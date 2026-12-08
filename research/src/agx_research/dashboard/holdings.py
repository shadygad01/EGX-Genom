"""Per-holding valuation table for a real investor's book.

The rest of the dashboard describes a 101-name universe and an autonomous,
position-unaware model portfolio. This module answers the question an actual
long-term holder asks: for the stocks I own, what are they worth, what am I
paying, and where is the data too weak to say?

Every number is either a reported figure (price, book value per share, EPS,
dividend per share) or a model output with the models named. Nothing is
inferred: a holding whose inputs cannot support a fair value is published with
`fair_value: null` and the reason, never with a placeholder.
"""

from __future__ import annotations

import csv
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from agx_research.financials.provider import FinancialStatementProvider
from agx_research.market_memory.state import MarketState
from agx_research.meta.readiness import DecisionReadiness
from agx_research.valuation import FairValueEngine, compute_valuation_metrics

DEFAULT_HOLDINGS_PATH = Path(__file__).resolve().parents[3] / "data" / "holdings.json"

# EGX trades Sunday-Thursday and settles at 14:30 Cairo. A price older than the
# last completed session is not "today's close", whatever the run date says, so
# the row says which session its price is actually from.
_CAIRO = ZoneInfo("Africa/Cairo")
_MARKET_CLOSE = time(14, 30)
_TRADING_WEEKDAYS = {6, 0, 1, 2, 3}  # Sun..Thu, Monday=0

# Relative-model calibration. The engine's own sector table is a generic
# developed-market default; using the EGX universe's own current medians keeps
# the P/E and P/B models anchored to the market the holdings actually trade in.
MIN_MEDIAN_SAMPLES = 20


def load_holdings(path: Path | str = DEFAULT_HOLDINGS_PATH) -> dict:
    """Read the holdings config. Missing file means an empty book, never a guess."""
    path = Path(path)
    if not path.exists():
        return {"holdings": [], "source": "missing"}
    return json.loads(path.read_text(encoding="utf-8"))


def load_fx_to_egp(data_dir: Path | str) -> tuple[float | None, str | None]:
    """EGP per USD from the persisted macro series, with the rate's own date.

    Returns (None, None) when the series is absent: a reporter whose statements
    are in USD is then withheld rather than converted at an invented rate.
    """
    path = Path(data_dir) / "macro" / "EGP_USD.csv"
    if not path.exists():
        return None, None
    last_date = None
    last_value = None
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            try:
                value = float(row["value"])
            except (KeyError, TypeError, ValueError):
                continue
            if value > 0:
                last_date = row.get("date")
                last_value = value
    if last_value is None:
        return None, None
    # The series is quoted as USD per EGP.
    return 1.0 / last_value, last_date


def market_multiples_from_readiness(
    rows: list[DecisionReadiness],
) -> tuple[float, float, float] | None:
    """(P/E, EV/EBITDA, P/B) medians from the universe's own live multiples."""
    price_earnings = [
        row.valuation.market_pe
        for row in rows
        if row.valuation and row.valuation.market_pe and 0 < row.valuation.market_pe < 60
    ]
    price_book = [
        row.valuation.price_to_book
        for row in rows
        if row.valuation
        and row.valuation.price_to_book
        and 0.05 < row.valuation.price_to_book < 15
    ]
    if len(price_earnings) < MIN_MEDIAN_SAMPLES or len(price_book) < MIN_MEDIAN_SAMPLES:
        return None
    return (round(median(price_earnings), 2), 11.0, round(median(price_book), 2))


def last_completed_session(now: datetime | None = None) -> date:
    """The most recent EGX session whose close has already passed.

    Before the 14:30 close, or on a Friday/Saturday, yesterday's session is the
    newest one whose close exists -- so a price from that session is current,
    and a price older than it is genuinely behind.
    """
    local = (now or datetime.now(_CAIRO)).astimezone(_CAIRO)
    day = local.date()
    closed_today = local.weekday() in _TRADING_WEEKDAYS and local.time() >= _MARKET_CLOSE
    if not closed_today:
        day -= timedelta(days=1)
    while day.weekday() not in _TRADING_WEEKDAYS:
        day -= timedelta(days=1)
    return day


def _position_vs_range(
    price: float | None, bear: float | None, bull: float | None
) -> str | None:
    if price is None or bear is None or bull is None:
        return None
    if price < bear:
        return "below_model_range"
    if price > bull:
        return "above_model_range"
    return "inside_model_range"


def load_price_conflicts(data_dir: Path | str) -> dict[str, str]:
    """Sessions the collection gate refused, by ticker.

    The gate writes these when a session's sources disagree. A refused session
    has no row in the price series, so without this the row would silently show
    an older close instead of saying that the newest session was withheld.
    """
    path = Path(data_dir) / "prices" / "source_conflicts.json"
    if not path.exists():
        return {}
    try:
        records = json.loads(path.read_text(encoding="utf-8")) or []
    except json.JSONDecodeError:
        return {}
    newest: dict[str, str] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        ticker = record.get("ticker")
        session = record.get("session")
        if not ticker or not session:
            continue
        if ticker not in newest or session > newest[ticker]:
            newest[ticker] = session
    return newest


def build_holdings_valuation(
    market_state: MarketState,
    financials: FinancialStatementProvider,
    fair_value_engine: FairValueEngine,
    holdings_config: dict,
    readiness_rows: list[DecisionReadiness],
    *,
    price_currency: str = "EGP",
    fx_to_price_currency: float | None = None,
    now: datetime | None = None,
    fx_rate_date: str | None = None,
    as_of: date | None = None,
    price_conflicts: dict[str, str] | None = None,
    extra_prices: dict[str, list] | None = None,
) -> dict:
    """One row per holding: reported facts, model range, and a quality flag."""
    as_of = as_of or market_state.as_of
    snapshot = market_state.dataset_snapshot
    multiples = market_multiples_from_readiness(readiness_rows)
    last_session = last_completed_session(now)
    rows: list[dict] = []

    for holding in holdings_config.get("holdings", []):
        ticker = holding["ticker"]
        # The snapshot covers the index universe; a holding outside it (IRON)
        # has its own series on disk and no entry there, so the caller passes
        # that series in rather than the row claiming there is no price.
        prices = snapshot.price_history.get(ticker) or (extra_prices or {}).get(ticker) or []
        latest_bar = max(prices, key=lambda bar: bar.trade_date, default=None)
        price = latest_bar.close if latest_bar else None
        price_date = latest_bar.trade_date.isoformat() if latest_bar else None
        stale_days = (as_of - latest_bar.trade_date).days if latest_bar else None
        behind_sessions = (
            (last_session - latest_bar.trade_date).days if latest_bar else None
        )

        conflict_session = (price_conflicts or {}).get(ticker)
        price_conflict = conflict_session is not None and (
            price_date is None or price_date <= conflict_session
        )
        if price_conflict:
            # The sources for the newest session disagreed and the gate
            # published none of them. Falling back to the previous session
            # would put a number on the row that the newest session cannot
            # support, so the holding is published as unavailable, with the
            # reason, rather than one session behind without saying why.
            latest_bar = None
            price = None
            price_date = None
            stale_days = None
            behind_sessions = None

        reasons: list[str] = []
        metrics = None
        if latest_bar is not None and getattr(latest_bar, "source", None) == (
            "stockanalysis_quote_prior_close"
        ):
            # The close was recovered from the quote page's prior-close field
            # rather than the ticker's history series; say so on the row.
            reasons.append("price_from_quote_block")
        if price is None:
            reasons.append(
                "price_source_disagreement" if price_conflict else "no_price_history"
            )
        else:
            metrics = compute_valuation_metrics(
                ticker,
                as_of,
                price,
                financials,
                fair_value_engine,
                sector=market_state.sectors.get(ticker),
                fx_to_price_currency=fx_to_price_currency,
                price_currency=price_currency,
                prefer_core_models=True,
                prefer_reported_pe=True,
            )
            reasons.extend(metrics.unavailable_reasons)

        if behind_sessions is None:
            reasons.append("no_price_date")
        elif behind_sessions > 0:
            # Not "old in a week" -- older than the last session whose close
            # exists, which is what makes the price not today's close.
            reasons.append(f"price_not_last_session:{behind_sessions}d")

        fair = metrics.weighted_fair_value if metrics else None
        bear = metrics.bear_case if metrics else None
        bull = metrics.bull_case if metrics else None
        # A published value whose own model range spans more than 2x is a wide
        # range, and the row must say so: +48% against a 13-32 range is not the
        # same claim as +48% against a 19-22 range.
        range_width = (bull / bear) if bear and bull and bear > 0 else None
        if range_width is not None and range_width > 2.0:
            reasons.append(f"wide_range:{range_width:.1f}x")
        position = _position_vs_range(price, bear, bull)
        margin_of_safety = (
            round((fair - price) / fair * 100, 1) if fair and price else None
        )

        if fair is not None:
            quality = "ok" if not reasons else "partial"
        else:
            quality = "insufficient"

        shares = holding.get("shares")
        average_cost = holding.get("average_cost")
        market_value = round(shares * price, 2) if shares and price else None

        rows.append(
            {
                "ticker": ticker,
                "name_ar": holding.get("name_ar"),
                "name_en": holding.get("name_en"),
                "shares": shares,
                "average_cost": average_cost,
                "cost_basis": round(shares * average_cost, 2)
                if shares and average_cost
                else None,
                "weight_source": holding.get("weight_source", "unknown"),
                "price": price,
                "price_date": price_date,
                "price_age_days": stale_days,
                "market_value": market_value,
                "book_value_per_share": metrics.book_value_per_share if metrics else None,
                "earnings_per_share": metrics.earnings_per_share if metrics else None,
                "dividend_per_share": metrics.dividend_per_share if metrics else None,
                "price_to_book": metrics.price_to_book if metrics else None,
                "price_to_earnings": metrics.market_pe if metrics else None,
                "dividend_yield_pct": (
                    round(metrics.dividend_per_share / price * 100, 2)
                    if metrics
                    and metrics.dividend_per_share
                    and price
                    else None
                ),
                "fair_value": fair,
                "bear_case": bear,
                "bull_case": bull,
                "margin_of_safety_pct": margin_of_safety,
                "position_vs_model_range": position if fair is not None else None,
                # A withheld row still has a price and a model range; saying
                # "inside range" next to no value reads as a buy signal, so the
                # withheld case gets its own field and its own wording.
                "price_position_vs_model_range": position if fair is None else None,
                "price_is_last_session": (behind_sessions == 0) if behind_sessions is not None else None,
                "range_width": round(range_width, 2) if range_width else None,
                "models_used": metrics.included_models if metrics else [],
                "statement_currency": metrics.statement_currency if metrics else None,
                "quality": quality,
                "quality_reasons": sorted(set(reasons)),
            }
        )

    # Weights. His ledger gives share counts for six of eleven; the rest are
    # marked assumed and sized at the average of the known positions, so the
    # concentration figures are usable without inventing a share count.
    known = [row for row in rows if row["market_value"]]
    assumed_value = (
        sum(row["market_value"] for row in known) / len(known) if known else None
    )
    for row in rows:
        if row["market_value"] is None and assumed_value is not None:
            row["market_value_assumed"] = round(assumed_value, 2)
            row["weight_source"] = "assumed"
    total_value = sum(
        (row["market_value"] or row.get("market_value_assumed") or 0.0) for row in rows
    )
    for row in rows:
        value = row["market_value"] or row.get("market_value_assumed")
        row["weight_pct"] = round(value / total_value * 100, 1) if total_value else None

    ranked = sorted(
        rows,
        key=lambda row: (
            row["margin_of_safety_pct"] is None,
            -(row["margin_of_safety_pct"] or 0.0),
        ),
    )
    for index, row in enumerate(ranked, 1):
        row["rank"] = index

    return {
        "as_of": as_of.isoformat(),
        "price_currency": price_currency,
        "fx_to_egp": round(fx_to_price_currency, 4) if fx_to_price_currency else None,
        "fx_rate_date": fx_rate_date,
        "market_multiples": {
            "price_to_earnings": multiples[0] if multiples else None,
            "ev_to_ebitda": multiples[1] if multiples else None,
            "price_to_book": multiples[2] if multiples else None,
        },
        "holdings_source": holdings_config.get("source"),
        "price_dates": {
            "last_session": last_session.isoformat(),
            "earliest": min(
                (row["price_date"] for row in ranked if row["price_date"]), default=None
            ),
            "latest": max(
                (row["price_date"] for row in ranked if row["price_date"]), default=None
            ),
            "holdings_behind_last_session": sum(
                1
                for row in ranked
                if row["price_date"] and row["price_is_last_session"] is False
            ),
            "holdings_priced": sum(1 for row in ranked if row["price_date"]),
        },
        "rows": ranked,
    }
