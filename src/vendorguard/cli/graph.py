"""``vg graph``: the LangGraph workflow (run, stream the steps, pause for review, resume)."""

from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer
from rich.markup import escape

from vendorguard.cli.common import console, guarded, load, open_memory
from vendorguard.errors import ConfigError
from vendorguard.eval.specs import load_spec
from vendorguard.graph.state import OverrideRequest
from vendorguard.models.finding import DraftStatus

if TYPE_CHECKING:  # langgraph is an optional group: import it only when a graph command runs
    from vendorguard.graph.run import GraphOutcome

graph_app = typer.Typer(help="LangGraph workflow: same agents, explicit state graph.")


def _step(node: str, delta: dict[str, Any]) -> None:
    """Print one line per graph step (this is the observable stream)."""
    detail = ""
    if node == "assess_next":
        detail = f"{len(delta.get('findings', []))} done, {len(delta.get('pending', []))} left"
    console.print(f"step {node} {detail}".rstrip(), markup=False)


def _report(outcome: "GraphOutcome") -> None:
    if outcome.status == "paused":
        console.print(
            f"PAUSED before human review. Unsettled controls: {', '.join(outcome.needs_review)}",
            markup=False,
        )
        console.print(
            f"Resume: vg graph resume {outcome.run_id} --override CONTROL=STATUS --reason TEXT "
            "--analyst NAME",
            markup=False,
        )
        return
    r = outcome.result
    assert r is not None  # noqa: S101 - a done outcome always has its result
    console.print(
        escape(f"done: {r.run_id} score {r.score.overall:g} ({r.score.band.value})"), soft_wrap=True
    )


@graph_app.command("run")
@guarded
def graph_run(
    vendor: Annotated[str | None, typer.Option(help="Vendor id (required with --docs).")] = None,
    docs: Annotated[list[Path] | None, typer.Option(help="Vendor document (repeatable).")] = None,
    sample: Annotated[str | None, typer.Option(help="A synthetic sample, e.g. quillfield.")] = None,
) -> None:
    """Assess a vendor through the graph; pauses before human review if a control needs it."""
    from vendorguard.graph.run import run_graph

    settings = load()
    if sample:
        if vendor or docs:
            raise ConfigError("use either --sample, or --vendor with --docs")
        spec = load_spec(settings.paths.samples_dir / "specs" / f"{sample}.yaml")
        vendor, docs = spec.vendor_id, [settings.paths.samples_dir / f"{sample}.pdf"]
    if not vendor or not docs:
        raise ConfigError("give --vendor and at least one --docs, or --sample")
    with open_memory(settings) as memory:
        _report(run_graph(settings, vendor, docs, memory=memory, on_step=_step))


@graph_app.command("resume")
@guarded
def graph_resume(
    run_id: str,
    override: Annotated[
        list[str] | None, typer.Option(help="CONTROL=STATUS, e.g. IAM-02=met (repeatable).")
    ] = None,
    reason: Annotated[str, typer.Option(help="Why the system's status is replaced.")] = "",
    analyst: Annotated[str, typer.Option(help="Who decided.")] = "",
) -> None:
    """Apply the analyst's overrides to a paused run and finish it."""
    from vendorguard.graph.run import resume_graph

    pairs = [o.split("=", 1) for o in (override or [])]
    if any(len(p) != 2 for p in pairs):
        raise ConfigError("--override must look like CONTROL=STATUS")
    requests = [
        OverrideRequest(
            control_id=c.strip().upper(),
            status=DraftStatus(s.strip()),
            reason=reason,
            analyst=analyst,
        )
        for c, s in pairs
    ]
    settings = load()
    with open_memory(settings) as memory:
        _report(resume_graph(settings, run_id, requests, memory=memory, on_step=_step))


__all__ = ["graph_app"]
