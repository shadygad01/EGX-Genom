"""The cross-source price gate: one case per rule the page depends on."""

from __future__ import annotations

from agx_research.collectors.price_reconciliation import (
    DISAGREEMENT_BAND,
    _precedence,
    PRICE_SOURCE_PRECEDENCE,
    REASON_NO_CANDIDATE,
    REASON_SOURCE_DISAGREEMENT,
    reconcile_session,
)


def test_single_source_is_accepted_but_not_corroborated():
    choice = reconcile_session("ORAS", "2026-12-07", {"stockanalysis": 749.90})
    assert choice.accepted
    assert choice.value == 749.90
    assert choice.source == "stockanalysis"
    assert choice.survivors == ("stockanalysis",)
    assert choice.corroborated is False


def test_no_candidate_means_no_choice():
    choice = reconcile_session("IRON", "2026-12-07", {"stockanalysis": None})
    assert not choice.accepted
    assert choice.reason == REASON_NO_CANDIDATE


def test_agreeing_sources_take_the_highest_precedence_one():
    choice = reconcile_session(
        "COMI", "2026-12-07", {"yahoo": 126.89, "stockanalysis": 126.89, "egx_bff": 126.89}
    )
    assert choice.accepted
    assert choice.source == "egx_bff"
    assert choice.value == 126.89
    assert choice.corroborated is True
    assert set(choice.survivors) == {"egx_bff", "stockanalysis", "yahoo"}


def test_wrong_unit_candidate_is_dropped_and_the_pair_still_publishes():
    # ORAS on the night of 2026-12-08: Yahoo said 71.05 while the exchange and
    # StockAnalysis both said 749.90. The wild one goes, the agreeing pair stays.
    choice = reconcile_session(
        "ORAS", "2026-12-07", {"yahoo": 71.05, "stockanalysis": 749.90, "egx_bff": 749.90}
    )
    assert choice.accepted
    assert choice.value == 749.90
    assert choice.source == "egx_bff"
    assert [d.source for d in choice.dropped] == ["yahoo"]
    assert choice.dropped[0].value == 71.05
    assert choice.dropped[0].deviation > DISAGREEMENT_BAND


def test_two_sources_that_disagree_publish_nothing():
    choice = reconcile_session("ORAS", "2026-12-07", {"yahoo": 71.05, "stockanalysis": 749.90})
    assert not choice.accepted
    assert choice.reason == REASON_SOURCE_DISAGREEMENT
    assert choice.value is None
    assert {d.source for d in choice.dropped} == {"yahoo", "stockanalysis"}


def test_a_lone_survivor_of_a_disagreement_is_refused():
    # Every candidate is more than the band away from the others, so one is
    # left standing. It is not published for being the last one up.
    choice = reconcile_session(
        "ORAS",
        "2026-12-07",
        {"yahoo": 140.0, "stockanalysis": 100.0, "egx_bff": 130.0},
    )
    assert not choice.accepted
    assert choice.reason == REASON_SOURCE_DISAGREEMENT
    assert len(choice.survivors) == 1


def test_the_most_authoritative_source_can_veto_a_majority():
    # Two redistributors agreeing with each other do not outvote the exchange.
    choice = reconcile_session(
        "ORAS",
        "2026-12-07",
        {"egx_bff": 749.90, "stockanalysis": 71.05, "yahoo": 71.05},
    )
    assert not choice.accepted
    assert choice.reason == REASON_SOURCE_DISAGREEMENT


def test_a_close_pair_survives_even_when_the_median_sits_between_them():
    # 100.00 / 101.00 agree within the band; 140.00 does not. The pair wins.
    choice = reconcile_session(
        "EAST", "2026-12-07", {"yahoo": 140.0, "stockanalysis": 101.0, "egx_bff": 100.0}
    )
    assert choice.accepted
    assert choice.value == 100.0
    assert choice.source == "egx_bff"


def test_rounding_never_trips_the_gate():
    choice = reconcile_session(
        "ABUK", "2026-12-07", {"stockanalysis": 70.83, "egx_bff": 70.83, "yahoo": 70.84}
    )
    assert choice.accepted
    assert choice.value == 70.83
    assert choice.dropped == ()


def test_precedence_order_is_the_one_the_owner_set():
    # Registry ids, which is what the collection service passes per document.
    assert PRICE_SOURCE_PRECEDENCE == ("egx_bff", "stockanalysis", "yahoo_finance", "mubasher")


def test_a_legs_short_name_ranks_the_same_as_its_registry_id():
    assert _precedence("yahoo") == _precedence("yahoo_finance")


def test_conflict_record_carries_the_numbers_needed_to_audit_it():
    choice = reconcile_session("ORAS", "2026-12-07", {"yahoo": 71.05, "stockanalysis": 749.90})
    record = choice.as_record("ORAS", "2026-12-07")
    assert record["ticker"] == "ORAS"
    assert record["session"] == "2026-12-07"
    assert record["reason"] == REASON_SOURCE_DISAGREEMENT
    assert record["candidates"] == {"stockanalysis": 749.90, "yahoo": 71.05}
    assert {d["source"] for d in record["dropped"]} == {"stockanalysis", "yahoo"}
    assert record["band"] == DISAGREEMENT_BAND
