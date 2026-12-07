"""Per-period unit normalisation for collected financial statements.

The collected sources do not agree on a scale. The same company's balance
sheet can be reported in EGP for one period and in thousands of EGP for the
next -- real rows in the current production data:

    ABUK 2025-12-31 total_equity 32,135,051,655   (EGP)
    ABUK 2026-03-31 total_equity     23,891,872   (thousands of EGP)

`compute_valuation_metrics` takes the latest period, so "latest equity" came
out 1000x too small and P/B printed 4,442 for a bank-like utility. The same
pattern breaks EAST (6,555) and CSAG (5,033), while COMI is consistent
period to period and its P/B of 1.79 is sane -- so the scale is a property
of a period's source, never of the company. A single per-company multiplier
would fix the first three and wreck the fourth.

Detection is deliberately conservative: a value is rescaled only when it is
more than two orders of magnitude away from the median of that same line
item's other periods AND the rescaled value lands within one order of
magnitude of it. Anything ambiguous -- a real 100x business change, a single
reported period, a non-positive value -- is left exactly as collected. This
never invents a value; it only undoes a unit prefix.
"""

from __future__ import annotations

import math

from collections import defaultdict
from statistics import median

from agx_research.financials.schema import FinancialStatementLineItem

# Only the prefixes a public EGX statement realistically uses. Deliberately
# no arbitrary exponents: 1e3 (thousands) and 1e6 (millions) are the two
# scales seen in practice, and 1e-3/1e-6 cover a value already inflated by
# a source that multiplied where it should not have.
_SCALES: tuple[float, ...] = (1e-6, 1e-3, 1e3, 1e6)

# More than two orders of magnitude from the line item's own median before a
# period is even considered a unit problem.
_SUSPECT_RATIO = 100.0
# After rescaling, the value must land within this factor of the median for
# the rescale to be accepted.
_ACCEPT_FACTOR = 10.0

# Snapshot rows (market_cap, market_pe, ...) are not statements and carry no
# period scale; they are never rescaled.
_NON_STATEMENT_PERIOD_TYPES = {"SNAPSHOT"}


def _rescale(value: float, reference: float) -> float:
    """Return `value` with an obvious unit prefix removed, or unchanged."""
    if value <= 0 or reference <= 0:
        return value
    ratio = value / reference
    if _SUSPECT_RATIO < ratio:
        for scale in _SCALES:
            if scale <= 1:
                continue
            if ratio / scale < _ACCEPT_FACTOR:
                return value / scale
    elif ratio < 1 / _SUSPECT_RATIO:
        for scale in _SCALES:
            if scale >= 1:
                continue
            if ratio / scale < _ACCEPT_FACTOR:
                return value / scale
    return value


def normalise_units(items: list[FinancialStatementLineItem]) -> list[FinancialStatementLineItem]:
    """Return `items` with per-period unit prefixes undone.

    Grouping is by (ticker, line_item) so a period's equity is compared only
    with the same company's equity in other periods -- never with its
    revenue, and never with another company's statements.
    """
    groups: dict[tuple[str, str], list[int]] = defaultdict(list)
    for index, item in enumerate(items):
        if item.period_type.upper() in _NON_STATEMENT_PERIOD_TYPES:
            continue
        groups[(item.ticker, item.line_item)].append(index)

    normalised = list(items)
    for indexes in groups.values():
        if len(indexes) < 3:
            # Two periods cannot tell a unit change from a real move; three
            # is the minimum that makes a median meaningful.
            continue
        magnitudes = [abs(items[index].value) for index in indexes if items[index].value > 0]
        if len(magnitudes) < 3:
            continue
        reference = median(magnitudes)
        for index in indexes:
            item = items[index]
            value = _rescale(item.value, reference)
            if value != item.value:
                normalised[index] = item.model_copy(update={"value": value})
    return normalised

# --- Within-period reconciliation -------------------------------------------
#
# `normalise_units` above fixes a *period-wide* scale change by comparing each
# line item with its own history. It cannot fix a period whose line items are
# themselves reported at different scales -- the second, worse half of the same
# live defect. Real production rows, ABUK 2025-12-31:
#
#     total_assets        42,219,047,998   (EGP)
#     revenue                 22,916        (millions of EGP)
#     cash_and_equivalents    23,217        (millions of EGP)
#
# Both are economically ~23bn EGP; written three orders of magnitude apart. Any
# model that mixes them (DCF, earnings power, EV/EBITDA, residual income) comes
# out wrong by 1e3-1e6, which is why the fair-value engine printed a DCF of
# 0.00 for a profitable company and then abstained.
#
# The anchor is the period's own balance sheet: total assets (or equity when
# assets are absent) is the one figure large enough that a unit prefix cannot
# hide, and every other magnitude in the period has a well-known relationship
# to it. A ratio outside [_MIN_RATIO, _MAX_RATIO] is not a real business fact
# -- no company earns revenue 10,000x smaller than its assets -- so the value is
# rescaled by the smallest prefix that puts it back inside the plausible band.
# Nothing is rescaled unless the rescaled value actually lands inside the
# tighter target band, so an ambiguous item is left exactly as collected for
# the valuation layer's own sanity gates to withhold rather than guess.

_RATIO_ITEMS: frozenset[str] = frozenset(
    {
        "revenue",
        "gross_profit",
        "operating_income",
        "net_income",
        "net_income_attributable",
        "operating_cash_flow",
        "free_cash_flow",
        "ebitda",
        "cash_and_equivalents",
        "total_debt",
    }
)
_ANCHOR_ITEMS: tuple[str, ...] = ("total_assets", "total_equity")
# Anything outside this band relative to the anchor is treated as a unit defect.
_MIN_RATIO = 1e-4
_MAX_RATIO = 1e2
# A rescale is only accepted when it lands inside this tighter band.
_TARGET_MIN_RATIO = 1e-3
_TARGET_MAX_RATIO = 1e1


def _period_scale(value: float, anchor: float) -> float:
    """Return the multiplier that puts `value` back on the anchor's scale.

    1.0 when the item already sits in a plausible band relative to the
    period's own balance sheet, or when no prefix lands it there.
    """
    if value == 0 or anchor <= 0:
        return 1.0
    ratio = abs(value) / anchor
    if _MIN_RATIO <= ratio <= _MAX_RATIO:
        return 1.0
    best: float | None = None
    for scale in (1e-6, 1e-3, 1e3, 1e6):
        scaled = ratio * scale
        if _TARGET_MIN_RATIO <= scaled <= _TARGET_MAX_RATIO:
            if best is None or abs(math.log10(scale)) < abs(math.log10(best)):
                best = scale
    return best if best is not None else 1.0


def reconcile_period_units(
    items: list[FinancialStatementLineItem],
) -> list[FinancialStatementLineItem]:
    """Return `items` with within-period scale differences removed.

    Runs after `normalise_units`: that pass aligns each line item with its own
    history, this one aligns every line item with the period's balance sheet.
    Snapshots carry no period scale and are never touched; per-share figures
    (eps, dps) and the share count are already currency-free and are never
    rescaled either.
    """
    periods: dict[tuple[str, object, str], list[int]] = defaultdict(list)
    for index, item in enumerate(items):
        if item.period_type.upper() in _NON_STATEMENT_PERIOD_TYPES:
            continue
        periods[(item.ticker, item.period_end_date, item.period_type.upper())].append(index)

    reconciled = list(items)
    for indexes in periods.values():
        period_items = [items[index] for index in indexes]
        anchor = max(
            (abs(item.value) for item in period_items if item.line_item in _ANCHOR_ITEMS),
            default=0.0,
        )
        if anchor <= 0:
            continue
        for index in indexes:
            item = items[index]
            if item.line_item not in _RATIO_ITEMS:
                continue
            scale = _period_scale(item.value, anchor)
            if scale != 1.0:
                reconciled[index] = item.model_copy(update={"value": item.value * scale})
    return reconciled


_CURRENCY_ALIASES: tuple[tuple[str, str], ...] = (
    ("USD", "USD"),
    ("US DOLLAR", "USD"),
    ("EGP", "EGP"),
    ("EGYPTIAN", "EGP"),
)


def normalise_currency_code(raw: str | None) -> str | None:
    """Map a source's free-text currency label onto ISO-style codes.

    Sources write "USD", "US Dollar(USD)" and "EGP" for the same two units.
    An unrecognised label is returned upper-cased rather than dropped, so a
    mismatch is visible instead of silently treated as EGP.
    """
    if not raw:
        return None
    text = raw.strip().upper()
    for needle, code in _CURRENCY_ALIASES:
        if needle in text:
            return code
    return text
