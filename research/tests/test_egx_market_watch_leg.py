"""The exchange market-watch leg: one request, dated by writeTime."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from agx_research.collectors.egx_prices import (
    EGX_BFF_MARKET_WATCH,
    EgxCompositePriceCollector,
)
from agx_research.collectors.price_reconciliation import (
    _precedence,
    reconcile_session,
)
from agx_research.sources.catalog import seed_sources

CAIRO = ZoneInfo("Africa/Cairo")


def market_payload(rows: list[dict]) -> str:
    return json.dumps({"data": {"data": rows}})


def row(ticker: str, close: float, *, write_time="202612081535", last_trade="2026-12-07T00:00:00",
        currency="Egyptian Pound", open_price=None, high=None, low=None, volume=1000):
    return {
        "reuters": f"{ticker}.CA",
        "closePrice": close,
        "openPrice": open_price if open_price is not None else close,
        "high": high if high is not None else close,
        "low": low if low is not None else close,
        "volume": volume,
        "curr": currency,
        "writeTime": write_time,
        "lastTradeDate": last_trade,
    }


class MarketWatchFetcher:
    """Serves the market-watch URL and fails every other leg."""

    def __init__(self, payload: str):
        self.payload = payload
        self.calls: list[str] = []

    def fetch_text(self, url, spec, *, headers=None):
        self.calls.append(url)
        if url == EGX_BFF_MARKET_WATCH:
            assert headers and headers.get("x-egx-bff-request") == "1"
            assert headers.get("Accept") == "application/json"
            return self.payload
        raise RuntimeError(f"unexpected fetch: {url}")


def spec():
    return next(s for s in seed_sources() if s.id == "egx_price_composite")


def collector_for(payload: str, symbols=("ABUK", "IRON"), now=None):
    fetcher = MarketWatchFetcher(payload)
    collector = EgxCompositePriceCollector(
        spec(),
        list(symbols),
        fetcher=fetcher,
        now=now or (lambda: datetime(2026, 12, 8, 16, 0, tzinfo=CAIRO)),
    )
    return collector, fetcher


def bars_by_ticker(collector):
    documents = collector.fetch()
    assert len(documents) == 1, [d.original_url for d in documents]
    batch = collector.parse(documents[0])
    return {bar.ticker: bar for bar in batch.price_bars}, batch


def test_one_request_carries_the_whole_market_and_the_exchange_close():
    payload = market_payload([row("ABUK", 68.25), row("IRON", 24.92), row("COMI", 126.11)])
    collector, fetcher = collector_for(payload)

    bars, _ = bars_by_ticker(collector)

    assert fetcher.calls.count(EGX_BFF_MARKET_WATCH) == 1
    assert set(bars) == {"ABUK", "IRON"}
    assert bars["ABUK"].close == 68.25
    assert bars["IRON"].close == 24.92
    assert bars["IRON"].trade_date.isoformat() == "2026-12-08"


def test_the_session_comes_from_write_time_not_last_trade_date():
    # On 2026-12-08 the whole market carried lastTradeDate 2026-12-07 beside a
    # 15:35 writeTime. Dating from the former would stamp the wrong session.
    payload = market_payload([row("ABUK", 68.25, write_time="202612081535",
                                  last_trade="2026-12-07T00:00:00")])
    collector, _ = collector_for(payload)

    bars, _ = bars_by_ticker(collector)

    assert bars["ABUK"].trade_date.isoformat() == "2026-12-08"


def test_an_intraday_write_time_is_refused():
    payload = market_payload([row("ABUK", 68.25, write_time="202612081130")])
    collector, _ = collector_for(payload)

    bars, batch = bars_by_ticker(collector)

    assert bars == {}
    assert any("no post-close writeTime" in warning for warning in batch.parse_warnings)


def test_a_stamp_between_the_close_and_the_settlement_is_refused():
    # The exchange settles at 15:35. A 14:35 stamp is a live quote, not the
    # close, so a run in that window must publish nothing rather than a
    # snapshot dressed as a close.
    payload = market_payload([row("ABUK", 68.25, write_time="202612081435")])
    collector, _ = collector_for(payload)

    bars, batch = bars_by_ticker(collector)

    assert bars == {}
    assert any("no post-close writeTime" in warning for warning in batch.parse_warnings)


def test_the_settled_stamp_is_accepted():
    payload = market_payload([row("ABUK", 68.25, write_time="202612081535")])
    collector, _ = collector_for(payload)

    bars, _ = bars_by_ticker(collector)

    assert bars["ABUK"].trade_date.isoformat() == "2026-12-08"


def test_a_row_in_another_currency_is_skipped():
    payload = market_payload([row("ABUK", 1.41, currency="US Dollar")])
    collector, _ = collector_for(payload)

    bars, batch = bars_by_ticker(collector)

    assert bars == {}
    assert any("quoted in US Dollar" in warning for warning in batch.parse_warnings)


def test_a_ticker_outside_the_requested_symbols_is_ignored():
    payload = market_payload([row("ABUK", 68.25), row("COMI", 126.11)])
    collector, _ = collector_for(payload, symbols=("ABUK",))

    bars, _ = bars_by_ticker(collector)

    assert set(bars) == {"ABUK"}


def test_a_broken_payload_does_not_raise():
    collector, _ = collector_for("not json")
    documents = collector.fetch()
    batch = collector.parse(documents[0])
    assert batch.price_bars == []
    assert batch.parse_warnings


def test_the_exchange_leg_outranks_every_other_source():
    assert _precedence("egx_bff") < _precedence("stockanalysis")
    assert _precedence("stockanalysis") < _precedence("yahoo_finance")
    assert _precedence("yahoo") == _precedence("yahoo_finance")
    choice = reconcile_session(
        "ORAS", "2026-12-07",
        {"egx_bff": 749.90, "stockanalysis": 749.90, "yahoo": 749.88},
    )
    assert choice.accepted
    assert choice.source == "egx_bff"

def test_market_watch_only_returns_one_document_and_never_touches_a_symbol_leg():
    """A prices-only refresh is one request: no Yahoo, no StockAnalysis, no Mubasher."""
    collector, fetcher = collector_for(market_payload([row("IRON", 24.43)]))
    collector.market_watch_only = True

    documents = collector.fetch()

    assert [document.original_url.split("#")[0] for document in documents] == [EGX_BFF_MARKET_WATCH]
    assert fetcher.calls == [EGX_BFF_MARKET_WATCH]


def test_market_watch_only_refuses_to_return_nothing_when_the_exchange_leg_fails():
    """With no other leg to fall back to, a failed request must fail the run."""
    class FailingFetcher:
        def fetch_text(self, url, spec, *, headers=None):
            raise RuntimeError("exchange unavailable")

    collector = EgxCompositePriceCollector(
        spec(),
        ["IRON"],
        fetcher=FailingFetcher(),
        now=lambda: datetime(2026, 12, 9, 16, 0, tzinfo=CAIRO),
        market_watch_only=True,
    )

    try:
        collector.fetch()
    except RuntimeError as exc:
        assert "prices-only refresh" in str(exc)
    else:  # pragma: no cover - the assertion below is the real failure signal
        raise AssertionError("a prices-only refresh must not silently return no documents")

