"""The Strands harness: tools, guardrails, verification and fail-safe (scripted model, offline)."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("strands")

from strands.models import Model  # noqa: E402

from vendorguard.config import Settings  # noqa: E402
from vendorguard.errors import ConfigError  # noqa: E402
from vendorguard.harness.agent import HarnessAgent  # noqa: E402
from vendorguard.harness.tools import ToolBox  # noqa: E402
from vendorguard.models.run import AssessmentResult  # noqa: E402
from vendorguard.observability.audit_log import AuditLog  # noqa: E402
from vendorguard.pipeline.orchestrator import run_assessment  # noqa: E402
from vendorguard.providers.memory.sqlite_store import SqliteMemoryStore  # noqa: E402
from vendorguard.utils.prompt_loader import PromptLoader  # noqa: E402

SAMPLES = Path(__file__).resolve().parents[3] / "data" / "samples"
Make = Callable[..., Settings]
Step = tuple[str, str, dict[str, Any]]


class ScriptedModel(Model):
    """A model that plays a fixed script: tool calls first, then a text answer."""

    def __init__(self, steps: list[Step]) -> None:
        self.steps = list(steps)
        self.calls = 0

    def update_config(self, **model_config: Any) -> None:
        return None

    def get_config(self) -> dict[str, Any]:
        return {"model_id": "scripted"}

    def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):  # type: ignore[no-untyped-def]
        raise NotImplementedError

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):  # type: ignore[no-untyped-def]
        self.calls += 1
        kind, name, payload = self.steps.pop(0)
        yield {"messageStart": {"role": "assistant"}}
        if kind == "tool":
            yield {
                "contentBlockStart": {
                    "start": {"toolUse": {"toolUseId": f"t{self.calls}", "name": name}}
                }
            }
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(payload)}}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "tool_use"}}
        elif kind == "boom":
            raise RuntimeError("model exploded")
        else:
            yield {"contentBlockStart": {"start": {}}}
            yield {"contentBlockDelta": {"delta": {"text": name}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn"}}
        yield {
            "metadata": {
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "metrics": {"latencyMs": 1},
            }
        }


@pytest.fixture
def world(
    settings_override: Make, tmp_path: Path
) -> tuple[Settings, SqliteMemoryStore, list[AssessmentResult]]:
    s = settings_override()
    store = SqliteMemoryStore(tmp_path / "h.db", s.memory.busy_timeout_s)
    year1 = run_assessment(s, "nimbara-hr", [SAMPLES / "nimbara-hr.txt"], memory=store)
    year2 = run_assessment(s, "nimbara-hr", [SAMPLES / "nimbara-hr-y2.txt"], memory=store)
    other = run_assessment(s, "quillfield", [SAMPLES / "quillfield.txt"], memory=store)
    return s, store, [year2, year1, other]


def _agent(
    s: Settings, store: SqliteMemoryStore, steps: list[Step], tmp: Path
) -> tuple[HarnessAgent, AuditLog, ScriptedModel]:
    audit = AuditLog(tmp / "audit.jsonl", "harness_test")
    model = ScriptedModel(steps)
    agent = HarnessAgent(
        model,
        PromptLoader(s.paths.prompts_dir, s.prompts),
        audit,
        store,
        s.harness,
        s.memory,
        s.reporting,
    )
    return agent, audit, model


def test_tool_using_answer_is_verified_and_cited(world, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    s, store, (y2, y1, _) = world
    steps: list[Step] = [
        ("tool", "list_runs", {}),
        ("tool", "compare_runs", {"newer_run_id": y2.run_id, "older_run_id": y1.run_id}),
        (
            "text",
            f"Since {y1.run_id}, OPS-02 is a new gap and IAM-04 is resolved in {y2.run_id}.",
            {},
        ),
    ]
    agent, audit, _ = _agent(s, store, steps, tmp_path)
    answer = agent.ask("nimbara-hr", "What changed?")
    assert answer.provider == "strands"
    assert set(answer.cited_run_ids) == {y1.run_id, y2.run_id}
    assert set(answer.cited_control_ids) == {"OPS-02", "IAM-04"}
    stages = [e.stage for e in audit.events()]
    assert stages.count("harness.tool") == 2 and "harness.fallback" not in stages


def test_invented_id_is_replaced_by_the_template(world, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    s, store, _ = world
    steps: list[Step] = [
        ("tool", "list_runs", {}),
        ("text", "Run run_deadbeef0000 is perfect.", {}),
    ]
    agent, audit, _ = _agent(s, store, steps, tmp_path)
    answer = agent.ask("nimbara-hr", "How is it?")
    assert "deadbeef" not in answer.text
    assert "harness.fallback" in [e.stage for e in audit.events()]


def test_answer_without_any_tool_call_is_not_trusted(world, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    s, store, _ = world
    agent, audit, _ = _agent(s, store, [("text", "Everything is fine.", {})], tmp_path)
    answer = agent.ask("nimbara-hr", "How is it?")
    assert answer.text != "Everything is fine."
    assert "harness.fallback" in [e.stage for e in audit.events()]


def test_tool_outside_the_allow_list_is_refused(world, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    s, store, _ = world
    steps: list[Step] = [("tool", "delete_everything", {}), ("text", "Done.", {})]
    agent, audit, _ = _agent(s, store, steps, tmp_path)
    agent.ask("nimbara-hr", "Delete it")
    stages = [e.stage for e in audit.events()]
    assert "harness.tool_refused" in stages and "harness.fallback" in stages


def test_tool_call_budget_is_enforced(world, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    s, store, _ = world
    tight = s.harness.model_copy(update={"max_tool_calls": 1})
    audit = AuditLog(tmp_path / "audit.jsonl", "harness_budget")
    model = ScriptedModel(
        [("tool", "list_runs", {}), ("tool", "list_runs", {}), ("text", "Two runs.", {})]
    )
    agent = HarnessAgent(
        model,
        PromptLoader(s.paths.prompts_dir, s.prompts),
        audit,
        store,
        tight,
        s.memory,
        s.reporting,
    )
    agent.ask("nimbara-hr", "List")
    stages = [e.stage for e in audit.events()]
    assert stages.count("harness.tool") == 1 and stages.count("harness.tool_refused") == 1


def test_a_failing_model_falls_back_instead_of_raising(world, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    s, store, _ = world
    agent, audit, _ = _agent(s, store, [("boom", "", {})], tmp_path)
    answer = agent.ask("nimbara-hr", "What changed?")
    assert answer.text
    assert "harness.fallback" in [e.stage for e in audit.events()]


def test_unknown_vendor_and_bad_questions(world, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    s, store, _ = world
    agent, _, model = _agent(s, store, [], tmp_path)
    assert "No assessments" in agent.ask("nobody", "Hello?").text
    assert model.calls == 0
    with pytest.raises(ConfigError):
        agent.ask("nimbara-hr", "   ")
    with pytest.raises(ConfigError):
        agent.ask("nimbara-hr", "x" * (s.memory.ask_max_question_chars + 1))


def test_tools_are_vendor_scoped_validated_and_capped(world) -> None:  # type: ignore[no-untyped-def]
    s, store, (y2, y1, other) = world
    box = ToolBox(store, "nimbara-hr", s.harness)
    list_runs, findings, compare = box.tools
    assert "error" in findings(run_id=other.run_id)  # another vendor's run
    assert "error" in findings(run_id="../etc/passwd")
    assert "error" in findings(run_id=y2.run_id, status="bogus")
    assert "error" in compare(newer_run_id=y2.run_id, older_run_id="run_missing")
    assert json.loads(list_runs())[0]["run_id"] == y2.run_id
    capped = ToolBox(
        store, "nimbara-hr", s.harness.model_copy(update={"max_tool_output_chars": 30})
    )
    assert capped.tools[0]().endswith("...[truncated]")


def test_answer_after_only_failed_tool_calls_is_not_trusted(world, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    s, store, _ = world
    steps: list[Step] = [
        (
            "tool",
            "compare_runs",
            {"newer_run_id": "run_guess0001", "older_run_id": "run_guess0002"},
        ),
        ("text", "I could not find those runs.", {}),
    ]
    agent, audit, _ = _agent(s, store, steps, tmp_path)
    answer = agent.ask("nimbara-hr", "What changed?")
    assert answer.text != "I could not find those runs."
    assert "harness.fallback" in [e.stage for e in audit.events()]


def test_latest_and_previous_stand_in_for_run_ids(world) -> None:  # type: ignore[no-untyped-def]
    s, store, (y2, y1, _) = world
    box = ToolBox(store, "nimbara-hr", s.harness)
    _, findings, compare = box.tools
    assert json.loads(findings())["run_id"] == y2.run_id  # default = latest
    assert json.loads(findings(run_id="previous"))["run_id"] == y1.run_id
    diff = json.loads(compare())  # default = latest against previous
    assert diff["new_gaps"] == ["OPS-02"]
    assert {y1.run_id, y2.run_id} <= box.seen_run_ids
    only_one = ToolBox(store, "quillfield", s.harness)
    assert "error" in only_one.tools[1](run_id="previous")


def test_alias_answer_with_no_arguments_is_accepted(world, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    s, store, (y2, y1, _) = world
    steps: list[Step] = [
        ("tool", "compare_runs", {}),
        ("text", f"OPS-02 is a new gap since {y1.run_id}; the latest run is {y2.run_id}.", {}),
    ]
    agent, audit, _ = _agent(s, store, steps, tmp_path)
    answer = agent.ask("nimbara-hr", "What changed?")
    assert "harness.fallback" not in [e.stage for e in audit.events()]
    assert set(answer.cited_run_ids) == {y1.run_id, y2.run_id}


def _box_after_compare(world):  # type: ignore[no-untyped-def]
    s, store, (y2, y1, _) = world
    box = ToolBox(store, "nimbara-hr", s.harness)
    box.tools[0]()
    box.tools[2]()
    return box, y2, y1


def test_verify_accepts_a_grounded_answer(world) -> None:  # type: ignore[no-untyped-def]
    from vendorguard.harness.verify import verify_answer

    box, y2, y1 = _box_after_compare(world)
    text = f"The score fell from 18.2 to 11.8, a drop of 6.4 points; OPS-02 is new in {y2.run_id}."
    assert verify_answer(text, box) == []


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("The risk score got worse by 6.4 points.", "worse but the risk score went down"),
        ("The score is now 99.9.", "number 99.9 is not in a tool result"),
        ("The control password policy is not met.", "states no fact"),
        ("OPS-77 is a new gap.", "ops-77 is not in the data"),
    ],
)
def test_verify_rejects_unsupported_answers(world, text: str, problem: str) -> None:  # type: ignore[no-untyped-def]
    from vendorguard.harness.verify import verify_answer

    box, _, _ = _box_after_compare(world)
    assert any(problem in p for p in verify_answer(text, box)), verify_answer(text, box)


def test_verify_rejects_better_when_the_score_went_up(world) -> None:  # type: ignore[no-untyped-def]
    from vendorguard.harness.verify import verify_answer

    s, store, (y2, y1, _) = world
    box = ToolBox(store, "nimbara-hr", s.harness)
    box.tools[2](newer_run_id=y1.run_id, older_run_id=y2.run_id)  # reversed: the score goes up
    assert any("better but the risk score went up" in p for p in verify_answer("It improved.", box))


def test_verify_checks_the_role_given_to_each_control(world) -> None:  # type: ignore[no-untyped-def]
    from vendorguard.harness.verify import verify_answer

    s, store, _ = world
    box = ToolBox(store, "nimbara-hr", s.harness)
    box.tools[0]()
    box.tools[2]()  # compare latest with previous: OPS-02 new; IAM-04, PEO-02, RES-03 resolved
    box.tools[1]()  # latest findings: statuses of every control
    live_answer = (  # a real answer of llama3.1:8b (see docs/evaluation/harness_live.json)
        "The changes between the two assessments include the resolution of three gaps "
        "(IAM-04, PEO-02, and RES-03) and the introduction of one new gap (OPS-02), "
        "resulting in a score decrease of 6.4 points."
    )
    assert verify_answer(live_answer, box) == []
    assert verify_answer("New gaps: OPS-02. Resolved gaps: IAM-04, PEO-02, RES-03.", box) == []
    swapped = verify_answer("IAM-04 is a new gap and OPS-02 was resolved.", box)
    assert any("iam-04 is called new" in p for p in swapped)
    assert any("ops-02 is called resolved" in p for p in swapped)
    gap = sorted(box.gaps - box.resolved_gaps - box.new_gaps)[0]
    assert any(f"{gap} is called met" in p for p in verify_answer(f"{gap.upper()} is met.", box))
    assert any("called gap" in p for p in verify_answer("DAT-01 is not met.", box)) or (
        "dat-01" in box.gaps
    )
