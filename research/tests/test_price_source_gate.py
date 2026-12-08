"""The cross-source gate inside CollectionService, not just in isolation.

The unit tests in test_price_reconciliation.py cover the rule. These cover the
write path: a second source with a wrong price must not be able to overwrite a
good row by being parsed later, and a session whose sources disagree must not be
published at all.
"""

from __future__ import annotations

import json
from datetime import date

from agx_research.collectors.base import CollectionBatch, Collector
from agx_research.collectors.raw import RawDocument, build_raw_document
from agx_research.collectors.service import CollectionService
from agx_research.data.schemas import PriceBar
from agx_research.sources.spec import (
    AccessMethod,
    SourceCategory,
    SourceSpec,
    SourceStatus,
)


def make_spec(**overrides) -> SourceSpec:
    defaults = dict(
        id="stub_source",
        name="Stub Source",
        category=SourceCategory.MARKET_DATA,
        access_method=AccessMethod.CSV_DOWNLOAD,
        status=SourceStatus.IMPLEMENTED,
        reliability_score=0.9,
        freshness_score=1.0,
    )
    defaults.update(overrides)
    return SourceSpec(**defaults)


class MultiProviderCollector(Collector):
    """One document per provider, each carrying the same session's bar."""

    name = "MultiProviderCollector"
    version = "1.0.0"

    def __init__(self, spec, documents: dict[str, tuple[str, PriceBar]], fetcher=None):
        super().__init__(spec, fetcher)
        self._documents = documents

    def fetch(self) -> list[RawDocument]:
        return [
            build_raw_document(
                source_id=self.spec.id,
                collector=self.name,
                collector_version=self.version,
                original_url=url,
                content_text=f"content for {url}",
                schema_version=self.spec.schema_version,
                license=self.spec.license,
            )
            for url in sorted(self._documents)
        ]

    def parse(self, document: RawDocument) -> CollectionBatch:
        _, bar = self._documents[document.original_url]
        return CollectionBatch(
            source_id=self.spec.id,
            raw_document_id=document.id,
            price_bars=[bar],
        )

    def provider_for_document(self, document: RawDocument) -> str:
        provider, _ = self._documents[document.original_url]
        return provider


def bar(close: float, session: date = date(2026, 12, 7)) -> PriceBar:
    return PriceBar(
        ticker="ORAS", trade_date=session, open=close, high=close, low=close,
        close=close, volume=0,
    )


def read_rows(tmp_path, ticker="ORAS") -> dict[str, dict]:
    path = tmp_path / "prices" / f"{ticker}.csv"
    if not path.exists():
        return {}
    import csv

    with path.open(newline="", encoding="utf-8") as handle:
        return {row["date"]: row for row in csv.DictReader(handle)}


def test_a_wrong_unit_source_cannot_overwrite_a_good_row(tmp_path):
    collector = MultiProviderCollector(
        make_spec(),
        {
            "https://x/stockanalysis": ("stockanalysis", bar(749.90)),
            "https://x/yahoo": ("yahoo", bar(71.05)),
        },
    )

    CollectionService(tmp_path, min_confidence=0.5).run(collector, expected_records=1)

    # Two sources disagree with nothing to break the tie: no number published.
    assert read_rows(tmp_path) == {}
    conflicts = json.loads((tmp_path / "prices" / "source_conflicts.json").read_text())
    assert len(conflicts) == 1
    assert conflicts[0]["ticker"] == "ORAS"
    assert conflicts[0]["session"] == "2026-12-07"
    assert conflicts[0]["reason"] == "source_disagreement"
    assert conflicts[0]["candidates"] == {"stockanalysis": 749.90, "yahoo": 71.05}


def test_agreeing_sources_publish_the_highest_precedence_value(tmp_path):
    collector = MultiProviderCollector(
        make_spec(),
        {
            "https://x/yahoo": ("yahoo", bar(749.88)),
            "https://x/stockanalysis": ("stockanalysis", bar(749.90)),
            "https://x/egx": ("egx_bff", bar(749.90)),
        },
    )

    CollectionService(tmp_path, min_confidence=0.5).run(collector, expected_records=1)

    rows = read_rows(tmp_path)
    assert list(rows) == ["2026-12-07"]
    assert float(rows["2026-12-07"]["close"]) == 749.90
    assert not (tmp_path / "prices" / "source_conflicts.json").exists()


def test_a_single_source_still_publishes(tmp_path):
    collector = MultiProviderCollector(
        make_spec(), {"https://x/stockanalysis": ("stockanalysis", bar(749.90))}
    )

    CollectionService(tmp_path, min_confidence=0.5).run(collector, expected_records=1)

    rows = read_rows(tmp_path)
    assert float(rows["2026-12-07"]["close"]) == 749.90


def test_a_refused_session_is_removed_from_an_existing_series(tmp_path):
    # A row published by an earlier run must not survive once the sources for
    # that session are found to disagree.
    prices = tmp_path / "prices"
    prices.mkdir(parents=True)
    (prices / "ORAS.csv").write_text(
        "date,open,high,low,close,volume,source\n"
        "2026-12-06,740.0,740.0,740.0,740.0,0,\n"
        "2026-12-07,749.9,749.9,749.9,749.9,0,\n",
        encoding="utf-8",
    )
    collector = MultiProviderCollector(
        make_spec(),
        {
            "https://x/stockanalysis": ("stockanalysis", bar(749.90)),
            "https://x/yahoo": ("yahoo", bar(71.05)),
        },
    )

    CollectionService(tmp_path, min_confidence=0.5).run(collector, expected_records=1)

    rows = read_rows(tmp_path)
    assert list(rows) == ["2026-12-06"]
    assert float(rows["2026-12-06"]["close"]) == 740.0


class MultiSessionCollector(MultiProviderCollector):
    """One document per provider, each carrying several sessions' bars."""

    def __init__(self, spec, documents: dict[str, tuple[str, list[PriceBar]]], fetcher=None):
        super().__init__(spec, {}, fetcher)
        self._docs = documents

    def fetch(self) -> list[RawDocument]:
        return [
            build_raw_document(
                source_id=self.spec.id,
                collector=self.name,
                collector_version=self.version,
                original_url=url,
                content_text=f"content for {url}",
                schema_version=self.spec.schema_version,
                license=self.spec.license,
            )
            for url in sorted(self._docs)
        ]

    def parse(self, document: RawDocument) -> CollectionBatch:
        _, bars = self._docs[document.original_url]
        return CollectionBatch(
            source_id=self.spec.id, raw_document_id=document.id, price_bars=list(bars)
        )

    def provider_for_document(self, document: RawDocument) -> str:
        provider, _ = self._docs[document.original_url]
        return provider


def test_an_older_session_that_disagrees_keeps_the_top_source_rather_than_vanishing(tmp_path):
    # Yahoo's sparse history disagrees with StockAnalysis on almost every
    # overlapping month. Only the newest session may be withheld; older rows
    # keep the highest-precedence source instead of being deleted from history.
    collector = MultiSessionCollector(
        make_spec(),
        {
            "https://x/stockanalysis": (
                "stockanalysis",
                [bar(749.90, date(2026, 12, 6)), bar(750.0, date(2026, 12, 7))],
            ),
            "https://x/yahoo": ("yahoo", [bar(71.05, date(2026, 12, 6))]),
        },
    )

    CollectionService(tmp_path, min_confidence=0.5).run(collector, expected_records=1)

    rows = read_rows(tmp_path)
    assert list(rows) == ["2026-12-06", "2026-12-07"]
    assert float(rows["2026-12-06"]["close"]) == 749.90
    assert float(rows["2026-12-07"]["close"]) == 750.0
    assert not (tmp_path / "prices" / "source_conflicts.json").exists()
