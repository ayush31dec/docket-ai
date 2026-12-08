# Docket AI

**An agentic accounts-payable cross-check for an Indian FMCG distributor.**
Suppliers send messy paperwork. Docket AI reads it, matches it against purchase orders and goods receipts, and routes only the genuine exceptions to a human, with an AI-drafted fix.

> **Design principle: code decides the route and the money. The agent explains, and it can only tighten a decision, never loosen it.**

---

## The problem (and why it's a good forward-deployed problem)

A distributor receives, per shipment, an invoice, packing list, lorry receipt, e-way bill, quality certificate, and sometimes credit/debit notes. They arrive as digital PDFs, scans, phone photos, spreadsheets and government e-invoice JSON, and one scanned file can hold several papers. An AP clerk checks price, quantity, GST, e-way value, certificate presence, shelf life and duplicates by hand.

What makes it hard is what makes real customer deployments hard:

- **Messy, heterogeneous inputs.** Bundles, scans, mixed formats.
- **Money is on the line.** A wrong auto-approval is a financial loss, so the LLM can't be the decision-maker.
- **Approvals have a real org structure.** Above ₹500,000 only a finance manager may approve.
- **Cost and reliability matter.** Workers die, APIs rate-limit, and batches are big.

Demo data: a fictional distributor ("Kaveri Distributors"), 51 papers across 10 shipments, with seeded problems (price drift, short deliveries, GST mismatches, duplicate invoices, missing certificates). See [demo-data/README.md](demo-data/README.md).

---

## Concepts showcased

| Concept | Where | Why it's there |
|---|---|---|
| **Multi-agent orchestration** | [app/agents/agents.py](app/agents/agents.py) | Classifier, extractors, reconciler, supervisor and exception resolver. The supervisor calls the reconciler as a tool (sub-agent-as-tool). |
| **Tool use** | [app/agents/tools/](app/agents/tools) | Read-only tools (PO/GRN lookup, supplier history, match engine, HSN, GSTIN check). Write tools exist only on the exception agent. |
| **Structured output** | [app/schemas.py](app/schemas.py) | Every agent returns a Pydantic schema via LangChain `ToolStrategy`. No free-text parsing. |
| **Retrieval over past cases (pgvector)** | `similar_cases` tool | Embeds past findings and resolutions, so the agent can say "we handled this for this supplier before". Falls back to supplier + issue-code matching if embeddings fail. |
| **Human-in-the-loop interrupt/resume** | [app/agents/middleware/](app/agents/middleware), `resume_pack` | The graph pauses on `propose_fix` and `draft_supplier_email` for approve, edit or reject, and can resume hours later on any worker. |
| **Durable agent memory / checkpointing** | LangGraph `PostgresSaver`, thread `pack-{id}` | Approvals survive restarts and deploys. |
| **Guardrail middleware stack** | [app/agents/middleware/stack.py](app/agents/middleware/stack.py) | PII masking, prompt-injection guard, call limits, retry, model fallback, rate limit, cost ledger, confidence gate. |
| **Deterministic rules engine** | [app/rules/](app/rules) | Match engine, validation, GSTIN checksum. The money and the route are computed in code. |
| **Model tiering + escalation ladder** | [app/agents/llm.py](app/agents/llm.py) | Small model first, validate, one strong-model re-read with the failures as feedback, then a human. |
| **Cheap-first ingestion** | [app/ingestion/readers.py](app/ingestion/readers.py), [app/agents/vision.py](app/agents/vision.py) | Free text layer first. A vision model is used only for scanned pages. Gov JSON needs no model. |
| **Prompt-injection defence** | `InjectionGuardMiddleware`, `COMMON_RULES` | Documents are untrusted input. An injection flag forces `human_review`. |
| **Idempotency and exactly-once effects** | [app/services/pipeline.py](app/services/pipeline.py) | Content-hash dedupe, atomic claims with leases, a reaper, and a unique `invoice_key` on exports. |
| **Priority queues + shared rate limiting** | [app/workers/](app/workers) | `urgent`/`normal`/`bulk` queues per worker pool, and a Redis token bucket shared by all workers. |
| **Cost + quality telemetry** | [app/services/quality.py](app/services/quality.py) | A per-call LLM ledger, `/stats` (automation rate, cost per document, cost by agent). |
| **Role-based approval** | `record_decisions` in the pipeline | The ₹500k rule is enforced in code, not in a prompt. |
| **Provider-agnostic LLM layer + fake model** | [app/agents/llm.py](app/agents/llm.py) | Gemini by default, OpenAI optional, and a scripted `fake` provider for tests. |
| **Full-stack delivery** | [web/](web) | React 19 + TypeScript review UI behind a small proxy that allow-lists API paths. |

---

## Architecture

### Pipeline

```mermaid
flowchart LR
  U[Upload batch<br/>priority: urgent/normal/bulk] --> R[read_document<br/>text first, vision for scans]
  R --> C[Classifier agent<br/>split bundles into papers]
  C --> X[Extractor agents<br/>one per doc type]
  X --> V[Validation<br/>code]
  V --> G[Group into packs<br/>union-find on shared keys]
  G --> M[Match engine<br/>code: PO + GRN + tolerances]
  M -->|auto_approve| OK[Auto-approved]
  M -->|not clean| S[Supervisor agent<br/>calls Reconciler as a tool]
  S -->|investigate| E[Exception agent<br/>proposes fix + supplier email]
  S -->|human_review| H
  E --> H[Human approves / edits / rejects<br/>role-checked]
  H -->|resume| E
  H --> EX[Export<br/>code only]
  OK --> EX
```

### Components

```mermaid
flowchart TB
  Web[React UI :8081] --> Proxy[Starlette proxy<br/>allow-listed paths + identity headers]
  Proxy --> API[FastAPI :8014]
  API --> PG[(Postgres 16 + pgvector<br/>data, LLM cache, cost ledger,<br/>LangGraph checkpoints)]
  API --> RD[(Redis<br/>Celery broker + token bucket)]
  RD --> WR[worker-reader pool<br/>reader.urgent/normal/bulk]
  RD --> WA[worker-agent pool<br/>agent.urgent/normal/bulk]
  RD --> B[beat: reaper every 60s]
  WR --> PG
  WA --> PG
  WA --> LLM[Gemini / OpenAI]
```

### How the agents are used

Every agent is built with LangChain `create_agent`, a Pydantic output schema, a shared `AgentContext` (ids and flags) and the same middleware stack. Each does one narrow job:

| Agent | Job | Tools | Output | Model tier |
|---|---|---|---|---|
| **Vision transcriber** | Turn one scanned page into text. This is a single cached model call, not an agent loop. | none | text | vision |
| **Classifier** | Split one uploaded file into per-document segments and classify each. | `page_text`, `page_image`, `doc_type_catalog` | `Classification` | small |
| **Extractors** (one per doc type) | Fill a typed form (invoice, packing list, lorry receipt, e-way bill, CoA, credit/debit note). | `hsn_lookup`, `gstin_check`, `unit_convert` | `InvoiceData`, etc. | small, then strong on validation failure |
| **Reconciler** | Link stray papers to a pack only on strong identifiers, run the match engine, summarise. | `pack_overview`, `find_related_docs`, `match_engine`, `tolerance_rules` | `ReconciliationReport` | mid |
| **Supervisor** | Per pack, choose `auto_approve`, `investigate` or `human_review`. | `run_reconciler` (wraps the reconciler agent), `pack_overview`, `match_engine` | `SupervisorDecision` | small |
| **Exception resolver** | Investigate the issue and propose a fix and a supplier email. | Read: `pack_overview`, `match_engine`, `po_grn_lookup`, `supplier_history`, `similar_cases`, `duplicate_search`. Write (HITL-gated): `propose_fix`, `draft_supplier_email` | `ExceptionFinding` | strong, with a Postgres checkpointer and `SummarizationMiddleware` |

How they fit together:

1. **Pipeline stages are Celery tasks**, not one big agent. Each stage is retryable, scalable and observable on its own. Scans fan out one task per page, and the last page queues classification.
2. **Code goes first.** The match engine computes the route (`auto_approve`, `human_review`, `investigate`, `wait`) and the payable amount. A clean pack never calls the supervisor, which is the free path (`supervisor_for_clean_packs=False`).
3. **The supervisor can only tighten.** Its route is merged with the code route via `stricter_route`. A raised `possible_injection` flag forces `human_review`. After the reconciler links papers, the code re-runs the match.
4. **The exception agent proposes, a human disposes.** Its write tools interrupt the graph. Proposals land in `pending_actions` with a `requires_role`. `POST /packs/{id}/decisions` enforces the role in code (an `ap_executive` on a >₹500k pack gets a 403) and writes `ReviewAction` audit rows. The graph then resumes via `Command(resume=...)`.
5. **The agent's number is cross-checked.** If the exception agent's `pay_amount` differs from the engine's payable by more than 1, a `_warning` is attached for the reviewer.
6. **Export is deliberately not a tool.** "No agent can move an invoice towards payment." `POST /exports` is code-only and idempotent.

### Escalation ladder (extractors)

```
small model → code validation (arithmetic, GSTIN checksum, dates)
   ├─ pass → done
   └─ fail → one strong-model re-read, with the failed checks as feedback
              ├─ pass → done
              └─ fail → confidence forced below 0.80 → human review
```

Code also repairs model output. `_repair_segments` guarantees every page is covered exactly once, and `link_documents` accepts a link only when papers share a real identifier.

---

## Safety and trust model

- **Code vs LLM split.** Validation, matching, money, tolerances (price 2%, quantity 0%, e-way value 1%, shelf life ≥ 180 days, duplicate window 7 days) and role limits are all deterministic. Prompts tell the model not to do arithmetic.
- **Middleware stack** (outermost first): PII masking (bank accounts and IFSC, with custom regexes that spare 12-digit e-way bill numbers) → injection guard (redacts instruction-like lines in documents and tool results; it is deliberately broad, since a false positive costs one human review) → model/tool call limits (12/20) → summarisation (exception agent, at 60k tokens) → model fallback → retry with backoff → rate limit → cost ledger → confidence gate (0.80) → human-in-the-loop.
- **Separation of privilege.** Read tools are everywhere. Write tools are on one agent and gated by a human. ERP export is plain code.
- **Audit trail.** Every decision is a `ReviewAction` row with user and role.

## Reliability and scale

- **At-least-once delivery with idempotent steps.** Celery uses `acks_late`, `reject_on_worker_lost` and prefetch 1. Documents and packs are claimed with an atomic UPDATE plus a lease, and a beat-driven reaper requeues abandoned work.
- **Exactly-once where it matters.** `try_finish_batch` and a row lock on grouping make a batch finish and group once. Exports have a unique `invoice_key`. Email drafts carry an idempotency key.
- **LLM cache** keyed by content hash, model, `prompt_version` and `schema_version`.
- **Two worker pools** (reader and agent) scale independently, each with urgent, normal and bulk queues. Priority propagates through every downstream task.
- **Shared rate limiter.** A Redis Lua token bucket (60 RPM default) is shared by all workers.
- **Try it:** `make demo-all`, then `make kill-reader` mid-batch to watch tasks redeliver.

## Cost and observability

- `LLMCall` rows record agent, model, tokens, USD cost, latency and success for every real call. The default prices are placeholders, so set `MODEL_PRICES_JSON`.
- `GET /stats` returns documents extracted/failed, low-confidence and escalation rates, pack status and route counts, **automation rate**, cost per document and cost by agent.
- structlog JSON lines carry `batch_id`, `document_id` and `task`, so one grep follows a batch across the API and workers. Flower shows queues, and `/healthz` and `/readyz` are provided.

---

## Tech stack

- **LLM/agents:** LangChain 1.4, LangGraph 1.2 (+ `langgraph-checkpoint-postgres`), Gemini via `langchain-google-genai` (OpenAI optional), Pydantic 2
- **Data:** Postgres 16 + pgvector, SQLAlchemy 2, psycopg3
- **Backend:** FastAPI, Celery 5.6, Redis 7, Flower, structlog
- **Ingestion:** pypdf, pypdfium2, pandas, openpyxl, Pillow
- **Frontend:** React 19, TypeScript, Vite 6, react-router 7, TanStack Query
- **Infra:** Docker Compose, Makefile

---

## Run it

Needs Docker Desktop and a Gemini API key.

```bash
make setup       # creates .env; put your GOOGLE_API_KEY in it
make up          # postgres, redis, api, reader + agent workers, beat, flower, web
make demo        # uploads a small starter set through the real API
make demo-all    # uploads all 51 demo papers
make test        # unit tests, no Docker or key needed
```

| What | URL |
|---|---|
| React review UI | http://localhost:8081 |
| API + Swagger | http://localhost:8014/docs |
| Flower | http://localhost:5557 |

In the UI, pick a name and role in the sidebar (`ap_executive` or `finance_manager`). Then upload with a priority, watch the batch move to *grouped*, open a pack in **Review**, approve or reject the agent's proposal (try approving a large one as `ap_executive` to see the 403), and finish in **Export**.

Useful extras: `make logs`, `make logs-api`, `make kill-reader`, `make web-dev` (Vite on :5173), `make reset` (wipes the DB).

## Tests

`make test` runs the pytest suite in [tests/](tests):

- `test_rules.py`: GSTIN checksum, normalisers, invoice arithmetic, the price/quantity "shampoo" case, a clean pack auto-approving, injection and low confidence forcing human review, a missing invoice waiting.
- `test_guards.py`: injection patterns, PII detectors sparing e-way numbers, grouping keys.
- `test_ui_server.py`: proxy path allow-list, identity header forwarding, 502 when the API is down.

---

## Design decisions and trade-offs

1. **LLM explains, code decides.** This costs some flexibility and buys auditability and bounded blast radius.
2. **Pipeline of small agents rather than one autonomous agent.** Each stage has its own model tier, retries, cache and metrics.
3. **Cheap-first, escalate on evidence.** Free text before vision, small before strong, and clean packs skip the LLM.
4. **Broad injection filter.** It favours false positives, because one extra human review is cheaper than a hijacked decision.
5. **Durable HITL over Postgres.** Approvals can take hours, so state lives in the database, not in a worker's memory.
6. **Weak grouping keys.** Vehicle numbers never group papers on their own.
7. **Left out on purpose:** OpenTelemetry, cloud infrastructure and an eval harness.

## Known limitations and next steps

- No LLM-in-the-loop or end-to-end tests yet. A `fake` provider hook exists for them, and an `EvalRun` table and `ground_truth.json` are ready for an eval harness.
- The agent, HITL and export paths need Docker and a live key, so they aren't covered by the unit tests.
- Model prices are placeholders, and model IDs should be checked against the provider's docs.
- Supplier emails are drafted into an outbox (`GET /outbox`), not sent.
- `LLM_PROVIDER=openai` needs `langchain-openai`, which isn't in `requirements.txt`.
- The reaper doesn't restart a batch stuck in `grouping`.

---

## Repo layout

```
app/
  config.py              all tunables (pydantic-settings)
  schemas.py             typed forms + agent output schemas
  agents/                agents.py, prompts.py, llm.py, vision.py, context.py
    middleware/          stack.py (guardrail stack), custom.py
    tools/               read_tools.py, write_tools.py
  rules/                 match_engine, validation, normalize, dedupe
  services/              pipeline.py, grouping.py, packs.py, quality.py
  workers/               celery_app.py, tasks.py, ratelimit.py
  api/main.py            FastAPI routes
  ui/server.py           proxy for the React app
  ingestion/             readers + storage
  db/                    models, session, seed
web/src/pages/           Upload, Batches, Review, Export
tests/  scripts/  demo-data/  docs/mockups/
```
