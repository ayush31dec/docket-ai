# Docket AI

Accounts-payable cross-check for an Indian FMCG distributor. Upload supplier papers (invoices,
packing lists, lorry receipts, e-way bills, quality certificates), and the system:

1. **reads** them in background workers (free text first; the model only for scans and form filling),
2. **groups** papers into shipments by shared keys (PO, invoice number, vehicle),
3. **matches** each shipment against the purchase order and goods receipts in plain code (price, quantity, GST, shelf life),
4. lets a **supervisor agent** explain any shipment that is not a clean auto-approve (it can only make the route stricter),
5. waits for a person with the right **role** to approve (above ₹500,000 only a finance manager may).

This repo is built **one feature per branch**, starting from step-6. See [STAGES.md](STAGES.md) for
the branch order, what each one adds, and what comes next.

## Run

Needs Docker Desktop and a Gemini key.

```bash
make setup      # creates .env, then put your GOOGLE_API_KEY in it
make up         # Postgres, Redis, API + screen, reader and agent worker pools
make demo       # uploads the PO-40002 and PO-40010 papers through the real API
```

Open http://localhost:8014 (Swagger at `/docs`). Use `make logs` to watch the workers. `make down` stops the stack, and `make reset` also deletes the database.

## Layout

```
app/
  api/main.py           HTTP routes (upload, batches, shipments, approve/reject)
  ui/page.py            the one-page screen
  workers/              Celery app + tasks (reader.* and agent.* queues)
  services/pipeline.py  the flow: read -> split -> fill -> check -> group -> match -> supervise
  agents/               every model call (agents.py) and its prompts (prompts.py)
  rules/                plain-code checks: validation, normalisation, the match engine
  ingestion/            file readers (PDF, image, spreadsheet, JSON) and storage
  db/                   SQLAlchemy models and session
scripts/                demo uploaders
demo-data/              51 demo papers + master data (POs, GRNs, suppliers, products)
```
