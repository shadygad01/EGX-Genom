"""The price a table calls "today" has to be the last session's close.

Two things are pinned here: which session counts as the last completed one
(Sun-Thu, 14:30 Cairo settle), and the collector's decision to fall back to the
post-close snapshot leg when neither history leg has that session yet.
"""

import json
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from agx_research.collectors.egx_prices import (
    EgxCompositePriceCollector,
    last_completed_session,
)
from agx_research.dashboard.holdings import last_completed_session as holdings_session
from agx_research.sources.catalog import seed_sources

CAIRO = ZoneInfo("Africa/Cairo")


def price_spec():
    return next(source for source in seed_sources() if source.id == "egx_price_composite")


def yahoo_payload(ticker: str, latest: str, close: float = 71.5) -> str:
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
                                    "close": [close],
                                    "volume": [123456],
                                }
                            ]
                        },
                    }
                ]
            }
        }
    )


def stockanalysis_payload(latest: str) -> str:
    return (
        'self.__next_f.push([1,"'
        f'{{a:70.0,c:71.5,h:72.0,l:69.0,o:70.0,t:"{latest}",v:123456}}'
        '"])'
    )


MUBASHER_PAYLOAD = """
<div class="market-summary__last-price">71.90</div>
<div>Open</div><div class="market-summary__block-number">70.10</div>
<div>High</div><div class="market-summary__block-number">72.30</div>
<div>Low</div><div class="market-summary__block-number">69.50</div>
<div>Volume</div><div class="market-summary__block-number">517,127</div>
"""


class MappingFetcher:
    def __init__(self, content):
        self.content = content
        self.calls = []

    def fetch_text(self, url, spec):
        self.calls.append(url)
        value = self.content.get(url)
        if value is None:
            raise KeyError(url)
        if isinstance(value, Exception):
            raise value
        return value


def test_last_completed_session_after_close_is_today():
    # Monday 2026-12-07, 22:00 Cairo: today's session has settled.
    assert last_completed_session(datetime(2026, 12, 7, 22, 0, tzinfo=CAIRO)) == date(2026, 12, 7)


def test_last_completed_session_before_close_is_previous_session():
    # Monday 2026-12-07, 10:00 Cairo: today has not settled; Sunday 12-06 is newest.
    assert last_completed_session(datetime(2026, 12, 7, 10, 0, tzinfo=CAIRO)) == date(2026, 12, 6)


def test_last_completed_session_skips_the_weekend():
    # Friday 2026-12-11 (no session) and Saturday 2026-12-12 both resolve to Thursday.
    assert last_completed_session(datetime(2026, 12, 11, 20, 0, tzinfo=CAIRO)) == date(2026, 12, 10)
    assert last_completed_session(datetime(2026, 12, 12, 20, 0, tzinfo=CAIRO)) == date(2026, 12, 10)


def test_holdings_and_collector_agree_on_the_session():
    moment = datetime(2026, 12, 7, 22, 0, tzinfo=UTC)
    assert holdings_session(moment) == last_completed_session(moment)


def test_snapshot_leg_fills_a_close_the_history_legs_do_not_have():
    """Both history legs stop at 12-03 while 12-07 has settled: use the snapshot."""
    ticker = "COMI"
    yahoo_url = EgxCompositePriceCollector.yahoo_url(ticker)
    stock_url = EgxCompositePriceCollector.stockanalysis_urls(ticker)[0]
    mubasher_url = EgxCompositePriceCollector.mubasher_url(ticker)
    fetcher = MappingFetcher(
        {
            yahoo_url: yahoo_payload(ticker, "2026-12-03"),
            stock_url: stockanalysis_payload("2026-12-03"),
            mubasher_url: MUBASHER_PAYLOAD,
        }
    )
    collector = EgxCompositePriceCollector(
        price_spec(),
        [ticker],
        fetcher=fetcher,
        now=lambda: datetime(2026, 12, 7, 22, 0, tzinfo=CAIRO),
    )
    documents = collector.fetch()
    assert mubasher_url in fetcher.calls
    assert any("provider=mubasher" in document.original_url for document in documents)


def test_no_snapshot_leg_when_the_history_already_has_the_session():
    ticker = "COMI"
    yahoo_url = EgxCompositePriceCollector.yahoo_url(ticker)
    stock_url = EgxCompositePriceCollector.stockanalysis_urls(ticker)[0]
    mubasher_url = EgxCompositePriceCollector.mubasher_url(ticker)
    fetcher = MappingFetcher(
        {
            yahoo_url: yahoo_payload(ticker, "2026-12-07"),
            stock_url: stockanalysis_payload("2026-12-07"),
            mubasher_url: MUBASHER_PAYLOAD,
        }
    )
    collector = EgxCompositePriceCollector(
        price_spec(),
        [ticker],
        fetcher=fetcher,
        now=lambda: datetime(2026, 12, 7, 22, 0, tzinfo=CAIRO),
    )
    collector.fetch()
    assert mubasher_url not in fetcher.calls
