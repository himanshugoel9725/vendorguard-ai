#!/usr/bin/env python3
"""Compare the size of every prompt version: words, characters and real model tokens.

    python scripts/prompt_tokens.py [--control IAM-02] [--sample quillfield] [--out FILE]

* Every file ``prompts/<name>.v<N>.md`` is measured as written (words, characters).
* The mapper and reviewer versions are also RENDERED with the same real evidence (the top-k chunks
  of one control from a synthetic sample, BM25) and sent to the local Ollama model with
  ``num_predict: 1``. Ollama's ``prompt_eval_count`` is the model's own prompt token count, the
  number that is billed on a hosted model. A one-word request between measurements keeps the
  model's prompt cache from lowering the next count. If Ollama is not reachable the token column
  is left empty (nothing is estimated).
Settings (model, URL, top-k, versions, paths) come from config/settings.yaml.
"""

import argparse
import json
import re
from pathlib import Path
from typing import Any

import httpx

from vendorguard.config import Settings, load_settings
from vendorguard.controls.loader import load_controls
from vendorguard.ingest.chunker import chunk_document
from vendorguard.ingest.loader import load_document
from vendorguard.ingest.text_cleaner import clean_document
from vendorguard.models.evidence import DraftCitation
from vendorguard.models.finding import DraftFinding, DraftStatus
from vendorguard.retrieval.hybrid import HybridRetriever
from vendorguard.retrieval.tokenizer import Tokenizer
from vendorguard.utils.prompt_loader import PromptLoader

FILE = re.compile(r"^(?P<name>[a-z_]+)\.(?P<version>v\d+)\.md$")
FLAGS = ["a quote is not in the documents", "the evidence does not support the status"]


def versions(prompts_dir: Path) -> dict[str, list[str]]:
    """Prompt name -> its versions, oldest first."""
    found: dict[str, list[str]] = {}
    for f in sorted(prompts_dir.glob("*.md")):
        m = FILE.match(f.name)
        if m:
            found.setdefault(m["name"], []).append(m["version"])
    return {k: sorted(v, key=lambda x: int(x[1:])) for k, v in found.items()}


def _variables(settings: Settings, control_id: str, sample: str) -> dict[str, Any]:
    """The variables the mapper and reviewer receive, built from real evidence."""
    controls = load_controls(settings.paths.controls_file)
    control = next(c for c in controls.controls if c.id == control_id)
    doc = clean_document(
        load_document(settings.paths.samples_dir / f"{sample}.pdf", settings.ingest),
        settings.ingest,
    )
    chunks = chunk_document(doc, settings.chunking)
    rules = settings.decision.rule
    k = settings.retrieval.top_k + settings.pipeline.review_extra_chunks
    hits = HybridRetriever(
        chunks, Tokenizer(settings.retrieval.stop_words), None, settings.retrieval
    ).for_control(control, k)
    top = sorted((h.chunk for h in hits[: settings.retrieval.top_k]), key=lambda c: c.chunk_id)
    wide = sorted((h.chunk for h in hits), key=lambda c: c.chunk_id)
    first = top[0]
    draft = DraftFinding(
        status=DraftStatus.PARTIAL,
        citations=[DraftCitation(chunk_id=first.chunk_id, quote=first.text[:120])],
        rationale="The text addresses the topic only in part.",
    )
    common = {
        "control": control,
        "max_citations": 3,
        "max_quote_chars": settings.verification.max_quote_chars,
        "max_rationale_words": 60,
        "negative_phrases": rules.negative_signal_phrases,
        "partial_phrases": rules.partial_signal_phrases,
    }
    return {
        "mapper": {**common, "chunks": top},
        "reviewer": {**common, "chunks": wide, "draft": draft, "flags": FLAGS},
    }


def _ollama(settings: Settings, messages: list[dict[str, str]]) -> int | None:
    body = {
        "model": settings.llm.model,
        "messages": messages,
        "stream": False,
        "options": {"num_predict": 1, "temperature": 0, "seed": settings.llm.seed},
    }
    url = f"{settings.llm.base_url.rstrip('/')}/api/chat"
    try:
        r = httpx.post(url, json=body, timeout=settings.llm.timeout_s)
        r.raise_for_status()
        return int(r.json()["prompt_eval_count"])
    except (httpx.HTTPError, KeyError, ValueError):
        return None


def measure(settings: Settings, control_id: str, sample: str) -> dict[str, Any]:
    """Sizes of every version; rendered token counts for the mapper and reviewer."""
    variables = _variables(settings, control_id, sample)
    ping = [{"role": "user", "content": "Say ok."}]
    out: dict[str, Any] = {}
    for name, vs in versions(settings.paths.prompts_dir).items():
        out[name] = []
        for v in vs:
            text = (settings.paths.prompts_dir / f"{name}.{v}.md").read_text(encoding="utf-8")
            row: dict[str, Any] = {
                "version": v,
                "active": getattr(settings.prompts, name, None) == v,
                "words": len(text.split()),
                "chars": len(text),
            }
            if name in variables:
                loader = PromptLoader(
                    settings.paths.prompts_dir, settings.prompts.model_copy(update={name: v})
                )
                msgs = loader.render(name, **variables[name]).messages
                payload = [{"role": m.role, "content": m.content} for m in msgs]
                _ollama(settings, ping)  # reset the model's prompt cache
                row["rendered_chars"] = sum(len(m["content"]) for m in payload)
                row["prompt_tokens"] = _ollama(settings, payload)
            out[name].append(row)
    return {
        "model": settings.llm.model,
        "control": control_id,
        "sample": sample,
        "top_k": settings.retrieval.top_k,
        "prompts": out,
    }


def main() -> None:
    """Measure and write the JSON file."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--control", default="IAM-02")
    ap.add_argument("--sample", default="quillfield")
    ap.add_argument("--out", type=Path, default=Path("docs/evaluation/prompt_tokens.json"))
    a = ap.parse_args()
    result = measure(load_settings(env_file=None), a.control, a.sample)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    for name, rows in result["prompts"].items():
        for r in rows:
            tok = r.get("prompt_tokens", "-")
            star = "*" if r["active"] else " "
            print(f"{name:9s} {r['version']}{star} words={r['words']:4d} tokens={tok}")


if __name__ == "__main__":
    main()
