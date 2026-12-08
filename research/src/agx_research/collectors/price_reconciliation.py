"""Cross-source sanity gate for daily price bars.

The composite EGX collector fetches the same session from several providers and
the collection service wrote them last-writer-wins. That meant a source whose
price was in the wrong unit, the wrong scale, or simply wrong could reach the
page just by being written last: a Yahoo bar of 71.05 for ORAS against 749.90
from both the exchange and StockAnalysis is exactly that failure, and nothing in
the write path looked at the other sources before publishing it.

This module is the gate. For one ticker and one session it takes every
candidate, groups the ones that agree within a sane band, and returns the
highest-precedence member of the largest agreeing group. When the sources do not
corroborate each other it returns no choice at all, so the caller publishes the
ticker as unavailable with a reason instead of publishing a number.

Two rules are deliberate and worth stating:

* A single candidate for a session is accepted. Most sessions genuinely have
  only one source, and refusing those would empty the page rather than protect
  it. It is not corroborated, and the caller knows that from ``survivors``.
* A lone survivor of a disagreement is refused. If three sources disagree and
  one is left standing, its survival is not evidence that it is right, so the
  session is withheld instead.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median

# The order the page trusts sources in, most authoritative first. The exchange
# feed is the exchange's own record; StockAnalysis mirrors the official close;
# Yahoo is a redistributor and is only ever a last resort.
PRICE_SOURCE_PRECEDENCE: tuple[str, ...] = (
    "egx_bff",
    "stockanalysis",
    "yahoo_finance",
    "mubasher",
)

# The collection service passes each leg's registry id, while a collector may
# name its own leg more briefly in metadata; both spellings have to rank the
# same, or a leg silently falls to the end of the order.
SOURCE_ALIASES: dict[str, str] = {
    "yahoo": "yahoo_finance",
    "egx": "egx_bff",
    "bff": "egx_bff",
}

# Two sources reporting the same session's official close should agree to the
# piaster. A 2% band is wide enough that rounding and a last-trade-versus-close
# difference never trip it, and narrow enough that a wrong unit (10x, 100x) or a
# stale or corrupted row cannot pass.
DISAGREEMENT_BAND = 0.02

REASON_SOURCE_DISAGREEMENT = "source_disagreement"
REASON_NO_CANDIDATE = "no_candidate"


@dataclass(frozen=True)
class DroppedCandidate:
    """A candidate the gate refused, with the numbers behind the refusal."""

    source: str
    value: float
    deviation: float


@dataclass(frozen=True)
class SessionChoice:
    """What the gate decided for one ticker and one session."""

    source: str | None
    value: float | None
    reason: str | None
    dropped: tuple[DroppedCandidate, ...] = ()
    survivors: tuple[str, ...] = ()
    band: float = DISAGREEMENT_BAND
    candidates: dict[str, float] = field(default_factory=dict)

    @property
    def accepted(self) -> bool:
        return self.source is not None

    @property
    def corroborated(self) -> bool:
        """True when more than one source agrees, so the value is cross-checked."""
        return self.accepted and len(self.survivors) > 1

    def as_record(self, ticker: str, session: str) -> dict:
        """Serializable form, for the conflict log the artifact reads."""
        return {
            "ticker": ticker,
            "session": session,
            "reason": self.reason,
            "band": self.band,
            "candidates": dict(sorted(self.candidates.items())),
            "dropped": [
                {"source": d.source, "value": d.value, "deviation": round(d.deviation, 6)}
                for d in self.dropped
            ],
            "survivors": list(self.survivors),
        }


def _precedence(source: str) -> int:
    canonical = SOURCE_ALIASES.get(source, source)
    try:
        return PRICE_SOURCE_PRECEDENCE.index(canonical)
    except ValueError:
        return len(PRICE_SOURCE_PRECEDENCE)


def _relative_gap(a: float, b: float) -> float:
    base = max(abs(a), abs(b))
    return abs(a - b) / base if base else 0.0


def _groups(values: dict[str, float], band: float) -> list[list[str]]:
    """Single-linkage groups of sources that agree within ``band``.

    Single linkage on purpose: with three sources where two agree and one is
    wild, the agreeing pair has to survive as a pair, not be split because the
    median sits between them.
    """
    ordered = sorted(values, key=lambda source: values[source])
    groups: list[list[str]] = []
    for source in ordered:
        if groups and _relative_gap(values[groups[-1][-1]], values[source]) <= band:
            groups[-1].append(source)
        else:
            groups.append([source])
    return groups


def reconcile_session(
    ticker: str,
    session: str,
    candidates: dict[str, float | None],
    *,
    band: float = DISAGREEMENT_BAND,
) -> SessionChoice:
    """Decide which candidate, if any, may be published for one session.

    ``ticker`` and ``session`` are only used for the conflict record; the
    decision itself depends solely on the candidate values and their sources.
    """
    values = {
        source: float(value)
        for source, value in candidates.items()
        if value is not None and float(value) > 0
    }
    if not values:
        return SessionChoice(None, None, REASON_NO_CANDIDATE, candidates={})

    if len(values) == 1:
        source, value = next(iter(values.items()))
        return SessionChoice(
            source, value, None, survivors=(source,), band=band, candidates=values
        )

    mid = median(values.values())
    dropped = tuple(
        sorted(
            (
                DroppedCandidate(source, value, abs(value - mid) / mid)
                for source, value in values.items()
                if abs(value - mid) / mid > band
            ),
            key=lambda d: (-d.deviation, d.source),
        )
    )

    groups = _groups(values, band)
    largest = max(len(group) for group in groups)
    winners = [group for group in groups if len(group) == largest]
    # Tie between equally sized groups: prefer the one holding the most
    # authoritative source rather than picking by dictionary order.
    winner = min(winners, key=lambda group: min(_precedence(s) for s in group))

    # The most authoritative source present can veto a majority. Two
    # redistributors agreeing with each other is not stronger evidence than the
    # exchange disagreeing with them, and a majority that excludes the most
    # authoritative source is an unresolved conflict, not a result.
    best_present = min(values, key=_precedence)
    if best_present not in winner:
        return SessionChoice(
            None,
            None,
            REASON_SOURCE_DISAGREEMENT,
            dropped=dropped,
            survivors=tuple(sorted(winner, key=_precedence)),
            band=band,
            candidates=values,
        )

    if len(winner) == 1:
        # Nothing corroborates this source. Its value is not published, however
        # plausible it looks, because the disagreement is unresolved.
        return SessionChoice(
            None,
            None,
            REASON_SOURCE_DISAGREEMENT,
            dropped=dropped,
            survivors=tuple(winner),
            band=band,
            candidates=values,
        )

    source = min(winner, key=_precedence)
    return SessionChoice(
        source,
        values[source],
        None,
        dropped=tuple(d for d in dropped if d.source not in winner),
        survivors=tuple(sorted(winner, key=_precedence)),
        band=band,
        candidates=values,
    )
