"""the insight pipeline orchestrator.

Signal Set
  → prepare_signals()           preparation.py     (code)
  → synthesize_facts()          facts.py           (model + code)
  → synthesize_inferences()     inferences.py      (model + code)
  → derive_gtm_implications()   gtm_implications.py (model + code)
  → deduplicate_insights()      dedup.py           (code)
  → validate_insight_schema()   validation.py      (code gate)
  → InsightPipelineResult

Determinism: insight IDs are code-derived; output ordering is
insight_id ascending, never model order. Failure semantics:
fact synthesis failure → pipeline fails; inference failure → facts
still returned (partial); gtm failure → insights still returned.

STOP BOUNDARY: output is FACT + INFERENCE only. No
RECOMMENDATION, no action, no final brief.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Iterable, Mapping

from ..deadline import deadline_scope
from ..intelligence.cache import SemanticCache
from ..intelligence.dtos import ResearchContext
from ..synthesis_budget import SynthesisBudget
from .claim_verification import verify_claims
from .dedup import deduplicate_insights
from .dtos import FACT, INFERENCE, InsightDiagnostics, InsightPipelineResult
from .evidence_support import FactSupport, apply_semantic_verdicts
from .facts import synthesize_facts
from .gtm_implications import GTMImplicationResult, derive_gtm_implications
from .inferences import InferenceSynthesisResult, synthesize_inferences
from .model import TASK_CLAIM_VERIFICATION
from .preparation import prepare_signals
from .support import compute_support_strength, distinct_source_count
from .validation import validate_insight_schema

_FACT_STAGE = "fact_synthesis"
_CLAIM_STAGE = "claim_verification"
_INFERENCE_STAGE = "inference_synthesis"
_GTM_STAGE = "gtm_implications"


def run_insight_pipeline(
    signals: Iterable[Mapping[str, Any]],
    evidence_by_id: Mapping[str, Mapping[str, Any]],
    model,
    *,
    research_context: ResearchContext | None = None,
    cache: SemanticCache | None = None,
    weak_signal_ids: set[str] | None = None,
    include_gtm_implications: bool = True,
    budget: SynthesisBudget | None = None,
    answer_first: bool = False,
) -> InsightPipelineResult:
    """Run the full Signal → FACT → INFERENCE → Insight pipeline (Phase 6A).

    Returns an InsightPipelineResult. Does NOT produce RECOMMENDATIONs
    or final briefs.
    """
    warnings: list[str] = []

    # 1. Prepare signals
    prepared, prep_warnings = prepare_signals(
        signals, evidence_by_id, weak_signal_ids=weak_signal_ids
    )
    warnings.extend(f"prepare: {w}" for w in prep_warnings)
    if not prepared:
        warnings.append("prepare: no signals to analyze")
        return InsightPipelineResult(warnings=tuple(warnings))

    ctx = research_context or ResearchContext()

    # 2. Synthesize facts
    if budget is not None:
        with deadline_scope(budget.stage_deadline(_FACT_STAGE)):
            fact_result = synthesize_facts(
                prepared, model, evidence_by_id,
                research_context=ctx, cache=cache, answer_first=answer_first,
            )
    else:
        fact_result = synthesize_facts(
            prepared, model, evidence_by_id,
            research_context=ctx, cache=cache, answer_first=answer_first,
        )
    warnings.extend(fact_result.warnings)
    if not fact_result.validated:
        if budget is not None:
            budget.mark_stage(
                _FACT_STAGE, "failed", "no valid facts produced"
            )
        warnings.append("fact_synthesis: no valid facts produced")
        # Facts are required for inferences; but we still return empty
        return InsightPipelineResult(
            warnings=tuple(warnings),
            model_status={_FACT_STAGE: fact_result.model_status},
        )
    if budget is not None:
        budget.mark_stage(
            _FACT_STAGE,
            "ok" if fact_result.model_status == "success" else "degraded",
        )

    # 2b. Verify claim → evidence → excerpt support (explicit stage).
    support_by_id: dict[str, FactSupport] = {
        iid: support
        for iid, support in zip(fact_result.insight_ids, fact_result.supports)
    }
    if budget is not None and fact_result.supports:
        claim_rows: list[dict[str, Any]] = []
        row_index: list[tuple[str, int]] = []
        for iid, support in support_by_id.items():
            for local, claim in enumerate(support.claims):
                if claim.verdict not in {"direct", "partial", "needs_semantic"}:
                    continue
                claim_rows.append({
                    "claim_index": len(claim_rows),
                    "claim": claim.claim,
                    "excerpt": claim.excerpt,
                    "source_role": "unclassified" if claim.independent else "vendor",
                })
                row_index.append((iid, local))
        if not claim_rows:
            budget.mark_stage(_CLAIM_STAGE, "skipped", "no structurally supported claims")
        else:
            allowed, reason = budget.allow(TASK_CLAIM_VERIFICATION)
            if not allowed:
                budget.record_refusal(TASK_CLAIM_VERIFICATION, reason)
                budget.mark_stage(_CLAIM_STAGE, "skipped", reason)
            else:
                with deadline_scope(budget.stage_deadline(_CLAIM_STAGE)):
                    verification = verify_claims(claim_rows, model)
                warnings.extend(verification.warnings)
                grouped: dict[str, list[dict[str, Any]]] = {}
                for verdict in verification.verdicts:
                    index = int(verdict["claim_index"])
                    if 0 <= index < len(row_index):
                        insight_id, local_index = row_index[index]
                        grouped.setdefault(insight_id, []).append({**verdict, "claim_index": local_index})
                for iid, verdicts in grouped.items():
                    support_by_id[iid] = apply_semantic_verdicts(
                        support_by_id[iid], verdicts
                    )
                unsupported = {
                    iid for iid, verdicts in grouped.items()
                    if any(v["verdict"] in {"conflicting", "unrelated"} for v in verdicts)
                }
                retained = [
                    (draft, iid) for draft, iid in zip(fact_result.validated, fact_result.insight_ids, strict=True)
                    if iid not in unsupported
                ]
                fact_result = replace(
                    fact_result,
                    validated=tuple(draft for draft, _ in retained),
                    insight_ids=tuple(iid for _, iid in retained),
                    supports=tuple(support_by_id[iid] for _, iid in retained),
                )
                if unsupported:
                    budget.mark_stage(_FACT_STAGE, "degraded", "semantic verifier rejected unsupported claims")
                    warnings.append(f"claim support: rejected {len(unsupported)} conflicting or unrelated fact(s)")
                budget.mark_stage(
                    _CLAIM_STAGE,
                    "ok" if verification.model_status == "success" else "degraded",
                    "" if verification.model_status == "success" else "semantic verification unavailable",
                )

    if not fact_result.validated:
        return InsightPipelineResult(warnings=tuple(warnings), model_status={_FACT_STAGE: "partial"})

    # 3. Synthesize inferences
    inference_skip = ""
    if answer_first:
        inference_skip = "optional inference deferred on the answer-first path"
        inference_result = InferenceSynthesisResult(model_status="not_requested")
        if budget is not None:
            budget.mark_stage(_INFERENCE_STAGE, "skipped", inference_skip)
    elif budget is not None:
        allowed, reason = budget.allow(_INFERENCE_STAGE)
        if allowed:
            with deadline_scope(budget.stage_deadline(_INFERENCE_STAGE)):
                inference_result = synthesize_inferences(
                    list(fact_result.validated), list(fact_result.insight_ids),
                    prepared, model, evidence_by_id,
                    research_context=ctx, cache=cache,
                )
        else:
            budget.record_refusal(_INFERENCE_STAGE, reason)
            inference_skip = reason
            inference_result = InferenceSynthesisResult(
                warnings=(reason,), model_status="unavailable"
            )
            budget.mark_stage(_INFERENCE_STAGE, "skipped", reason)
    else:
        inference_result = synthesize_inferences(
            list(fact_result.validated), list(fact_result.insight_ids),
            prepared, model, evidence_by_id,
            research_context=ctx, cache=cache,
        )
    warnings.extend(inference_result.warnings)
    if budget is not None and not inference_skip:
        budget.mark_stage(
            _INFERENCE_STAGE,
            "ok" if inference_result.model_status == "success" else "degraded",
        )

    # 4. Derive GTM implications (for each validated fact + inference)
    fact_insights = [
        (f, fid, FACT)
        for f, fid in zip(fact_result.validated, fact_result.insight_ids, strict=True)
    ]
    inference_insights = [
        (inf, iid, INFERENCE)
        for inf, iid in zip(inference_result.validated, inference_result.insight_ids, strict=True)
    ]
    all_insights = fact_insights + inference_insights

    if include_gtm_implications:
        gtm_skip = ""
        if budget is not None and all_insights:
            allowed, reason = budget.allow(_GTM_STAGE)
            if allowed:
                with deadline_scope(budget.stage_deadline(_GTM_STAGE)):
                    gtm_result = derive_gtm_implications(
                        all_insights, model, research_context=ctx, cache=cache,
                    )
            else:
                budget.record_refusal(_GTM_STAGE, reason)
                gtm_skip = reason
                gtm_result = GTMImplicationResult(
                    warnings=(reason,), model_status="unavailable"
                )
                budget.mark_stage(_GTM_STAGE, "skipped", reason)
        else:
            gtm_result = derive_gtm_implications(
                all_insights, model, research_context=ctx, cache=cache,
            )
        warnings.extend(gtm_result.warnings)
        gtm_map = {gi.insight_id: gi.implications for gi in gtm_result.implications}
        if budget is not None and not gtm_skip and all_insights:
            budget.mark_stage(
                _GTM_STAGE,
                "ok" if gtm_result.model_status == "success" else "degraded",
            )
    else:
        gtm_result = None
        gtm_map = {}
        if budget is not None:
            budget.mark_stage(_GTM_STAGE, "skipped", "not requested")

    # 5. Build insight dicts (conforming to insight.schema.json)
    insight_dicts: list[dict] = []
    for draft, ins_id, ins_type in all_insights:
        ins_dict: dict[str, Any] = {
            "insight_id": ins_id,
            "type": ins_type,
            "statement": draft.statement,
            "signal_ids": list(draft.signal_ids),
            "evidence_ids": list(draft.evidence_ids),
            "confidence": draft.confidence,
        }
        if ins_id in gtm_map:
            implications = gtm_map[ins_id]
            if implications:
                ins_dict["gtm_implications"] = dict(implications)
        if draft.rationale:
            ins_dict["rationale"] = draft.rationale
        insight_dicts.append(ins_dict)

    # 6. Deduplicate
    dedup_result = deduplicate_insights(insight_dicts)
    warnings.extend(dedup_result.warnings)

    # 7. Validate schema (code gate)
    validated_insights: list[dict] = []
    for ins_dict in dedup_result.kept:
        violations = validate_insight_schema(ins_dict)
        if violations:
            warnings.append(
                f"schema: {ins_dict.get('insight_id')}: "
                f"{'; '.join(violations)}"
            )
        else:
            validated_insights.append(ins_dict)

    # 8. Deterministic order: insight_id ascending
    validated_insights.sort(key=lambda i: str(i.get("insight_id") or ""))

    # 9. Build diagnostics (§16, §26, §35)
    diagnostics: list[InsightDiagnostics] = []
    for ins_dict in validated_insights:
        ins_type = ins_dict["type"]
        signal_ids = tuple(ins_dict.get("signal_ids") or ())
        evidence_ids = tuple(ins_dict.get("evidence_ids") or ())
        supporting_facts: tuple[str, ...] = ()
        inference_distance = 0
        if ins_type == INFERENCE:
            # Find the inference draft to get fact_ids + distance
            for inf_draft, iid in zip(inference_result.validated, inference_result.insight_ids, strict=True):
                if iid == ins_dict["insight_id"]:
                    supporting_facts = inf_draft.fact_ids
                    inference_distance = inf_draft.inference_distance
                    break
        weak = any(ps.weak_signal for ps in prepared if ps.signal_id in set(signal_ids))
        contradiction = any(
            bool(ps.counter_evidence_summaries)
            for ps in prepared if ps.signal_id in set(signal_ids)
        )
        support_strength = compute_support_strength(
            insight_type=ins_type,
            n_signals=len(signal_ids),
            n_evidence=len(evidence_ids),
            n_sources=distinct_source_count(evidence_ids, evidence_by_id),
            n_facts=len(supporting_facts),
            contradiction_preserved=contradiction,
            weak_signal=weak,
        )
        diagnostics.append(InsightDiagnostics(
            insight_id=ins_dict["insight_id"],
            type=ins_type,
            support_strength=support_strength,
            inference_distance=inference_distance,
            supporting_fact_ids=supporting_facts,
            supporting_signal_ids=signal_ids,
            supporting_evidence_ids=evidence_ids,
            weak_signal=weak,
            contradiction_preserved=contradiction,
            support_status=support_by_id.get(ins_dict["insight_id"], FactSupport("")).status,
            support_claims=tuple(
                claim.to_dict()
                for claim in support_by_id.get(
                    ins_dict["insight_id"], FactSupport("")
                ).claims
            ),
            support_reasons=support_by_id.get(
                ins_dict["insight_id"], FactSupport("")
            ).reasons,
            independent_origins=support_by_id.get(
                ins_dict["insight_id"], FactSupport("")
            ).independent_origins,
            semantic_verification=support_by_id.get(
                ins_dict["insight_id"], FactSupport("")
            ).semantic_status,
        ))

    # 10. Model status
    model_status = {
        _FACT_STAGE: fact_result.model_status,
    }
    if not answer_first:
        model_status[_INFERENCE_STAGE] = inference_result.model_status
    if gtm_result is not None:
        model_status[_GTM_STAGE] = gtm_result.model_status

    return InsightPipelineResult(
        insights=tuple(validated_insights),
        diagnostics=tuple(diagnostics),
        warnings=tuple(warnings),
        model_status=model_status,
    )
