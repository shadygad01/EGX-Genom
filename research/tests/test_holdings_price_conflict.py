"""A holding whose newest session was refused by the price gate says so.

The gate (collectors/price_reconciliation.py) removes a session whose sources
disagree. Without this wiring the row would quietly fall back to the previous
session's close; with it, the holding is published as unavailable and names the
reason, which is what the page is allowed to claim.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from agx_research.data.mock_provider import MockDataProvider
from agx_research.data.snapshot import build_snapshot
from agx_research.dashboard.holdings import build_holdings_valuation, load_price_conflicts
from agx_research.financials.collected import CollectedFinancialStatementProvider
from agx_research.market_memory.state import MarketState, TradingSession
from agx_research.valuation import FairValueEngine

MOCK_ROOT = Path(__file__).resolve().parents[1] / "data" / "mock"
AS_OF = date(2026, 6, 14)

HOLDINGS = {
    "source": "test",
    "holdings": [
        {"ticker": "COMI", "name_ar": "x", "name_en": "Commercial International Bank",
         "shares": 10, "average_cost": 100.0, "weight_source": "ledger"},
    ],
}


def _state() -> MarketState:
    snapshot = build_snapshot(
        MockDataProvider(MOCK_ROOT),
        tickers=["COMI"],
        macro_series_ids=[],
        as_of=AS_OF,
        lookback_days=30,
    )
    return MarketState(
        as_of=AS_OF,
        dataset_snapshot=snapshot,
        constituents={"COMI": "Commercial International Bank"},
        sectors={"COMI": "Banks"},
        trading_session=TradingSession(session_date=AS_OF, is_trading_day=True),
    )


def _row(tmp_path, conflicts):
    provider = CollectedFinancialStatementProvider(tmp_path)
    result = build_holdings_valuation(
        _state(),
        provider,
        FairValueEngine(provider),
        HOLDINGS,
        [],
        as_of=AS_OF,
        price_conflicts=conflicts,
    )
    return result["rows"][0]


def test_a_refused_newest_session_withholds_the_price_and_says_why(tmp_path):
    row = _row(tmp_path, {"COMI": "2099-01-01"})
    assert row["price"] is None
    assert row["price_date"] is None
    assert "price_source_disagreement" in row["quality_reasons"]
    assert "no_price_history" not in row["quality_reasons"]


def test_an_older_conflict_does_not_touch_a_newer_published_session(tmp_path):
    row = _row(tmp_path, {"COMI": "2000-01-01"})
    assert row["price"] is not None
    assert "price_source_disagreement" not in row["quality_reasons"]


def test_no_conflict_file_means_no_conflicts(tmp_path):
    assert load_price_conflicts(tmp_path) == {}


def test_conflict_file_is_read_per_ticker_and_keeps_the_newest_session(tmp_path):
    prices = tmp_path / "prices"
    prices.mkdir(parents=True)
    (prices / "source_conflicts.json").write_text(
        json.dumps(
            [
                {"ticker": "ORAS", "session": "2026-12-06", "reason": "source_disagreement"},
                {"ticker": "ORAS", "session": "2026-12-07", "reason": "source_disagreement"},
                {"ticker": "COMI", "session": "2026-12-07", "reason": "source_disagreement"},
            ]
        ),
        encoding="utf-8",
    )
    conflicts = load_price_conflicts(tmp_path)
    assert conflicts == {"ORAS": "2026-12-07", "COMI": "2026-12-07"}
