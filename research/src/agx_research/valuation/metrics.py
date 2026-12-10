"""Decision-facing valuation metrics derived only from reported inputs."""

from __future__ import annotations

from datetime import date, timedelta

from pydantic import BaseModel, Field

from agx_research.financials.provider import FinancialStatementProvider
from agx_research.financials.units import normalise_currency_code
from agx_research.valuation.engine import FairValueEngine, FairValueResult


class ValuationMetrics(BaseModel):
    ticker: str
    as_of: date
    latest_financial_period: date | None = None
    latest_market_snapshot_date: date | None = None
    current_price: float | None = None
    market_cap: float | None = None
    market_pe: float | None = None
    market_eps: float | None = None
    dividend_yield: float | None = None
    beta: float | None = None
    enterprise_value: float | None = None
    ebitda: float | None = None
    ev_to_ebitda: float | None = None
    price_to_book: float | None = None
    book_value_per_share: float | None = None
    earnings_per_share: float | None = None
    dividend_per_share: float | None = None
    statement_currency: str | None = None
    price_currency: str | None = None
    dcf_per_share: float | None = None
    weighted_fair_value: float | None = None
    # The raw model output when the sanity gate below refused to publish it,
    # kept so a withheld value is auditable instead of invisible.
    fair_value_withheld: float | None = None
    bear_case: float | None = None
    bull_case: float | None = None
    included_models: list[str] = Field(default_factory=list)
    unavailable_reasons: list[str] = Field(default_factory=list)


def _latest(items, line_item: str):
    matches = [item for item in items if item.line_item == line_item]
    return max(matches, key=lambda item: item.period_end_date, default=None)


# A published multiple outside these bands is not a cheap stock, it is a
# broken input (a statement in the wrong unit, or a stale market cap next to
# a current price). Live data has printed P/B 4,442 for ABUK and 6,555 for
# EAST for exactly that reason. Rather than show a number that is off by
# 1000x, the multiple is withheld with an explicit reason and the dashboard
# renders an honest gap.
_MULTIPLE_BANDS: dict[str, tuple[float, float]] = {
    "price_to_book": (0.05, 100.0),
    "market_pe": (0.5, 200.0),
    "ev_to_ebitda": (0.5, 100.0),
}


# A per-share figure is only publishable when it is in a sane relationship to
# the market price. Book value per share outside 2%..50x of price, or a fair
# value outside 0.2x..5x of price, is a broken input (mixed units, a stale
# share count, a wrong currency), not an investment insight -- it is withheld
# with a reason instead of printed.
_BVPS_PRICE_BAND: tuple[float, float] = (0.02, 50.0)
_FAIR_VALUE_PRICE_BAND: tuple[float, float] = (0.2, 5.0)
# How far apart the individual models may sit before their average stops
# meaning anything. Two models that disagree by 4x do not "average" into a fair
# value -- they say the inputs do not determine one. The base value is withheld
# and the observed range published instead.
_MAX_MODEL_SPREAD = 3.0


def _banded(
    name: str, value: float | None, reasons: list[str]
) -> float | None:
    """Return `value` when it sits inside its sane band, else None + a reason."""
    if value is None:
        return None
    low, high = _MULTIPLE_BANDS[name]
    if low <= value <= high:
        return value
    reasons.append(f"{name}_implausible")
    return None


def compute_valuation_metrics(
    ticker: str,
    as_of: date,
    current_price: float | None,
    provider: FinancialStatementProvider,
    fair_value_engine: FairValueEngine,
    *,
    sector: str | None = None,
    fx_to_price_currency: float | None = None,
    price_currency: str = "EGP",
    prefer_core_models: bool = False,
    prefer_reported_pe: bool = False,
) -> ValuationMetrics:
    items = provider.get_line_items(ticker, as_of - timedelta(days=3000), as_of)
    reported_items = [
        item for item in items if item.period_type.upper() in {"ANNUAL", "QUARTERLY"}
    ]
    snapshot_items = [item for item in items if item.period_type.upper() == "SNAPSHOT"]
    latest_period = max((item.period_end_date for item in reported_items), default=None)
    latest_snapshot = max((item.period_end_date for item in snapshot_items), default=None)
    values = {
        name: (_latest(items, name).value if _latest(items, name) is not None else None)
        for name in (
            "shares_outstanding",
            "total_equity",
            "total_debt",
            "cash_and_equivalents",
            "ebitda",
            "market_cap",
            "market_pe",
            "market_eps",
            "market_dividend_yield",
            "market_beta",
        )
    }
    shares = values["shares_outstanding"]
    equity = values["total_equity"]
    debt = values["total_debt"]
    cash = values["cash_and_equivalents"]
    ebitda = values["ebitda"]
    market_cap = values["market_cap"]
    # Prefer a market cap built from today's price and the reported share
    # count over a SNAPSHOT market_cap row: the live data carries market_cap
    # rows dated 2026-09-02 next to prices from 2026-12-02, so the snapshot
    # understates or overstates the multiple by however far the price moved.
    if current_price and shares and shares > 0:
        market_cap = current_price * shares
    fair_diagnostics: dict = {}
    fair: FairValueResult | None = fair_value_engine.value(
        ticker,
        as_of,
        sector=sector,
        fx_to_price_currency=fx_to_price_currency,
        price_currency=price_currency,
        beta=values["market_beta"],
        diagnostics=fair_diagnostics,
        prefer_core_models=prefer_core_models,
    )
    statement_currencies = [
        normalise_currency_code(item.currency)
        for item in reported_items
        if normalise_currency_code(item.currency) is not None
    ]
    statement_currency = (
        max(sorted(set(statement_currencies)), key=statement_currencies.count)
        if statement_currencies
        else price_currency
    )
    reasons: list[str] = []
    if statement_currency != price_currency and not fx_to_price_currency:
        reasons.append("currency_mismatch")
    enterprise_value = (
        market_cap + debt - cash
        if market_cap is not None and debt is not None and cash is not None
        else None
    )
    # Per-share statement figures are in the statements' currency; every
    # comparison below is against a price in `price_currency`.
    per_share_fx = (
        fx_to_price_currency
        if fx_to_price_currency and statement_currency != price_currency
        else 1.0
    )
    book_value_per_share = (
        equity / shares * per_share_fx
        if equity is not None and shares and shares > 0
        else None
    )
    if (
        book_value_per_share is not None
        and current_price
        and not (
            _BVPS_PRICE_BAND[0]
            <= book_value_per_share / current_price
            <= _BVPS_PRICE_BAND[1]
        )
    ):
        reasons.append("book_value_per_share_implausible")
        book_value_per_share = None
    price_to_book = _banded(
        "price_to_book",
        (
            current_price / book_value_per_share
            if current_price and book_value_per_share
            else (market_cap / equity if market_cap is not None and equity and equity > 0 else None)
        ),
        reasons,
    )
    earnings_item = _latest(items, "eps_diluted") or _latest(items, "eps_basic")
    earnings_per_share = (
        earnings_item.value * per_share_fx
        if earnings_item is not None
        else (values["market_eps"] if values["market_eps"] else None)
    )
    dividend_item = _latest(items, "dividend_per_share")
    dividend_per_share = (
        dividend_item.value * per_share_fx if dividend_item is not None else None
    )
    # The SNAPSHOT market_dividend_yield row is the vendor's own figure, frozen
    # at its capture date (2026-08-06 for EAST) and re-stamped with every later
    # collection date, so it quotes a yield against a price that no longer
    # exists: 7.56% beside the 8.38% the holdings table computes from the same
    # dividend per share and the current close. Compute it the way the holdings
    # table does, and fall back to the snapshot only when either input is
    # missing -- the same preference the module already applies to P/E and
    # market cap above.
    dividend_yield = (
        dividend_per_share / current_price * 100
        if dividend_per_share and current_price and current_price > 0
        else values["market_dividend_yield"]
    )
    # A price-based P/E is current; the SNAPSHOT market_pe rows in the live
    # data are months old (2026-09-02 beside 2026-12-02 prices), so prefer
    # price / reported EPS and fall back to the snapshot only when no EPS was
    # collected.
    market_pe = _banded(
        "market_pe",
        (
            current_price / earnings_per_share
            if prefer_reported_pe
            and current_price
            and earnings_per_share
            and earnings_per_share > 0
            else values["market_pe"]
        ),
        reasons,
    )
    ev_to_ebitda = _banded(
        "ev_to_ebitda",
        (
            enterprise_value / ebitda
            if enterprise_value is not None and ebitda and ebitda > 0
            else None
        ),
        reasons,
    )
    if shares is None:
        reasons.append("shares_outstanding")
    if equity is None:
        reasons.append("total_equity")
    if debt is None:
        reasons.append("total_debt")
    if cash is None:
        reasons.append("cash_and_equivalents")
    if ebitda is None:
        reasons.append("ebitda")
    if current_price is None:
        reasons.append("current_price")

    # Fair-value sanity gate: a value this far from the traded price is a
    # broken input, not a mispricing signal, and must never reach the page.
    if fair is None and fair_diagnostics.get("reason") == "insufficient_models":
        reasons.append(
            "fair_value_insufficient_models:"
            + (",".join(fair_diagnostics.get("computable_models") or []) or "none")
        )
    elif fair is None and fair_diagnostics.get("reason") == "models_disagree":
        reasons.append("fair_value_models_disagree")
    fair_value_withheld = None
    fair_bear = fair.bear_case if fair else None
    fair_bull = fair.bull_case if fair else None
    if fair is not None:
        # Only the models the engine actually averaged -- the reference-only
        # outputs (a book multiple, a dividend model for a non-payer) are
        # deliberately not part of the value and must not widen the spread.
        computable = [
            fair.models[name]
            for name in fair.included_models
            if fair.models.get(name) and fair.models[name] > 0
        ]
        spread = (max(computable) / min(computable)) if len(computable) > 1 else 1.0
        if spread > _MAX_MODEL_SPREAD:
            # Publish the observed range, withhold the average.
            fair_value_withheld = fair.weighted_fair_value
            reasons.append(f"models_disagree:{spread:.1f}x")
            fair_bear, fair_bull = min(computable), max(computable)
            fair = None
    if fair is not None and current_price:
        ratio = fair.weighted_fair_value / current_price
        if not (_FAIR_VALUE_PRICE_BAND[0] <= ratio <= _FAIR_VALUE_PRICE_BAND[1]):
            fair_value_withheld = fair.weighted_fair_value
            reasons.append("fair_value_implausible")
            fair = None
    return ValuationMetrics(
        ticker=ticker,
        as_of=as_of,
        latest_financial_period=latest_period,
        latest_market_snapshot_date=latest_snapshot,
        current_price=current_price,
        market_cap=market_cap,
        market_pe=market_pe,
        market_eps=values["market_eps"],
        dividend_yield=dividend_yield,
        beta=values["market_beta"],
        enterprise_value=enterprise_value,
        ebitda=ebitda,
        ev_to_ebitda=ev_to_ebitda,
        price_to_book=price_to_book,
        book_value_per_share=book_value_per_share,
        earnings_per_share=earnings_per_share,
        dividend_per_share=dividend_per_share,
        statement_currency=statement_currency,
        price_currency=price_currency,
        fair_value_withheld=fair_value_withheld,
        dcf_per_share=(fair.models.get("dcf") if fair else None),
        weighted_fair_value=(fair.weighted_fair_value if fair else None),
        bear_case=(fair.bear_case if fair else fair_bear),
        bull_case=(fair.bull_case if fair else fair_bull),
        included_models=(fair.included_models if fair else []),
        unavailable_reasons=sorted(set(reasons)),
    )
