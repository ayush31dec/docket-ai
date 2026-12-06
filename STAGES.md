# Stages: from step-6 to the full `app/`, one feature per branch

`main` = step-6 (commit `ff82521`). Each branch below adds **one** feature on top of the previous one,
until `app/` looks like the full system (kept on branch `reference/full-system`). Cloud (Terraform,
GKE, CI deploy), Prometheus/Grafana, `eval/` and `datagen/` are left out on purpose.

## Status

| Stage | Branch | Built from | Status |
|---|---|---|---|
| 1 | `app-layout` | `main` | **done** |
| 2 | `observability` | `app-layout` | **next** |
| 3 | `safe-to-rerun` | `observability` | todo |
| 4 | `reading-agents` | `safe-to-rerun` | todo |
| 5 | `safety-middleware` | `reading-agents` | todo |
| 6 | `human-in-the-loop` | `safety-middleware` | todo |
| 7 | `exports-and-quality` | `human-in-the-loop` | todo |
| 8 | `react-and-tests` | `exports-and-quality` | todo |

**To resume:** `git switch -c <next branch> <previous branch>`, build the "Next stage" below,
verify, commit, then mark it done here. Files marked *verbatim* are copied with
`git show reference/full-system:<path> > <path>`.

Run any stage: `make up`, `make demo`, open http://localhost:8014 (Swagger at `/docs`).
Ports: Postgres 5437, Redis 6383, API 8014 (Flower 5557 and web 8081 arrive later).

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

## Next stage: 2 `observability` ("seeing inside", step-7 without Prometheus/Grafana)

- Add *verbatim*: `app/observability/{__init__,logging,metrics,tracing}.py`
- Add to `requirements.txt`: the OpenTelemetry / json-logging packages those files import (pin from `reference/full-system:requirements.txt`). Also add `flower`.
- `app/workers/celery_app.py`: main's `worker_process_init` / `worker_ready` hooks (`configure_logging`, `setup_metrics(start_http_server=True)`, `setup_tracing(celery=True)`)
- `app/workers/tasks.py`: bind `batch_id` / `document_id` into the logs and record metrics (see main's `_observe` / `_progress`)
- `app/api/main.py`: `/readyz`, `/metrics`, `/queues` (queue depth per priority, using `READER_QUEUES` / `AGENT_QUEUES`)
- `docker-compose.yml`: a `flower` service on **5557**. Tracing exporter `none`. No Prometheus, no Grafana.
- Verify: `/metrics` shows counters after `make demo`; `/queues` shows depths; Flower lists the tasks.

Later stages (3-8) are described in the plan: `safe-to-rerun` (claim + lease, LLMCache table,
`db/seed.py` + migrate service, `rules/dedupe.py`, `services/packs.py`, `workers/ratelimit.py`, beat
+ reaper), `reading-agents` (vision, classifier, extractor, finer task chain), `safety-middleware`,
`human-in-the-loop` (tools, exception agent, `/packs/*/decisions`, pgvector), `exports-and-quality`,
`react-and-tests` (`web/`, `app/ui/server.py` without the GCP token code, `tests/`).
