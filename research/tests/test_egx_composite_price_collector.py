"""Offline contract tests for the live multi-provider EGX price adapter."""

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from agx_research.collectors.egx_prices import EgxCompositePriceCollector, _stockanalysis_columns
from agx_research.collectors.fetcher import HttpFetcher
from agx_research.collectors.raw import RawDocumentRepository
from agx_research.collectors.service import CollectionService
from agx_research.config import Horizon
from agx_research.data.mock_provider import LocalCsvDataProvider
from agx_research.financials.collected import CollectedFinancialStatementProvider
from agx_research.market_memory.memory import MarketMemory
from agx_research.meta.readiness import assess_decision_readiness
from agx_research.production.collector_plan import build_live_collector
from agx_research.sources.catalog import seed_sources
from agx_research.universe.provider import MappingUniverseProvider
from agx_research.universe.sector import StaticSectorProvider

CAIRO = ZoneInfo("Africa/Cairo")


def price_spec():
    return next(source for source in seed_sources() if source.id == "egx_price_composite")


def yahoo_payload(ticker="COMI", latest="2026-07-26"):
    timestamp = int(datetime.fromisoformat(f"{latest}T12:00:00+00:00").timestamp())
    return json.dumps(
        {
            "chart": {
                "result": [
                    {
                        "meta": {"symbol": f"{ticker}.CA"},
                        "timestamp": [timestamp],
                        "indicators": {
                            "quote": [
                                {
                                    "open": [70.0],
                                    "high": [72.0],
                                    "low": [69.0],
                                    "close": [71.5],
                                    "volume": [123456],
                                }
                            ]
                        },
                        "events": {
                            "dividends": {str(timestamp): {"date": timestamp, "amount": 1.25}},
                            "splits": {
                                str(timestamp - 1): {
                                    "date": timestamp,
                                    "numerator": 2,
                                    "denominator": 1,
                                    "splitRatio": "2:1",
                                }
                            },
                        },
                    }
                ],
                "error": None,
            },
        }
    )


STOCK_PAYLOAD = """<script>data:[
{a:71.4,c:71.5,h:72,l:69,o:70,t:"2026-07-26",v:123456,ch:1.2},
{a:68,c:68,h:69,l:67,o:67.5,t:"2026-07-25",v:111000,ch:.5}
],created_at:"now"</script>"""

# Captured from the live page on 2026-12-08, when StockAnalysis replaced its
# per-row history objects with one columnar block. Columns are newest-first.
STOCK_COLUMNS_PAYLOAD = """<script>self.__next_f.push([1,"cols:["t","o","h","l","c","v"],v:[["2026-12-07","2026-12-06"],[72.45,69.02],[72.6,72.7],[70.75,68.05],[70.83,72.45],[1163160,2912923]]"])</script>"""

# Quote-block-only pages, captured 2026-12-08. ORHD publishes no history table
# at all and quotes a LATER trade date, so its prior close is the session
# before; CSAG quotes the very session it would be filling.
QUOTE_ONLY_LATER_TRADE_DATE = """<script>quote:{e:false,p:11.04,c:-.16,cp:-1.428571,cdr:-1,cl:11.2,o:11.2,h:11.26,l:10.98,v:7100742,u:"At close: Dec 8, 2026",td:"2026-12-08",ms:"closed"}</script>"""

QUOTE_ONLY_SAME_TRADE_DATE = """<script>quote:{e:false,p:34.43,c:.09,cp:.262085,cdr:1,cl:34.34,o:34.34,h:35,l:34.34,v:135874,u:"At close: Dec 7, 2026",td:"2026-12-07",ms:"open"}</script>"""

MUBASHER_PAYLOAD = """
<div class="market-summary__last-price">15.47</div>
<div>Open</div><div class="market-summary__block-number">15.46</div>
<div>High</div><div class="market-summary__block-number">15.65</div>
<div>Low</div><div class="market-summary__block-number">15.40</div>
<div>Volume</div><div class="market-summary__block-number">517,127</div>
"""


class MappingFetcher:
    def __init__(self, content):
        self.content = content
        self.calls = []

    def fetch_text(self, url, spec):
        self.calls.append(url)
        value = self.content[url]
        if isinstance(value, Exception):
            raise value
        return value


def test_parse_yahoo_price_and_corporate_actions():
    """The Yahoo parser stays pinned even though the leg is no longer fetched.

    Its robots.txt disallows the chart endpoint for every ticker, so the leg was
    removed from ``_fetch_symbol``; the parser is kept so a source that becomes
    fetchable again cannot rot, and so the corporate-action shape it produced is
    still covered.
    """
    ticker = "COMI"
    url = EgxCompositePriceCollector.yahoo_url(ticker)
    collector = EgxCompositePriceCollector(
        price_spec(),
        [ticker],
        fetcher=MappingFetcher({}),
        now=lambda: datetime(2026, 7, 26, 15, tzinfo=CAIRO),
    )
    yahoo = collector._document("yahoo", ticker, url, yahoo_payload())
    batch = collector.parse(yahoo)
    assert [(bar.ticker, bar.trade_date, bar.close) for bar in batch.price_bars] == [
        ("COMI", date(2026, 7, 26), 71.5)
    ]
    assert {event.event_type for event in batch.corporate_events} == {"dividend", "stock_split"}


def test_yahoo_chart_endpoint_is_never_requested():
    """The dead Yahoo leg must not cost a request per ticker."""
    ticker = "COMI"
    stock_url = EgxCompositePriceCollector.stockanalysis_urls(ticker)[0]
    fetcher = MappingFetcher({stock_url: STOCK_PAYLOAD})
    collector = EgxCompositePriceCollector(
        price_spec(),
        [ticker],
        fetcher=fetcher,
        now=lambda: datetime(2026, 7, 26, 15, tzinfo=CAIRO),
    )
    documents = collector.fetch()
    assert [collector._metadata(document.original_url)["provider"] for document in documents] == [
        "stockanalysis"
    ]
    assert all("yahoo" not in url for url in fetcher.calls)
    assert "yahoo" not in str(collector.fetch_failures)


def test_stockanalysis_history_is_materialized(tmp_path: Path):
    ticker = "COMI"
    stock_url = EgxCompositePriceCollector.stockanalysis_urls(ticker)[0]
    fetcher = MappingFetcher({stock_url: STOCK_PAYLOAD})
    collector = EgxCompositePriceCollector(
        price_spec(),
        [ticker],
        fetcher=fetcher,
        now=lambda: datetime(2026, 7, 26, 15, tzinfo=CAIRO),
    )
    result = CollectionService(
        tmp_path, raw_documents=RawDocumentRepository(tmp_path / "raw.json")
    ).run(collector, expected_records=1)
    csv_text = (tmp_path / "prices" / "COMI.csv").read_text(encoding="utf-8")
    assert result.documents_fetched == 1
    assert "2026-07-26,70.0,72.0,69.0,71.5,123456" in csv_text
    assert "2026-07-25,67.5,69.0,67.0,68.0,111000" in csv_text


def test_parse_stockanalysis_columnar_history_block():
    """The 2026-12-08 columnar page shape must produce the same bars as the old rows."""
    ticker = "COMI"
    fetcher = MappingFetcher(
        {
            EgxCompositePriceCollector.yahoo_url(ticker): yahoo_payload(),
            EgxCompositePriceCollector.stockanalysis_urls(ticker)[0]: STOCK_COLUMNS_PAYLOAD,
        }
    )
    collector = EgxCompositePriceCollector(
        price_spec(),
        [ticker],
        fetcher=fetcher,
        now=lambda: datetime(2026, 12, 8, 9, 0, tzinfo=CAIRO),
    )
    documents = collector.fetch()
    stock = next(d for d in documents if "provider=stockanalysis" in d.original_url)
    bars = sorted(collector.parse(stock).price_bars, key=lambda bar: bar.trade_date)
    assert [(bar.trade_date, bar.open, bar.close, bar.volume) for bar in bars] == [
        (date(2026, 12, 6), 69.02, 72.45, 2912923),
        (date(2026, 12, 7), 72.45, 70.83, 1163160),
    ]


def test_parse_stockanalysis_keeps_the_object_rows_when_both_shapes_are_present():
    """The old shape stays the first attempt, so a page carrying both never double-counts."""
    ticker = "COMI"
    fetcher = MappingFetcher(
        {
            EgxCompositePriceCollector.yahoo_url(ticker): yahoo_payload(),
            EgxCompositePriceCollector.stockanalysis_urls(ticker)[0]: (
                STOCK_PAYLOAD + STOCK_COLUMNS_PAYLOAD
            ),
        }
    )
    collector = EgxCompositePriceCollector(
        price_spec(),
        [ticker],
        fetcher=fetcher,
        now=lambda: datetime(2026, 12, 8, 9, 0, tzinfo=CAIRO),
    )
    documents = collector.fetch()
    stock = next(d for d in documents if "provider=stockanalysis" in d.original_url)
    bars = collector.parse(stock).price_bars
    assert sorted(bar.trade_date for bar in bars) == [date(2026, 7, 25), date(2026, 7, 26)]


def test_latest_stockanalysis_date_reads_the_columnar_block():
    assert EgxCompositePriceCollector._latest_stockanalysis_date(STOCK_COLUMNS_PAYLOAD) == date(
        2026, 12, 7
    )


def test_columnar_stockanalysis_close_is_not_the_previous_close():
    """The quote block's cl is the prior close; only the c column is that session's close."""
    columns = _stockanalysis_columns(STOCK_COLUMNS_PAYLOAD)
    assert columns is not None
    dates, _opens, _highs, _lows, closes, _volumes = columns
    assert dict(zip(dates, closes, strict=True))["2026-12-07"] == 70.83


def _parse_stockanalysis_payload(payload, *, now):
    ticker = "COMI"
    fetcher = MappingFetcher(
        {
            EgxCompositePriceCollector.yahoo_url(ticker): yahoo_payload(),
            EgxCompositePriceCollector.stockanalysis_urls(ticker)[0]: payload,
        }
    )
    collector = EgxCompositePriceCollector(price_spec(), [ticker], fetcher=fetcher, now=lambda: now)
    documents = collector.fetch()
    stock = next(d for d in documents if "provider=stockanalysis" in d.original_url)
    return collector.parse(stock).price_bars


def test_history_table_present_is_unchanged_and_never_uses_the_quote_block():
    bars = _parse_stockanalysis_payload(
        STOCK_COLUMNS_PAYLOAD, now=datetime(2026, 12, 8, 21, 0, tzinfo=CAIRO)
    )
    assert sorted(bar.trade_date for bar in bars) == [date(2026, 12, 6), date(2026, 12, 7)]
    assert all(bar.source is None for bar in bars)


def test_missing_table_fills_the_session_before_a_later_trade_date():
    """ORHD: quote trade date Dec-8, so Dec-7's close is the prior-close field."""
    bars = _parse_stockanalysis_payload(
        QUOTE_ONLY_LATER_TRADE_DATE, now=datetime(2026, 12, 8, 21, 0, tzinfo=CAIRO)
    )
    assert len(bars) == 1
    [bar] = bars
    assert bar.trade_date == date(2026, 12, 7)
    assert bar.close == 11.2
    assert bar.source == "stockanalysis_quote_prior_close"


def test_missing_table_refuses_the_quote_blocks_own_trade_date():
    """CSAG: the quote's trade date is the session itself, so its last price is never a close."""
    bars = _parse_stockanalysis_payload(
        QUOTE_ONLY_SAME_TRADE_DATE, now=datetime(2026, 12, 8, 21, 0, tzinfo=CAIRO)
    )
    assert [bar.trade_date for bar in bars] == [date(2026, 12, 6)]
    assert bars[0].close == 34.34
    assert 34.43 not in [bar.close for bar in bars]


def test_quote_block_fallback_refuses_a_session_that_has_not_closed_yet():
    """A quote dated before the last completed session cannot reach forward."""
    bars = _parse_stockanalysis_payload(
        QUOTE_ONLY_LATER_TRADE_DATE, now=datetime(2026, 12, 3, 9, 0, tzinfo=CAIRO)
    )
    assert bars == []


def test_per_ticker_fallback_reaches_mubasher_after_close():
    ticker = "ICFC"
    yahoo_url = EgxCompositePriceCollector.yahoo_url(ticker)
    stock_urls = EgxCompositePriceCollector.stockanalysis_urls(ticker)
    mubasher_url = EgxCompositePriceCollector.mubasher_url(ticker)
    fetcher = MappingFetcher(
        {
            yahoo_url: yahoo_payload(ticker, latest="2026-07-19"),
            stock_urls[0]: KeyError("not found"),
            stock_urls[1]: KeyError("not found"),
            mubasher_url: MUBASHER_PAYLOAD,
        }
    )
    collector = EgxCompositePriceCollector(
        price_spec(),
        [ticker],
        fetcher=fetcher,
        now=lambda: datetime(2026, 7, 26, 15, tzinfo=CAIRO),
    )
    documents = collector.fetch()
    mubasher = next(d for d in documents if "provider=mubasher" in d.original_url)
    [bar] = collector.parse(mubasher).price_bars
    assert (bar.ticker, bar.trade_date, bar.close, bar.volume) == (
        "ICFC",
        date(2026, 7, 26),
        15.47,
        517127,
    )


def test_mubasher_snapshot_is_stamped_with_the_session_it_represents():
    """A late-evening run stamps the session it just saw close, not the run date.

    The snapshot page has no date field, so the only date the leg can honestly
    claim is the session whose close has passed. It must also stop asserting
    market_complete, because a quote page cannot attest that the close settled.
    """
    ticker = "ICFC"
    yahoo_url = EgxCompositePriceCollector.yahoo_url(ticker)
    stock_urls = EgxCompositePriceCollector.stockanalysis_urls(ticker)
    mubasher_url = EgxCompositePriceCollector.mubasher_url(ticker)
    fetcher = MappingFetcher(
        {
            yahoo_url: yahoo_payload(ticker, latest="2026-07-19"),
            stock_urls[0]: KeyError("not found"),
            stock_urls[1]: KeyError("not found"),
            mubasher_url: MUBASHER_PAYLOAD,
        }
    )
    collector = EgxCompositePriceCollector(
        price_spec(),
        [ticker],
        fetcher=fetcher,
        now=lambda: datetime(2026, 7, 26, 23, 18, tzinfo=CAIRO),
    )
    documents = collector.fetch()
    mubasher = next(d for d in documents if "provider=mubasher" in d.original_url)
    [bar] = collector.parse(mubasher).price_bars
    assert bar.trade_date == date(2026, 7, 26)
    assert "trade_date=2026-07-26" in mubasher.original_url
    assert "market_complete" not in mubasher.original_url


def test_mubasher_fills_the_session_when_the_history_leg_has_nothing():
    """With the Yahoo leg gone the snapshot fallback is the only other leg.

    It is fetched after the Sun-Thu close when StockAnalysis has not published
    the session, and it is stamped with the session it belongs to.
    """
    ticker = "IEEC"
    stock_urls = EgxCompositePriceCollector.stockanalysis_urls(ticker)
    mubasher_url = EgxCompositePriceCollector.mubasher_url(ticker)
    collector = EgxCompositePriceCollector(
        price_spec(),
        [ticker],
        fetcher=MappingFetcher(
            {
                stock_urls[0]: KeyError("not found"),
                stock_urls[1]: KeyError("not found"),
                mubasher_url: MUBASHER_PAYLOAD,
            }
        ),
        now=lambda: datetime(2026, 7, 26, 15, tzinfo=CAIRO),
    )

    documents = collector.fetch()

    assert [collector._metadata(document.original_url)["provider"] for document in documents] == [
        "mubasher",
    ]
    assert "trade_date=2026-07-26" in documents[0].original_url


def test_universe_symbols_are_injected_without_a_fixed_ticker_list():
    fetcher = MappingFetcher({})
    collector = build_live_collector(
        "egx_price_composite",
        price_spec(),
        fetcher=fetcher,
        tickers=["AAA", "BBB"],
    )
    assert isinstance(collector, EgxCompositePriceCollector)
    assert collector.symbols == ["AAA", "BBB"]


def test_live_wiring_preserves_shared_robots_policy_for_price_collector():
    shared = HttpFetcher(respect_robots=True, timeout_seconds=7)
    collector = build_live_collector(
        "egx_price_composite",
        price_spec(),
        fetcher=shared,
        tickers=["COMI"],
    )
    assert collector.fetcher is shared
    assert collector.fetcher.respect_robots is True
    assert collector.fetcher.timeout_seconds == 7
    assert collector.spec.retry_policy.max_attempts == 2


def test_collected_prices_reach_market_memory_and_decision_readiness(tmp_path: Path):
    as_of = date(2026, 7, 26)
    rows = []
    for offset in range(20):
        day = as_of - timedelta(days=offset)
        rows.append(f'{{a:10,c:10,h:11,l:9,o:10,t:"{day.isoformat()}",v:100000,ch:0}}')
    stock_payload = f"<script>data:[{','.join(rows)}],created_at:'now'</script>"
    ticker = "NEWC"
    yahoo_url = EgxCompositePriceCollector.yahoo_url(ticker)
    stock_url = EgxCompositePriceCollector.stockanalysis_urls(ticker)[0]
    collector = EgxCompositePriceCollector(
        price_spec(),
        [ticker],
        fetcher=MappingFetcher(
            {
                yahoo_url: KeyError("not listed"),
                stock_url: stock_payload,
            }
        ),
        now=lambda: datetime(2026, 7, 26, 15, tzinfo=CAIRO),
    )
    CollectionService(tmp_path).run(collector, expected_records=20)

    universe = MappingUniverseProvider({ticker: "New constituent"})
    state = MarketMemory(
        LocalCsvDataProvider(tmp_path),
        universe,
        StaticSectorProvider({}),
        lookback_days=30,
    ).reconstruct(as_of)
    [readiness] = assess_decision_readiness(
        state,
        CollectedFinancialStatementProvider(tmp_path),
        [],
    )
    assert state.dataset_snapshot.tickers == [ticker]
    assert readiness.price_observations == 20
    assert readiness.latest_price_date == as_of
    # Collection reachability is necessary but no longer sufficient for a
    # decision: micro readiness also requires enough history and validated
    # micro-horizon knowledge.
    assert Horizon.MICRO not in readiness.ready_horizons
    assert readiness.horizon_blockers[Horizon.MICRO]
    assert all("price" not in blocker.lower() for blocker in readiness.blockers)
