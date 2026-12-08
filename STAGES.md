# Stages: from step-6 to the full `app/`, one feature per branch

`main` = step-6 (commit `ff82521`). Each branch below adds **one** feature on top of the previous one,
until `app/` looks like the full system (kept on branch `reference/full-system`). Cloud (Terraform,
GKE, CI deploy), GCP / Cloud Storage / Vertex, OpenTelemetry (maybe at the final stage),
Prometheus/Grafana, `eval/` and `datagen/` are left out on purpose.

**Naming rule for every stage:** the reference code still says `crossexam`; it is `docket-ai` here
(service name, Celery app, logger, Postgres user/db, titles, metric names).

## Status

| Stage | Branch | Built from | Status |
|---|---|---|---|
| 1 | `app-layout` | `main` | **done** |
| 2 | `observability` | `app-layout` | **done** |
| 3 | `idempotent-reruns` | `main` (after stage 2 merged) | **done** |
| 4 | `agents` | `main` (after stage 3 merged) | **built, not yet verified** (needs Docker) |
| 5 | `safety-middleware` | `main` (after stage 4 merged) | **built, verified** (middleware stack + reconciler) |
| 6 | `human-in-the-loop` | `main` (after stage 5 merged) | **built, not yet verified** (needs Docker + model key) |
| 7 | `exports-and-quality` | `human-in-the-loop` | todo |
| 8 | `react-and-tests` | `exports-and-quality` | todo |

**To resume:** `git switch -c <next branch> <previous branch>`, build the "Next stage" below,
verify, commit, then mark it done here. Files from the full system are copied with
`git show reference/full-system:<path> > <path>`, then `crossexam` → `docket-ai`, and any
OpenTelemetry / GCP code is stripped out.

Run any stage: `make up`, `make demo`, open http://localhost:8014 (Swagger at `/docs`).
Ports: Postgres 5437, Redis 6383, API 8014, Flower 5557 (web 8081 arrives in stage 8).

---

## Stage 1: `app-layout`: step-6, moved into the `app/` layout (no new behaviour)

**Why:** step-6 lived in `ladder/step6/` as flat files that imported each other by bare name. The
full system organises the same ideas by layer. Moving first, with nothing new, means every later
stage only *adds* to files that are already where they will end up.

| Step-6 file | Now | What it holds |
|---|---|---|
| `api.py` | `app/api/main.py` | upload, list batches/shipments, approve/reject with the ₹500,000 role rule |
| `web.py` | `app/ui/page.py` | the one-page screen (until stage 8's React app) |
| `celery_app.py` | `app/workers/celery_app.py` | Celery app, `reader.*` / `agent.*` queues × urgent/normal/bulk |
| `tasks.py` | `app/workers/tasks.py` | `read_one` (reader pool) → `finalize_batch_task` (agent pool) |
| `pipeline.py` + `match.py` + `common.py` | `app/services/pipeline.py` | read → split → fill → check; group → match → supervisor → save |
| `supervisor.py` (+ the model calls from `pipeline.py`) | `app/agents/agents.py` | **every** model call: `transcribe`, `fill_form`, `supervise` |
| prompts scattered in 2 files | `app/agents/prompts.py` | TRANSCRIBE, FILL, SUPERVISOR |
| `seed_demo.py`, `seed_all.py` | `scripts/` | upload demo papers through the real API |

The rest of `app/` (`db/`, `rules/`, `ingestion/`, `services/grouping.py`, `schemas.py`,
`config.py`, `agents/llm.py`, `agents/context.py`) is untouched. It was already the same as the full system.

**The flow (say it in this order):**
```
POST /batches ─► save file, dedupe by hash ─► queue read_one (reader.*)
read_one: free text reader ─► vision only for scans ─► split by titles ─► fill form (model) ─► validate (code)
last file read ─► finalize_batch_task (agent.*)
finalize: group by shared keys ─► match engine decides route ─► supervisor explains if not auto_approve
          ─► agent may only make the route STRICTER ─► awaiting_approval
POST /shipments/{id}/decide ─► role check (₹500k) ─► review_actions audit row
```

**Verified:** `make demo` → PO-40002 `investigate` / awaiting_approval, payable 678,300.00, debit
note 21,710.85, with the agent's finding; PO-40010 `auto_approve`. `ap_executive` approve → **403**,
`finance_manager` → 200. Re-upload → "9 already seen".

**Talking point:** "It's one system organised by layer: API, workers, services, agents. Only
`agents.py` talks to a model. Code decides the route and the money; the agent explains, and can
only tighten a decision, never loosen it."

---

## Stage 2: `observability`: logs and Flower

**Scope, on purpose:** structured logs + Flower only. No OpenTelemetry (no metrics, no tracing, no
`/metrics`); it may come back at the final stage. All GCP code is removed too: it returns only with
a cloud deploy.

| File | Change |
|---|---|
| `app/observability/logging.py` (new) | from the reference minus `_add_trace` (OTel) and `_gcp_fields` (Cloud Logging). structlog → one JSON line on stdout; `bind()` puts ids on every line until `clear()` |
| `app/workers/celery_app.py` | `worker_process_init` / `worker_ready` → `configure_logging()`; task events on (for Flower); `worker_redirect_stdouts=False` so JSON lines aren't wrapped as Celery WARNING lines |
| `app/workers/tasks.py` | `_observe(task, **ids)`: bind ids, log `task_started` / `task_done` (+`seconds`) / `task_failed`. `read_one` also binds `batch_id`, `filename`, logs `papers_found` |
| `app/api/main.py` | logs `batch_uploaded`, `shipment_decided`, `shipment_decision_refused`; `/readyz` (DB + Redis) |
| `docker-compose.yml`, `Makefile` | `flower` service on **5557**; `make logs-api` |
| `config.py`, `agents/llm.py`, `ingestion/storage.py` | removed: `GCSStorage`, `storage_backend`, `gcs_bucket`, Vertex provider, `gcp_*`, Cloud Run DB-URL assembly, `otel_exporter` / `metrics_*` |
| everywhere | `crossexam` → `docket-ai` (Postgres user/db too: `make reset` once) |

**Verified:** `make reset && make up && make demo` → same results as stage 1 (PO-40002 investigate
678,300.00 / 21,710.85; PO-40010 auto_approve; 403 then 200). `docker compose logs api worker-reader
worker-agent | grep <batch_id>` follows the batch from `batch_uploaded` → each `read_one` →
`finalize_batch` `task_done`. Flower lists `reader@…` and `agent@…` and every task with its state.
`/readyz` → ok, `/metrics` → 404.

**Talking point:** "Every log line is JSON and carries the batch and document ids, so one grep tells a
document's whole story across the API and both worker pools. Flower shows the workers live: what is
running, what failed, what is queued. Metrics and tracing are a later decision, not a default."

---

## Stage 3: `idempotent-reruns`: every step can crash and run again

**Scope:** no new behaviour on the happy path. The same demo gives the same answers, but a duplicate
upload, a redelivered message or a killed worker no longer duplicates or loses work.

| File | Change |
|---|---|
| `app/services/pipeline.py` | `ingest_file` (same bytes = same file), `claim_document` (one atomic UPDATE + lease), `release_document`, `try_finish_batch` (true once per batch), `reap_stale`; `cached()` now reads/writes the `LLMCache` table (the `data/cache` files are gone); `finalize_batch` row-locks the batch so a second run stops; master data comes from the database through `build_snapshot` |
| `app/services/packs.py` (new), `app/rules/dedupe.py` (new) | from the reference: a pack is loaded from DB tables into the match-engine snapshot; the same invoice sent twice (exact number or same amount within 7 days) is flagged |
| `app/db/seed.py` (new) | from the reference, without the `datagen` demo generator: loads `demo-data/master.json` into suppliers / products / POs / goods receipts. Safe to run twice |
| `app/workers/ratelimit.py` (new) | Redis token bucket shared by all workers; `transcribe`, `fill_form`, `supervise` each `acquire()` a token first |
| `app/workers/tasks.py` | `read_one` claims its file first (lost claim = no-op); a failure gives the claim back (failed after 3 attempts); new `reap_stale` task |
| `app/workers/celery_app.py` | `beat_schedule`: `reap_stale` every 60 s |
| `app/api/main.py` | upload goes through `ingest_file`; the `create_all` on startup is replaced by the `migrate` service |
| `docker-compose.yml` | `migrate` (one-shot: tables + master data) and `beat` (exactly one) services; everything waits for `migrate`; `CLAIM_LEASE_SECONDS=180` |
| `app/db/session.py` | `init_db` skips the LangGraph checkpointer tables until stage 6 installs LangGraph |

**Verify (Docker):** `make reset && make up && make demo` gives the same results as stage 2, and
nothing is read from `demo-data/master.json` any more. Upload the same files again: `duplicate_files`
lists them and no work is queued. `make demo-all`, then `make kill-reader`: the killed worker's file
is back on the queue after the lease (~3 min) and the batch still reaches `grouped`.

**Known limit:** the reaper does not restart a batch stuck in `grouping` (the grouping worker died).
The broker redelivers that task after `visibility_timeout` (1 h) and the row lock makes it safe.

**Talking point:** "Every step can crash and rerun: claim with a lease, a hash cache in the database,
upserts, and a reaper on a clock."

---

## Stage 4: `agents`: a classifier, an extractor and a vision step replace "fill the form"

**Scope:** same demo, same answers; the one `read_one` task becomes a chain of small tasks, and "fill
the form" becomes two agents. No middleware yet (stage 5), no reconciler / exception agent (stage 6),
no metrics / OTel.

```
read_document ─► (scans) transcribe_page ×N ─► classify_document ─► extract_document ×M
                 (text / gov JSON skip ahead)    splits a bundle        small model, strong model once if the checks fail
last paper done ─► group_batch ─► process_pack ×K   (match engine + supervisor, as in stage 1)
```

| File | Change |
|---|---|
| `app/agents/vision.py` (new) | `transcribe_page`: one page → text, cached in `LLMCache`, rate-limited |
| `app/agents/agents.py` | `classify` (+ `_repair_segments`: code makes every page belong to exactly one segment) and `extract` replace `transcribe` / `fill_form`; `supervise` unchanged |
| `app/agents/tools/read_tools.py` (new) | the six read-only tools the two agents may call: `page_text`, `page_image`, `doc_type_catalog`, `hsn_lookup`, `gstin_check`, `unit_convert` |
| `app/agents/prompts.py` | `CLASSIFIER`, `EXTRACTOR`, `COMMON_RULES` added; `FILL` removed |
| `app/agents/llm.py` | client keeps 2 retries (`max_retries`) until stage 5 moves them into middleware |
| `app/services/pipeline.py` | `read_step`, `transcribe_step`, `classify_step`, `extract_step`, `group_step`, `process_pack_step`; `reap_stale` covers the new states |
| `app/workers/tasks.py` | `read_document`, `transcribe_page`, `classify_document`, `extract_document`, `group_batch`, `process_pack` |

**Verify (Docker):** `make reset && make up && make demo` gives the same results as stage 3. A
bundle scan is split into children by the classifier. `docker compose logs api worker-reader
worker-agent | grep <batch_id>` follows `read_document` → `transcribe_page` → `classify_document` →
`extract_document` → `group_batch` → `process_pack`. Re-upload queues nothing; `make kill-reader`
mid-batch is recovered by the reaper.

**Talking point:** "Celery moves the volume, each task is one small step. The model reads and
classifies; code checks every form and decides every route."

---

## Stage 6: `human-in-the-loop`: an exception agent proposes, a person decides

**Scope:** a pack routed `investigate` now goes to a resumable exception agent. It investigates with
read-only tools, then proposes a fix and a supplier email; both writes are held until a person approves,
edits or rejects. No exports / quality (stage 7), no web app (stage 8), no metrics / OTel.

```
process_pack ─► route investigate ─► investigate_pack ─► agent runs ─► stops at propose_fix + draft_supplier_email
                                                                       (pack = awaiting_approval, rows in pending_actions)
POST /packs/{id}/decisions ─► record_decisions (role rule in code) ─► resume_pack ─► agent continues from its Postgres checkpoint
```

| File | Change |
|---|---|
| `app/agents/tools/write_tools.py` (new) | `draft_supplier_email`, `propose_fix` (idempotent writes), `HITL_CONFIG`; ERP export is deliberately not a tool |
| `app/agents/tools/read_tools.py` | `po_grn_lookup`, `supplier_history`, `similar_cases` (pgvector), `duplicate_search`; `EXCEPTION_READ_TOOLS` |
| `app/agents/agents.py` | Postgres checkpointer, `build_exception_agent`, `run_exception_agent` (start / resume) |
| `app/agents/prompts.py` | `EXCEPTION` prompt |
| `app/services/pipeline.py` | `claim_pack`; `process_pack_step` sets `investigating` / `needs_review` / `waiting_for_invoice` instead of `awaiting_approval`; `investigate_step`, `resume_step`, `record_decisions`, `manual_decision`; reaper requeues `investigating` packs that hold no pending action |
| `app/workers/tasks.py` | `investigate_pack`, `resume_pack`; `process_pack` queues `investigate_pack` |
| `app/api/main.py` | `GET /packs`, `GET /packs/{id}`, `POST /packs/{id}/decisions`, `POST /packs/{id}/manual-decision`; the stage-1 `/shipments/{id}/decide` still works (also for `needs_review`) and supersedes held actions |
| `app/ui/page.py` | Approve / Reject also shown for `needs_review` |
| `app/db/session.py`, `requirements.txt`, `docker-compose.yml` | LangGraph checkpointer tables always created; `langgraph`, `langgraph-checkpoint-postgres`, `pgvector` added; Postgres image `pgvector/pgvector:pg16`; `ENABLE_PGVECTOR=1` |

**Verify (Docker):** `make reset` (the `resolutions.embedding` column changes type) `&& make up && make demo`.
PO-40002 should reach `awaiting_approval` with a proposal and pending actions (`GET /packs/{id}`);
`ap_executive` approving an amount above Rs 500,000 → **403**, `finance_manager` → queued, pack becomes
`approved`; PO-40010 still `auto_approve`.

**Known limits:** if the `resume_pack` message is lost after a decision, the reaper requeues
`investigate_pack`, which starts a new message on the same thread instead of resuming it.

---

## Next stage: 7 `exports-and-quality`

Remember: `crossexam` → `docket-ai`, no OTel imports (drop any `metrics.*` calls the reference has),
no GCP. Branch workflow: fetch, create the branch on the remote from `origin/main`, leave changes
uncommitted for diff review.

Later stages: `exports-and-quality` (`/exports`, `/outbox`, `app/services/quality.py`), then `react-and-tests`
(`web/`, `app/ui/server.py` without the GCP token code, `tests/`). Leave out the reference's `metrics.*` / tracing calls.
