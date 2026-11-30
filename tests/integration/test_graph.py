"""The LangGraph workflow: same result as the pipeline, pause for review, resume, limits."""

import json
from collections.abc import Callable
from pathlib import Path

import pytest

pytest.importorskip("langgraph")

from langgraph.errors import GraphRecursionError  # noqa: E402

from vendorguard.config import Settings  # noqa: E402
from vendorguard.errors import ConfigError  # noqa: E402
from vendorguard.graph import nodes  # noqa: E402
from vendorguard.graph.run import peek_state, resume_graph, run_graph  # noqa: E402
from vendorguard.graph.state import OverrideRequest  # noqa: E402
from vendorguard.models.finding import ControlFinding, ControlStatus, DraftStatus  # noqa: E402
from vendorguard.models.run import RunStatus  # noqa: E402
from vendorguard.observability.audit_log import read_audit_log  # noqa: E402
from vendorguard.observability.run_manifest import read_manifest  # noqa: E402
from vendorguard.pipeline.orchestrator import run_assessment  # noqa: E402
from vendorguard.utils.hashing import hash_obj  # noqa: E402

SAMPLE = Path(__file__).resolve().parents[2] / "data" / "samples" / "quillfield.txt"
Make = Callable[..., Settings]
FLAGGED = "IAM-02"


@pytest.fixture
def flag_one_control(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the cascade give up on one control, as it does when the evidence stays doubtful."""
    real = nodes.run_cascade

    def cascade(ctx, control, evidence):  # type: ignore[no-untyped-def]
        finding = real(ctx, control, evidence)
        if control.id != FLAGGED:
            return finding
        flagged = ControlFinding(
            control_id=control.id,
            status=ControlStatus.NEEDS_HUMAN_REVIEW,
            citations=[],
            rationale="The evidence stayed doubtful.",
            trace=finding.trace,
            review_rounds=1,
        )
        ctx.audit.record(  # what the real cascade writes for the finding it returns
            stage="cascade.finding",
            actor="python",
            control_id=control.id,
            input_hash=hash_obj(control.id),
            output_hash=hash_obj(flagged.model_dump(mode="json")),
            tokens_in=0,
            tokens_out=0,
            usd=0.0,
            latency_ms=0.0,
            cached=False,
        )
        return flagged

    monkeypatch.setattr(nodes, "run_cascade", cascade)


def test_graph_result_equals_the_pipeline_result(settings_override: Make, tmp_path: Path) -> None:
    pipeline = run_assessment(settings_override(), "quillfield", [SAMPLE])
    s = settings_override(paths={"runs_dir": tmp_path / "graph-runs"})
    steps: list[str] = []
    outcome = run_graph(s, "quillfield", [SAMPLE], on_step=lambda n, _d: steps.append(n))
    assert outcome.status == "done" and outcome.result is not None
    # The run id (and so the result hash) depends on the config paths, so compare the content.
    assert outcome.result.findings == pipeline.findings
    assert outcome.result.score == pipeline.score
    assert outcome.result.summary == pipeline.summary
    assert outcome.result.profile == pipeline.profile
    assert steps[0] == "prepare" and steps[-2:] == ["triage", "finalize"]
    assert steps.count("assess_next") == 25
    manifest = read_manifest(s.paths.runs_dir / outcome.run_id / "manifest.json")
    assert manifest.status is RunStatus.DONE


def test_unsettled_control_pauses_then_resume_applies_the_override(
    settings_override: Make, flag_one_control: None
) -> None:
    s = settings_override()
    paused = run_graph(s, "quillfield", [SAMPLE])
    assert paused.status == "paused" and paused.result is None
    assert paused.needs_review == [FLAGGED]
    run_dir = s.paths.runs_dir / paused.run_id
    assert read_manifest(run_dir / "manifest.json").status is RunStatus.RUNNING
    assert not (run_dir / "result.json").exists()
    assert peek_state(s, paused.run_id)["vendor_id"] == "quillfield"

    req = OverrideRequest(
        control_id=FLAGGED, status=DraftStatus.MET, reason="Checked by hand.", analyst="Ana"
    )
    done = resume_graph(s, paused.run_id, [req])
    assert done.status == "done" and done.result is not None
    finding = next(f for f in done.result.findings if f.control_id == FLAGGED)
    assert finding.status is ControlStatus.NEEDS_HUMAN_REVIEW
    assert finding.effective_status is ControlStatus.MET
    assert finding.override is not None and finding.override.analyst == "Ana"
    stages = [e.stage for e in read_audit_log(run_dir / "audit.jsonl")]
    assert stages.count("analyst_override") == 1
    assert read_manifest(run_dir / "manifest.json").status is RunStatus.DONE
    seqs = [e.seq for e in read_audit_log(run_dir / "audit.jsonl")]
    assert seqs == sorted(set(seqs))  # the resumed log continues, never restarts


def test_resume_without_a_pause_or_checkpoint_is_refused(settings_override: Make) -> None:
    s = settings_override()
    with pytest.raises(ConfigError, match="no graph checkpoint"):
        resume_graph(s, "run_does_not_exist", [])
    done = run_graph(s, "quillfield", [SAMPLE])
    with pytest.raises(ConfigError, match="not waiting for review"):
        resume_graph(s, done.run_id, [])


def test_pause_can_be_switched_off(settings_override: Make, flag_one_control: None) -> None:
    s = settings_override(graph={"interrupt_for_review": False})
    outcome = run_graph(s, "quillfield", [SAMPLE])
    assert outcome.status == "done" and outcome.result is not None
    flagged = next(f for f in outcome.result.findings if f.control_id == FLAGGED)
    assert flagged.status is ControlStatus.NEEDS_HUMAN_REVIEW


def test_recursion_limit_stops_the_graph_and_marks_the_run_failed(
    settings_override: Make,
) -> None:
    s = settings_override(graph={"recursion_limit": 4})
    with pytest.raises(GraphRecursionError):
        run_graph(s, "quillfield", [SAMPLE])
    runs = list(s.paths.runs_dir.iterdir())
    assert len(runs) == 1
    assert read_manifest(runs[0] / "manifest.json").status is RunStatus.FAILED


def test_override_for_an_unknown_control_is_an_error(
    settings_override: Make, flag_one_control: None
) -> None:
    s = settings_override()
    paused = run_graph(s, "quillfield", [SAMPLE])
    bad = OverrideRequest(control_id="ZZZ-99", status=DraftStatus.MET, reason="x", analyst="Ana")
    with pytest.raises(ConfigError, match="no finding"):
        resume_graph(s, paused.run_id, [bad])


def test_resume_refuses_documents_that_changed_while_paused(
    settings_override: Make, flag_one_control: None, tmp_path: Path
) -> None:
    doc = tmp_path / "quillfield.txt"
    doc.write_text(SAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    s = settings_override()
    paused = run_graph(s, "quillfield", [doc])
    assert paused.status == "paused"
    doc.write_text(doc.read_text(encoding="utf-8") + "\nWe now encrypt everything.\n")
    req = OverrideRequest(control_id=FLAGGED, status=DraftStatus.MET, reason="x", analyst="Ana")
    with pytest.raises(ConfigError, match="changed since it was paused"):
        resume_graph(s, paused.run_id, [req])


def test_override_text_is_length_capped_like_the_rest_api(
    settings_override: Make, flag_one_control: None
) -> None:
    s = settings_override()
    paused = run_graph(s, "quillfield", [SAMPLE])
    long_reason = "r" * (s.api.max_override_reason_chars + 1)
    req = OverrideRequest(
        control_id=FLAGGED, status=DraftStatus.MET, reason=long_reason, analyst="Ana"
    )
    with pytest.raises(ConfigError, match="reason is longer"):
        resume_graph(s, paused.run_id, [req])
    req = OverrideRequest(
        control_id=FLAGGED,
        status=DraftStatus.MET,
        reason="ok",
        analyst="a" * (s.api.max_override_analyst_chars + 1),
    )
    with pytest.raises(ConfigError, match="analyst name is longer"):
        resume_graph(s, paused.run_id, [req])


def test_resume_refuses_a_checkpoint_that_no_longer_matches_the_audit_log(
    settings_override: Make, flag_one_control: None
) -> None:
    s = settings_override()
    paused = run_graph(s, "quillfield", [SAMPLE])
    audit = s.paths.runs_dir / paused.run_id / "audit.jsonl"
    lines = audit.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        event = json.loads(line)
        if event["stage"] == "cascade.finding" and event["control_id"] == "DAT-01":
            event["output_hash"] = "0" * 64  # as if the finding had been edited afterwards
            lines[i] = json.dumps(event)
    audit.write_text("\n".join(lines) + "\n", encoding="utf-8")
    req = OverrideRequest(control_id=FLAGGED, status=DraftStatus.MET, reason="x", analyst="Ana")
    with pytest.raises(ConfigError, match="does not match its audit log"):
        resume_graph(s, paused.run_id, [req])
