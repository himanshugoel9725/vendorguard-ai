"""The harness tools: read-only views of ONE vendor's stored history, with typed arguments.

Least privilege: the toolbox is bound to a vendor and a read-only ``MemoryStore``; it cannot
write, cannot see another vendor and registers no shell, file or network tool. Every tool
validates its arguments and returns an error string instead of raising, so the model can correct
its call. Output is capped by ``harness.max_tool_output_chars``.
"""

import json
from typing import Any

from strands import tool

from vendorguard.config_models.core import HarnessSettings
from vendorguard.diff.reassessment import compute_diff
from vendorguard.interfaces.memory import MemoryStore
from vendorguard.models.finding import ControlStatus
from vendorguard.models.run import AssessmentResult
from vendorguard.pipeline.run_index import RUN_ID_PATTERN

ALIASES = {"latest": 0, "previous": 1}  # position in the newest-first history


def _numbers_in(payload: Any) -> set[str]:
    """Every number in a JSON-like payload, as ``f"{abs(x):g}"`` (so -6.4 is "6.4")."""
    if isinstance(payload, bool):
        return set()
    if isinstance(payload, int | float):
        return {f"{abs(payload):g}"}
    if isinstance(payload, dict):
        return set().union(*(_numbers_in(v) for v in payload.values())) if payload else set()
    if isinstance(payload, list | tuple):
        return set().union(*(_numbers_in(v) for v in payload)) if payload else set()
    return set()


class ToolBox:
    """Tools for one vendor, plus a record of every ID the tools have shown the model."""

    def __init__(self, memory: MemoryStore, vendor_id: str, settings: HarnessSettings) -> None:
        self._memory = memory
        self._vendor_id = vendor_id
        self._cap = settings.max_tool_output_chars
        self.seen_run_ids: set[str] = set()
        self.seen_control_ids: set[str] = set()
        self.data_calls = 0  # tool calls that returned data (not an error message)
        self.seen_numbers: set[str] = set()  # numbers in tool results, as plain strings
        self.score_delta: float | None = None  # last score change a tool returned
        # What the tools said about each control (lower case): used to check the role an answer
        # gives it ("resolved", "new gap", "not met", "met").
        self.new_gaps: set[str] = set()
        self.resolved_gaps: set[str] = set()
        self.gaps: set[str] = set()  # not met in some run, or new or resolved gaps
        self.met: set[str] = set()
        self.tools = [self._list_runs(), self._get_run_findings(), self._compare_runs()]

    def _emit(self, payload: Any) -> str:
        self.data_calls += 1
        self.seen_numbers.update(_numbers_in(payload))
        text = json.dumps(payload, sort_keys=True)
        return text if len(text) <= self._cap else text[: self._cap] + " ...[truncated]"

    def _load(self, run_id: str) -> AssessmentResult | str:
        """The vendor's run, or an error message (also for a run of another vendor).

        ``latest`` and ``previous`` are accepted in place of an ID, so the model never has to
        know an ID before it has listed the runs.
        """
        if run_id in ALIASES:
            runs = self._memory.list_assessments(self._vendor_id)
            index = ALIASES[run_id]
            if len(runs) <= index:
                return f"error: this vendor has no '{run_id}' run"
            run_id = runs[index].run_id
        if not RUN_ID_PATTERN.match(run_id):
            return f"error: '{run_id}' is not a valid run id"
        result = self._memory.get_assessment(run_id)
        if result is None or result.vendor_id != self._vendor_id:
            return f"error: no run '{run_id}' for this vendor"
        self.seen_run_ids.add(result.run_id)
        return result

    def _list_runs(self) -> Any:
        @tool
        def list_runs() -> str:
            """List this vendor's stored assessment runs, newest first, with score and band."""
            try:
                runs = self._memory.list_assessments(self._vendor_id)
            except Exception as exc:  # a tool must answer, never crash the agent loop
                return f"error: could not read the history ({type(exc).__name__})"
            self.seen_run_ids.update(r.run_id for r in runs)
            return self._emit(
                [{"run_id": r.run_id, "overall": r.overall, "band": r.band.value} for r in runs]
            )

        return list_runs

    def _get_run_findings(self) -> Any:
        @tool
        def get_run_findings(run_id: str = "latest", status: str | None = None) -> str:
            """Control statuses of one run of this vendor.

            Args:
                run_id: A run ID from list_runs, or "latest" (default) or "previous".
                status: Optional filter: met, partial, not_met, no_evidence or needs_human_review.
            """
            if status is not None and status not in {s.value for s in ControlStatus}:
                return f"error: unknown status '{status}'"
            loaded = self._load(run_id)
            if isinstance(loaded, str):
                return loaded
            rows = {
                f.control_id: f.effective_status.value
                for f in loaded.findings
                if status is None or f.effective_status.value == status
            }
            self.seen_control_ids.update(rows)
            for cid, state in rows.items():
                (self.met if state == "met" else self.gaps).add(cid.casefold())
            return self._emit({"run_id": loaded.run_id, "findings": rows})

        return get_run_findings

    def _compare_runs(self) -> Any:
        @tool
        def compare_runs(newer_run_id: str = "latest", older_run_id: str = "previous") -> str:
            """What changed between two runs of this vendor: new gaps, resolved gaps, score change.

            Args:
                newer_run_id: The later run: an ID from list_runs, or "latest" (default).
                older_run_id: The earlier run: an ID from list_runs, or "previous" (default).
            """
            newer, older = self._load(newer_run_id), self._load(older_run_id)
            if isinstance(newer, str):
                return newer
            if isinstance(older, str):
                return older
            diff = compute_diff(newer.findings, newer.score, older)
            self.seen_control_ids.update([*diff.new_gaps, *diff.resolved_gaps])
            self.score_delta = float(diff.score_delta)
            self.new_gaps.update(c.casefold() for c in diff.new_gaps)
            self.resolved_gaps.update(c.casefold() for c in diff.resolved_gaps)
            self.gaps.update(c.casefold() for c in [*diff.new_gaps, *diff.resolved_gaps])
            return self._emit(
                {
                    "new_gaps": diff.new_gaps,
                    "resolved_gaps": diff.resolved_gaps,
                    "score_delta": diff.score_delta,
                }
            )

        return compare_runs


__all__ = ["ToolBox"]
