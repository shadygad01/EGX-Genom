"""Point-in-time multi-model fair value, ported from Smartlist IVE V2.

The method is shared; no Smartlist result or database is consumed here.
"""

from __future__ import annotations

from datetime import date, timedelta
from itertools import pairwise
from statistics import median

from pydantic import BaseModel, Field

from agx_research.financials.provider import FinancialStatementProvider
from agx_research.financials.units import normalise_currency_code

# Models that actually price a business from its own economics. P/B is
# excluded from the core set because it is ROE-blind -- applied to a company
# earning 54% on equity it says 6.97 while the earnings models say 31.79 -- and
# DDM only means something for a stable payer, so both stay as reference
# outputs rather than entering the average unless nothing else is computable.
CORE_MODELS: tuple[str, ...] = ("dcf", "residual_income", "earnings_power", "pe")
CORE_MIN_MODELS = 2
CORE_MAX_SPREAD = 2.5

MODEL_WEIGHTS = {
    "dcf": 0.30, "ddm": 0.10, "residual_income": 0.15,
    "earnings_power": 0.15, "ev_ebitda": 0.10, "pe": 0.10, "pb": 0.10,
}
SECTOR_MULTIPLES = {
    "Banks": (9.0, 7.0, 1.0), "Real Estate": (12.0, 9.0, 1.5),
    "Technology": (20.0, 14.0, 3.0), "Telecommunications": (10.0, 7.0, 1.5),
    "Materials": (9.0, 7.0, 1.2), "default": (11.0, 8.5, 1.3),
}


class ValuationAssumptions(BaseModel):
    version: str = "smartlist-ive-v2.2"
    risk_free_rate: float = 0.125
    equity_risk_premium: float = 0.07
    beta: float = 1.0
    wacc: float = 0.16
    terminal_growth: float = 0.04
    tax_rate: float = 0.225


class FairValueResult(BaseModel):
    ticker: str
    as_of: date
    weighted_fair_value: float = Field(gt=0)
    bear_case: float = Field(gt=0)
    base_case: float = Field(gt=0)
    bull_case: float = Field(gt=0)
    models: dict[str, float | None]
    included_models: list[str]
    latest_period: date
    assumptions_version: str


def _latest(rows, field):
    return next((row.get(field) for row in reversed(rows) if row.get(field) is not None), None)


def _growth(rows, field):
    values = [row.get(field) for row in rows]
    rates = []
    for previous, current in pairwise(values):
        if previous not in (None, 0) and current is not None:
            rates.append((current - previous) / abs(previous))
    return sum(rates[-3:]) / len(rates[-3:]) if rates else None


def _forecast(rows, assumptions):
    forecasts = []
    values = {name: _latest(rows, name) for name in ("revenue", "eps", "free_cash_flow", "dividend")}
    growth = {}
    for name in ("revenue", "eps", "free_cash_flow"):
        historical = _growth(rows, name)
        historical = assumptions.terminal_growth if historical is None else max(-0.20, min(0.20, historical))
        growth[name] = 0.5 * historical + 0.5 * assumptions.terminal_growth
    growth["dividend"] = 0.7 * growth["eps"]
    for _ in range(5):
        for name, value in list(values.items()):
            values[name] = value * (1 + growth[name]) if value is not None else None
        forecasts.append(dict(values))
    return forecasts


def _multiples(sector):
    for key, values in SECTOR_MULTIPLES.items():
        if key != "default" and sector and key.lower() in sector.lower():
            return values
    return SECTOR_MULTIPLES["default"]


def _is_bank(sector: str | None) -> bool:
    return bool(sector and "bank" in sector.lower())


def _build_rows(items):
    periods: dict[date, dict[str, float]] = {}
    period_types: dict[date, str] = {}
    for item in items:
        periods.setdefault(item.period_end_date, {})[item.line_item] = item.value
        period_types[item.period_end_date] = item.period_type.upper()
    rows = [dict(period=period, **values) for period, values in sorted(periods.items())]
    quarterly = [row for row in rows if period_types[row["period"]] == "QUARTERLY"]
    if len(quarterly) >= 4:
        quarters = quarterly[-4:]
        flow_fields = {
            "revenue", "cost_of_revenue", "gross_profit", "operating_income",
            "net_income", "net_income_attributable", "operating_cash_flow", "free_cash_flow", "ebitda",
            "dividend_per_share", "eps_basic", "eps_diluted",
        }
        ttm = {"period": quarters[-1]["period"]}
        for field in {key for row in quarters for key in row if key != "period"}:
            values = [row.get(field) for row in quarters]
            if field in flow_fields and all(value is not None for value in values):
                ttm[field] = sum(values)
            elif field == "shares_outstanding":
                known = [value for value in values if value is not None]
                if known:
                    ttm[field] = sum(known) / len(known)
            else:
                ttm[field] = next((value for value in reversed(values) if value is not None), None)
        rows = [row for row in rows if period_types[row["period"]] == "ANNUAL"] + [ttm]
    return rows


class FairValueEngine:
    def __init__(self, provider: FinancialStatementProvider, assumptions=None):
        self.provider = provider
        self.assumptions = assumptions or ValuationAssumptions()

    def value(
        self,
        ticker: str,
        as_of: date,
        *,
        sector: str | None = None,
        fx_to_price_currency: float | None = None,
        price_currency: str = "EGP",
        beta: float | None = None,
        diagnostics: dict | None = None,
        market_multiples: tuple[float, float, float] | None = None,
        prefer_core_models: bool = False,
    ) -> FairValueResult | None:
        """Point-in-time fair value per share, in `price_currency`.

        `fx_to_price_currency` converts one unit of the statements' own
        currency into the price's currency (e.g. EGP per USD). A reporter
        whose statements are not in the price currency is refused outright
        when no rate is supplied: a per-share value in USD printed against an
        EGP price is off by the whole exchange rate, which is exactly how
        ORAS produced a "fair value" of 1.45 against a 761 EGP quote.
        """
        items = self.provider.get_line_items(ticker, as_of - timedelta(days=1100), as_of)
        # A current market snapshot (P/E, market cap, beta) is useful for
        # relative valuation, but it is not a reporting period and must never
        # make stale statements look fresh or enter the DCF forecast history.
        reported_items = [
            item for item in items if item.period_type.upper() in {"ANNUAL", "QUARTERLY"}
        ]
        if not reported_items:
            return None
        rows = _build_rows(reported_items)
        latest_period = rows[-1]["period"]
        if (as_of - latest_period).days > 550:
            return None
        # Canonical aliases keep the engine source-agnostic.
        for row in rows:
            row["eps"] = row.get("eps_diluted", row.get("eps_basic"))
            row["equity"] = row.get("total_equity")
            row["cash"] = row.get("cash_and_equivalents")
            row["debt"] = row.get("total_debt")
            row["shares"] = row.get("shares_outstanding")
            row["dividend"] = row.get("dividend_per_share")
        forecasts = _forecast(rows, self.assumptions)
        a = self.assumptions
        # Each issuer's own collected beta when the source published one --
        # the shared 1.0 default applied one discount rate to a utility and to
        # a leveraged real-estate developer alike, which moves a residual
        # income value more than any operating fact does.
        if beta is not None and 0.1 <= beta <= 3.0:
            a = a.model_copy(update={"beta": beta})
        shares = _latest(rows, "shares")
        if not shares:
            # The only share count most sources publish is a market SNAPSHOT
            # row, and SNAPSHOT rows are (correctly) excluded from the
            # statement history above. Without this fallback `shares` is None
            # for most of Shady's holdings, which silently disabled five of the
            # seven models (DCF, residual income, earnings power, EV/EBITDA,
            # P/B) and left only DDM and P/E -- below the three-model floor, so
            # the engine abstained on the whole portfolio.
            snapshot_shares = [
                item
                for item in items
                if item.period_type.upper() == "SNAPSHOT"
                and item.line_item == "shares_outstanding"
                and item.value > 0
            ]
            if snapshot_shares:
                shares = max(snapshot_shares, key=lambda item: item.period_end_date).value
        cash, debt = _latest(rows, "cash") or 0.0, _latest(rows, "debt")
        ke = a.risk_free_rate + a.beta * a.equity_risk_premium
        # `market_multiples` (P/E, EV/EBITDA, P/B) lets the caller calibrate the
        # relative models to the market the company actually trades in. The
        # module's own SECTOR_MULTIPLES table is a generic developed-market
        # default; applied to the EGX it made every quality name look 30-50%
        # overvalued purely because EGX names trade at a premium to that table.
        pe, ev_ebitda, pb = market_multiples or _multiples(sector)
        results: dict[str, float | None] = {name: None for name in MODEL_WEIGHTS}
        # DDM and P/E are already per-share models (dividend-per-share and
        # EPS are per-share figures by definition) -- many real issuer
        # disclosures (e.g. a quarterly highlights press release) report
        # EPS or DPS directly without ever stating total shares
        # outstanding. Gating these behind `shares` was a real bug: it
        # discarded two computable models whenever a source reported a
        # per-share figure but not the share count itself, exactly the
        # kind of avoidable evidence loss the mission's "rank using the
        # best available evidence" rule warns against.
        dividend = forecasts[0]["dividend"]
        if dividend and dividend > 0 and ke > a.terminal_growth:
            results["ddm"] = dividend / (ke - a.terminal_growth)
        eps = _latest(rows, "eps")
        if eps and eps > 0:
            results["pe"] = eps * pe
        if shares and shares > 0:
            fcf = [row["free_cash_flow"] for row in forecasts]
            # FCFF DCF, EPV and EV/EBITDA are not economically comparable for
            # banks: deposits are operating funding and regulatory capital is
            # the binding constraint.  Keep the raw fields visible, but never
            # let these industrial-company models influence a bank fair value.
            if (
                not _is_bank(sector)
                and all(value is not None for value in fcf)
                and a.wacc > a.terminal_growth
            ):
                pv = sum(value / (1 + a.wacc) ** year for year, value in enumerate(fcf, 1))
                terminal = fcf[-1] * (1 + a.terminal_growth) / (a.wacc - a.terminal_growth)
                results["dcf"] = (pv + terminal / (1 + a.wacc) ** 5 + cash - (debt or 0)) / shares
            equity = _latest(rows, "equity")
            if equity and forecasts[0]["eps"] is not None and ke > a.terminal_growth:
                bv = equity / shares
                pv_ri = 0.0
                for year, forecast in enumerate(forecasts, 1):
                    ri = forecast["eps"] - ke * bv
                    pv_ri += ri / (1 + ke) ** year
                    bv += forecast["eps"] - (_latest(rows, "dividend") or 0)
                terminal_ri = (forecasts[-1]["eps"] - ke * bv) * 0.5 / (ke - a.terminal_growth)
                results["residual_income"] = equity / shares + pv_ri + terminal_ri / (1 + ke) ** 5
            ebit_values = [row.get("operating_income") for row in rows[-3:] if row.get("operating_income") is not None]
            if ebit_values and not _is_bank(sector):
                epv = (sum(ebit_values) / len(ebit_values)) * (1 - a.tax_rate) / a.wacc
                results["earnings_power"] = (epv + cash - (debt or 0)) / shares
            ebitda = _latest(rows, "ebitda")
            if ebitda and ebitda > 0 and not _is_bank(sector):
                results["ev_ebitda"] = (ebitda * ev_ebitda + cash - (debt or 0)) / shares
            if equity and equity > 0:
                results["pb"] = equity / shares * pb
        # Currency: a per-share result inherits the statements' currency. When
        # that is not the price's currency the value must be converted with a
        # stated rate or withheld entirely.
        statement_currencies = [
            code
            for code in (
                normalise_currency_code(item.currency) for item in reported_items
            )
            if code is not None
        ]
        statement_currency = (
            max(sorted(set(statement_currencies)), key=statement_currencies.count)
            if statement_currencies
            else price_currency
        )
        if statement_currency != price_currency:
            if not fx_to_price_currency or fx_to_price_currency <= 0:
                if diagnostics is not None:
                    diagnostics.update(reason="currency_mismatch", statement_currency=statement_currency)
                return None
            results = {
                name: (value * fx_to_price_currency if value is not None else None)
                for name, value in results.items()
            }
        candidates = {name: value for name, value in results.items() if value and value > 0}
        # Opt-in: only the per-holding table prices a business from the
        # economics-only model set. Every other consumer keeps the original
        # blend, so this change cannot silently move a number on another page.
        core = (
            {name: value for name, value in candidates.items() if name in CORE_MODELS}
            if prefer_core_models
            else {}
        )
        included: dict[str, float] = {}
        if len(core) >= CORE_MIN_MODELS:
            core_spread = max(core.values()) / min(core.values())
            if core_spread <= CORE_MAX_SPREAD:
                # The earnings-based models agree with each other: price the
                # business from them alone rather than diluting them with a
                # book multiple that ignores returns on equity, or a dividend
                # model that only means something for a stable payer.
                included = core
        if not included:
            if len(candidates) < 3:
                if diagnostics is not None:
                    diagnostics.update(
                        reason="insufficient_models",
                        computable_models=sorted(candidates),
                        model_values={name: (round(value, 4) if value else None) for name, value in results.items()},
                        required_models=3,
                    )
                return None
            midpoint = median(candidates.values())
            included = {
                name: value
                for name, value in candidates.items()
                if midpoint / 3 <= value <= midpoint * 3
            }
            if len(included) < 3:
                if diagnostics is not None:
                    diagnostics.update(
                        reason="models_disagree",
                        computable_models=sorted(candidates),
                        model_values={name: (round(value, 4) if value else None) for name, value in results.items()},
                        required_models=3,
                    )
                return None
        weight = sum(MODEL_WEIGHTS[name] for name in included)
        fair = sum(MODEL_WEIGHTS[name] * value for name, value in included.items()) / weight
        bear = max(min(included.values()), fair * 0.60)
        bull = min(max(included.values()), fair * 1.60)
        rounded = {name: round(value, 4) if value else None for name, value in results.items()}
        return FairValueResult(
            ticker=ticker, as_of=as_of, weighted_fair_value=round(fair, 4),
            bear_case=round(bear, 4), base_case=round(fair, 4), bull_case=round(bull, 4),
            models=rounded, included_models=sorted(included), latest_period=latest_period,
            assumptions_version=a.version,
        )
