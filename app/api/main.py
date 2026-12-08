"""The HTTP API: upload papers, list batches and shipments, decide what the exception agent proposes.

The approval rule is the real one, settings.manager_approval_threshold_inr (app/config.py,
Rs 500,000): above that amount only a finance_manager may approve; below it an ap_executive may.
Every decision is written to review_actions, the audit trail.

Every upload and every decision is also written as one JSON log line (app/observability/logging.py).
/readyz answers only when PostgreSQL and Redis both answer.

The upload returns at once: reading happens in the workers (app/workers/tasks.py).

Run: make up   (then http://localhost:8014, Swagger at /docs)
"""
from __future__ import annotations

from typing import Literal

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import HTMLResponse
import redis
from pydantic import BaseModel
from sqlalchemy import func, select, text, update

from app.config import settings
from app.db.models import Batch, Document, EmailOutbox, PackStatus, PendingAction, Priority, ReviewAction, ShipmentPack
from app.db.session import session_scope
from app.observability.logging import configure_logging, get_logger
from app.services import pipeline
from app.services.pipeline import ingest_file
from app.services.quality import quality_snapshot
from app.ui.page import PAGE
from app.workers.celery_app import queue_for
from app.workers.tasks import enqueue_document, resume_pack

configure_logging()
log = get_logger(__name__)
_redis = redis.Redis.from_url(settings.redis_url)

app = FastAPI(title="Docket AI")

ROLES = {"ap_executive": 0, "finance_manager": 1}  # higher may approve anything a lower role may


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
async def create_batch(files: list[UploadFile] = File(...), name: str = "",
                       priority: Priority = Priority.normal, username: str = "") -> dict:
    """priority: urgent | normal | bulk (picks the queue). username: who uploaded, shown as 'Created by'."""
    uploads = [(f.filename or "upload.bin", await f.read()) for f in files]
    created_by = username.strip() or "unknown"
    with session_scope() as db:
        batch = Batch(name=name or f"Upload ({len(uploads)} file(s))", status="processing",
                      priority=priority, created_by=created_by)
        db.add(batch)
        db.flush()
        accepted: list[str] = []
        duplicates: list[str] = []
        for filename, data in uploads:
            doc, is_new = ingest_file(db, batch, filename, data)
            if not is_new:
                duplicates.append(filename)
                continue
            accepted.append(doc.id)
        if not accepted:
            batch.status = "grouped"
        db.commit()
        batch_id = batch.id
    for doc_id in accepted:
        enqueue_document(doc_id, priority.value)
    log.info("batch_uploaded", batch_id=batch_id, accepted=len(accepted), duplicates=len(duplicates),
             priority=priority.value, username=created_by)
    return {"batch_id": batch_id, "accepted": len(accepted), "duplicate_files": duplicates}


@app.get("/batches")
def list_batches() -> list[dict]:
    with session_scope() as db:
        rows = db.scalars(select(Batch).order_by(Batch.created_at.desc())).all()
        papers = dict(db.execute(select(Document.batch_id, func.count()).where(Document.parent_id.is_(None)).group_by(Document.batch_id)).all())
        return [{"id": b.id, "name": b.name, "status": b.status, "priority": b.priority.value,
                 "created_by": b.created_by, "papers": papers.get(b.id, 0),
                 "created_at": b.created_at.isoformat()} for b in rows]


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
        if shipment.status not in (PackStatus.awaiting_approval, PackStatus.needs_review):
            raise HTTPException(409, f"shipment is {shipment.status.value}, not awaiting_approval or needs_review")
        if (decision == "approve" and shipment.payable_amount
                and shipment.payable_amount > settings.manager_approval_threshold_inr
                and ROLES[role] < ROLES["finance_manager"]):
            log.warning("shipment_decision_refused", shipment_id=shipment_id, actor=actor, role=role,
                        decision=decision, payable_amount=str(shipment.payable_amount))
            raise HTTPException(403, f"{role} may not approve {shipment.payable_amount:,.2f} -- above "
                                     f"{settings.manager_approval_threshold_inr:,.2f}, this needs a finance_manager.")
        shipment.status = PackStatus.approved if decision == "approve" else PackStatus.rejected
        db.execute(update(PendingAction).where(PendingAction.pack_id == shipment_id, PendingAction.status == "pending")
                   .values(status="superseded"))  # a whole-pack decision replaces the agent's held actions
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


# ------------------------------------------------------------------------------- stage 6: the agent's proposals
def _pack_json(p: ShipmentPack, actions: list[PendingAction], audit: list[ReviewAction]) -> dict:
    return {**_shipment_json(p), "batch_id": p.batch_id, "supplier_gstin": p.supplier_gstin, "flags": p.flags,
            "proposal": p.proposal, "match_result": p.match_result,
            "actions": [{"id": a.id, "tool": a.tool_name, "args": a.args, "description": a.description,
                         "status": a.status, "requires_role": a.requires_role, "decided_by": a.decided_by}
                        for a in actions],
            "audit": [{"actor": a.actor, "role": a.role, "action": a.action, "detail": a.detail,
                       "at": a.created_at} for a in audit]}


@app.get("/packs")
def list_packs(status: str | None = None, batch_id: str | None = None, limit: int = 200) -> list[dict]:
    """Shipments, newest first. status may be a comma list, e.g. ?status=awaiting_approval,needs_review."""
    q = select(ShipmentPack).order_by(ShipmentPack.updated_at.desc()).limit(limit)
    if status:
        try:
            q = q.where(ShipmentPack.status.in_([PackStatus(x) for x in status.split(",")]))
        except ValueError as exc:
            raise HTTPException(400, f"unknown status: {exc}") from exc
    if batch_id:
        q = q.where(ShipmentPack.batch_id == batch_id)
    with session_scope() as db:
        return [_shipment_json(p) for p in db.scalars(q).all()]


@app.get("/packs/{pack_id}")
def pack_detail(pack_id: str) -> dict:
    """One shipment with the agent's finding and proposal, the actions waiting for a person, and the audit trail."""
    with session_scope() as db:
        pack = db.get(ShipmentPack, pack_id)
        if pack is None:
            raise HTTPException(404, "no such shipment")
        actions = db.scalars(select(PendingAction).where(PendingAction.pack_id == pack_id)
                             .order_by(PendingAction.id)).all()
        audit = db.scalars(select(ReviewAction).where(ReviewAction.pack_id == pack_id)
                           .order_by(ReviewAction.created_at)).all()
        return _pack_json(pack, actions, audit)


class Decision(BaseModel):
    action_id: int
    type: Literal["approve", "edit", "reject"]
    args: dict | None = None  # for 'edit': the corrected tool arguments
    message: str | None = None  # for 'reject': why


class DecisionRequest(BaseModel):
    decisions: list[Decision]


@app.post("/packs/{pack_id}/decisions")
def decide_actions(pack_id: str, body: DecisionRequest, actor: str, role: str) -> dict:
    """A person approves, edits or rejects the actions the exception agent is holding; the agent then
    resumes from its saved checkpoint. The role rule is code (record_decisions), not a prompt: amounts
    above the limit need a finance_manager."""
    if role not in ROLES:
        raise HTTPException(400, f"role must be one of {sorted(ROLES)}")
    try:
        resume = pipeline.record_decisions(pack_id, [d.model_dump() for d in body.decisions], actor, role)
    except PermissionError as exc:
        log.warning("pack_decision_refused", pack_id=pack_id, actor=actor, role=role)
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    resume_pack.apply_async((pack_id, resume), queue=queue_for("agent", "urgent"))
    log.info("pack_decided", pack_id=pack_id, actor=actor, role=role, decisions=[d.type for d in body.decisions])
    return {"queued": True}


class ManualDecision(BaseModel):
    decision: Literal["approve", "reject"]
    comment: str = ""


@app.post("/packs/{pack_id}/manual-decision")
def manual_decide(pack_id: str, body: ManualDecision, actor: str, role: str) -> dict:
    """For a shipment with no agent proposal (needs_review, waiting_for_invoice): a person decides directly."""
    if role not in ROLES:
        raise HTTPException(400, f"role must be one of {sorted(ROLES)}")
    try:
        pipeline.manual_decision(pack_id, body.decision, actor, role, body.comment)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


# ------------------------------------------------------------------------------- export, outbox, stats
@app.post("/exports")
def export(actor: str, role: str) -> dict:
    """Record approved invoices as exported, in the database only. Code only: no agent can call this."""
    if role not in ROLES:
        raise HTTPException(400, f"role must be one of {sorted(ROLES)}")
    result = pipeline.export_approved(actor)
    log.info("export_done", export_id=result["export_id"], exported=result["exported"], actor=actor, role=role)
    return result


@app.get("/outbox")
def outbox() -> list[dict]:
    """Supplier emails the exception agent drafted (nothing is sent). Shown in the browser."""
    with session_scope() as db:
        rows = db.scalars(select(EmailOutbox).order_by(EmailOutbox.created_at.desc()).limit(100)).all()
        return [{"id": r.id, "pack_id": r.pack_id, "to": r.to_address, "subject": r.subject, "body": r.body,
                 "status": r.status, "approved_by": r.approved_by, "created_at": r.created_at} for r in rows]


@app.get("/stats")
def stats(hours: int = 24 * 30) -> dict:
    return quality_snapshot(hours=hours)
