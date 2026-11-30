"""The graph's nodes: thin steps that call the same agents, cascade and scoring as the pipeline."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from vendorguard.diff.reassessment import compute_diff, find_previous
from vendorguard.errors import ConfigError
from vendorguard.graph.runtime import GraphRuntime
from vendorguard.graph.state import GraphState, OverrideRequest
from vendorguard.models.finding import ControlFinding, ControlStatus, Override
from vendorguard.models.run import AssessmentResult, RunStatus
from vendorguard.models.score import InherentRisk
from vendorguard.models.vendor import VendorProfile
from vendorguard.observability.run_manifest import finish_manifest, result_hash, write_manifest
from vendorguard.pipeline.control_cascade import run_cascade
from vendorguard.pipeline.orchestrator import _default_renderer, _publish
from vendorguard.pipeline.run_folder import MANIFEST_FILE, persist_result
from vendorguard.reporting.facts import build_facts
from vendorguard.scoring.inherent_risk import inherent_risk
from vendorguard.scoring.rules_engine import score_findings
from vendorguard.utils.hashing import hash_obj
from vendorguard.utils.timeutil import utcnow

Node = Callable[[GraphState], dict[str, Any]]


def _findings(state: GraphState) -> list[ControlFinding]:
    return [ControlFinding.model_validate(f) for f in state.get("findings", [])]


def make_nodes(rt: GraphRuntime) -> dict[str, Node]:
    """Bind the nodes to one run's runtime. Node names are the graph's vocabulary."""
    ctx, s = rt.ctx, rt.ctx.settings

    def prepare(state: GraphState) -> dict[str, Any]:
        profile = ctx.intake.extract(rt.chunks)
        inherent = inherent_risk(profile, s.scoring.inherent_risk)
        return {
            "profile": profile.model_dump(mode="json"),
            "inherent": inherent.model_dump(mode="json"),
            "pending": sorted(c.id for c in rt.controls.controls),
            "findings": [],
            "status": "running",
        }

    def assess_next(state: GraphState) -> dict[str, Any]:
        """One control per step: the checkpoint after each step makes a crash cheap to resume."""
        control_id, *rest = state["pending"]
        control = next(c for c in rt.controls.controls if c.id == control_id)
        finding = run_cascade(ctx, control, rt.evidence[control_id])
        return {
            "pending": rest,
            "findings": [*state["findings"], finding.model_dump(mode="json")],
        }

    def triage(state: GraphState) -> dict[str, Any]:
        flagged = sorted(
            f.control_id for f in _findings(state) if f.status is ControlStatus.NEEDS_HUMAN_REVIEW
        )
        return {"needs_review": flagged}

    def human_review(state: GraphState) -> dict[str, Any]:
        """Runs after the pause: applies the analyst's overrides, each one audited."""
        by_id = {f.control_id: f for f in _findings(state)}
        for raw in state.get("overrides", []):
            req = OverrideRequest.model_validate(raw)
            old = by_id.get(req.control_id)
            if old is None:
                raise ConfigError(f"no finding for control '{req.control_id}'")
            by_id[req.control_id] = old.model_copy(
                update={
                    "override": Override(
                        analyst=req.analyst, new_status=req.status, reason=req.reason, at=utcnow()
                    )
                }
            )
            ctx.audit.record(
                stage="analyst_override",
                actor="analyst",
                control_id=req.control_id,
                input_hash=hash_obj(
                    {"control": req.control_id, "status": old.effective_status.value}
                ),
                output_hash=hash_obj({"control": req.control_id, "status": req.status.value}),
                tokens_in=0,
                tokens_out=0,
                usd=0.0,
                latency_ms=0.0,
                cached=False,
            )
        ordered = sorted(by_id.values(), key=lambda f: f.control_id)
        return {"findings": [f.model_dump(mode="json") for f in ordered]}

    def finalize(state: GraphState) -> dict[str, Any]:
        findings = sorted(_findings(state), key=lambda f: f.control_id)
        profile = VendorProfile.model_validate(state["profile"])
        inherent = InherentRisk.model_validate(state["inherent"])
        score = score_findings(findings, rt.controls, inherent.tier, s.scoring)
        previous = find_previous(rt.memory, state["vendor_id"], ctx.run_id) if rt.memory else None
        diff = compute_diff(findings, score, previous) if previous else None
        facts = build_facts(profile.vendor_name, inherent, score, findings, diff)
        result = AssessmentResult(
            run_id=ctx.run_id,
            vendor_id=state["vendor_id"],
            created_at=utcnow(),
            profile=profile,
            inherent_risk=inherent,
            findings=findings,
            score=score,
            diff=diff,
            summary=ctx.reporter.summarize(facts),
            cost=ctx.cost.summary(),
            manifest_path=Path(ctx.run_id) / MANIFEST_FILE,
        )
        persist_result(ctx.run_dir, result)
        digest = result_hash(result)
        done = finish_manifest(rt.manifest, RunStatus.DONE, digest)
        write_manifest(ctx.run_dir / MANIFEST_FILE, done)
        if rt.metrics:
            rt.metrics.run_finished("done")
        _publish(result, ctx.run_dir, ctx.audit, _default_renderer(rt.controls, s), rt.memory)  # type: ignore[arg-type]
        return {"status": "done", "result_hash": digest}

    return {
        "prepare": prepare,
        "assess_next": assess_next,
        "triage": triage,
        "human_review": human_review,
        "finalize": finalize,
    }


def route_after_assess(state: GraphState) -> str:
    """Loop while controls are pending, then triage the findings."""
    return "assess_next" if state.get("pending") else "triage"


def route_after_triage(state: GraphState, interrupt_enabled: bool) -> str:
    """Pause for an analyst only when a control is unsettled and the setting allows it."""
    return "human_review" if state.get("needs_review") and interrupt_enabled else "finalize"


__all__ = ["make_nodes", "route_after_assess", "route_after_triage"]
