# Architecture

LLMs extract and draft. Python decides the flow and computes the scores (ADR-001, see [Decisions](DECISIONS.md)).

## Pipeline

One module, `pipeline/orchestrator.py`, wires the stages together. Both the CLI and the API call it.

```mermaid
flowchart LR
    DOC["Documents<br/>PDF, TXT, MD"] --> ING["Ingest<br/>load, clean, chunk"]
    ING --> RET["Hybrid retrieval<br/>BM25 + embeddings"]
    ING --> INT["Intake agent<br/>vendor profile"]
    INT --> INH["Inherent risk tier"]
    RET --> CAS["Per-control cascade<br/>25 controls"]
    CAS --> SCO["Scoring<br/>rules engine"]
    INH --> SCO
    SCO --> DIF["Re-assessment diff<br/>vs previous run"]
    DIF --> REP["Reporter agent<br/>+ summary guard"]
    REP --> OUT["Reports<br/>HTML, MD, JSON"]
    OUT --> MEM[("Memory store<br/>SQLite")]
```

| Stage | What happens |
|---|---|
| Ingest | Load (type, size, page and encoding checks), clean (Unicode normalisation, repeated headers removed, de-hyphenation), chunk (sentence-aware, with page numbers) |
| Retrieve | One retrieval per control: BM25 plus cosine similarity on embeddings, combined with weights from settings. If the embedder fails, all controls fall back to BM25 only and one audit event records it |
| Intake | One LLM call extracts services, data categories, hosting, certifications and subprocessors. Python turns the data categories into an inherent risk tier (low, medium, high) |
| Cascade | Per control, see below. Controls run on a thread pool and results are sorted by control ID |
| Scoring | Exact decimal arithmetic. Weights, points per status, bands and the inherent-risk multiplier come from settings |
| Diff | If the vendor has a stored earlier run, new gaps, resolved gaps and the score change are computed |
| Report | The Reporter writes a short summary from structured facts; HTML, Markdown and JSON reports are rendered |

## The per-control cascade

```mermaid
flowchart TD
    A["Control + top-k evidence chunks"] --> T{"Triage gate<br/>addressed?"}
    T -- "No, confident" --> NE["no_evidence<br/>no LLM call"]
    T -- "Yes or unsure" --> M["Mapper agent<br/>verbatim quotes"]
    M --> C{"Citation check<br/>quotes exist in source?"}
    C -- "Yes" --> V{"Verify gate<br/>evidence supports status?"}
    C -- "No" --> R["Reviewer agent<br/>wider evidence"]
    V -- "Yes, confident" --> OK["Accepted finding"]
    V -- "No or unsure" --> R
    R --> C2{"Citations valid and<br/>verify passes?"}
    C2 -- "Yes" --> OK
    C2 -- "No, after max rounds" --> H["needs_human_review"]
```

The model extracts quotes. Python derives the status from the quotes (ADR-017), reading the full source
sentence of each quote so that a clause cut out of "We do not encrypt ..." still reads as `not_met`.
A finding is accepted only if its quotes pass the citation check and the verify gate is confident.
The Reviewer runs at most `pipeline.max_review_rounds` rounds (1 in the shipped settings). A control
still in doubt becomes `needs_human_review`. Each gate decision is written to the audit log with its reason.

## Agents

| Agent | Job | Output |
|---|---|---|
| Intake | Extract vendor facts from the first chunks | `VendorProfile` |
| Mapper | Quote evidence for one control; status is derived from the quotes | `DraftFinding` |
| Reviewer | Second look at flagged findings, with extra evidence | revised `DraftFinding` |
| Reporter | Executive summary from structured facts only | text, checked by the summary guard |
| Ask | Answer questions about a vendor's stored history | `Answer` with cited run and control IDs |

Every agent shares one base class. It renders a versioned prompt from `prompts/`, calls the LLM with a JSON
schema, validates the output with Pydantic and writes exactly one audit event per call.

## Topology and boundaries

The topology is a **pipeline supervised by Python**: `pipeline/orchestrator.py` is the supervisor that owns
the flow, and the agents are workers that never call each other. Each agent has one job, a typed output
model and one audit event per call (table above). What an agent may touch:

| Agent | May read | May write | May call |
|---|---|---|---|
| Intake, Mapper, Reviewer, Reporter | The chunks the orchestrator hands over | Nothing (it returns a Pydantic model) | The LLM, through the cache and budget guard |
| Ask | Stored results of one vendor | Nothing | The LLM |
| Harness (Strands) | Stored results of one vendor, through three read-only tools | Nothing | The LLM and the allow-listed tools, up to `harness.max_tool_calls` |

Writing happens only in Python: the orchestrator writes the run folder and the memory store, the override
flow writes analyst decisions. Safety limits are in code: a cost and call budget per run, a tool allow-list
and call budget for the harness, citation and summary guards, and `needs_human_review` as the fail-safe
status. Agents talk through Pydantic models (`models/`), never free text.

## LangGraph workflow (optional)

`vg graph run` runs the same agents and cascade as an explicit LangGraph `StateGraph`. It is a second front
end, not a replacement (ADR-022); the orchestrator stays the default.

```mermaid
flowchart LR
    S(("start")) --> P["prepare<br/>intake + inherent risk"]
    P --> A["assess_next<br/>one control per step"]
    A -- "controls pending" --> A
    A -- "none left" --> T["triage<br/>list unsettled controls"]
    T -- "unsettled" --> H["human_review<br/>PAUSE before this node"]
    T -- "all settled" --> F["finalize<br/>score, summary, reports, memory"]
    H --> F
    F --> E(("end"))
```

- **State.** `graph/state.py` is a `TypedDict` of plain JSON data (pending control IDs, findings, overrides).
  Providers and retrieval evidence live in `GraphRuntime`, which is rebuilt on resume.
- **Checkpoints.** A SQLite checkpointer (`graph.checkpoint_path`) saves the state after every step; the
  thread ID is the run ID. A crash or a pause is resumed from the last step. On resume the documents must
  hash the same as at the start, the checkpointed findings must match the audit log's finding hashes, and
  the resume holds the run's lock.
- **Human in the loop.** The graph is compiled with `interrupt_before=["human_review"]`. If the cascade could
  not settle a control, the run pauses; `vg graph resume RUN --override IAM-02=met --reason ... --analyst ...`
  applies the overrides (each one audited) and finishes the run.
- **Limits.** `graph.recursion_limit` stops a runaway graph; the loop ends when no control is pending.
- **Observability.** `graph.stream(..., stream_mode="updates")` prints one line per step.
- **Same result.** On the mock LLM the findings, score and summary equal the pipeline's (tested).

## Strands harness (optional)

`vg harness ask VENDOR "question"` answers with a Strands `Agent` that has three read-only tools
(`list_runs`, `get_run_findings`, `compare_runs`), all bound to one vendor. Run arguments are optional and accept
`latest` and `previous`, so the model never has to know an ID in advance. Phases: the prompt
(`prompts/harness.v2.md`) asks the model to plan and execute with tools; hooks enforce the allow-list and the
call budget and write an audit event per call (`harness.tool`, `harness.tool_refused`); Python then VERIFIES
the answer (`harness/verify.py`): it must rest on at least one tool call that returned data, every ID and every
number it writes must be in a tool result, it must state at least one such fact, and its wording must not
contradict the sign of a score change (a lower risk score is not "worse"), and the role it gives a control
("resolved", "new gap", "not met", "met") must match what the tools said about that control. Otherwise, and on any failure, the
template answer is used and `harness.fallback` is audited. It runs on Ollama only and is not part of the
evaluation.

**Measured on the stored nimbara-hr history, three questions, one run each** (`docs/evaluation/harness_live.json`):

| Model and checks | Tool use | Result |
|---|---|---|
| `qwen2.5:3b` | Failed: invented run IDs, copied the placeholder text of the tool description | Every answer came from the template |
| `llama3.1:8b`, checks on IDs only | Worked: one correct call per question | 1 of 3 answers right; 2 wrong answers were accepted (an invented control name, and "worse" for a score that fell from 18.2 to 11.8) |
| `llama3.1:8b`, full checks | Worked | The model's answer was accepted for 1 question; the 2 wrong answers were rejected and replaced by the correct template answers |

So a stronger model does call the tools correctly, but it still states wrong things in plain words; the checks
are what keep those out. They cover IDs, numbers, direction and the role of each control, not every
sentence: a wrong sentence about something the tools did not report on, or a role word the checks do not
know, would still pass. Three questions and one model
are a small sample.

## Decision layer

Two gates (triage and verify) use a pluggable decider. Choose it with `decision.provider`.

| Decider | What it is |
|---|---|
| `rule` (default) | Keyword and retrieval-score rules; no model call, $0 |
| `llm_judge` | An LLM answers the gate question with a label and a confidence |
| `jev` | A hosted decision model reached through an API (opt-in, paid, needs a key) |
| `mock` | The rules under another name, for tests |

If the `jev` decider is unavailable, or an LLM judge fails, a fallback wrapper switches to the rule decider
and writes an audit event, so a run does not stop. The thresholds `triage_threshold` and `verify_threshold`
are applied by the cascade, not by the decider. See ADR-004 and ADR-016 in [Decisions](DECISIONS.md).

## Determinism

| Level | Mechanism |
|---|---|
| Pure code | Rules engine, citation checks, diff and rendering use stable sorting (ties broken by ID) and canonical JSON |
| Cache | Every model call goes through a record/replay cache keyed by provider, model, purpose, rendered messages, schema, generation parameters and hints |
| Model settings | Temperature 0, fixed seed, JSON-schema output, Pydantic validation, bounded repair attempts |
| Run identity | `run_id` is a hash of the vendor, the input document hashes and the config fingerprint (`pipeline.deterministic_run_ids`). The same documents with the same settings give the same ID |

Cache modes are `off`, `read_write` and `read_only`. In `read_only` (replay) a miss raises an error that
tells you to re-record, and the model is never called. CI replays committed cassettes this way.

A real model is not repeatable on its own. In the measured runs, with the cache off, two identical runs
did not give identical results; see [Evaluation](EVALUATION.md) for the numbers. Exact repeatability comes
from the cache.

## Untrusted documents

Vendor documents are untrusted input.

- Prompts wrap document text in `<document>` tags and tell the model to ignore instructions inside them.
- Every quote the model returns is checked against the source chunk text after Unicode normalisation. An
  exact match passes. A near match above `citation_min_similarity` is replaced by the source text. Anything
  else is invalid.
- A finding with no valid quote is not accepted as `met` or `partial` (`verification.require_citation_for`).
- The summary guard rejects an executive summary that contains a number or control ID not found in the facts,
  and the template summary is used instead. The Ask guard does the same for run and control IDs.
- One sample vendor contains an injected instruction as a regression test.

## Providers and the factory

Code depends on Protocols in `interfaces/` (LLM client, embedder, decider, cache backend, memory store, memory
assistant). Concrete classes are created only in `factory.py`, through registries keyed by the names that
appear in `config/settings.yaml`.

| Kind | Registered implementations |
|---|---|
| LLM (`llm.provider`) | `ollama`, `openai`, `groq`, `openai_compat`, `mock` |
| Embeddings (`embeddings.provider`) | `ollama`, `none` |
| Decider (`decision.provider`) | `rule`, `llm_judge`, `jev`, `mock` |
| Cache (`cache.backend`) | `sqlite`, `jsonl` |
| Memory (`memory.provider`) | `sqlite` |

The LLM is nested as a cache around a budget guard around the client, so only real calls are checked and
paid, and replays still work after the budget is spent. The budget guard enforces `cost.max_llm_calls_per_run`
and `cost.max_usd_per_run`. Local models run through Ollama and cost $0.

## Memory and re-assessment

The SQLite memory store keeps each finished result (canonical JSON as the source of truth), vendors, findings
and overrides. When a vendor already has a stored run, the orchestrator compares the new findings with the
newest earlier run and records new gaps, resolved gaps, every status change and the score delta. The diff
appears in the reports and in the `result.json`. `vg ask` and `POST /v1/vendors/{id}/ask` answer from this
history. The Ask agent is told only facts; a guard rejects answers that cite IDs that do not exist or that
write IDs without citing them, and a fixed template answer is used instead (ADR-018).

Letta, the stateful-agent memory named in the early design, is not built (ADR-019).

## Analyst override

An override replaces a control's effective status and keeps the system's own status in the finding. The score is
recomputed, the summary is rebuilt from the template (no model call, so the numbers stay true) and the reports
are rewritten. The override reason and analyst go in the result; the audit log records an
`analyst_override` event with hashes only.

## Audit log and run manifest

Each run writes a folder with these files (see [CLI](cli.md#run-folder)):

| File | Content |
|---|---|
| `audit.jsonl` | One JSON line per event, in order: stage, actor, SHA-256 of input and output, tokens, cost, latency, cached flag, control ID and decision. Texts of documents are not stored |
| `manifest.json` | Status, config fingerprint, prompt hashes, providers and models, input document hashes, git SHA, result hash |
| `result.json` | The full `AssessmentResult` |

The result hash covers the result without timestamps, cost and manifest path, so two runs of the same inputs
can be compared. Logs redact every configured secret. The API exposes counters and timings at `/metrics`
(Prometheus text format).
