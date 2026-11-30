"""Build the Strands model from settings and answer one question (used by ``vg harness ask``)."""

from strands.models import Model

from vendorguard.config import Settings
from vendorguard.errors import ConfigError
from vendorguard.harness.agent import HarnessAgent
from vendorguard.interfaces.memory import MemoryStore
from vendorguard.models.run import Answer
from vendorguard.observability.audit_log import AuditLog
from vendorguard.pipeline.ask_service import ASK_ID_CHARS
from vendorguard.utils.hashing import hash_obj
from vendorguard.utils.prompt_loader import PromptLoader
from vendorguard.utils.timeutil import utcnow


def build_model(settings: Settings) -> Model:
    """The Strands model for the configured LLM. Only the local Ollama profile is wired: the
    harness is a free, local option (hosted profiles belong to the main pipeline)."""
    llm = settings.llm
    if llm.provider != "ollama":
        raise ConfigError("the harness runs on Ollama: set llm.provider to ollama")
    from strands.models.ollama import OllamaModel

    return OllamaModel(
        host=llm.base_url,
        model_id=llm.model,
        temperature=llm.temperature,
        max_tokens=llm.max_output_tokens,
        options={"seed": llm.seed},
    )


def answer_with_harness(
    settings: Settings,
    memory: MemoryStore,
    vendor_id: str,
    question: str,
    model: Model | None = None,
) -> Answer:
    """Answer through the Strands agent; one audit file per question under ``state_dir/harness``.

    ``model`` is injectable for tests; the memory store is the caller's and is not closed.
    """
    trace = (
        "harness_"
        + hash_obj({"v": vendor_id, "q": question, "at": utcnow().isoformat()})[:ASK_ID_CHARS]
    )
    agent = HarnessAgent(
        model or build_model(settings),
        PromptLoader(settings.paths.prompts_dir, settings.prompts),
        AuditLog(settings.paths.state_dir / "harness" / f"{trace}.jsonl", trace),
        memory,
        settings.harness,
        settings.memory,
        settings.reporting,
    )
    return agent.ask(vendor_id, question)


__all__ = ["answer_with_harness", "build_model"]
