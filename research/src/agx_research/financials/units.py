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
