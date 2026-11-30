"""Guardrail and observability hooks for the Strands agent (budget, allow-list, audit trail)."""

from strands.hooks import AfterToolCallEvent, BeforeToolCallEvent, HookProvider, HookRegistry

from vendorguard.config_models.core import HarnessSettings
from vendorguard.interfaces.audit import AuditSink
from vendorguard.utils.hashing import hash_obj
from vendorguard.utils.timeutil import monotonic_s


class GuardrailHooks(HookProvider):
    """Before a tool call: enforce the allow-list and the call budget (the call is cancelled with
    a message the model can read). After it: one audit event per call, so a run can be traced."""

    def __init__(self, settings: HarnessSettings, audit: AuditSink) -> None:
        self._allowed = set(settings.allowed_tools)
        self._budget = settings.max_tool_calls
        self._audit = audit
        self.calls = 0
        self.cancelled = 0
        self._started: dict[str, float] = {}

    def register_hooks(self, registry: HookRegistry, **kwargs: object) -> None:
        """Subscribe to the tool events."""
        registry.add_callback(BeforeToolCallEvent, self._before)
        registry.add_callback(AfterToolCallEvent, self._after)

    def _before(self, event: BeforeToolCallEvent) -> None:
        name = str(event.tool_use["name"])
        self._started[str(event.tool_use["toolUseId"])] = monotonic_s()
        if name not in self._allowed:
            event.cancel_tool = f"tool '{name}' is not allowed"
        elif self.calls >= self._budget:
            event.cancel_tool = "the tool-call budget for this question is used up"
        if event.cancel_tool:
            self.cancelled += 1
        else:
            self.calls += 1

    def _after(self, event: AfterToolCallEvent) -> None:
        started = self._started.pop(str(event.tool_use["toolUseId"]), monotonic_s())
        failed = event.cancel_message is not None or isinstance(event.result, Exception)
        self._audit.record(
            stage="harness.tool" if not failed else "harness.tool_refused",
            actor=f"strands/{event.tool_use['name']}",
            input_hash=hash_obj(event.tool_use["input"]),
            output_hash=hash_obj(str(event.result)),
            tokens_in=0,
            tokens_out=0,
            usd=0.0,
            latency_ms=(monotonic_s() - started) * 1000,
            cached=False,
        )


__all__ = ["GuardrailHooks"]
