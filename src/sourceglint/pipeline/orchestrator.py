"""ResearchPipeline orchestrator.

Sequential pipeline:

  validate plan + registry
  -> expand queries
  -> build retrieval plans
  -> select eligible sources
  -> for each (source, query): retrieve via adapter (with optional cache)
  -> normalize raw results to Evidence
  -> apply time window filter
  -> deduplicate
  -> write to ledger
  -> build coverage report

The orchestrator owns:
  * composition (calls into the modules)
  * error capture (per-source degradation)
  * ledger write ordering

The orchestrator MUST NOT:
  * call LLM
  * score signals
  * synthesize insights
  * generate recommendations
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from time import monotonic
from typing import Callable, Iterable, Mapping, Sequence

import jsonschema

from ..deadline import deadline_scope, remaining_time
from ..ledger import EvidenceLedger
from ..provenance import known_platform
from ..normalization import (
    EvidenceNormalizationError,
    normalize_raw,
    validate_evidence_payload,
)
from .adaptive import AdaptiveResearch, has_substantive_body
from .adapters import AdapterError, RawSourceResult, SourceAdapter
from .cache import RetrievalCache, cache_key_for
from .coverage import CoverageReport, build_coverage_report


from .deduplication import deduplicate
from .degradation import (
    AllSourcesFailedError,
    InvalidResearchPlanError,
    SourceStatus,
    SourceStatusReport,
    classify_adapter_exception,
)
from .query_expansion import expand_queries
from .retrieval_plan import build_retrieval_plans
from .source_registry import SourceRegistry, load_registry
from .time_filter import apply_time_filter


def _collect_absences(adapter: object, sink: list[dict]) -> None:
    """Copy absence observations before the adapter resets them per query."""
    for obs in getattr(adapter, "absence_observations", ()) or ():
        sink.append(dict(obs))

# Starting a request with less time than this left cannot finish, and the
# late reply desynchronises the host protocol. Stop and degrade instead.
MIN_REQUEST_SECONDS = 12.0
MIN_ASSESS_SECONDS = 15.0


def _time_available(minimum: float = MIN_REQUEST_SECONDS) -> bool:
    left = remaining_time()
    return left is None or left > minimum


def _host_of(url: str) -> str:
    from urllib.parse import urlsplit

    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def _domain_matches(host: str, domains: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _platform_scope_filter(
    rows: list[RawSourceResult], scope: Mapping[str, object]
) -> tuple[list[RawSourceResult], int]:
    """Constrain host evidence to the requested platforms and drop excluded ones.

    Direct sources are already filtered at the registry; this guard also
    applies to host pages, including when a platform was excluded but the host
    still returned one of its pages.
    """
    include = {str(x).casefold() for x in scope.get("include_platforms", ()) or ()}
    include_domains = [str(x).lower() for x in scope.get("include_domains", ()) or ()]
    exclude = {str(x).casefold() for x in scope.get("exclude_platforms", ()) or ()}
    exclude_domains = [str(x).lower() for x in scope.get("exclude_domains", ()) or ()]
    if not include and not exclude and not exclude_domains:
        return rows, 0
    kept: list[RawSourceResult] = []
    dropped = 0
    for row in rows:
        host = _host_of(row.url)
        label = known_platform(row.url)
        label_key = label.casefold()
        if label_key in exclude or (host and _domain_matches(host, exclude_domains)):
            dropped += 1
            continue
        if include and row.source == "host_web_search":
            if label_key not in include and not (host and _domain_matches(host, include_domains)):
                dropped += 1
                continue
        kept.append(row)
    return kept, dropped


@dataclass(frozen=True)
class PipelineConfig:
    """Pipeline-wide configuration. as_of is injected (deterministic).

    Cache TTL ownership (Closeout §4):
      1. per-request override via `cache_ttl_seconds` on PipelineConfig
         (set by the orchestrator to the registry entry's `cache_ttl`)
      2. `default_cache_ttl_seconds` (Phase 3 default = 900 s)

    Phase 3 wires rule (1) from the SourceEntry cache_ttl that the
    registry runtime already loads. Phase 4 may add a per-request
    override hook on the orchestrator.run(...) signature without
    touching this config schema.
    """

    as_of: str
    window: str = "current"
    cache: RetrievalCache | None = None
    default_cache_ttl_seconds: int = 900
    cache_ttl_seconds: int | None = None  # explicit per-request override

    def __post_init__(self):
        # __setattr__ is frozen — go around via object.__setattr__.
        if self.default_cache_ttl_seconds < 0:
            raise ValueError(
                f"default_cache_ttl_seconds must be >= 0; got {self.default_cache_ttl_seconds}"
            )
        if self.cache_ttl_seconds is not None and self.cache_ttl_seconds < 0:
            raise ValueError(
                f"cache_ttl_seconds must be >= 0 or None; got {self.cache_ttl_seconds}"
            )


@dataclass(frozen=True)
class ResearchPipelineResult:
    """Structured output of one pipeline run."""

    evidence_ids: list[str]
    coverage: CoverageReport
    warnings: list[str]
    source_statuses: dict[str, SourceStatusReport]


# Adapter factory type: name -> adapter instance (or None to skip).
AdapterFactory = Callable[[str, Mapping[str, object]], SourceAdapter | None]


def _validate_plan_shape(plan: Mapping[str, object]) -> None:
    """Catch the most common Research-Plan shape errors BEFORE retrieval."""
    if not isinstance(plan, Mapping):
        raise InvalidResearchPlanError("plan must be a mapping")
    if not str(plan.get("topic") or "").strip():
        raise InvalidResearchPlanError("plan.topic is required and non-empty")
    mode = str(plan.get("mode") or "")
    if mode not in {"general", "trend", "competitor", "market", "voc", "launch", "channel"}:
        raise InvalidResearchPlanError(f"plan.mode unknown: {mode!r}")
    if not plan.get("time_window"):
        raise InvalidResearchPlanError("plan.time_window is required")


def _validate_registry_shape(sources: Iterable[Mapping[str, object]]) -> SourceRegistry:
    """Validate once and retain the same registry for per-source metadata."""
    import yaml
    return load_registry(yaml_text=yaml.safe_dump(list(sources), allow_unicode=True, sort_keys=True))


class ResearchPipeline:
    """Sequential orchestrator. Single responsibility: compose the modules."""

    def __init__(
        self,
        *,
        config: PipelineConfig,
        adapter_factory: AdapterFactory,
    ) -> None:
        self.config = config
        self.adapter_factory = adapter_factory

    def run(
        self,
        *,
        plan: Mapping[str, object],
        sources: Sequence[Mapping[str, object]],
        ledger: EvidenceLedger,
        adaptive: AdaptiveResearch | None = None,
        target: str = "",
    ) -> ResearchPipelineResult:
        # 1) Validate plan + registry before any I/O.
        _validate_plan_shape(plan)
        registry = _validate_registry_shape(sources)

        # 2) Expand queries.
        expanded = expand_queries(plan)

        # Registry entries own source TTLs. The retrieval planner below applies
        # market/language eligibility to each query, including multilingual plans.
        source_entries_by_name = {entry.name: entry for entry in registry.entries}

        # 4) Build retrieval plans.
        retrievals = build_retrieval_plans(plan, list(sources), expanded)

        if adaptive:
            with deadline_scope(adaptive.deadline):
                retrievals = adaptive.prepare(retrievals, target=target)
            plan = adaptive.plan

        requested = {route.source for route in retrievals}
        planned_routes = list(retrievals)
        per_source: dict[str, SourceStatusReport] = {}
        host_observations: list[dict] = []
        absence_observations: list[dict] = []
        raw_results: list[RawSourceResult] = []
        warnings: list[str] = []
        normalized: list[dict] = []
        retained: list[dict] = []
        dropped_by_time = 0
        normalization_drops = 0
        official_dropped = 0
        platform_scope_dropped = 0
        blocked: set[str] = set()
        rounds = adaptive.budget.rounds if adaptive else 1
        for round_number in range(1, rounds + 1):
            round_started = monotonic()
            retrieval_started = monotonic()
            with deadline_scope(adaptive.deadline if adaptive else None):
                batch, reports, observations, trace, absences = self._retrieve_batch(
                    plan, retrievals, source_entries_by_name, blocked, adaptive=adaptive is not None,
                    interactive=adaptive is not None and adaptive.interactive,
                )
            retrieval_seconds = monotonic() - retrieval_started
            raw_results.extend(batch)
            host_observations.extend(observations)
            absence_observations.extend(absences)
            for name, report in reports.items():
                previous = per_source.get(name)
                if previous:
                    report.count += previous.count
                    for warning in previous.warnings:
                        report.append_warning(warning)
                    if previous.status in (SourceStatus.SUCCESS, SourceStatus.PARTIAL) and report.warnings:
                        report.status = SourceStatus.PARTIAL
                per_source[name] = report

            # Normalize each raw record once. Both passes share the window and
            # the final deduplication, so duplicate evidence counts only once.
            if plan.get("exclude_official"):
                before = len(batch)
                batch = [
                    row for row in batch
                    if row.source != "official_web"
                    and not row.source.endswith("_official")
                    and not any(bool(row.raw_metadata.get(flag)) for flag in (
                        "official", "vendor", "press_release", "self_published",
                    ))
                ]
                official_dropped += before - len(batch)
            scope_plan = plan.get("platform_scope")
            if isinstance(scope_plan, Mapping) and scope_plan:
                before = len(batch)
                batch, scope_dropped = _platform_scope_filter(batch, scope_plan)
                platform_scope_dropped += scope_dropped
            batch_normalized, rejected = self._normalize(batch, warnings)
            normalization_drops += rejected
            normalized.extend(batch_normalized)
            filtered = apply_time_filter(batch_normalized, plan["time_window"], as_of=self.config.as_of)
            dropped_by_time += len(filtered.dropped)
            retained.extend(filtered.kept)
            if not adaptive:
                break
            snapshot = deduplicate(retained).kept
            previous_ids = set(adaptive.rounds[-1]["retained_ids"]) if adaptive.rounds else set()
            retained_ids = [item["evidence_id"] for item in snapshot]
            adaptive.rounds.append({
                "round": round_number, "planned_routes": len(retrievals),
                "executed_routes": sum(status != "cached" for _, _, status, _ in trace),
                "cached_routes": sum(status == "cached" for _, _, status, _ in trace),
                "empty_routes": sum(status == "returned" and not rows for _, _, status, rows in trace),
                "failed_routes": sum(status not in ("cached", "returned") for _, _, status, _ in trace),
                "retained_evidence": len(snapshot),
                "host_reported_gaps": list(dict.fromkeys(
                    part for obs in observations for part in obs["unanswered_parts"]
                ))[:12],
                "host_observations": observations,
                "retained_ids": retained_ids,
                "new_evidence": len(set(retained_ids) - previous_ids),
                "routes": [{"source": source, "query": query, "status": status, "raw_items": len(rows)}
                           for source, query, status, rows in trace],
                "retrieval_seconds": round(retrieval_seconds, 2),
            })
            assessment_started = monotonic()
            assessment_deadline = min(adaptive.deadline, monotonic() + 14) if adaptive.interactive else adaptive.deadline
            with deadline_scope(assessment_deadline):
                expired = not _time_available(7 if adaptive.interactive else MIN_ASSESS_SECONDS)
                if adaptive.interactive and sum(has_substantive_body(item) for item in snapshot) >= 2:
                    adaptive.stop_reason = "no_material_gain"
                    retrievals = []
                    expired = False
                elif not expired:
                    retrievals = adaptive.assess(
                        snapshot, blocked=blocked,
                        allow_search=round_number < rounds,
                        min_new_relevance=round_number > 1,
                        host_gaps=[part for obs in host_observations for part in obs["unanswered_parts"]],
                        absence_observations=absence_observations,
                    )
                else:
                    retrievals = []
            adaptive.rounds[-1]["assessment_seconds"] = round(monotonic() - assessment_started, 2)
            adaptive.rounds[-1]["subquestions"] = adaptive.assessments
            adaptive.rounds[-1]["elapsed_seconds"] = round(monotonic() - round_started, 2)
            if expired or monotonic() >= adaptive.deadline:
                adaptive.stop_reason = "deadline_exceeded"
                retrievals = []
            elif round_number > 1 and adaptive.stop_reason in {"followup_budget_reached", "no_material_gain"} and not adaptive.rounds[-1]["new_evidence"]:
                adaptive.stop_reason = "no_new_evidence"
            if not retrievals:
                break
            planned_routes.extend(retrievals)
            requested.update(route.source for route in retrievals)

        if normalization_drops:
            warnings.append(f"normalization_dropped={normalization_drops}")
        if official_dropped:
            warnings.append(f"official_evidence_excluded={official_dropped}")
        if platform_scope_dropped:
            warnings.append(f"platform_scope_dropped={platform_scope_dropped}")
        if dropped_by_time:
            warnings.extend((f"time_filter_dropped={dropped_by_time}",
                             f"time_filter_normalized_before_drop={len(normalized)}"))
        dedup = deduplicate(retained)
        evidence_list = dedup.kept
        if dedup.duplicate_count:
            warnings.append(f"dedup_dropped={dedup.duplicate_count}")
        warnings.append(f"dedup_pre_drop={len(retained)}")

        # 9) Write ledger.
        written: list[str] = []
        for ev in evidence_list:
            try:
                rec = ledger.add(ev)
                written.append(rec.evidence_id)
            except Exception as exc:
                warnings.append(f"ledger_reject: {ev.get('evidence_id', '<')}: {exc}")

        # 10) Coverage report.
        # `evidence_list` has been mutated through:
        #   raw -> normalize -> time_filter -> dedup
        # We pass the post-dedup list as `kept_evidence`; build_coverage
        # will compute `final_evidence_count` from it and expose the
        # pre-dedup / pre-time-filter counts too.
        kept_evidence = evidence_list
        coverage_queries = planned_routes if adaptive else expanded
        coverage = build_coverage_report(
            requested_sources=sorted(requested),
            attempted_sources=sorted(per_source),
            source_statuses=per_source,
            expanded_queries=[
                q.to_dict() if hasattr(q, "to_dict")
                else {
                    "text": getattr(q, "text", getattr(q, "query", "")),
                    "intent": getattr(q, "intent", ""),
                    "query_language": getattr(q, "query_language", ""),
                    "market": getattr(q, "market", ""),
                }
                for q in coverage_queries
            ],
            raw_results=[rr.to_dict() for rr in raw_results],
            normalized_evidence=normalized,
            deduplicated_dropped=dedup.duplicate_count,
            dropped_by_time_filter=dropped_by_time,
            kept_evidence=kept_evidence,
            host_observations=[
                {**item, "unanswered_parts": ()}
                for item in host_observations
            ] if adaptive else host_observations,
            absence_observations=absence_observations,
        )

        if adaptive:
            coverage = replace(
                coverage, adaptive_research=adaptive.report(),
                unanswered_parts=tuple(
                    row["question"] for row in adaptive.assessments if row["status"] != "covered"
                ),
            )
            adaptive.plan["queries"] = list(dict.fromkeys(route.query for route in planned_routes))
        # 11) All-sources-failed guard.
        if (
            coverage.attempted_sources
            and not coverage.successful_sources
            and coverage.attempted_sources == coverage.failed_sources
        ):
            if not adaptive:
                raise AllSourcesFailedError(per_source=per_source)

        return ResearchPipelineResult(
            evidence_ids=written,
            coverage=coverage,
            warnings=warnings,
            source_statuses=per_source,
        )

    @staticmethod
    def _record_host_observation(adapter, route, observations):
        if hasattr(adapter, "searched_targets"):
            observations.append({
                "source": route.source, "query": route.query,
                "coverage_reported": getattr(adapter, "coverage_reported", False),
                "searched_targets": list(adapter.searched_targets),
                "limitations": list(adapter.limitations),
                "unanswered_parts": list(adapter.unanswered_parts),
            })

    def _retrieve_batch(self, plan, retrievals, source_entries_by_name, blocked, *, adaptive, interactive=False):
        raw_results: list[RawSourceResult] = []
        per_source: dict[str, SourceStatusReport] = {}
        host_observations: list[dict] = []
        absence_observations: list[dict] = []
        trace: list[tuple[str, str, str, list[RawSourceResult]]] = []
        products = tuple(plan.get("research_objects") or ()) if interactive and plan.get("mode") == "competitor" else ()
        if len(products) < 2:
            products = ()
        minimum_request_seconds = 1.0 if interactive else MIN_REQUEST_SECONDS

        # Group retrieval plans by source so each adapter call is one request
        # (the cache key includes the query, so a per-(source,query) request
        # is also acceptable; we group for symmetry with Phase 4).
        by_source: dict[str, list] = {}
        for r in retrievals:
            by_source.setdefault(r.source, []).append(r)

        for source_name in (by_source if adaptive else sorted(by_source)):
            if adaptive and not _time_available(minimum_request_seconds):
                break
            rep = SourceStatusReport(source=source_name)
            try:
                adapter = self.adapter_factory(source_name, plan)
            except Exception as exc:
                if not adaptive:
                    raise
                rep.status = SourceStatus.UNAVAILABLE
                rep.append_warning(f"adapter initialization failed: {type(exc).__name__}")
                per_source[source_name] = rep
                blocked.add(source_name)
                continue
            if adapter is None:
                rep.status = SourceStatus.UNAVAILABLE
                rep.append_warning("no adapter registered for source")
                per_source[source_name] = rep
                blocked.add(source_name)
                continue
            adapter_results: list[RawSourceResult] = []
            for r in by_source[source_name]:
                if adaptive and not _time_available(minimum_request_seconds):
                    rep.status = SourceStatus.PARTIAL if adapter_results else SourceStatus.TIMEOUT
                    rep.append_warning("research deadline too close to start another query")
                    break
                # Cache check first.
                cached = self._cache_get(source_name, r, plan)
                if cached is not None:
                    adapter_results.extend(cached)
                    trace.append((source_name, r.query, "cached", cached))
                    rep.append_warning("cached retrieval: source access and enrichment limits were not rechecked in this run")
                    continue
                request = {
                    "query": r.query,
                    "query_language": r.query_language,
                    "market": r.market,
                    "retrieved_at": self.config.as_of,
                }
                if adaptive:
                    request["host_target_budget"] = 3
                if products and source_name == "host_web_search":
                    request["comparison_entities"] = list(products)
                try:
                    route_deadline = None
                    if interactive:
                        seconds = 62 if source_name == "host_web_search" else (12 / len(products) if products else 6)
                        route_deadline = monotonic() + seconds
                    with deadline_scope(route_deadline):
                        if adaptive:
                            request["remaining_seconds"] = remaining_time()
                        out = adapter.retrieve(plan=plan, request=request)
                except AdapterError as exc:
                    self._record_host_observation(adapter, r, host_observations)
                    _collect_absences(adapter, absence_observations)
                    status = classify_adapter_exception(exc)
                    local_timeout = bool(products and r.query in products and status == SourceStatus.TIMEOUT)
                    if not local_timeout:
                        blocked.add(source_name)
                    trace.append((source_name, r.query, status.value, []))
                    for limitation in getattr(adapter, "limitations", []):
                        if limitation not in rep.warnings:
                            rep.append_warning(limitation)
                    if adapter_results:
                        # Earlier query variants produced usable records. A
                        # later timeout/rate limit makes this source partial,
                        # not wholly unavailable; preserve both the evidence
                        # and the exact failure boundary.
                        rep.status = SourceStatus.PARTIAL
                        rep.append_warning(
                            f"partial after {status.value}: {exc.reason}"
                        )
                    else:
                        rep.status = status
                        rep.append_warning(f"{status.value}: {exc.reason}")
                    if local_timeout:
                        continue
                    break
                except Exception as exc:  # pragma: no cover - defensive
                    blocked.add(source_name)
                    trace.append((source_name, r.query, "unavailable", []))
                    rep.status = SourceStatus.UNAVAILABLE
                    rep.append_warning(f"unavailable: {exc}")
                    break
                self._record_host_observation(adapter, r, host_observations)
                _collect_absences(adapter, absence_observations)
                # Adapters reset per-query diagnostics. Capture each query's
                # limits before the next variant can clear them, including
                # empty but incomplete retrievals.
                for limitation in getattr(adapter, "limitations", []):
                    if limitation not in rep.warnings:
                        rep.append_warning(limitation)
                # Cache write.
                ttl = self._ttl_for_source(
                    source_name, source_entries_by_name
                )
                if getattr(adapter, "limitations", []) or hasattr(adapter, "searched_targets"):
                    # This cache stores rows only, not coverage diagnostics.
                    # Do not cache an incomplete or host-reported retrieval
                    # as though a future hit proved complete live access.
                    ttl = 0
                self._cache_put(
                    source_name,
                    r,
                    plan,
                    [_rr.to_dict() for _rr in out],
                    ttl_seconds=ttl,
                )
                adapter_results.extend(out)
                trace.append((source_name, r.query, "returned", out))

            raw_results.extend(adapter_results)
            rep.count = len(adapter_results)
            if rep.count and rep.status == SourceStatus.TIMEOUT:
                rep.status = SourceStatus.PARTIAL
            for limitation in getattr(adapter, "limitations", []):
                if limitation not in rep.warnings:
                    rep.warnings.append(limitation)
            if rep.status == SourceStatus.SUCCESS and rep.warnings:
                rep.status = SourceStatus.PARTIAL
            per_source[source_name] = rep

        return raw_results, per_source, host_observations, trace, absence_observations

    def _normalize(self, batch: Sequence[RawSourceResult], warnings: list[str]) -> tuple[list[dict], int]:
        evidence_list: list[dict] = []
        normalization_warnings = 0
        for raw in batch:
            try:
                ev = normalize_raw(
                    raw,
                    as_of=self.config.as_of,
                    window=self.config.window,
                )
                validate_evidence_payload(ev)
            except (EvidenceNormalizationError, jsonschema.ValidationError) as exc:
                normalization_warnings += 1
                warnings.append(f"normalization_dropped: {raw.source}/{raw.source_native_id}: {exc}")
                continue
            evidence_list.append(ev)
        return evidence_list, normalization_warnings

    def _cache_get(
        self,
        source: str,
        retrieval,
        plan: Mapping[str, object],
    ) -> list[RawSourceResult] | None:
        if self.config.cache is None:
            return None
        key = cache_key_for(
            source=source,
            query=retrieval.query,
            query_language=retrieval.query_language,
            market=retrieval.market,
            time_window=retrieval.time_window,
        )
        cached = self.config.cache.get(key, as_of=self.config.as_of)
        if cached is None:
            return None
        out: list[RawSourceResult] = []
        for entry in cached:
            if not isinstance(entry, dict):
                continue
            try:
                out.append(RawSourceResult(**entry))
            except TypeError:
                # Cached value doesn't match the current RawSourceResult shape —
                # treat as miss.
                return None
        return out

    def _ttl_for_source(
        self,
        source_name: str,
        source_entries_by_name: Mapping[str, object],
    ) -> int:
        """Resolve cache TTL for one source.

        Priority (Closeout §4):
          1. explicit per-request override on PipelineConfig.cache_ttl_seconds
          2. source-specific cache_ttl from the registry entry
             (cache_ttl == 0 is treated as "do not cache", returns 0)
          3. PipelineConfig.default_cache_ttl_seconds (900)
        """
        cfg_ttl = self.config.cache_ttl_seconds
        if cfg_ttl is not None:
            return cfg_ttl
        entry = source_entries_by_name.get(source_name)
        if entry is None:
            return self.config.default_cache_ttl_seconds
        entry_ttl = getattr(entry, "cache_ttl", None)
        if entry_ttl is None:
            return self.config.default_cache_ttl_seconds
        if entry_ttl <= 0:
            return 0
        return entry_ttl

    def _cache_put(
        self,
        source: str,
        retrieval,
        plan: Mapping[str, object],
        items: list[dict],
        *,
        ttl_seconds: int,
    ) -> None:
        """Write raw-result items to the cache at the resolved TTL.

        ttl_seconds <= 0 means "do not cache". A cache failure NEVER
        breaks the pipeline (Closeout §17: cache must not be required
        for correctness).
        """
        if self.config.cache is None:
            return
        if ttl_seconds <= 0:
            return
        key = cache_key_for(
            source=source,
            query=retrieval.query,
            query_language=retrieval.query_language,
            market=retrieval.market,
            time_window=retrieval.time_window,
        )
        try:
            self.config.cache.set(
                key,
                items,
                ttl_seconds=ttl_seconds,
                as_of=self.config.as_of,
            )
        except Exception:  # pragma: no cover - cache failure must not break pipeline
            pass
