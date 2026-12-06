"""The HTTP API: upload papers, list batches and shipments, approve or reject a shipment.

The approval rule is the real one, settings.manager_approval_threshold_inr (app/config.py,
Rs 500,000): above that amount only a finance_manager may approve; below it an ap_executive may.
Every decision is written to review_actions, the audit trail.

Every upload and every decision is also written as one JSON log line (app/observability/logging.py).
/readyz answers only when PostgreSQL and Redis both answer.

The upload returns at once: reading happens in the workers (app/workers/tasks.py).

Run: make up   (then http://localhost:8014, Swagger at /docs)
"""
from __future__ import annotations

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import HTMLResponse
import redis
from sqlalchemy import select, text

from app.config import settings
from app.db.models import Base, Batch, Document, DocStatus, PackStatus, ReviewAction, ShipmentPack
from app.db.session import engine, session_scope
from app.ingestion.storage import get_storage, raw_path
from app.observability.logging import configure_logging, get_logger
from app.services.pipeline import fingerprint
from app.ui.page import PAGE
from app.workers.tasks import enqueue_document

configure_logging()
log = get_logger(__name__)
_redis = redis.Redis.from_url(settings.redis_url)

app = FastAPI(title="Docket AI")

ROLES = {"ap_executive": 0, "finance_manager": 1}  # higher may approve anything a lower role may


@app.on_event("startup")
def _startup() -> None:
    # Stage 1 just creates the tables. Stage 3 moves this into a one-shot `migrate` service
    # (python -m app.db.seed), as main does.
    Base.metadata.create_all(engine)


@app.get("/", response_class=HTMLResponse)
def screen() -> str:
    return PAGE


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.get("/readyz")
def readyz() -> dict:
    """Ready = the database and the queue both answer. A 500 here means one of them is down."""
    with session_scope() as db:
        db.execute(text("SELECT 1"))
    _redis.ping()
    return {"ok": True}


@app.post("/batches")
async def create_batch(files: list[UploadFile] = File(...), name: str = "") -> dict:
    storage = get_storage()
    uploads = [(f.filename or "upload.bin", await f.read()) for f in files]
    with session_scope() as db:
        batch = Batch(name=name or f"Upload ({len(uploads)} file(s))", status="processing", created_by="recording")
        db.add(batch)
        db.flush()
        accepted: list[str] = []
        duplicates: list[str] = []
        for filename, data in uploads:
            file_hash = fingerprint(data)
            existing = db.scalars(select(Document).where(Document.file_hash == file_hash)).first()
            if existing:
                duplicates.append(filename)
                continue
            storage.put(raw_path(file_hash, filename), data)
            doc = Document(batch_id=batch.id, file_hash=file_hash, filename=filename,
                            storage_path=raw_path(file_hash, filename), status=DocStatus.queued)
            db.add(doc)
            db.flush()
            accepted.append(doc.id)
        if not accepted:
            batch.status = "grouped"
        db.commit()
        batch_id = batch.id
    for doc_id in accepted:
        enqueue_document(doc_id)
    log.info("batch_uploaded", batch_id=batch_id, accepted=len(accepted), duplicates=len(duplicates))
    return {"batch_id": batch_id, "accepted": len(accepted), "duplicate_files": duplicates}


@app.get("/batches")
def list_batches() -> list[dict]:
    with session_scope() as db:
        rows = db.scalars(select(Batch).order_by(Batch.created_at.desc())).all()
        return [{"id": b.id, "name": b.name, "status": b.status, "created_at": b.created_at.isoformat()} for b in rows]


@app.get("/batches/{batch_id}/shipments")
def batch_shipments(batch_id: str) -> list[dict]:
    with session_scope() as db:
        rows = db.scalars(select(ShipmentPack).where(ShipmentPack.batch_id == batch_id)
                          .order_by(ShipmentPack.created_at)).all()
        return [_shipment_json(p) for p in rows]


@app.get("/shipments")
def list_shipments() -> list[dict]:
    with session_scope() as db:
        rows = db.scalars(select(ShipmentPack).order_by(ShipmentPack.created_at.desc())).all()
        return [_shipment_json(p) for p in rows]


@app.post("/shipments/{shipment_id}/decide")
def decide_shipment(shipment_id: str, decision: str, actor: str, role: str) -> dict:
    """decision: 'approve' or 'reject'. role: 'ap_executive' or 'finance_manager'. Logged in
    review_actions (app/db/models.py) -- the real audit trail the finished system uses."""
    if decision not in ("approve", "reject"):
        raise HTTPException(400, "decision must be 'approve' or 'reject'")
    if role not in ROLES:
        raise HTTPException(400, f"role must be one of {sorted(ROLES)}")
    with session_scope() as db:
        shipment = db.get(ShipmentPack, shipment_id)
        if shipment is None:
            raise HTTPException(404, "no such shipment")
        if shipment.status != PackStatus.awaiting_approval:
            raise HTTPException(409, f"shipment is {shipment.status.value}, not awaiting_approval")
        if (decision == "approve" and shipment.payable_amount
                and shipment.payable_amount > settings.manager_approval_threshold_inr
                and ROLES[role] < ROLES["finance_manager"]):
            log.warning("shipment_decision_refused", shipment_id=shipment_id, actor=actor, role=role,
                        decision=decision, payable_amount=str(shipment.payable_amount))
            raise HTTPException(403, f"{role} may not approve {shipment.payable_amount:,.2f} -- above "
                                     f"{settings.manager_approval_threshold_inr:,.2f}, this needs a finance_manager.")
        shipment.status = PackStatus.approved if decision == "approve" else PackStatus.rejected
        db.add(ReviewAction(pack_id=shipment_id, actor=actor, role=role, action=decision,
                            detail={"payable_amount": str(shipment.payable_amount)}))
        status = shipment.status.value
    log.info("shipment_decided", shipment_id=shipment_id, actor=actor, role=role, decision=decision, status=status)
    return {"shipment_id": shipment_id, "status": status}


def _shipment_json(p: ShipmentPack) -> dict:
    debit = (p.match_result or {}).get("debit_note_amount", "0")
    return {"id": p.id, "po_number": p.po_number, "status": p.status.value, "route": p.route,
            "issue_codes": p.issue_codes, "invoice_total": str(p.invoice_total), "payable_amount": str(p.payable_amount),
            "debit_note_amount": debit, "finding": p.finding}
