"""Per-period statement unit normalisation (financials.units).

The rows below are the real shapes found in production data: the same
company's statement reported in EGP for older periods and in thousands of
EGP for the newest one, which is what printed P/B 4,442 for ABUK.
"""

from datetime import date

from agx_research.financials.collected import CollectedFinancialStatementProvider
from agx_research.financials.schema import FinancialStatementLineItem
from agx_research.financials.units import normalise_units


def _item(ticker, period, value, line_item="total_equity", period_type="ANNUAL"):
    return FinancialStatementLineItem(
        ticker=ticker,
        period_end_date=period,
        period_type=period_type,
        statement_type="BALANCE_SHEET",
        line_item=line_item,
        value=value,
    )


def test_thousands_period_is_rescaled_to_egp():
    items = [
        _item("ABUK", date(2025, 6, 30), 30_890_192_901.0),
        _item("ABUK", date(2025, 9, 30), 32_135_051_655.0),
        _item("ABUK", date(2026, 3, 31), 23_891_872.453),
    ]
    values = [item.value for item in normalise_units(items)]
    assert values[0] == 30_890_192_901.0
    assert values[1] == 32_135_051_655.0
    # 23,891,872.453 thousands is 23.9bn, not 23.9m.
    assert round(values[2] / 1e9, 2) == 23.89


def test_consistent_company_is_left_untouched():
    items = [
        _item("COMI", date(2024, 12, 31), 152_819_321_000.0),
        _item("COMI", date(2025, 3, 31), 158_217_542_000.0),
        _item("COMI", date(2025, 12, 31), 231_514_218_000.0),
    ]
    assert [item.value for item in normalise_units(items)] == [item.value for item in items]


def test_two_periods_are_never_rescaled():
    items = [
        _item("CSAG", date(2025, 3, 31), 1_375_390_246.0),
        _item("CSAG", date(2025, 6, 30), 1_552_333.593),
    ]
    assert [item.value for item in normalise_units(items)] == [item.value for item in items]


def test_a_real_hundredfold_move_is_not_mistaken_for_a_unit_change():
    # 100x growth is inside the "suspect" band but does not land within an
    # order of magnitude of the median after a 1000x rescale, so it stands.
    items = [
        _item("GROW", date(2024, 12, 31), 10_000_000.0),
        _item("GROW", date(2025, 6, 30), 1_000_000_000.0),
        _item("GROW", date(2025, 12, 31), 1_050_000_000.0),
    ]
    assert [item.value for item in normalise_units(items)] == [item.value for item in items]


def test_snapshot_rows_are_never_rescaled():
    items = [
        _item("ABUK", date(2025, 6, 30), 30_890_192_901.0),
        _item("ABUK", date(2025, 9, 30), 32_135_051_655.0),
        _item("ABUK", date(2026, 3, 31), 23_891_872.453),
        _item("ABUK", date(2026, 9, 2), 106_150_000_000.0, "market_cap", "SNAPSHOT"),
    ]
    normalised = normalise_units(items)
    assert normalised[3].value == 106_150_000_000.0


def test_provider_normalises_on_read(tmp_path):
    statements = tmp_path / "financial_statements"
    statements.mkdir()
    (statements / "ABUK.csv").write_text(
        "period_end_date,period_type,statement_type,line_item,value,currency\n"
        "2025-06-30,ANNUAL,BALANCE_SHEET,total_equity,30890192901.0,EGP\n"
        "2025-09-30,ANNUAL,BALANCE_SHEET,total_equity,32135051655.0,EGP\n"
        "2026-03-31,ANNUAL,BALANCE_SHEET,total_equity,23891872.453,EGP\n",
        encoding="utf-8",
    )
    items = CollectedFinancialStatementProvider(tmp_path).get_line_items(
        "ABUK", date(2025, 1, 1), date(2026, 12, 31)
    )
    latest = max(items, key=lambda item: item.period_end_date)
    assert round(latest.value / 1e9, 2) == 23.89


class _Provider:
    def __init__(self, items):
        self.items = items

    def get_line_items(self, ticker, start, end, *, statement_type=None):
        return [item for item in self.items if start <= item.period_end_date <= end]


class _NoFairValue:
    def value(self, ticker, as_of, sector=None, **_kwargs):
        return None


def test_implausible_multiple_is_withheld_instead_of_published():
    from agx_research.valuation import compute_valuation_metrics

    # Equity in thousands next to a market cap in EGP: P/B of ~4,442, the
    # exact number the live dashboard printed for ABUK.
    items = [
        _item("ABUK", date(2026, 3, 31), 23_891_872.453),
        _item("ABUK", date(2026, 3, 31), 1_400_000_000.0, "shares_outstanding"),
    ]
    metrics = compute_valuation_metrics(
        "ABUK", date(2026, 12, 3), 70.58, _Provider(items), _NoFairValue()
    )
    assert metrics.price_to_book is None
    assert "price_to_book_implausible" in metrics.unavailable_reasons
    # The market cap itself is still a real number: price x shares.
    assert round(metrics.market_cap / 1e9, 1) == 98.8
