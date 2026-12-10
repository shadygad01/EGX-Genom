"""Multi-provider EGX daily-price collector.

The collector is intentionally one capability adapter: the exchange's own
market-watch feed supplies the official close for the whole market in one
request, StockAnalysis supplies the recent daily history, and Mubasher is a
post-close snapshot fallback for a symbol that leg has not updated. The Yahoo
chart leg is no longer attempted: its robots.txt disallows the endpoint for
every ticker, so it is a recorded dead source (see ``sources/catalog.py``)
rather than a leg that fails once per symbol. Symbols are injected by the
production ``UniverseProvider``; this module owns no index constituent list.
"""

from __future__ import annotations

import html
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from agx_research.collectors.base import CollectionBatch, Collector
from agx_research.collectors.raw import RawDocument, build_raw_document
from agx_research.data.schemas import CorporateEvent, PriceBar

_CAIRO = ZoneInfo("Africa/Cairo")
_MARKET_CLOSE = time(14, 30)

# The exchange's own market-watch endpoint: one JSON document for the whole
# market, carrying closePrice per ticker stamped with the exchange's writeTime
# (YYYYMMDDHHMM, 15:35 Cairo on a trading day). Undocumented and fragile, so it
# is fetched once per run and never polled.
EGX_BFF_MARKET_WATCH = (
    "https://beta.egx.com.eg/api/bff/egx/market-watch"
    "?Page=1&PageSize=400&SortBy=value&SortDescending=true"
)
EGX_BFF_HEADERS = {"x-egx-bff-request": "1", "Accept": "application/json"}
# The exchange settles the session's close and stamps writeTime at 15:35. A
# stamp before 15:30 is an intraday snapshot: its price is a live quote, not
# the official close, so it must never be written as one.
EGX_BFF_SETTLED = time(15, 30)
_EGX_BFF_CURRENCY = "Egyptian Pound"
_TRADING_WEEKDAYS = {6, 0, 1, 2, 3}  # Sun..Thu, Monday=0


def last_completed_session(now: datetime) -> date:
    """Newest EGX session whose close has already passed.

    The history leg (StockAnalysis) publishes today's bar only after the
    exchange settles it, so before that the newest usable close is the previous
    session's. Judging staleness against this date instead of a three-day window
    is what lets the post-close snapshot leg fill a close the history leg has
    not published yet.
    """
    local = now.astimezone(_CAIRO)
    day = local.date()
    if not (local.weekday() in _TRADING_WEEKDAYS and local.time() >= _MARKET_CLOSE):
        day -= timedelta(days=1)
    while day.weekday() not in _TRADING_WEEKDAYS:
        day -= timedelta(days=1)
    return day
_NUMBER = r"-?(?:\d+(?:\.\d*)?|\.\d+)"
_SA_TABLE_KEY = 'cols:["t","o","h","l","c","v"],v:'


_SA_QUOTE_BODY = re.compile(r"quote:\{(?P<body>[^{}]*)\}")


def _previous_session(day: date) -> date:
    """The trading session immediately before ``day`` on the Sun-Thu calendar."""
    previous = day - timedelta(days=1)
    while previous.weekday() not in _TRADING_WEEKDAYS:
        previous -= timedelta(days=1)
    return previous


def _stockanalysis_quote(payload: str) -> tuple[date, float] | None:
    """Return the quote block's (trade_date, prior_close) when both are present."""
    match = _SA_QUOTE_BODY.search(payload)
    if not match:
        return None
    body = match["body"]
    trade_date_match = re.search(r'td:"(?P<date>\d{4}-\d{2}-\d{2})"', body)
    prior_close_match = re.search(rf"\bcl:(?P<close>{_NUMBER})", body)
    if not trade_date_match or not prior_close_match:
        return None
    try:
        return (
            date.fromisoformat(trade_date_match["date"]),
            float(prior_close_match["close"]),
        )
    except ValueError:
        return None


def _stockanalysis_columns(payload: str) -> list[list] | None:
    """Return the columnar history block as [dates, open, high, low, close, volume].

    StockAnalysis served one object per history row until 2026-12-08, when the
    same data started arriving as a single ``cols``/``v`` block whose columns
    are newest-first. The block is plain JSON, so it is located by
    bracket-matching and decoded whole rather than pattern-matched field by
    field: that keeps the parse independent of key order, whitespace and the
    next cosmetic change to the page.
    """
    index = payload.find(_SA_TABLE_KEY)
    if index < 0:
        return None
    start = payload.find("[", index + len(_SA_TABLE_KEY))
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for position in range(start, len(payload)):
        character = payload[position]
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character == "[":
            depth += 1
        elif character == "]":
            depth -= 1
            if depth == 0:
                try:
                    columns = json.loads(payload[start : position + 1])
                except json.JSONDecodeError:
                    return None
                if isinstance(columns, list) and len(columns) == 6:
                    return columns
                return None
    return None


_SA_ROW = re.compile(
    rf"\{{a:(?P<adjusted>{_NUMBER}),c:(?P<close>{_NUMBER}),"
    rf"h:(?P<high>{_NUMBER}),l:(?P<low>{_NUMBER}),o:(?P<open>{_NUMBER}),"
    rf't:"(?P<date>\d{{4}}-\d{{2}}-\d{{2}})",v:(?P<volume>{_NUMBER})'
)


class EgxCompositePriceCollector(Collector):
    """Fetch and merge three public EGX price surfaces per Universe symbol."""

    name = "EgxCompositePriceCollector"
    version = "1.0.0"

    def __init__(
        self,
        spec,
        symbols: list[str],
        fetcher=None,
        *,
        now=None,
        market_watch_only: bool = False,
    ):
        super().__init__(spec, fetcher)
        self.symbols = sorted({symbol.strip().upper() for symbol in symbols if symbol.strip()})
        # A prices-only refresh fetches the exchange's single market-watch
        # document and nothing else: no per-symbol legs, one request, seconds.
        # The full run leaves this False and keeps every cross-source leg.
        self.market_watch_only = market_watch_only
        self._now = now or (lambda: datetime.now(_CAIRO))
        self.fetch_failures: dict[str, list[str]] = {}

    @staticmethod
    def yahoo_url(ticker: str) -> str:
        query = urlencode({"range": "max", "interval": "1d", "events": "div,splits"})
        return f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}.CA?{query}"

    @staticmethod
    def stockanalysis_urls(ticker: str) -> tuple[str, str]:
        base = "https://stockanalysis.com/quote/egx"
        return (f"{base}/{ticker}/history/", f"{base}/{ticker}.CA/history/")

    @staticmethod
    def mubasher_url(ticker: str) -> str:
        return f"https://english.mubasher.info/markets/EGX/stocks/{ticker}/"

    def _document(
        self, provider: str, ticker: str, url: str, payload: str, **metadata
    ) -> RawDocument:
        fragment = urlencode({"provider": provider, "ticker": ticker, **metadata})
        return build_raw_document(
            source_id=self.spec.id,
            collector=self.name,
            collector_version=self.version,
            original_url=f"{url}#{fragment}",
            content_text=payload,
            schema_version=self.spec.schema_version,
            license=self.spec.license,
        )

    def _try_fetch(self, ticker: str, provider: str, urls: tuple[str, ...]):
        errors: list[str] = []
        for url in urls:
            try:
                return url, self.fetcher.fetch_text(url, self.spec)
            except Exception as exc:  # noqa: BLE001 - injected fetchers share no exception base
                errors.append(f"{type(exc).__name__}: {exc}")
        self.fetch_failures.setdefault(ticker, []).append(f"{provider}: {' | '.join(errors)}")
        return None

    @staticmethod
    def _latest_yahoo_date(payload: str) -> date | None:
        try:
            result = json.loads(payload)["chart"]["result"][0]
            timestamps = result.get("timestamp") or []
            quote = result["indicators"]["quote"][0]
            fields = ("open", "high", "low", "close", "volume")
            arrays = {field: quote.get(field) or [] for field in fields}
            complete_timestamps = [
                timestamp
                for index, timestamp in enumerate(timestamps)
                if all(
                    index < len(arrays[field]) and arrays[field][index] is not None
                    for field in fields
                )
            ]
            return (
                datetime.fromtimestamp(max(complete_timestamps), UTC).date()
                if complete_timestamps
                else None
            )
        except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError):
            return None

    @staticmethod
    def _latest_stockanalysis_date(payload: str) -> date | None:
        dates = []
        for match in _SA_ROW.finditer(payload):
            try:
                dates.append(date.fromisoformat(match["date"]))
            except ValueError:
                continue
        if not dates:
            columns = _stockanalysis_columns(payload)
            if columns:
                for raw_date in columns[0]:
                    try:
                        dates.append(date.fromisoformat(str(raw_date)))
                    except ValueError:
                        continue
        return max(dates) if dates else None

    def _fetch_symbol(self, ticker: str, now: datetime) -> list[RawDocument]:
        documents: list[RawDocument] = []
        # The Yahoo chart endpoint is no longer attempted. Its robots.txt
        # disallows /v8/finance/chart/ for every ticker (verified 2026-12-10
        # across all eleven holdings), so the leg could only ever fail, and a
        # per-ticker failure line for a source that is never allowed to be
        # fetched buries the failures that matter. Prices are carried by the
        # exchange's own market watch and StockAnalysis, which still
        # cross-check each other session by session.
        stock = self._try_fetch(ticker, "stockanalysis", self.stockanalysis_urls(ticker))
        stock_latest = None
        if stock:
            url, payload = stock
            stock_latest = self._latest_stockanalysis_date(payload)
            documents.append(self._document("stockanalysis", ticker, url, payload))

        # Mubasher exposes an intraday snapshot, not a dated historical API.
        # Use it after the Sun-Thu close whenever the history leg has not got
        # the last completed session yet -- that is exactly the window in which
        # a table claiming "today" would otherwise show a two-day-old close.
        session = last_completed_session(now)
        stale_stock = stock_latest is None or stock_latest < session
        market_closed = now.weekday() in {6, 0, 1, 2, 3} and now.time() >= _MARKET_CLOSE
        if stale_stock and market_closed:
            mubasher = self._try_fetch(ticker, "mubasher", (self.mubasher_url(ticker),))
            if mubasher:
                url, payload = mubasher
                # The page carries no date of its own, and the snapshot it
                # serves is the latest trade on the session that has just
                # closed, so stamp it with that session -- not with the run's
                # own calendar date, which is a different day for any run after
                # midnight. The leg is deliberately NOT marked market_complete:
                # the payload is a quote page, so a settled close is something
                # this leg cannot attest to, and nothing downstream reads the
                # flag to soften that claim.
                documents.append(
                    self._document(
                        "mubasher",
                        ticker,
                        url,
                        payload,
                        trade_date=session.isoformat(),
                    )
                )
        return documents

    def fetch(self) -> list[RawDocument]:
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=_CAIRO)
        now = now.astimezone(_CAIRO)

        # One request for the whole market, made once per run. Its close is the
        # exchange's own record for every symbol it lists, which is what makes
        # the page carry the session on the day it closed rather than a session
        # behind; a failure here is tolerated and the other legs still run.
        documents: list[RawDocument] = []
        market = self._fetch_market_watch()
        if market is None and self.market_watch_only:
            raise RuntimeError(
                "The EGX market-watch request failed and this is a prices-only "
                "refresh: there is no other leg to fall back to."
            )
        if market is not None:
            documents.append(market)
        if self.market_watch_only:
            return documents

        # Network latency dominates a 101-symbol run. Fetch a small bounded
        # number of symbols concurrently, then consume futures in Universe
        # order so each ticker's provider overwrite order and the archive are
        # deterministic.
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(self.symbols)))) as executor:
            futures = [executor.submit(self._fetch_symbol, ticker, now) for ticker in self.symbols]
            documents.extend(document for future in futures for document in future.result())
        if not documents:
            raise RuntimeError(
                "Every StockAnalysis and eligible Mubasher request failed; "
                "no EGX price document was collected."
            )
        return documents

    @staticmethod
    def _metadata(url: str) -> dict[str, str]:
        values = parse_qs(urlsplit(url).fragment)
        return {key: items[-1] for key, items in values.items() if items}

    @classmethod
    def provider_for_document(cls, document: RawDocument) -> str | None:
        """Return the registry id of the provider leg that produced a raw document."""
        provider = cls._metadata(document.original_url).get("provider")
        return {
            "egx_bff": "egx_bff",
            "yahoo": "yahoo_finance",
            "stockanalysis": "stockanalysis",
            "mubasher": "mubasher",
        }.get(provider)

    def _fetch_market_watch(self) -> RawDocument | None:
        """One request for the whole market, or nothing at all.

        A failure is recorded and skipped: the exchange leg is the primary, not
        a prerequisite, and the historical legs still run behind it.
        """
        url = EGX_BFF_MARKET_WATCH
        try:
            try:
                payload = self.fetcher.fetch_text(url, self.spec, headers=EGX_BFF_HEADERS)
            except TypeError:
                # A fetcher that predates header support: the headers are the
                # only way the endpoint answers, so this leg then simply
                # fails and the historical legs carry the run.
                payload = self.fetcher.fetch_text(url, self.spec)
        except Exception as exc:  # noqa: BLE001 - injected fetchers share no exception base
            self.fetch_failures.setdefault("MARKET", []).append(
                f"egx_bff: {type(exc).__name__}: {exc}"
            )
            return None
        return self._document("egx_bff", "MARKET", url, payload)

    @staticmethod
    def _egx_bff_ticker(row: dict) -> str | None:
        """The ticker from the row's Reuters code ("COMI.CA")."""
        reuters = str(row.get("reuters") or "").strip().upper()
        if reuters.endswith(".CA") and len(reuters) > 3:
            return reuters[:-3]
        return None

    @staticmethod
    def _egx_bff_session(raw) -> date | None:
        """The session a row belongs to, from writeTime -- never lastTradeDate.

        On 2026-12-08 every one of the eleven holdings carried a closePrice
        stamped 202612081535 while lastTradeDate still read 2026-12-07, so a
        parser using the latter would stamp the wrong session for the whole
        market. A writeTime before the close is an intraday snapshot and is
        refused: its price is not a close.
        """
        text = str(raw or "").strip()
        if len(text) < 12 or not text[:12].isdigit():
            return None
        try:
            stamp = datetime.strptime(text[:12], "%Y%m%d%H%M").replace(tzinfo=_CAIRO)
        except ValueError:
            return None
        if stamp.time() < EGX_BFF_SETTLED:
            return None
        return stamp.date()

    @staticmethod
    def _egx_bff_number(raw) -> float | None:
        try:
            value = float(str(raw).replace(",", "").strip())
        except (TypeError, ValueError):
            return None
        return value

    def _parse_egx_bff(self, document: RawDocument, batch: CollectionBatch) -> None:
        try:
            payload = json.loads(document.content_text)
        except json.JSONDecodeError:
            batch.parse_warnings.append("EGX market-watch payload was not JSON.")
            return
        rows = payload.get("data") if isinstance(payload, dict) else None
        rows = rows.get("data") if isinstance(rows, dict) else None
        if not isinstance(rows, list):
            batch.parse_warnings.append("EGX market-watch payload carried no data rows.")
            return
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=_CAIRO)
        last_session = last_completed_session(now.astimezone(_CAIRO))
        for row in rows:
            if not isinstance(row, dict):
                continue
            ticker = self._egx_bff_ticker(row)
            if ticker is None or ticker not in self.symbols:
                continue
            currency = str(row.get("curr") or "").strip()
            if currency and currency != _EGX_BFF_CURRENCY:
                batch.parse_warnings.append(
                    f"{ticker}: exchange row was quoted in {currency}; skipped."
                )
                continue
            session = self._egx_bff_session(row.get("writeTime"))
            if session is None:
                batch.parse_warnings.append(
                    f"{ticker}: exchange row had no post-close writeTime; skipped."
                )
                continue
            if session > last_session:
                continue
            close = self._egx_bff_number(row.get("closePrice"))
            if close is None or close <= 0:
                continue
            batch.price_bars.append(
                PriceBar(
                    ticker=ticker,
                    trade_date=session,
                    open=self._egx_bff_number(row.get("openPrice")) or close,
                    high=self._egx_bff_number(row.get("high")) or close,
                    low=self._egx_bff_number(row.get("low")) or close,
                    close=close,
                    volume=int(self._egx_bff_number(row.get("volume")) or 0),
                )
            )

    @staticmethod
    def _parse_yahoo(document: RawDocument, ticker: str, batch: CollectionBatch) -> None:
        try:
            result = json.loads(document.content_text)["chart"]["result"][0]
            timestamps = result.get("timestamp") or []
            quote = result["indicators"]["quote"][0]
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            batch.parse_warnings.append(f"Yahoo payload has no chart result: {exc}")
            return

        fields = ("open", "high", "low", "close", "volume")
        arrays = {field: quote.get(field) or [] for field in fields}
        for index, timestamp in enumerate(timestamps):
            try:
                values = {field: arrays[field][index] for field in fields}
                if any(value is None for value in values.values()):
                    continue
                batch.price_bars.append(
                    PriceBar(
                        ticker=ticker,
                        trade_date=datetime.fromtimestamp(timestamp, UTC).date(),
                        open=float(values["open"]),
                        high=float(values["high"]),
                        low=float(values["low"]),
                        close=float(values["close"]),
                        volume=int(values["volume"]),
                    )
                )
            except (IndexError, TypeError, ValueError):
                continue

        events = result.get("events") or {}
        for kind, event_type in (("dividends", "dividend"), ("splits", "stock_split")):
            for event in events.get(kind, {}).values():
                try:
                    event_date = datetime.fromtimestamp(event["date"], UTC).date()
                except (KeyError, TypeError, ValueError, OSError):
                    continue
                details = {
                    key: event[key]
                    for key in ("amount", "numerator", "denominator", "splitRatio")
                    if key in event
                }
                batch.corporate_events.append(
                    CorporateEvent(
                        ticker=ticker,
                        event_date=event_date,
                        event_type=event_type,
                        description=f"Yahoo Finance reported {event_type.replace('_', ' ')}",
                        details=details,
                    )
                )

    def _parse_stockanalysis(
        self, document: RawDocument, ticker: str, batch: CollectionBatch
    ) -> None:
        # The per-row object shape is kept as the first attempt on purpose: it
        # is what every archived document and every recorded fixture uses, and
        # it must keep parsing even if the columnar block disappears again.
        for match in _SA_ROW.finditer(document.content_text):
            try:
                batch.price_bars.append(
                    PriceBar(
                        ticker=ticker,
                        trade_date=date.fromisoformat(match["date"]),
                        open=float(match["open"]),
                        high=float(match["high"]),
                        low=float(match["low"]),
                        close=float(match["close"]),
                        volume=int(float(match["volume"])),
                    )
                )
            except ValueError:
                continue
        if batch.price_bars:
            return
        columns = _stockanalysis_columns(document.content_text)
        if columns:
            dates, opens, highs, lows, closes, volumes = columns
            for index, raw_date in enumerate(dates):
                try:
                    batch.price_bars.append(
                        PriceBar(
                            ticker=ticker,
                            trade_date=date.fromisoformat(str(raw_date)),
                            open=float(opens[index]),
                            high=float(highs[index]),
                            low=float(lows[index]),
                            close=float(closes[index]),
                            volume=int(float(volumes[index])),
                        )
                    )
                except (IndexError, TypeError, ValueError):
                    continue
        if not batch.price_bars:
            self._fill_session_from_quote(document.content_text, ticker, batch)
        if not batch.price_bars:
            batch.parse_warnings.append("StockAnalysis embedded history rows were not found.")

    def _fill_session_from_quote(
        self, payload: str, ticker: str, batch: CollectionBatch
    ) -> None:
        """Recover the session before the quote's trade date from its prior close.

        Some tickers serve no history table at all, only a quote block. The
        quote's own trade date is refused on purpose: its last price is not
        evidence of an official close, and writing it as one would invent a
        number. The session immediately before that date is a different case --
        it has already closed, and the quote's prior-close field is that
        session's close. Bars recovered this way are tagged so the page can say
        where the number came from.
        """
        quote = _stockanalysis_quote(payload)
        if quote is None:
            return
        trade_date, prior_close = quote
        session = _previous_session(trade_date)
        if session >= trade_date or prior_close <= 0:
            return
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=_CAIRO)
        if session > last_completed_session(now.astimezone(_CAIRO)):
            return
        batch.price_bars.append(
            PriceBar(
                ticker=ticker,
                trade_date=session,
                open=prior_close,
                high=prior_close,
                low=prior_close,
                close=prior_close,
                volume=0,
                source="stockanalysis_quote_prior_close",
            )
        )

    @staticmethod
    def _mubasher_value(text: str, label: str) -> str | None:
        patterns = (
            rf">\s*{re.escape(label)}\s*<.*?market-summary__block-number[^>]*>\s*([^<]+)",
            rf"{re.escape(label)}\s*</[^>]+>\s*<[^>]*>\s*([^<]+)",
        )
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
            if match:
                return html.unescape(match.group(1)).strip().replace(",", "")
        return None

    @classmethod
    def _parse_mubasher(
        cls, document: RawDocument, ticker: str, metadata: dict[str, str], batch: CollectionBatch
    ) -> None:
        close_match = re.search(
            r"market-summary__last-price[^>]*>\s*([\d,.]+)",
            document.content_text,
            re.IGNORECASE,
        )
        values = {
            key: cls._mubasher_value(document.content_text, label)
            for key, label in (
                ("open", "Open"),
                ("high", "High"),
                ("low", "Low"),
                ("volume", "Volume"),
            )
        }
        if not close_match or any(value is None for value in values.values()):
            batch.parse_warnings.append("Mubasher market summary fields were incomplete.")
            return
        try:
            batch.price_bars.append(
                PriceBar(
                    ticker=ticker,
                    trade_date=date.fromisoformat(metadata["trade_date"]),
                    open=float(values["open"]),
                    high=float(values["high"]),
                    low=float(values["low"]),
                    close=float(close_match.group(1).replace(",", "")),
                    volume=int(float(values["volume"])),
                )
            )
        except (KeyError, ValueError) as exc:
            batch.parse_warnings.append(f"Mubasher snapshot was invalid: {exc}")

    def parse(self, document: RawDocument) -> CollectionBatch:
        metadata = self._metadata(document.original_url)
        batch = CollectionBatch(source_id=document.source_id, raw_document_id=document.id)
        ticker = metadata.get("ticker")
        provider = metadata.get("provider")
        if not ticker or not provider:
            batch.parse_warnings.append("Provider/ticker provenance metadata is missing.")
            return batch
        if provider == "egx_bff":
            self._parse_egx_bff(document, batch)
        elif provider == "yahoo":
            self._parse_yahoo(document, ticker, batch)
        elif provider == "stockanalysis":
            self._parse_stockanalysis(document, ticker, batch)
        elif provider == "mubasher":
            self._parse_mubasher(document, ticker, metadata, batch)
        else:
            batch.parse_warnings.append(f"Unknown provider {provider!r}.")
        return batch
