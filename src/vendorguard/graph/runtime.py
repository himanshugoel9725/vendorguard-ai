"""GraphRuntime: the non-serialisable half of a graph run (providers, agents, evidence)."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from vendorguard.config import Settings
from vendorguard.errors import ConfigError
from vendorguard.factory import DeciderDeps, Providers, build_decider, build_providers
from vendorguard.ingest.chunker import chunk_document
from vendorguard.interfaces.memory import MemoryStore
from vendorguard.models.control import ControlSet
from vendorguard.models.evidence import Chunk
from vendorguard.models.run import ManifestInput, RunManifest
from vendorguard.observability.audit_log import AuditLog
from vendorguard.observability.metrics import Metrics
from vendorguard.observability.run_manifest import (
    current_git_sha,
    read_manifest,
    start_manifest,
    write_manifest,
)
from vendorguard.pipeline.context import RunContext
from vendorguard.pipeline.orchestrator import (
    PROMPT_AGENTS,
    _context,
    _llm_model,
    _load_documents,
    _providers_label,
    _select_controls,
)
from vendorguard.pipeline.retrieval_plan import ControlEvidence, plan_evidence
from vendorguard.pipeline.run_folder import AUDIT_FILE, MANIFEST_FILE, prepare_run_dir
from vendorguard.pipeline.run_index import RUN_ID_PATTERN, VENDOR_ID_PATTERN
from vendorguard.utils.ids import make_run_id
from vendorguard.utils.prompt_loader import PromptLoader


@dataclass
class GraphRuntime:
    """Built once per process for one run; closed with ``close()``."""

    ctx: RunContext
    controls: ControlSet
    chunks: list[Chunk]
    manifest: RunManifest
    memory: MemoryStore | None
    metrics: Metrics | None
    providers: Providers
    _evidence: dict[str, ControlEvidence] | None = None

    @property
    def evidence(self) -> dict[str, ControlEvidence]:
        """Retrieval per control, computed on first use (deterministic, so rebuilt on resume)."""
        if self._evidence is None:
            c = self.ctx
            self._evidence = plan_evidence(
                self.chunks, self.controls, c.embedder, c.settings, c.audit
            )
        return self._evidence

    def close(self) -> None:
        """Close the decider and the providers built for this run."""
        close = getattr(self.ctx.decider, "close", None)
        if callable(close):
            close()
        self.providers.close()


def open_runtime(
    settings: Settings,
    vendor_id: str,
    doc_paths: Sequence[Path],
    *,
    memory: MemoryStore | None = None,
    metrics: Metrics | None = None,
    resume_run_id: str | None = None,
) -> GraphRuntime:
    """Validate the input, load the documents and build every collaborator.

    A new run gets a fresh run folder and manifest; ``resume_run_id`` reopens an existing folder
    (audit log appended, manifest read) so a paused run continues where it stopped.
    """
    if not VENDOR_ID_PATTERN.match(vendor_id):
        raise ConfigError("vendor_id: 1-64 letters, digits, '.', '_' or '-'")
    if resume_run_id is not None and not RUN_ID_PATTERN.match(resume_run_id):
        raise ConfigError(f"'{resume_run_id}' is not a valid run id")
    if not doc_paths:
        raise ConfigError("at least one document is required")
    chosen = _select_controls(settings, None)
    docs = _load_documents(doc_paths, settings)
    chunks = sorted(
        (c for d in docs for c in chunk_document(d, settings.chunking)), key=lambda c: c.chunk_id
    )
    if not chunks:
        raise ConfigError("the documents contain no text")
    prompts = PromptLoader(settings.paths.prompts_dir, settings.prompts)
    rid = resume_run_id or make_run_id(
        vendor_id,
        [d.sha256 for d in docs],
        settings.fingerprint(),
        deterministic=settings.pipeline.deterministic_run_ids,
    )
    if resume_run_id:
        run_dir = settings.paths.runs_dir / rid
        manifest = read_manifest(run_dir / MANIFEST_FILE)
        if {d.sha256 for d in docs} != {i.sha256 for i in manifest.inputs}:
            raise ConfigError(
                f"the documents of run '{rid}' changed since it was paused: "
                "resuming would mix old findings with new text"
            )
    else:
        manifest = start_manifest(
            rid,
            settings,
            controls_version=chosen.version,
            prompt_hashes={n: prompts.load(n).prompt_hash for n in PROMPT_AGENTS},
            providers=_providers_label(settings, _llm_model(settings)),
            inputs=[
                ManifestInput(filename=d.filename, sha256=d.sha256, pages=len(d.pages))
                for d in docs
            ],
            git_sha=current_git_sha(Path.cwd(), settings.observability.git_timeout_s),
        )
        run_dir = prepare_run_dir(settings.paths.runs_dir, rid)
        write_manifest(run_dir / MANIFEST_FILE, manifest)
    audit = AuditLog(run_dir / AUDIT_FILE, rid, on_event=metrics.observe_event if metrics else None)
    prov = build_providers(settings)
    decider = build_decider(settings, DeciderDeps(prov.llm, prompts, audit, prov.tracker))
    ctx = _context(settings, rid, run_dir, audit, prov, prompts, decider)
    return GraphRuntime(ctx, chosen, chunks, manifest, memory, metrics, prov)


__all__ = ["GraphRuntime", "open_runtime"]
