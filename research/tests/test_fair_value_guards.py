"""Fair-value guards: share count, currency, and the publish/withhold gates."""

from datetime import date

from agx_research.financials.schema import FinancialStatementLineItem
from agx_research.financials.provider import FinancialStatementProvider
from agx_research.valuation.engine import FairValueEngine


class _Provider(FinancialStatementProvider):
    def __init__(self, items):
        self._items = items

    def get_line_items(self, ticker, start, end, *, statement_type=None):
        return [item for item in self._items if start <= item.period_end_date <= end]


def _annual(period, line_item, value, currency="EGP"):
    return FinancialStatementLineItem(
        ticker="TEST",
        period_end_date=period,
        period_type="ANNUAL",
        statement_type="INCOME_STATEMENT",
        line_item=line_item,
        value=value,
        currency=currency,
    )


def _snapshot(line_item, value, currency="EGP"):
    return FinancialStatementLineItem(
        ticker="TEST",
        period_end_date=date(2026, 9, 2),
        period_type="SNAPSHOT",
        statement_type="MARKET_FUNDAMENTALS",
        line_item=line_item,
        value=value,
        currency=currency,
    )


def _statements(currency="EGP"):
    periods = [date(2022, 12, 31), date(2023, 12, 31), date(2024, 12, 31), date(2025, 12, 31)]
    items = []
    for index, period in enumerate(periods):
        scale = 1 + index * 0.15
        items += [
            _annual(period, "revenue", 1000.0 * scale, currency),
            _annual(period, "operating_income", 200.0 * scale, currency),
            _annual(period, "net_income", 150.0 * scale, currency),
            _annual(period, "free_cash_flow", 120.0 * scale, currency),
            _annual(period, "total_equity", 800.0 * scale, currency),
            _annual(period, "total_assets", 1500.0 * scale, currency),
            _annual(period, "total_debt", 300.0 * scale, currency),
            _annual(period, "cash_and_equivalents", 200.0 * scale, currency),
            _annual(period, "eps_basic", 1.5 * scale, currency),
            _annual(period, "dividend_per_share", 0.6 * scale, currency),
            _annual(period, "ebitda", 260.0 * scale, currency),
        ]
    # The share count only ever exists as a market snapshot.
    items.append(_snapshot("shares_outstanding", 100.0, currency))
    return items


def test_share_count_falls_back_to_the_market_snapshot():
    engine = FairValueEngine(_Provider(_statements()))
    result = engine.value("TEST", date(2026, 12, 6))
    assert result is not None
    # Per-share models that need a share count are computable at all only
    # because the snapshot row supplied it.
    assert any(name in result.included_models for name in ("pb", "dcf", "residual_income", "ev_ebitda"))


def test_usd_statements_without_a_rate_are_refused():
    engine = FairValueEngine(_Provider(_statements(currency="USD")))
    assert engine.value("TEST", date(2026, 12, 6), price_currency="EGP") is None


def test_usd_statements_are_converted_when_a_rate_is_supplied():
    engine = FairValueEngine(_Provider(_statements(currency="USD")))
    unconverted = engine.value(
        "TEST", date(2026, 12, 6), price_currency="EGP", fx_to_price_currency=1.0
    )
    converted = engine.value(
        "TEST", date(2026, 12, 6), price_currency="EGP", fx_to_price_currency=50.0
    )
    assert unconverted is not None and converted is not None
    assert converted.weighted_fair_value > unconverted.weighted_fair_value * 10


def test_engine_reports_why_it_withheld_a_value():
    thin = [
        _annual(date(2025, 12, 31), "total_equity", 800.0),
        _annual(date(2025, 12, 31), "net_income", 150.0),
        _snapshot("shares_outstanding", 100.0),
    ]
    diagnostics: dict = {}
    engine = FairValueEngine(_Provider(thin))
    assert engine.value("TEST", date(2026, 12, 6), diagnostics=diagnostics) is None
    assert diagnostics["reason"] in {"insufficient_models", "models_disagree"}
    assert "model_values" in diagnostics
