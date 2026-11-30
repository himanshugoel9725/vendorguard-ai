"""Run, stream and resume the assessment graph (the LangGraph twin of ``run_assessment``)."""

import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver

from vendorguard.config import Settings
from vendorguard.errors import ConfigError
from vendorguard.graph.build import build_graph
from vendorguard.graph.integrity import check_findings_against_audit
from vendorguard.graph.runtime import open_runtime
from vendorguard.graph.state import GraphState, OverrideRequest
from vendorguard.interfaces.memory import MemoryStore
from vendorguard.models.run import AssessmentResult
from vendorguard.observability.metrics import Metrics
from vendorguard.pipeline.orchestrator import _fail
from vendorguard.pipeline.override import _run_lock
from vendorguard.pipeline.run_folder import AUDIT_FILE
from vendorguard.pipeline.run_index import RUN_ID_PATTERN, read_result

log = logging.getLogger(__name__)
StepCallback = Callable[[str, dict[str, Any]], None]


@dataclass(frozen=True)
class GraphOutcome:
    """``paused`` runs wait for an analyst (``result`` is None); ``done`` runs carry the result."""

    run_id: str
    status: str
    steps: list[str]
    needs_review: list[str]
    result: AssessmentResult | None


@contextmanager
def _saver(settings: Settings) -> Iterator[SqliteSaver]:
    path = settings.graph.checkpoint_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with SqliteSaver.from_conn_string(str(path)) as saver:
        yield saver


def peek_state(settings: Settings, run_id: str) -> GraphState:
    """The last checkpointed state of a run, read without building any provider."""
    if not RUN_ID_PATTERN.match(run_id):
        raise ConfigError(f"'{run_id}' is not a valid run id")
    with _saver(settings) as saver:
        tup = saver.get_tuple({"configurable": {"thread_id": run_id}})
    if tup is None:
        raise ConfigError(f"no graph checkpoint for run '{run_id}'")
    values: GraphState = tup.checkpoint["channel_values"]  # type: ignore[assignment]
    return values


def _check_overrides(settings: Settings, overrides: Sequence[OverrideRequest]) -> None:
    """The same length limits as the REST override route (``api.max_override_*``)."""
    for o in overrides:
        if len(o.reason) > settings.api.max_override_reason_chars:
            raise ConfigError(
                f"the reason is longer than {settings.api.max_override_reason_chars} characters"
            )
        if len(o.analyst) > settings.api.max_override_analyst_chars:
            limit = settings.api.max_override_analyst_chars
            raise ConfigError(f"the analyst name is longer than {limit} characters")


def run_graph(
    settings: Settings,
    vendor_id: str,
    doc_paths: Sequence[Path],
    *,
    memory: MemoryStore | None = None,
    metrics: Metrics | None = None,
    resume_run_id: str | None = None,
    overrides: Sequence[OverrideRequest] = (),
    on_step: StepCallback | None = None,
) -> GraphOutcome:
    """Start a graph run, or continue a paused one (``resume_run_id``) after applying overrides.

    Every node update is streamed to ``on_step`` (observable steps). The run is bounded by
    ``graph.recursion_limit``. Errors mark the run ``failed`` exactly like the pipeline does.
    """
    _check_overrides(settings, overrides)
    rt = open_runtime(
        settings, vendor_id, doc_paths, memory=memory, metrics=metrics, resume_run_id=resume_run_id
    )
    steps: list[str] = []
    try:
        with ExitStack() as stack:
            if resume_run_id:  # one writer per run folder, like the REST and CLI override flows
                stack.enter_context(_run_lock(rt.ctx.run_dir))
            saver = stack.enter_context(_saver(settings))
            graph = build_graph(rt, saver)
            config: dict[str, Any] = {
                "configurable": {"thread_id": rt.ctx.run_id},
                "recursion_limit": settings.graph.recursion_limit,
            }
            first: dict[str, Any] | None = {
                "vendor_id": vendor_id,
                "run_id": rt.ctx.run_id,
                "doc_paths": [str(p) for p in doc_paths],
            }
            if resume_run_id:
                snapshot_before = graph.get_state(config)
                if not snapshot_before.next:
                    raise ConfigError(f"run '{resume_run_id}' is not waiting for review")
                check_findings_against_audit(
                    snapshot_before.values.get("findings", []), rt.ctx.run_dir / AUDIT_FILE
                )
                if overrides:
                    graph.update_state(
                        config, {"overrides": [o.model_dump(mode="json") for o in overrides]}
                    )
                first = None
            for update in graph.stream(first, config, stream_mode="updates"):
                for node, delta in update.items():
                    steps.append(node)
                    if on_step:
                        on_step(node, delta or {})
            snapshot = graph.get_state(config)
        paused = bool(snapshot.next)
        flagged = list(snapshot.values.get("needs_review", [])) if paused else []
        result = None if paused else read_result(rt.ctx.run_dir)
        return GraphOutcome(rt.ctx.run_id, "paused" if paused else "done", steps, flagged, result)
    except BaseException as exc:
        log.error("graph run %s failed: %s", rt.ctx.run_id, type(exc).__name__)
        _fail(rt.ctx.audit, rt.manifest, rt.ctx.run_dir, exc)  # type: ignore[arg-type]
        if metrics:
            metrics.run_finished("failed")
        raise
    finally:
        rt.close()


def resume_graph(
    settings: Settings,
    run_id: str,
    overrides: Sequence[OverrideRequest],
    *,
    memory: MemoryStore | None = None,
    metrics: Metrics | None = None,
    on_step: StepCallback | None = None,
) -> GraphOutcome:
    """Resume a paused run: the vendor and documents come from its checkpoint."""
    state = peek_state(settings, run_id)
    return run_graph(
        settings,
        state["vendor_id"],
        [Path(p) for p in state["doc_paths"]],
        memory=memory,
        metrics=metrics,
        resume_run_id=run_id,
        overrides=overrides,
        on_step=on_step,
    )


__all__ = ["GraphOutcome", "peek_state", "resume_graph", "run_graph"]
