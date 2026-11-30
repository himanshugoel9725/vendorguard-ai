"""The Strands harness agent: plan -> execute (tools) -> verify, with a deterministic fallback."""

import logging
from typing import Any

from strands import Agent
from strands.models import Model

from vendorguard.agents.ask import NO_RUNS, _run_data, clean_question
from vendorguard.config_models.core import HarnessSettings, ReportingSettings
from vendorguard.config_models.providers import MemorySettings
from vendorguard.errors import ConfigError
from vendorguard.harness.hooks import GuardrailHooks
from vendorguard.harness.tools import ToolBox
from vendorguard.interfaces.audit import AuditSink
from vendorguard.interfaces.memory import MemoryStore
from vendorguard.models.outputs import AskOutput
from vendorguard.models.run import Answer, AssessmentResult
from vendorguard.reporting.fallback_answer import fallback_answer
from vendorguard.utils.hashing import hash_obj
from vendorguard.utils.prompt_loader import PromptLoader
from vendorguard.verification.answer_guard import CONTROL_ID, RUN_ID, check_answer
from vendorguard.verification.text_normalize import normalize_text

log = logging.getLogger(__name__)
PROVIDER = "strands"


class HarnessAgent:
    """Answers one question about one vendor with a Strands ``Agent`` that calls read-only tools.

    PLAN and EXECUTE happen inside the model loop (the prompt asks for both; the hooks enforce the
    tool allow-list and budget and write one audit event per tool call). VERIFY is Python: the
    answer must rest on at least one tool call, and every run or control ID it writes must have
    been returned by a tool. Otherwise, and on any agent failure, the deterministic template
    answers (the same fail-safe as the Ask agent) and an ``harness.fallback`` event is written.
    """

    def __init__(
        self,
        model: Model,
        prompts: PromptLoader,
        audit: AuditSink,
        memory: MemoryStore,
        harness: HarnessSettings,
        memory_settings: MemorySettings,
        reporting: ReportingSettings,
    ) -> None:
        self._model = model
        self._prompts = prompts
        self._audit = audit
        self._memory = memory
        self._harness = harness
        self._history = memory_settings.ask_max_history_runs
        self._max_chars = memory_settings.ask_max_question_chars
        self._max_words = reporting.summary_max_words

    def ask(self, vendor_id: str, question: str) -> Answer:
        """Answer ``question`` about ``vendor_id``; never raises for a model or tool failure."""
        question = clean_question(question)
        if not question:
            raise ConfigError("the question must not be empty")
        if len(question) > self._max_chars:
            raise ConfigError(f"the question is longer than {self._max_chars} characters")
        summaries = self._memory.list_assessments(vendor_id)[: self._history]
        results = [r for s in summaries if (r := self._memory.get_assessment(s.run_id))]
        if not results:
            return self._answer(AskOutput(text=NO_RUNS, cited_run_ids=[], cited_control_ids=[]))
        box = ToolBox(self._memory, vendor_id, self._harness)
        hooks = GuardrailHooks(self._harness, self._audit)
        rendered = self._prompts.render(
            "harness", max_words=self._max_words, question=question
        ).messages
        try:
            agent = Agent(
                model=self._model,
                tools=box.tools,
                system_prompt=rendered[0].content,
                hooks=[hooks],
                callback_handler=None,
            )
            text = str(agent(rendered[1].content)).strip()
        except Exception as exc:  # the harness must fail safe, whatever the framework raised
            return self._fallback(question, results, [type(exc).__name__])
        problems = self._verify(text, box, hooks)
        return (
            self._fallback(question, results, problems) if problems else self._grounded(text, box)
        )

    def _verify(self, text: str, box: ToolBox, hooks: GuardrailHooks) -> list[str]:
        """VERIFY phase: grounded in tool results, and no ID the tools did not show."""
        if not text:
            return ["empty answer"]
        if hooks.calls == 0:
            return ["no tool was called"]
        if box.data_calls == 0:
            return ["no tool returned data"]
        norm = normalize_text(text)
        runs = {r for r in RUN_ID.findall(norm)}
        controls = set(CONTROL_ID.findall(RUN_ID.sub(" ", norm)))
        out = AskOutput(text=text, cited_run_ids=sorted(runs), cited_control_ids=sorted(controls))
        return check_answer(out, box.seen_run_ids, box.seen_control_ids)

    def _grounded(self, text: str, box: ToolBox) -> Answer:
        norm = normalize_text(text)
        runs = {r for r in box.seen_run_ids if r.casefold() in norm}
        controls = {c for c in box.seen_control_ids if c.casefold() in norm}
        return self._answer(
            AskOutput(text=text, cited_run_ids=sorted(runs), cited_control_ids=sorted(controls))
        )

    def _answer(self, out: AskOutput) -> Answer:
        return Answer(
            text=out.text,
            cited_run_ids=sorted(out.cited_run_ids),
            cited_control_ids=sorted(c.upper() for c in out.cited_control_ids),
            provider=PROVIDER,
        )

    def _fallback(
        self, question: str, results: list[AssessmentResult], problems: list[str]
    ) -> Answer:
        log.warning(
            "the harness answer was replaced by the template (%d problem(s))", len(problems)
        )
        data: list[dict[str, Any]] = _run_data(results)
        self._audit.record(
            stage="harness.fallback",
            actor="python/fallback_answer",
            input_hash=hash_obj({"question": question}),
            output_hash=hash_obj(problems),
            tokens_in=0,
            tokens_out=0,
            usd=0.0,
            latency_ms=0.0,
            cached=False,
        )
        runs = [{k: d[k] for k in ("run_id", "overall", "band", "findings")} for d in data]
        return self._answer(AskOutput.model_validate(fallback_answer(question, runs)))


__all__ = ["HarnessAgent"]
