"""ProductionPipeline: the first end-to-end production execution path.

Wires every already-completed system together, in the exact order the
production execution chain requires:

    Entry Point -> Source Registry -> Discovery Engine -> Collector
    Selection -> Collector Execution -> Raw Archive -> Canonical
    Transformation -> Validation -> Event Platform -> Market Memory ->
    Knowledge Base -> Research Pipeline -> Genome -> Investment Case
    Generator -> Dashboard Artifact Generator -> Mission Control Update ->
    Execution Report

Nothing here reimplements a completed system: `CollectionService`,
`DailyResearchPipeline`, `RuntimeEngine`, `RecommendationService`,
`PortfolioConstructor`, `write_dashboard_artifacts`, and the Acquisition
Intelligence Engine are all called exactly as they already exist. This
module is composition -- constructing them against a shared `data_dir` so
data collected in "Collector Execution" is what "Research Pipeline"
actually reads (previously two disconnected paths: `agx collect` wrote to
`--data-dir`, but `agx run` always read from the separate, static
`--mock-data` directory regardless).

Some stages are mutations (Collector Execution, Research Pipeline);
others are reporting checkpoints over state a neighboring stage already
mutated (Raw Archive/Canonical Transformation/Validation report on what
Collector Execution just did; Genome reports on what Research Pipeline
just did) -- because gene creation and knowledge promotion are one atomic
flow inside `DailyResearchPipeline` (a completed system this doesn't
redesign), "Genome" cannot be a separate mutation step without duplicating
that flow. Every stage still appears, in order, with a real result.

Failure isolation: each stage is wrapped independently. A stage that
raises is recorded FAILED with its error message; execution continues to
the next stage regardless, exactly as `RuntimeEngine.run_day` already
isolates one bad day from the rest of a range.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from agx_research.acquisition_intelligence.capability import Capability
from agx_research.acquisition_intelligence.capability_engine import (
    CapabilityDecision,
    CapabilityDecisionEngine,
    CapabilityStrategyAttempt,
    rank_capability_strategies,
)
from agx_research.acquisition_intelligence.continuity import AcquisitionContinuityMonitor
from agx_research.acquisition_intelligence.engine import AcquisitionIntelligenceEngine
from agx_research.acquisition_intelligence.live import (
    build_live_fetch_text,
    build_live_prober,
    build_live_robots_checker,
    build_live_wayback_client,
)
from agx_research.acquisition_intelligence.target import (
    seed_target_organizations,
)
from agx_research.agents.corporate_events import CorporateEventsAgent
from agx_research.agents.financial_performance import FinancialPerformanceAgent
from agx_research.agents.historical_patterns import HistoricalPatternsAgent
from agx_research.agents.liquidity import LiquidityAgent
from agx_research.agents.macro import MacroAgent
from agx_research.agents.market_structure import MarketStructureAgent
from agx_research.agents.news_intelligence import NewsIntelligenceAgent
from agx_research.agents.technical_structure import TechnicalStructureAgent
from agx_research.collectors.archive import RawArchive
from agx_research.collectors.discovery_reconciliation import reconcile_discovery_news
from agx_research.collectors.fetcher import HttpFetcher
from agx_research.collectors.provenance_index import ProvenanceIndexRepository
from agx_research.collectors.raw import RawDocumentRepository
from agx_research.methodology import MethodologyRegistry, seed_methodology_registry
from agx_research.collectors.service import CollectionRunResult, CollectionService
from agx_research.dashboard.committee_summary import build_committee_summary
from agx_research.dashboard.export import ARTIFACT_FILENAMES, write_dashboard_artifacts
from agx_research.dashboard.holdings import (
    build_holdings_valuation,
    load_fx_to_egp,
    load_holdings,
    load_price_conflicts,
)
from agx_research.dashboard.manifest import ArtifactPublicationManifest, build_manifest
from agx_research.dashboard.monitoring import build_warnings
from agx_research.dashboard.portfolio_summary import build_portfolio_summary
from agx_research.dashboard.publish import (
    CANONICAL_PRODUCTION_DASHBOARD_DIR,
    publish_canonical_dataset,
)
from agx_research.data.mock_provider import LocalCsvDataProvider
from agx_research.decision_service.country_risk import assess_country_risk
from agx_research.decision_service.liquidity_floor import compute_illiquid_tickers
from agx_research.decision_service.macro_overlay import MacroDecisionOverlay, assess_macro_overlay
from agx_research.domain.identifiers import new_id
from agx_research.events.repository import EventRepository
from agx_research.events.service import EventPlatform
from agx_research.financials.collected import CollectedFinancialStatementProvider
from agx_research.financials.coverage import build_financial_coverage_report
from agx_research.financials.schema import FinancialStatementLineItem
from agx_research.genome.service import AlphaGenome
from agx_research.graph.knowledge_graph import KnowledgeGraph
from agx_research.hypotheses.repository import HypothesisRepository
from agx_research.investment_proof.portfolio_validation import PortfolioValidationEngine
from agx_research.knowledge.store import KnowledgeStore
from agx_research.market_memory.memory import MarketMemory
from agx_research.meta.decision_engine import Recommendation
from agx_research.meta.decision_ledger import DecisionLedger
from agx_research.meta.decision_quality import apply_decision_quality_gate
from agx_research.meta.system_maturity import compute_system_maturity
from agx_research.meta.publication_gate import (
    LegalPublicationApproval,
)
from agx_research.meta.readiness import assess_decision_readiness
from agx_research.runtime.instrumentation import MemoryWatch, memory_line
from agx_research.meta.research_candidates import build_research_candidates
from agx_research.orchestration.pipeline import DailyResearchPipeline
from agx_research.papers.repository import PaperRepository
from agx_research.portfolio.constructor import PortfolioConstructor, PortfolioRecommendation
from agx_research.production import artifacts as production_artifacts
from agx_research.production.collector_plan import (
    EXPECTED_RECORDS,
    EXPECTED_RECORDS_LIVE,
    LIVE_MACRO_LOOKBACK_DAYS,
    LIVE_MACRO_SERIES_IDS,
    LIVE_MACRO_SERIES_SOURCES,
    LIVE_PATTERN_LOOKBACK_DAYS,
    LIVE_PRICE_LOOKBACK_DAYS,
    ExecutionMode,
    build_collector_plan,
    build_live_collector,
    live_wired_source_ids,
    unavailable_sources,
)
from agx_research.production.decision_lineage import export_decision_routes
from agx_research.production.mission_control import build_mission_control_status
from agx_research.production.report import (
    PIPELINE_VERSION,
    ExecutionReport,
    PipelineExecutionRepository,
    derive_overall_status,
)
from agx_research.production.stages import StageName, StageResult, StageStatus
from agx_research.runtime.engine import RunRecord, RunRecordRepository, RunStatus, RuntimeEngine
from agx_research.shadow_fund.engine import advance as advance_shadow_fund
from agx_research.shadow_fund.export import export_shadow_fund, export_shadow_fund_history
from agx_research.shadow_fund.repository import ShadowFundLedger
from agx_research.sources.catalog import seed_registry
from agx_research.sources.health import HealthAlertRepository, HealthMonitor
from agx_research.sources.registry import SourceRegistry
from agx_research.sources.reputation import SourceMetricsRepository
from agx_research.universe.collected import CollectedUniverseProvider
from agx_research.universe.provider import UniverseProvider
from agx_research.universe.sector import CollectedSectorProvider
from agx_research.valuation import FairValueEngine

_DEFAULT_MACRO_SERIES = ["BRENT_USD", "EGP_USD", "egypt_cpi_inflation"]
# A bounded live timeout prevents one unreachable free endpoint from consuming
# the entire Pages job. The collector layer still records the failure and
# routes to the next verified source; mock/replay paths keep their own defaults.
LIVE_HTTP_TIMEOUT_SECONDS = 15.0

# Egyptian Live Data Sprint (original): fresh discovery started restricted
# to exactly the project owner's first named priority order (EGX official ->
# EGX30/EGX70 Investor Relations -> CBE -> Enterprise -> Mubasher -> Zawya).
# Coverage-expansion mission: that allowlist meant every target added to
# target.py's seed catalog afterward (Reuters, Trading Economics, Asharq
# Business, CNBC Arabia, and the nine outlets this mission added) was
# catalogued but never actually attempted by a real production run -- only
# reachable via a manual `discover-sources --target <id>` CLI call, which is
# how this mission itself found `skynews_arabia_economy`'s live feed. Fresh
# discovery now runs every non-per-constituent seeded target every live run
# (still governed by `TargetOrganization.priority` for processing order, and
# still real-network-verified/legality-gated per target, same as always) so
# a newly catalogued target is automatically covered with no second
# registration step required.


class ProductionPipeline:
    def __init__(
        self,
        *,
        data_dir: Path | str,
        universe_provider: UniverseProvider | None = None,
        macro_series_ids: list[str] | None = None,
        macro_lookback_days: int | None = None,
        price_lookback_days: int | None = None,
    ):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.universe_provider = universe_provider or CollectedUniverseProvider(self.data_dir)
        # Deferred to `run()`, which knows the execution mode: LIVE fetches
        # real FRED/World Bank series ids, which differ from the mock
        # fixtures' placeholder ids -- an explicit override here always wins.
        self._macro_series_ids_override = macro_series_ids
        self.macro_series_ids = macro_series_ids or list(_DEFAULT_MACRO_SERIES)
        # Same deferral as macro_series_ids: LIVE's annual/quarterly official
        # statistics need a much longer window than the mock fixtures'
        # matched-to-lookback_days dates do.
        self._macro_lookback_days_override = macro_lookback_days
        self.macro_lookback_days = macro_lookback_days or 30
        # Same deferral again: LIVE mode's real, accumulating price history
        # needs a window wide enough to actually clear
        # `orchestration.pipeline.PipelineConfig.min_observations` (see
        # `LIVE_PRICE_LOOKBACK_DAYS`'s own comment for the real bug this
        # closes); MOCK/REPLAY fixtures stay at the original 30 days.
        self._price_lookback_days_override = price_lookback_days
        self.price_lookback_days = price_lookback_days or 30
        # Same deferral again, this time for historical_patterns_agent's
        # search window (see data/snapshot.py's pattern_lookback_days):
        # mock/replay fixtures are far too short for meaningful analog
        # search, so only LIVE requests the wide window.
        self.pattern_lookback_days = 0
        # LIVE mode's real series ids map to a known source (see
        # `data.point_in_time`'s publication-lag assumptions); mock/replay's
        # placeholder ids don't model real publication delay, so they default
        # to no filtering change (empty mapping -> 0 assumed lag).
        self.macro_series_sources: dict[str, str] = {}

        # Populated by stages as they run; downstream stages check these
        # rather than assume a prior stage succeeded.
        self.registry: SourceRegistry | None = None
        self.raw_documents: RawDocumentRepository | None = None
        self.event_platform: EventPlatform | None = None
        self.collection_results: dict[str, CollectionRunResult] = {}
        self.materialized_source_results: dict[str, CollectionRunResult] = {}
        self.market_memory: MarketMemory | None = None
        self.market_state_summary: str = ""
        self.knowledge_store: KnowledgeStore | None = None
        self.genome: AlphaGenome | None = None
        self.knowledge_before = 0
        self.knowledge_after = 0
        self.genome_before = 0
        self.genome_after = 0
        self.events_before = 0
        self.events_after = 0
        self.run_records_this_execution: list[RunRecord] = []
        self.investment_cases: dict | None = None
        self.dashboard_counts: dict[str, int] = {}
        # Set by _stage_dashboard_artifact_generator; ExecutionReport's own
        # git_commit/workflow_run_id are sourced from this exact object
        # (AD-65), never independently recomputed, so the two always agree.
        self._last_manifest: ArtifactPublicationManifest | None = None
        self.mode: ExecutionMode = ExecutionMode.LIVE
        self._unavailable: dict[str, str] = {}
        self._standby: dict[str, str] = {}
        self.collector_failures: dict[str, str] = {}
        self.metrics: SourceMetricsRepository | None = None
        # Capability-driven acquisition (LIVE mode only): one decision per
        # `Capability`, recording every strategy considered -- see
        # `acquisition_intelligence.capability_engine`.
        self.capability_decisions: list[CapabilityDecision] = []

    def _tickers(self, as_of: date) -> list[str]:
        """Resolve membership at use time; the provider is the only source of truth."""
        return sorted(self.universe_provider.constituents(as_of))

    def _ticker_companies(self, as_of: date) -> dict[str, str]:
        """{ticker: company_name} for real entity resolution in news
        collectors (`universe.entity_resolution.resolve_ticker_mentions`),
        from the same provider `_tickers` already reads -- never a second,
        possibly-drifting source of company names."""
        return dict(self.universe_provider.constituents(as_of))

    def _latest_successful_as_of(self) -> date | None:
        """Use the newest persisted trading run when today's execution is a weekend/holiday.

        Pages can be rebuilt on any calendar day (for example after a UI push on Friday).
        Publishing null universe/market artifacts on those days discards the last usable
        trading snapshot even though it remains present in production state.
        """
        upper_bound = self._run_as_of
        successful_dates = [
            record.run_date
            for record in RunRecordRepository(self.data_dir / "runs.json").all_latest()
            if record.status == RunStatus.SUCCEEDED and record.run_date <= upper_bound
        ]
        return max(successful_dates, default=None)

    # ---- the public entrypoint ----------------------------------------

    def run(
        self,
        start: date,
        end: date | None = None,
        *,
        mode: ExecutionMode = ExecutionMode.LIVE,
        dashboard_out: Path | None = None,
    ) -> ExecutionReport:
        end = end or start
        if end < start:
            raise ValueError("end must be on or after start")
        requested_out = dashboard_out or (self.data_dir / "dashboard")
        publishing_canonically = requested_out.resolve() == CANONICAL_PRODUCTION_DASHBOARD_DIR
        # Artifact provenance (AD-64): refuse outright, before any stage
        # runs, rather than letting one stage fail while every other stage
        # (mission_control_update, execution_report) still writes into the
        # same forbidden directory. Mock/replay runs publish nowhere near
        # what GitHub Pages actually serves -- not "mostly nowhere". A
        # LIVE-mode run that isn't actually the canonical GitHub Actions
        # workflow is not rejected here (mode alone can't know that) -- it
        # runs all the way through and is rejected at the atomic publish
        # step below instead, by the real manifest check (AD-65).
        if mode != ExecutionMode.LIVE and publishing_canonically:
            raise ValueError(
                f"Refusing to run in {mode.value} mode with dashboard_out="
                f"{CANONICAL_PRODUCTION_DASHBOARD_DIR}, the canonical production "
                "publication path. Mock/replay runs must publish to a different "
                "directory -- see AD-64 in docs/ARCHITECTURE_DECISIONS.md."
            )
        staging_dir: Path | None = None
        if publishing_canonically:
            # AD-65: never write directly into the canonical path. Every
            # stage below writes into a private staging directory instead;
            # publish_canonical_dataset() re-validates the finished bundle
            # from scratch (shape, provenance, cross-artifact consistency)
            # and only then atomically replaces the canonical directory --
            # this method never touches it directly itself.
            staging_dir = Path(tempfile.mkdtemp(prefix="agx_dashboard_staging_"))
            dashboard_out = staging_dir
        else:
            dashboard_out = requested_out
        self.mode = mode
        self._run_as_of = end
        if self._macro_series_ids_override is not None:
            self.macro_series_ids = list(self._macro_series_ids_override)
        elif mode == ExecutionMode.LIVE:
            self.macro_series_ids = list(LIVE_MACRO_SERIES_IDS)
        else:
            self.macro_series_ids = list(_DEFAULT_MACRO_SERIES)
        if self._macro_lookback_days_override is not None:
            self.macro_lookback_days = self._macro_lookback_days_override
        elif mode == ExecutionMode.LIVE:
            self.macro_lookback_days = LIVE_MACRO_LOOKBACK_DAYS
        else:
            self.macro_lookback_days = 30
        if self._price_lookback_days_override is not None:
            self.price_lookback_days = self._price_lookback_days_override
        elif mode == ExecutionMode.LIVE:
            self.price_lookback_days = LIVE_PRICE_LOOKBACK_DAYS
        else:
            self.price_lookback_days = 30
        self.macro_series_sources = (
            dict(LIVE_MACRO_SERIES_SOURCES) if mode == ExecutionMode.LIVE else {}
        )
        self.pattern_lookback_days = LIVE_PATTERN_LOOKBACK_DAYS if mode == ExecutionMode.LIVE else 0

        started_at = datetime.now()
        # Sampled every 30s for the whole run: a job that is killed leaves no
        # traceback, so a climbing sample series is the only evidence that the
        # process was accumulating rather than the platform cutting it off.
        watch = MemoryWatch(interval_seconds=30.0, label="run").start()
        stages: list[StageResult] = []
        errors: list[str] = []
        warnings: list[str] = []

        def execute(name: StageName, fn) -> StageResult:
            stage_started = datetime.now()
            print(memory_line(f"stage={name.value} start"), flush=True)
            try:
                status, detail, stage_warnings = fn()
            except Exception as exc:  # per-stage isolation -- never propagates
                status = StageStatus.FAILED
                detail = ""
                stage_warnings = []
                error = f"{type(exc).__name__}: {exc}"
                errors.append(f"{name.value}: {error}")
                stage_completed = datetime.now()
                result = StageResult(
                    name=name,
                    status=status,
                    started_at=stage_started,
                    completed_at=stage_completed,
                    duration_seconds=(stage_completed - stage_started).total_seconds(),
                    detail=detail,
                    error=error,
                )
                print(
                    memory_line(
                        f"stage={name.value} failed "
                        f"elapsed={(stage_completed - stage_started).total_seconds():.0f}s"
                    ),
                    flush=True,
                )
                stages.append(result)
                return result
            stage_completed = datetime.now()
            print(
                memory_line(
                    f"stage={name.value} done "
                    f"elapsed={(stage_completed - stage_started).total_seconds():.0f}s"
                ),
                flush=True,
            )
            warnings.extend(stage_warnings)
            result = StageResult(
                name=name,
                status=status,
                started_at=stage_started,
                completed_at=stage_completed,
                duration_seconds=(stage_completed - stage_started).total_seconds(),
                detail=detail,
                warnings=stage_warnings,
            )
            stages.append(result)
            return result

        execute(
            StageName.ENTRYPOINT,
            lambda: (
                StageStatus.SUCCEEDED,
                f"Production pipeline v{PIPELINE_VERSION} started for {start}..{end}, mode={mode.value}.",
                [],
            ),
        )
        execute(StageName.SOURCE_REGISTRY, self._stage_source_registry)
        execute(StageName.DISCOVERY_ENGINE, self._stage_discovery_engine)
        execute(
            StageName.COLLECTOR_SELECTION,
            lambda: self._stage_collector_selection(mode, end),
        )
        execute(StageName.COLLECTOR_EXECUTION, self._stage_collector_execution)
        execute(StageName.RAW_ARCHIVE, self._stage_raw_archive)
        execute(StageName.CANONICAL_TRANSFORMATION, self._stage_canonical_transformation)
        execute(StageName.VALIDATION, self._stage_validation)
        execute(StageName.EVENT_PLATFORM, self._stage_event_platform)
        execute(StageName.MARKET_MEMORY, lambda: self._stage_market_memory(end))
        execute(StageName.KNOWLEDGE_BASE, self._stage_knowledge_base)
        execute(StageName.RESEARCH_PIPELINE, lambda: self._stage_research_pipeline(start, end))
        execute(StageName.GENOME, self._stage_genome)
        execute(StageName.INVESTMENT_CASE_GENERATOR, self._stage_investment_case_generator)
        execute(
            StageName.DASHBOARD_ARTIFACT_GENERATOR,
            lambda: self._stage_dashboard_artifact_generator(dashboard_out, end),
        )

        completed_at = datetime.now()
        report = ExecutionReport(
            id=new_id("execution"),
            execution_mode=mode.value,
            # Sourced from the same manifest _stage_dashboard_artifact_generator
            # just wrote, not recomputed -- see AD-65.
            git_commit=self._last_manifest.git_commit if self._last_manifest else None,
            workflow_run_id=self._last_manifest.workflow_run_id if self._last_manifest else None,
            run_dates=[
                (start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)
            ],
            started_at=started_at,
            completed_at=completed_at,
            duration_seconds=(completed_at - started_at).total_seconds(),
            overall_status=self._overall_status(stages),
            stages=list(stages),
            artifacts_generated=dict(self.dashboard_counts),
            errors=list(errors),
            warnings=list(warnings),
            skipped_stages=[s.name.value for s in stages if s.status == StageStatus.SKIPPED],
            knowledge_before=self.knowledge_before,
            knowledge_after=self.knowledge_after,
            genome_before=self.genome_before,
            genome_after=self.genome_after,
            events_before=self.events_before,
            events_after=self.events_after,
        )

        execute(
            StageName.MISSION_CONTROL_UPDATE,
            lambda: self._stage_mission_control_update(report, dashboard_out),
        )
        # Recompute with the mission-control stage included (it only ever
        # adds a SUCCEEDED/FAILED entry; status can still change if it fails).
        report = report.model_copy(
            update={
                "stages": list(stages),
                "overall_status": self._overall_status(stages),
                "skipped_stages": [s.name.value for s in stages if s.status == StageStatus.SKIPPED],
            }
        )

        execution_report_path = dashboard_out / "execution_report.json"
        execute(
            StageName.EXECUTION_REPORT,
            lambda: self._stage_execution_report(report, execution_report_path),
        )
        # The report written above can't include its own finalizing stage;
        # rewrite once more so the artifact on disk is complete.
        final_report = report.model_copy(update={"stages": list(stages)})
        try:
            execution_report_path.write_text(
                json.dumps(final_report.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
            )
            if staging_dir is not None:
                # AD-65: the only call in this codebase permitted to touch the
                # canonical directory. Re-validates the fully-staged bundle from
                # scratch (shape, provenance, cross-artifact consistency) and
                # publishes atomically only if every check passes; raises
                # PublicationError (nothing published, canonical directory left
                # exactly as it was) otherwise. Not wrapped in execute() --
                # a publish failure must fail run() itself, not be absorbed into
                # a stage-level FAILED entry the overall report could still call
                # SUCCEEDED/PARTIAL around.
                publish_canonical_dataset(staging_dir, canonical_dir=CANONICAL_PRODUCTION_DASHBOARD_DIR)
        finally:
            watch.stop()
            # Staging cleanup must run even if the report write itself fails
            # (disk error, serialization error) -- not just when publish fails.
            if staging_dir is not None:
                shutil.rmtree(staging_dir, ignore_errors=True)
        return final_report

    @staticmethod
    def _has_material_collection_output(result: CollectionRunResult) -> bool:
        return any(
            getattr(result, field, 0) > 0
            for field in (
                "batches_materialized",
                "price_bars_written",
                "macro_observations_written",
                "news_items_written",
                "corporate_events_written",
                "index_constituents_written",
                "financial_statement_line_items_written",
                "events_registered",
            )
        )

    def _overall_status(self, stages: list[StageResult]) -> StageStatus:
        """Apply the live-mode no-fabrication gate after generic stage status.

        A collector result object can exist even when its request failed or
        parsed zero usable records. Dictionary presence is not evidence of a
        successful live collection, so at least one material output is
        required before a live run can be called anything other than failed.
        """
        status = derive_overall_status(stages)
        if self.mode == ExecutionMode.LIVE:
            if not any(
                self._has_material_collection_output(result)
                for result in self.collection_results.values()
            ):
                return StageStatus.FAILED
        return status

    # ---- individual stages ---------------------------------------------

    def _stage_source_registry(self):
        self.registry = seed_registry(SourceRegistry(self.data_dir / "source_registry.json"))
        self.metrics = SourceMetricsRepository(self.data_dir / "source_metrics.json")
        return (
            StageStatus.SUCCEEDED,
            f"{len(self.registry.all_latest())} source(s) catalogued; "
            f"{len(self.registry.collectable())} collectable.",
            [],
        )

    def _stage_discovery_engine(self):
        if self.registry is None:
            return StageStatus.SKIPPED, "No registry available.", []
        # LIVE-mode only: this stage's engine is real-network-backed
        # (`HttpFetcher`) regardless of mode, and MOCK/REPLAY are
        # testing-only and must never touch the real network.
        if self.mode != ExecutionMode.LIVE:
            return (
                StageStatus.SUCCEEDED,
                f"Discovery is a live-network operation; not applicable in {self.mode.value} mode.",
                [],
            )

        fetcher = HttpFetcher(timeout_seconds=LIVE_HTTP_TIMEOUT_SECONDS)
        engine = AcquisitionIntelligenceEngine(
            prober=build_live_prober(fetcher),
            fetch_text=build_live_fetch_text(fetcher),
            robots_checker=build_live_robots_checker(fetcher),
            registry=self.registry,
            wayback=build_live_wayback_client(),
        )

        # Acquisition is frozen: routine Pages deployments must collect from
        # already-approved sources, not spend ~57 minutes probing every
        # blocked/planned target. Recovery remains available, but is opt-in so
        # a daily dashboard refresh cannot be held hostage by a large DOWN
        # catalog; the weekly discovery workflow is the normal recovery path.
        if os.getenv("AGX_ENABLE_CONTINUITY_RECOVERY", "0") != "1":
            return (
                StageStatus.SUCCEEDED,
                "Acquisition freeze active: fresh discovery and continuity recovery "
                "skipped; approved live sources only. Set AGX_ENABLE_CONTINUITY_RECOVERY=1 "
                "for an explicit recovery run.",
                [],
            )
        monitor = AcquisitionContinuityMonitor(engine, seed_target_organizations())
        recovery_results = monitor.check_and_recover(self.registry)
        recovered = sum(1 for r in recovery_results if r.registered)
        return (
            StageStatus.SUCCEEDED,
            "Acquisition freeze active: fresh discovery skipped; "
            f"{len(recovery_results)} DOWN source(s) needed recovery "
            f"({recovered} recovered).",
            [],
        )

    def _stage_collector_selection(self, mode: ExecutionMode, as_of: date | None = None):
        if self.registry is None:
            return StageStatus.SKIPPED, "No registry available.", []
        self.raw_documents = RawDocumentRepository(self.data_dir / "raw_documents.json")

        if mode == ExecutionMode.LIVE:
            # Capability-driven selection (mission: acquisition strategy is
            # ranked per capability, never a fixed per-website list). Actual
            # collector construction is deferred to Collector Execution,
            # since a capability's next-ranked strategy is only built if a
            # higher-ranked one fails or yields nothing -- this stage only
            # ranks, it never fetches.
            self._planned = []
            self._capability_rankings = {
                capability: rank_capability_strategies(capability, self.registry, self.metrics)
                for capability in Capability
            }
            ready_total = sum(
                1 for scores in self._capability_rankings.values() for s in scores if s.ready
            )
            candidate_total = sum(len(scores) for scores in self._capability_rankings.values())
            return (
                StageStatus.SUCCEEDED,
                f"Ranked {candidate_total} candidate strategy(ies) across "
                f"{len(self._capability_rankings)} capability(ies); {ready_total} collectable now.",
                [],
            )

        self._planned = build_collector_plan(
            self.registry,
            mode=mode,
            raw_documents=self.raw_documents,
            tickers=self._tickers(as_of or self._run_as_of),
            companies=self._ticker_companies(as_of or self._run_as_of),
        )
        self._unavailable = unavailable_sources(self.registry, {p.source_id for p in self._planned})
        if not self._planned:
            return (
                StageStatus.SKIPPED,
                f"No collectable source matched this pipeline's collector plan "
                f"({len(self._unavailable)} source(s) unavailable).",
                [],
            )
        return (
            StageStatus.SUCCEEDED,
            f"Selected {len(self._planned)} collector(s): "
            f"{', '.join(p.source_id for p in self._planned)} (mode={mode.value}); "
            f"{len(self._unavailable)} source(s) unavailable this run.",
            [],
        )

    def _stage_collector_execution(self):
        if self.mode == ExecutionMode.LIVE:
            return self._stage_collector_execution_capability_driven()

        planned = getattr(self, "_planned", None)
        if not planned:
            return StageStatus.SKIPPED, "No collectors selected.", []

        self.event_platform = EventPlatform(
            repository=EventRepository(self.data_dir / "events.json")
        )
        service = CollectionService(
            self.data_dir,
            raw_documents=self.raw_documents,
            event_platform=self.event_platform,
            provenance_index=ProvenanceIndexRepository(self.data_dir / "provenance_index.json"),
            metrics=self.metrics or SourceMetricsRepository(self.data_dir / "source_metrics.json"),
            health_monitor=HealthMonitor(
                HealthAlertRepository(self.data_dir / "health_alerts.json")
            ),
            registry=self.registry,
            min_confidence=0.5,
        )

        failures: list[str] = []
        for plan in planned:
            try:
                result = service.run(
                    plan.collector, expected_records=EXPECTED_RECORDS.get(plan.source_id, 1)
                )
                self.collection_results[plan.source_id] = result
            except Exception as exc:
                # The exact reason -- exception type + message -- never
                # abort the remaining collectors for one source's failure.
                reason = f"{type(exc).__name__}: {exc}"
                failures.append(f"{plan.source_id}: {reason}")
                self.collector_failures[plan.source_id] = reason

        succeeded = len(self.collection_results)
        total = len(planned)
        if succeeded == 0:
            return StageStatus.FAILED, f"All {total} collector(s) failed.", failures
        if failures:
            return (
                StageStatus.PARTIAL,
                f"{succeeded}/{total} collector(s) succeeded.",
                failures,
            )
        return StageStatus.SUCCEEDED, f"{succeeded}/{total} collector(s) succeeded.", []

    def _stage_collector_execution_capability_driven(self):
        """LIVE mode's Collector Execution: capability-driven, not a fixed
        per-website list. For every `Capability`, `CapabilityDecisionEngine`
        ranks catalogued strategies and executes the best collectable one,
        automatically falling through to the next on failure or zero yield
        (mission Phase 4) -- reusing the exact same `CollectionService`
        every mode has always used, so raw archive/canonical transformation/
        validation/health/reputation bookkeeping is unchanged.
        """
        if self.registry is None:
            return StageStatus.SKIPPED, "No registry available.", []

        self.event_platform = EventPlatform(
            repository=EventRepository(self.data_dir / "events.json")
        )
        service = CollectionService(
            self.data_dir,
            raw_documents=self.raw_documents,
            event_platform=self.event_platform,
            provenance_index=ProvenanceIndexRepository(self.data_dir / "provenance_index.json"),
            metrics=self.metrics or SourceMetricsRepository(self.data_dir / "source_metrics.json"),
            health_monitor=HealthMonitor(
                HealthAlertRepository(self.data_dir / "health_alerts.json")
            ),
            registry=self.registry,
            min_confidence=0.5,
        )
        fetcher = HttpFetcher(timeout_seconds=LIVE_HTTP_TIMEOUT_SECONDS)
        raw_archive = RawArchive(self.data_dir / "raw_archive")

        # A holding outside the index universe still needs a price. IRON is
        # owned but is not one of the 101 constituents, so the price legs were
        # never asked for it and the page could only say "no price series"
        # while the sources served 127 rows of it. The price legs get the
        # union; the universe itself is untouched, so this adds nothing to
        # coverage, breadth or the rankings.
        universe_tickers = self._tickers(self._run_as_of)
        holding_tickers = {
            holding["ticker"]
            for holding in load_holdings().get("holdings", [])
            if holding.get("ticker")
        }
        price_tickers = sorted(set(universe_tickers) | holding_tickers)

        def factory(source_id: str, spec):
            return build_live_collector(
                source_id,
                spec,
                fetcher=fetcher,
                tickers=(
                    price_tickers
                    if source_id in {"egx_price_composite", "egx_official_prices"}
                    else universe_tickers
                ),
                companies=self._ticker_companies(self._run_as_of),
                archive=raw_archive,
            )

        engine = CapabilityDecisionEngine(self.registry, factory, metrics=self.metrics)

        self.capability_decisions = []
        failures: list[str] = []
        for capability in Capability:
            # Which capability owns the 79-minute collection stage is a fact
            # nobody has measured yet: the price legs alone take about a second
            # per ticker. Print it per capability so the next run answers it.
            capability_started = time.monotonic()
            print(memory_line(f"capability={capability.value} start"), flush=True)
            decision, results, capability_failures = engine.decide_and_execute(
                capability,
                service,
                expected_records=EXPECTED_RECORDS_LIVE,
            )
            print(
                memory_line(
                    f"capability={capability.value} done "
                    f"elapsed={time.monotonic() - capability_started:.0f}s "
                    f"sources={len(results)} failures={len(capability_failures)}"
                ),
                flush=True,
            )
            self.capability_decisions.append(decision)
            for source_id, result in results.items():
                if self._has_material_collection_output(result):
                    self.collection_results[source_id] = result
                else:
                    reason = "collector returned zero usable records"
                    self.collector_failures.setdefault(source_id, reason)
                    failures.append(f"{source_id}: {reason}")
            self.collector_failures.update(capability_failures)
            for source_id, reason in capability_failures.items():
                failures.append(f"{source_id}: {reason}")

        # These two capabilities are materialized by existing production
        # providers, not fetched as independent network feeds. Record that
        # operational fact instead of leaving Mission Control falsely red.
        universe_tickers = self._tickers(self._run_as_of)
        universe_result = CollectionRunResult(
            source_id="egx_universe_seed",
            documents_fetched=1,
            batches_materialized=1,
            batches_withheld=0,
            price_bars_written=0,
            macro_observations_written=0,
            news_items_written=0,
            corporate_events_written=0,
            index_constituents_written=len(universe_tickers),
            financial_statement_line_items_written=0,
            events_registered=0,
            assessments=[],
        )
        self.materialized_source_results["egx_universe_seed"] = universe_result

        def record_materialized_capability(
            capability: Capability, source_id: str, reason: str, yield_count: int
        ) -> None:
            replacement = CapabilityDecision(
                capability=capability.value,
                decided_at=datetime.now().astimezone(),
                attempts=[
                    CapabilityStrategyAttempt(
                        source_id=source_id,
                        rank=1,
                        composite_score=1.0,
                        outcome="succeeded",
                        reason=reason,
                        yield_count=yield_count,
                    )
                ],
                selected_source_ids=[source_id],
                succeeded=True,
            )
            self.capability_decisions = [
                replacement if decision.capability == capability.value else decision
                for decision in self.capability_decisions
            ]

        record_materialized_capability(
            Capability.INDEX_CONSTITUENTS,
            "egx_universe_seed",
            "Satisfied by the materialized official UniverseProvider snapshot.",
            len(universe_tickers),
        )
        price_result = self.collection_results.get("egx_price_composite")
        if price_result is not None and price_result.price_bars_written > 0:
            record_materialized_capability(
                Capability.MARKET_BREADTH,
                "egx_price_composite",
                "Derived from collected price bars across the complete UniverseProvider.",
                price_result.price_bars_written,
            )

        attempted_ids = (
            set(self.collection_results)
            | set(self.materialized_source_results)
            | set(self.collector_failures)
        )
        wired_ids = live_wired_source_ids(self.registry)
        self._standby = {
            source_id: (
                "Live collector is wired and ready as a fallback, but was not selected "
                "because a higher-ranked strategy already satisfied its capability this run."
            )
            for source_id in sorted(wired_ids - attempted_ids)
        }
        self._unavailable = unavailable_sources(self.registry, attempted_ids | set(self._standby))

        succeeded = len(self.collection_results)
        attempted = succeeded + len(self.collector_failures)
        if attempted == 0:
            return (
                StageStatus.SKIPPED,
                "No capability had a collectable strategy ready to attempt this run.",
                [],
            )
        if succeeded == 0:
            return StageStatus.FAILED, f"All {attempted} attempted collector(s) failed.", failures
        if failures:
            return StageStatus.PARTIAL, f"{succeeded}/{attempted} collector(s) succeeded.", failures
        return StageStatus.SUCCEEDED, f"{succeeded}/{attempted} collector(s) succeeded.", []

    def _stage_raw_archive(self):
        if self.raw_documents is None:
            return StageStatus.SKIPPED, "No raw document repository available.", []
        count = len(self.raw_documents.all_latest())
        return (
            StageStatus.SUCCEEDED,
            f"{count} raw document(s) archived (content-addressed, write-once).",
            [],
        )

    def _stage_canonical_transformation(self):
        if not self.collection_results:
            return StageStatus.SKIPPED, "No collection results to transform.", []
        prices = sum(r.price_bars_written for r in self.collection_results.values())
        macro = sum(r.macro_observations_written for r in self.collection_results.values())
        news = sum(r.news_items_written for r in self.collection_results.values())
        return (
            StageStatus.SUCCEEDED,
            f"Canonical transformation produced {prices} price bar(s), "
            f"{macro} macro observation(s), {news} news item(s).",
            [],
        )

    def _stage_validation(self):
        if not self.collection_results:
            return StageStatus.SKIPPED, "No collection results to validate.", []
        materialized = sum(r.batches_materialized for r in self.collection_results.values())
        withheld = sum(r.batches_withheld for r in self.collection_results.values())
        status = StageStatus.SUCCEEDED if withheld == 0 else StageStatus.PARTIAL
        return (
            status,
            f"{materialized} batch(es) materialized, {withheld} withheld below the "
            f"confidence floor (never silently degraded).",
            [],
        )

    def _stage_event_platform(self):
        if self.event_platform is None:
            self.event_platform = EventPlatform(
                repository=EventRepository(self.data_dir / "events.json")
            )
        self.events_before = len(self.event_platform.repository.all_latest())
        # DISCOVERY-tier sources (GDELT) never reach news.csv/the Event
        # Platform directly (collectors.service enforces that structurally)
        # -- this is the one place a candidate gets promoted, and only once
        # a PRIMARY source independently reported the same ticker nearby in
        # time. Runs every day so a discovery item collected before a
        # matching primary report existed still gets promoted once one
        # appears, not just on the day both happen to land together.
        reconciliation = reconcile_discovery_news(self.data_dir)
        return (
            StageStatus.SUCCEEDED,
            f"{self.events_before} event(s) registered in the Event Platform so far. "
            f"Discovery reconciliation: {reconciliation.promoted} promoted, "
            f"{reconciliation.still_pending} still pending primary-source corroboration.",
            [],
        )

    def _stage_market_memory(self, as_of: date):
        if self.event_platform is None:
            self.event_platform = EventPlatform(
                repository=EventRepository(self.data_dir / "events.json")
            )
        self.market_memory = MarketMemory(
            LocalCsvDataProvider(self.data_dir),
            self.universe_provider,
            CollectedSectorProvider(self.data_dir),
            macro_series_ids=self.macro_series_ids,
            lookback_days=self.price_lookback_days,
            macro_lookback_days=self.macro_lookback_days,
            macro_series_sources=self.macro_series_sources,
            pattern_lookback_days=self.pattern_lookback_days,
            event_platform=self.event_platform,
            financials_provider=CollectedFinancialStatementProvider(self.data_dir),
            financials_lookback_days=3000,
        )
        state = self.market_memory.reconstruct(as_of)
        self.market_state_summary = (
            f"Reconstructed market state as of {as_of}: "
            f"{len(state.constituents)} constituent(s), {len(state.events)} event(s) this snapshot."
        )
        return StageStatus.SUCCEEDED, self.market_state_summary, []

    def _stage_knowledge_base(self):
        self.knowledge_store = KnowledgeStore(self.data_dir / "knowledge.json")
        self.genome = AlphaGenome(self.data_dir / "genes.json")
        self.knowledge_before = len(self.knowledge_store.all_latest())
        self.genome_before = len(self.genome.repository.all_latest())
        return (
            StageStatus.SUCCEEDED,
            f"Knowledge base ready: {self.knowledge_before} promoted knowledge object(s) so far.",
            [],
        )

    def _stage_research_pipeline(self, start: date, end: date):
        if self.market_memory is None or self.knowledge_store is None or self.genome is None:
            return StageStatus.SKIPPED, "Market memory or knowledge base not ready.", []

        tickers = self._tickers(end)
        agents = [
            MarketStructureAgent(
                ticker_pairs=[(a, b) for i, a in enumerate(tickers) for b in tickers[i + 1 :]],
                max_findings=250,
            ),
            MacroAgent(),
            CorporateEventsAgent(),
            LiquidityAgent(),
            TechnicalStructureAgent(),
            NewsIntelligenceAgent(),
            HistoricalPatternsAgent(),
            FinancialPerformanceAgent(),
        ]
        daily_pipeline = DailyResearchPipeline(
            self.market_memory,
            agents,
            hypothesis_repository=HypothesisRepository(self.data_dir / "hypotheses.json"),
            claim_registry=seed_methodology_registry(
                MethodologyRegistry(
                    self.data_dir / "methodology_sources.json",
                    self.data_dir / "claims.json",
                )
            ).claims,
            knowledge_store=self.knowledge_store,
            genome=self.genome,
            paper_repository=PaperRepository(self.data_dir / "papers.json"),
            graph=KnowledgeGraph(
                self.data_dir / "graph_nodes.json", self.data_dir / "graph_edges.json"
            ),
        )
        runtime_engine = RuntimeEngine(
            daily_pipeline, run_records=RunRecordRepository(self.data_dir / "runs.json")
        )
        records = runtime_engine.run_range(start, end)
        self.run_records_this_execution = records
        for record in records:
            print(
                f"{record.run_date} {record.status.value}: "
                f"{record.hypotheses} hypotheses, {record.promoted} promoted"
                + (f" ({record.error})" if record.error else "")
            )

        statuses = [r.status for r in records]
        warnings = [f"{r.run_date}: {r.error}" for r in records if r.status == RunStatus.FAILED]
        if all(s == RunStatus.FAILED for s in statuses):
            return StageStatus.FAILED, f"All {len(records)} day(s) failed.", warnings
        if any(s == RunStatus.FAILED for s in statuses):
            return (
                StageStatus.PARTIAL,
                f"{sum(1 for s in statuses if s == RunStatus.SUCCEEDED)}/{len(records)} day(s) succeeded.",
                warnings,
            )
        return (
            StageStatus.SUCCEEDED,
            f"{len(records)} day(s) processed "
            f"({sum(1 for s in statuses if s == RunStatus.SUCCEEDED)} succeeded, "
            f"{sum(1 for s in statuses if s == RunStatus.SKIPPED_NON_TRADING)} non-trading).",
            [],
        )

    def _stage_genome(self):
        if self.genome is None:
            return StageStatus.SKIPPED, "No genome available.", []
        self.genome_after = len(self.genome.repository.all_latest())
        if self.knowledge_store is not None:
            self.knowledge_after = len(self.knowledge_store.all_latest())
        return (
            StageStatus.SUCCEEDED,
            f"{self.genome_after} gene(s) total ({self.genome_after - self.genome_before} new this "
            f"execution).",
            [],
        )

    def _stage_investment_case_generator(self):
        if self.knowledge_store is None or self.event_platform is None:
            return StageStatus.SKIPPED, "Knowledge base not ready.", []
        as_of = self._latest_successful_as_of()
        ready_horizons_by_ticker = None
        latest_prices = None
        sectors_by_ticker = None
        if as_of is not None:
            state = self.market_memory.reconstruct(as_of)
            macro_overlay = assess_macro_overlay(state.dataset_snapshot.macro_series, as_of)
            readiness_rows = assess_decision_readiness(
                state,
                CollectedFinancialStatementProvider(self.data_dir),
                self.knowledge_store.all_latest(),
                FairValueEngine(CollectedFinancialStatementProvider(self.data_dir)),
            )
            ready_horizons_by_ticker = {
                row.ticker: set(row.ready_horizons) for row in readiness_rows
            }
            latest_prices = {
                ticker: max(bars, key=lambda bar: bar.trade_date).close
                for ticker, bars in state.dataset_snapshot.price_history.items()
                if bars
            }
            sectors_by_ticker = state.sectors
        if as_of is None:
            # A real, live incident (2026-07-31): this stage previously
            # called `self._tickers(None)` unconditionally before this
            # check, and `UniverseProvider.constituents()` compares dates
            # (`entry.as_of_date <= as_of`) -- `None` isn't orderable
            # against a `date`, so any execution whose entire requested
            # range fell on non-trading days (e.g. a single-day scheduled
            # run landing on an EGX weekend) crashed here instead of
            # skipping cleanly. Checked first now, never calling
            # `_tickers`/`export_investment_cases` with no `as_of` at all.
            return (
                StageStatus.SKIPPED,
                "No successfully-completed trading day this execution; no investment case generated.",
                [],
            )
        self.investment_cases = production_artifacts.export_investment_cases(
            self.knowledge_store,
            self.event_platform,
            tickers=self._tickers(as_of),
            as_of=as_of,
            ready_horizons_by_ticker=ready_horizons_by_ticker,
            latest_prices=latest_prices,
            sectors_by_ticker=sectors_by_ticker,
            fair_value_engine=FairValueEngine(CollectedFinancialStatementProvider(self.data_dir)),
            macro_overlay=macro_overlay,
        )
        n = len(self.investment_cases["recommendations"])
        return (
            StageStatus.SUCCEEDED,
            f"{n} recommendation(s) as of {as_of}; portfolio constructed.",
            [],
        )

    def _stage_dashboard_artifact_generator(self, dashboard_out: Path, end: date):
        if self.knowledge_store is None or self.market_memory is None:
            return StageStatus.SKIPPED, "Nothing to export yet.", []
        # The mock/production path-separation guard lives in run(), before
        # any stage executes -- see AD-64. Not repeated here.
        dashboard_out.mkdir(parents=True, exist_ok=True)

        # The dashboard reads this unified, provenance-carrying snapshot
        # directly. Publish it whenever the live macro refresh materialized
        # one in the runtime data directory; do not fabricate a fallback.
        macro_snapshot = self.data_dir / "macro" / "macro_snapshot.json"
        if macro_snapshot.is_file():
            (dashboard_out / "macro_snapshot.json").write_text(
                macro_snapshot.read_text(encoding="utf-8"), encoding="utf-8"
            )
            self.dashboard_counts["macro_snapshot.json"] = 1

        as_of = self._latest_successful_as_of()

        counts = write_dashboard_artifacts(
            knowledge_store=self.knowledge_store,
            event_repository=self.event_platform.repository,
            runs=RunRecordRepository(self.data_dir / "runs.json"),
            memory=self.market_memory,
            as_of=as_of,
            out_dir=dashboard_out,
            registry=self.registry,
        )

        investment_cases = self.investment_cases or {
            "as_of": None,
            "recommendations": [],
            "portfolio": None,
            "macro_overlay": None,
        }
        (dashboard_out / "investment_cases.json").write_text(
            json.dumps(investment_cases, indent=2, sort_keys=True) + "\n"
        )
        counts["investment_cases.json"] = len(investment_cases["recommendations"])

        decision_ledger = DecisionLedger(self.data_dir / "decision_ledger.json")
        if as_of is not None:
            decision_ledger.evaluate_expired(self.market_memory.reconstruct(as_of).dataset_snapshot)
        performance_models = decision_ledger.performance_summary()
        decision_performance = [summary.model_dump(mode="json") for summary in performance_models]
        (dashboard_out / "decision_performance.json").write_text(
            json.dumps(decision_performance, indent=2, sort_keys=True) + "\n"
        )
        counts["decision_performance.json"] = len(decision_performance)

        # Publishing is governed by each decision's own quality (evidence,
        # thesis, invalidation conditions, internal consistency), not by
        # historical track record or a human sign-off -- see
        # `meta.decision_quality`'s module docstring for the full
        # architectural reasoning (project owner direction, 2026-08-02).
        gated_recommendations = apply_decision_quality_gate(
            [Recommendation.model_validate(row) for row in investment_cases["recommendations"]]
        )

        # System Maturity is the separate, non-blocking credibility label
        # historical track record now feeds instead -- an optional human
        # governance review (unchanged shape, `LegalPublicationApproval`)
        # can only ever raise it to "verified", never gate publishing.
        legal_path = self.data_dir / "legal_publication_approval.json"
        legal_approval = None
        if legal_path.exists():
            try:
                legal_approval = LegalPublicationApproval.model_validate_json(
                    legal_path.read_text(encoding="utf-8")
                )
            except (ValueError, OSError):
                legal_approval = None
        system_maturity = compute_system_maturity(
            performance_models, as_of=as_of or end, governance=legal_approval
        )
        (dashboard_out / "system_maturity.json").write_text(
            json.dumps(system_maturity.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
        )
        counts["system_maturity.json"] = 1
        investment_cases["recommendations"] = [
            item.model_dump(mode="json") for item in gated_recommendations
        ]
        # `write_dashboard_artifacts()` writes a legacy recommendation view
        # before the production readiness gates are assembled. Keep the
        # canonical dashboard endpoint in lock-step with the final, gated
        # investment-case payload; otherwise the CIO table silently loses
        # valuation-only Investment decisions that were generated later in
        # this stage.
        (dashboard_out / "recommendations.json").write_text(
            json.dumps(investment_cases["recommendations"], indent=2, sort_keys=True) + "\n"
        )
        counts["recommendations.json"] = len(gated_recommendations)
        investment_cases["portfolio"] = (
            PortfolioConstructor()
            .construct(
                gated_recommendations,
                as_of or end,
                macro_overlay=(
                    MacroDecisionOverlay.model_validate(
                        investment_cases["macro_overlay"]
                    )
                    if investment_cases.get("macro_overlay")
                    else None
                ),
            )
            .model_dump(mode="json")
        )
        (dashboard_out / "investment_cases.json").write_text(
            json.dumps(investment_cases, indent=2, sort_keys=True) + "\n"
        )
        decision_ledger.record_recommendations(gated_recommendations)
        decision_history = [
            record.model_dump(mode="json") for record in decision_ledger.all_latest()
        ]
        (dashboard_out / "decision_history.json").write_text(
            json.dumps(decision_history, indent=2, sort_keys=True) + "\n"
        )
        counts["decision_history.json"] = len(decision_history)

        # Shadow Fund: the persistent state of a virtual portfolio that
        # follows this platform's own INVESTMENT-horizon recommendations,
        # autonomously, day over day. Safe to drive `decide_portfolio()`
        # here (unlike a real investor's decisions) because the fund's own
        # prior state -- never a real investor's holdings -- is the only
        # position state fed in; see `shadow_fund.engine`'s module
        # docstring for why this is the one deliberate exception to
        # "never wire decision_service into a scheduled run".
        shadow_fund_ledger = ShadowFundLedger(self.data_dir / "shadow_fund.json")
        previous_fund_state = shadow_fund_ledger.latest_snapshot()
        if as_of is not None and (previous_fund_state is None or previous_fund_state.date < as_of):
            fund_snapshot = self.market_memory.reconstruct(as_of).dataset_snapshot
            prior_history = shadow_fund_ledger.daily_history()
            new_fund_state = advance_shadow_fund(
                previous_fund_state,
                gated_recommendations,
                as_of,
                fund_snapshot,
                country_risk=assess_country_risk(fund_snapshot.macro_series, as_of),
                illiquid_tickers=compute_illiquid_tickers(fund_snapshot),
                knowledge_store=self.knowledge_store,
                prior_daily_returns=[
                    s.daily_return_pct for s in prior_history if s.daily_return_pct is not None
                ],
                prior_nav_series=[s.nav for s in prior_history],
            )
            shadow_fund_ledger.record(new_fund_state)
        shadow_fund_state = export_shadow_fund(shadow_fund_ledger)
        if shadow_fund_state is not None:
            (dashboard_out / "shadow_fund.json").write_text(
                json.dumps(shadow_fund_state.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
            )
            counts["shadow_fund.json"] = 1
        shadow_fund_history = export_shadow_fund_history(shadow_fund_ledger)
        (dashboard_out / "shadow_fund_history.json").write_text(
            json.dumps(shadow_fund_history.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
        )
        counts["shadow_fund_history.json"] = len(shadow_fund_history.nav_series)

        collector_status = production_artifacts.export_collector_status(
            self.registry,
            {**self.collection_results, **self.materialized_source_results},
            unavailable=self._unavailable,
            failures=self.collector_failures,
            standby=self._standby,
        )
        (dashboard_out / "collector_status.json").write_text(
            json.dumps(collector_status, indent=2, sort_keys=True) + "\n"
        )
        counts["collector_status.json"] = len(collector_status)

        last_record = (
            self.run_records_this_execution[-1] if self.run_records_this_execution else None
        )
        runtime_status = production_artifacts.export_runtime_status(last_record)
        (dashboard_out / "runtime_status.json").write_text(
            json.dumps(runtime_status, indent=2, sort_keys=True) + "\n"
        )
        counts["runtime_status.json"] = 1 if runtime_status else 0

        genes = production_artifacts.export_genes(self.genome) if self.genome else []
        (dashboard_out / "genes.json").write_text(
            json.dumps(genes, indent=2, sort_keys=True) + "\n"
        )
        counts["genes.json"] = len(genes)

        papers = production_artifacts.export_papers(PaperRepository(self.data_dir / "papers.json"))
        (dashboard_out / "papers.json").write_text(
            json.dumps(papers, indent=2, sort_keys=True) + "\n"
        )
        counts["papers.json"] = len(papers)

        hypotheses = production_artifacts.export_hypotheses(
            HypothesisRepository(self.data_dir / "hypotheses.json")
        )
        (dashboard_out / "hypotheses.json").write_text(
            json.dumps(hypotheses, indent=2, sort_keys=True) + "\n"
        )
        counts["hypotheses.json"] = len(hypotheses)

        claims = production_artifacts.export_claims(
            MethodologyRegistry(
                self.data_dir / "methodology_sources.json",
                self.data_dir / "claims.json",
            ).claims
        )
        (dashboard_out / "claims.json").write_text(
            json.dumps(claims, indent=2, sort_keys=True) + "\n"
        )
        counts["claims.json"] = len(claims)

        knowledge_graph = production_artifacts.export_knowledge_graph(
            KnowledgeGraph(self.data_dir / "graph_nodes.json", self.data_dir / "graph_edges.json")
        )
        (dashboard_out / "knowledge_graph.json").write_text(
            json.dumps(knowledge_graph, indent=2, sort_keys=True) + "\n"
        )
        counts["knowledge_graph.json"] = len(knowledge_graph["nodes"])

        # A real live incident (2026-07-31): when the whole requested range
        # falls on non-trading days, `as_of` is `None` here -- `_tickers(None)`
        # can silently return an empty/unfiltered universe depending on the
        # provider, and `FinancialCoverageReport.as_of` requires a real
        # `date` regardless. Fall back to `end` (the pipeline's own
        # requested date), matching the exact pattern this stage already
        # uses for `compute_system_maturity`/`PortfolioConstructor` above.
        coverage_as_of = as_of or end
        financial_statements = production_artifacts.export_financial_statements(
            self.data_dir, self._tickers(coverage_as_of), coverage_as_of
        )
        (dashboard_out / "financial_statements.json").write_text(
            json.dumps(financial_statements, indent=2, sort_keys=True) + "\n"
        )
        counts["financial_statements.json"] = len(financial_statements)

        financial_coverage = build_financial_coverage_report(
            tickers=self._tickers(coverage_as_of),
            items=[FinancialStatementLineItem.model_validate(row) for row in financial_statements],
            as_of=coverage_as_of,
        )
        (dashboard_out / "financial_coverage.json").write_text(
            financial_coverage.model_dump_json(indent=2) + "\n"
        )
        counts["financial_coverage.json"] = financial_coverage.universe_count

        decision_readiness_rows = []
        market_state_for_breadth = None
        if as_of is not None:
            market_state_for_breadth = self.market_memory.reconstruct(as_of)
            decision_readiness_rows = assess_decision_readiness(
                market_state_for_breadth,
                CollectedFinancialStatementProvider(self.data_dir),
                self.knowledge_store.all_latest(),
                FairValueEngine(CollectedFinancialStatementProvider(self.data_dir)),
            )
        decision_readiness = [row.model_dump(mode="json") for row in decision_readiness_rows]
        (dashboard_out / "decision_readiness.json").write_text(
            json.dumps(decision_readiness, indent=2, sort_keys=True) + "\n"
        )
        counts["decision_readiness.json"] = len(decision_readiness)

        # Per-holding valuation table: the only artifact aimed at the real
        # investor rather than at the autonomous model portfolio. Built from
        # the same readiness rows (for the universe's own multiple medians) and
        # the same fair-value engine, so it can never disagree with the rest of
        # the bundle about a ticker's inputs.
        holdings_valuation: dict = {}
        holdings_config = load_holdings()
        if as_of is not None and holdings_config.get("holdings"):
            fx_rate, fx_rate_date = load_fx_to_egp(self.data_dir)
            holdings_valuation = build_holdings_valuation(
                market_state_for_breadth,
                CollectedFinancialStatementProvider(self.data_dir),
                FairValueEngine(CollectedFinancialStatementProvider(self.data_dir)),
                holdings_config,
                decision_readiness_rows,
                fx_to_price_currency=fx_rate,
                fx_rate_date=fx_rate_date,
                as_of=as_of,
                price_conflicts=load_price_conflicts(self.data_dir),
                extra_prices={
                    holding["ticker"]: LocalCsvDataProvider(self.data_dir).get_price_history(
                        holding["ticker"],
                        as_of - timedelta(days=400),
                        as_of,
                    )
                    for holding in holdings_config.get("holdings", [])
                },
            )
        (dashboard_out / "holdings_valuation.json").write_text(
            json.dumps(holdings_valuation, indent=2, sort_keys=True) + "\n"
        )
        counts["holdings_valuation.json"] = len(holdings_valuation.get("rows", []))

        research_candidates = [candidate.model_dump(mode="json") for candidate in build_research_candidates(decision_readiness_rows)]
        (dashboard_out / "research_candidates.json").write_text(
            json.dumps(research_candidates, indent=2, sort_keys=True) + "\n"
        )
        counts["research_candidates.json"] = len(research_candidates)

        ticker_data_gap_report = production_artifacts.export_ticker_data_gap_report(
            decision_readiness_rows
        )
        (dashboard_out / "ticker_data_gap_report.json").write_text(
            json.dumps(ticker_data_gap_report, indent=2, sort_keys=True) + "\n"
        )
        counts["ticker_data_gap_report.json"] = len(ticker_data_gap_report)

        market_breadth = production_artifacts.export_market_breadth(market_state_for_breadth)
        (dashboard_out / "market_breadth.json").write_text(
            json.dumps(market_breadth, indent=2, sort_keys=True) + "\n"
        )
        counts["market_breadth.json"] = 0 if market_breadth is None else 1

        market_regime = production_artifacts.export_market_regime(market_state_for_breadth)
        (dashboard_out / "market_regime.json").write_text(
            json.dumps(market_regime, indent=2, sort_keys=True) + "\n"
        )
        counts["market_regime.json"] = 0 if market_regime is None else 1

        # CIO Desk artifacts (Portfolio Summary / Warnings / Investment
        # Committee Summary) -- all built from the autonomous, position-
        # unaware model portfolio `investment_cases["portfolio"]` already
        # constructed above (same "decision_service needs real investor
        # positions, so it stays on-demand only" boundary every other
        # position-aware artifact in this codebase respects). `None` on any
        # non-trading-day/no-portfolio run, the same honest-absence
        # convention `market_breadth.json`/`market_regime.json` already use.
        portfolio_summary = None
        warnings_payload = None
        committee_summary = None
        portfolio_obj = (
            PortfolioRecommendation.model_validate(investment_cases["portfolio"])
            if investment_cases.get("portfolio")
            else None
        )
        if as_of is not None and market_state_for_breadth is not None and portfolio_obj is not None:
            snapshot = market_state_for_breadth.dataset_snapshot
            country_risk_for_desk = assess_country_risk(snapshot.macro_series, as_of)
            illiquid_tickers = compute_illiquid_tickers(snapshot)
            sectors = market_state_for_breadth.sectors

            portfolio_summary = build_portfolio_summary(
                portfolio_obj,
                as_of,
                is_live_portfolio=False,
                sectors=sectors,
                illiquid_tickers=illiquid_tickers,
            ).model_dump(mode="json")

            portfolio_validation = PortfolioValidationEngine().validate(
                portfolio_obj.positions,
                portfolio_obj.cash_weight,
                as_of,
                sectors=sectors,
                illiquid_tickers=illiquid_tickers,
            )
            warnings_payload = build_warnings(
                as_of=as_of,
                portfolio=portfolio_obj,
                recommendations=gated_recommendations,
                knowledge_store=self.knowledge_store,
                corporate_events=snapshot.corporate_events,
                country_risk=country_risk_for_desk,
                illiquid_tickers=illiquid_tickers,
                portfolio_validation=portfolio_validation,
            ).model_dump(mode="json")

            portfolio_tickers = [p.ticker for p in portfolio_obj.positions]
            knowledge_by_ticker = {
                ticker: [k for k in self.knowledge_store.all_latest() if ticker in k.affected_assets]
                for ticker in portfolio_tickers
            }
            latest_prices = {ticker: bars[-1].close for ticker, bars in snapshot.price_history.items() if bars}
            committee_summary = build_committee_summary(
                as_of,
                portfolio_tickers,
                knowledge_by_ticker,
                latest_prices=latest_prices,
                portfolio_validation=portfolio_validation,
            ).model_dump(mode="json")

        (dashboard_out / "portfolio_summary.json").write_text(
            json.dumps(portfolio_summary, indent=2, sort_keys=True) + "\n"
        )
        counts["portfolio_summary.json"] = 0 if portfolio_summary is None else 1

        (dashboard_out / "warnings.json").write_text(
            json.dumps(warnings_payload, indent=2, sort_keys=True) + "\n"
        )
        counts["warnings.json"] = 0 if warnings_payload is None else len(warnings_payload.get("warnings", []))

        (dashboard_out / "committee_summary.json").write_text(
            json.dumps(committee_summary, indent=2, sort_keys=True) + "\n"
        )
        counts["committee_summary.json"] = 0 if committee_summary is None else 1

        acquisition_decisions = production_artifacts.export_acquisition_decisions(
            self.capability_decisions
        )
        (dashboard_out / "acquisition_decisions.json").write_text(
            json.dumps(acquisition_decisions, indent=2, sort_keys=True) + "\n"
        )
        counts["acquisition_decisions.json"] = len(acquisition_decisions)

        source_metrics = production_artifacts.export_source_metrics(
            self.registry,
            self.metrics or SourceMetricsRepository(self.data_dir / "source_metrics.json"),
        )
        (dashboard_out / "source_metrics.json").write_text(
            json.dumps(source_metrics, indent=2, sort_keys=True) + "\n"
        )
        counts["source_metrics.json"] = len(source_metrics)

        decision_routes = export_decision_routes(self.registry)
        (dashboard_out / "decision_source_routes.json").write_text(
            json.dumps(decision_routes, indent=2, sort_keys=True) + "\n"
        )
        counts["decision_source_routes.json"] = len(decision_routes)

        source_truth = production_artifacts.export_source_truth(
            self.registry,
            collector_status,
            source_metrics,
            decision_routes,
        )
        (dashboard_out / "source_truth.json").write_text(
            json.dumps(source_truth, indent=2, sort_keys=True) + "\n"
        )
        counts["source_truth.json"] = len(source_truth)

        dashboard_metrics = production_artifacts.export_dashboard_metrics(dashboard_out, counts)
        (dashboard_out / "dashboard_metrics.json").write_text(
            json.dumps(dashboard_metrics, indent=2, sort_keys=True) + "\n"
        )
        counts["dashboard_metrics.json"] = len(counts)

        # Artifact provenance (AD-64): every published bundle records where
        # it actually came from -- written last, over the final `counts`,
        # so `manifest.json` always reflects the same execution that
        # produced every file alongside it.
        manifest = build_manifest(
            mode=self.mode.value, generator_version=PIPELINE_VERSION, source_data_as_of=as_of
        )
        (dashboard_out / "manifest.json").write_text(
            json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
        )
        counts["manifest.json"] = 1
        self._last_manifest = manifest

        self.dashboard_counts = counts
        return (
            StageStatus.SUCCEEDED,
            f"{len(counts)} artifact(s) written to {dashboard_out}.",
            [],
        )

    def _stage_mission_control_update(self, report: ExecutionReport, dashboard_out: Path):
        history = PipelineExecutionRepository(self.data_dir / "pipeline_executions.json")
        history.add(report)
        status = build_mission_control_status(report, history)
        dashboard_out.mkdir(parents=True, exist_ok=True)
        (dashboard_out / "mission_status.json").write_text(
            json.dumps(status.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
        )
        return (
            StageStatus.SUCCEEDED,
            f"Mission Control updated: pipeline_status={status.pipeline_status.value}, "
            f"total_executions={status.total_executions}.",
            [],
        )

    def _stage_execution_report(self, report: ExecutionReport, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True) + "\n")
        return StageStatus.SUCCEEDED, f"Execution report written to {path}.", []


__all__ = ["ARTIFACT_FILENAMES", "ExecutionMode", "ProductionPipeline"]
