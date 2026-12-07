"""Within-period unit reconciliation and the per-share valuation gates.

The live defect these cover: ABUK reported 2025-12-31 total assets in EGP
(42,219,047,998) and the same period's revenue in millions (22,916). Mixed
inside one period, every model that divides one by the other was off by 1e3,
which is why the engine printed a DCF of 0.00 and then abstained.
"""

from datetime import date

from agx_research.financials.schema import FinancialStatementLineItem
from agx_research.financials.units import (
    normalise_currency_code,
    normalise_units,
    reconcile_period_units,
)


def _item(line_item: str, value: float, period: date = date(2025, 12, 31), currency: str = "EGP"):
    return FinancialStatementLineItem(
        ticker="ABUK",
        period_end_date=period,
        period_type="ANNUAL",
        statement_type="BALANCE_SHEET",
        line_item=line_item,
        value=value,
        currency=currency,
    )


def _value(items, line_item):
    return next(item.value for item in items if item.line_item == line_item)


def test_millions_are_rescaled_onto_the_balance_sheet_scale():
    items = [
        _item("total_assets", 42_219_047_998.0),
        _item("total_equity", 32_135_051_655.0),
        _item("revenue", 22_916.0),
        _item("cash_and_equivalents", 23_217.0),
    ]
    reconciled = reconcile_period_units(items)
    assert _value(reconciled, "revenue") == 22_916.0 * 1e6
    assert _value(reconciled, "cash_and_equivalents") == 23_217.0 * 1e6
    # The anchor itself is never rescaled.
    assert _value(reconciled, "total_assets") == 42_219_047_998.0


def test_a_period_already_on_one_scale_is_left_alone():
    items = [
        _item("total_assets", 1_000_000.0),
        _item("total_equity", 600_000.0),
        _item("revenue", 400_000.0),
        _item("net_income", 90_000.0),
    ]
    assert reconcile_period_units(items) == items


def test_per_share_figures_are_never_rescaled():
    items = [
        _item("total_assets", 1_000_000.0),
        _item("total_equity", 600_000.0),
        _item("eps_basic", 6.32),
        _item("dividend_per_share", 6.0),
        _item("shares_outstanding", 1_450_532_932.0),
    ]
    assert reconcile_period_units(items) == items


def test_snapshot_rows_are_never_rescaled():
    snapshot = FinancialStatementLineItem(
        ticker="ABUK",
        period_end_date=date(2026, 9, 2),
        period_type="SNAPSHOT",
        statement_type="MARKET_FUNDAMENTALS",
        line_item="market_cap",
        value=106_150_000_000.0,
        currency="EGP",
    )
    items = [_item("total_assets", 42_219_047_998.0), snapshot]
    assert reconcile_period_units(items) == items


def test_cross_period_and_within_period_fixes_compose():
    # 2026-03-31 is reported in thousands (period scale) and its revenue is
    # reported in millions of that scale -- both prefixes must come off.
    periods = [
        _item("total_assets", 42_219_047_998.0, date(2025, 12, 31)),
        _item("total_assets", 44_017_819.0, date(2026, 3, 31)),
        _item("total_assets", 40_000_000_000.0, date(2025, 6, 30)),
        _item("revenue", 44_000.0, date(2026, 3, 31)),
    ]
    reconciled = reconcile_period_units(normalise_units(periods))
    q1_assets = next(
        item.value
        for item in reconciled
        if item.line_item == "total_assets" and item.period_end_date == date(2026, 3, 31)
    )
    q1_revenue = _value(reconciled, "revenue")
    assert 1e9 < q1_assets < 1e11
    assert q1_revenue / q1_assets < 1.0


def test_currency_labels_are_normalised():
    assert normalise_currency_code("US Dollar(USD)") == "USD"
    assert normalise_currency_code("EGP") == "EGP"
    assert normalise_currency_code("usd") == "USD"
    assert normalise_currency_code(None) is None
    assert normalise_currency_code("JOD") == "JOD"
