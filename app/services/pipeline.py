"""The pipeline's steps as plain functions. Celery tasks (app/workers/tasks.py) are thin wrappers
around these, so the whole flow reads top to bottom in one file:

    read_papers      one uploaded file -> every paper inside it, its kind, its form, its issues
    finalize_batch   all papers of a batch -> shipments (group) -> match -> supervisor -> saved

The model is called in exactly three places, all in app/agents/agents.py: transcribe a scanned
page, fill one paper's form, and explain a flagged shipment. Everything else -- which reader to
use, where one paper ends and the next begins, whether a form is valid, which papers belong
together, what to pay -- is plain code.

Every step is safe to run twice (stage 3):
  1. files are deduplicated by content hash on intake (ingest_file),
  2. work is *claimed* with one atomic UPDATE before it starts (claim_document); the claim carries a
     lease, so if a worker dies the reaper (reap_stale) puts the work back after the lease runs out,
  3. model answers are cached in the LLMCache table, so a rerun never pays for the same page twice,
  4. a batch is finished exactly once (try_finish_batch) and grouped exactly once (a row lock).
"""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.agents import FORMS, fill_form, supervise, transcribe
from app.config import settings
from app.db.models import (TERMINAL_DOC_STATES, Batch, DocStatus, Document, Extraction, LLMCache, PackDocument,
                           PackStatus, ShipmentPack)
from app.db.session import session_scope
from app.ingestion.readers import read_document, render_page_png
from app.ingestion.storage import get_storage, raw_path
from app.observability.logging import get_logger
from app.rules.match_engine import run_match
from app.rules.normalize import norm_po
from app.rules.validation import validate
from app.services.grouping import group_documents
from app.services.packs import build_snapshot

log = get_logger(__name__)


# ============================================================================ small helpers
def now() -> datetime:
    return datetime.now(UTC)


def fingerprint(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ============================================================================ the model-answer cache
def _cache_key(group: str, key: str) -> str:
    """One answer is identified by what was asked (group + key) and by which prompt, schema and
    provider asked it: change any of them and the old answer is no longer reused."""
    raw = f"{group}|{key}|{settings.prompt_version}|{settings.schema_version}|{settings.llm_provider}"
    return hashlib.sha256(raw.encode()).hexdigest()


def cached(group: str, key: str, make):
    """The saved answer for `key`, or compute it once with make() and save it. A second run of the
    same paper is free and gives the same answer. Returns (value, was_saved)."""
    row_key = _cache_key(group, key)
    with session_scope() as db:
        row = db.get(LLMCache, row_key)
        if row is not None:
            return row.value["v"], True
    value = make()
    with session_scope() as db:
        db.merge(LLMCache(key=row_key, value={"v": value}))  # merge = upsert: a concurrent worker is harmless
    return value, False


# ============================================================================ intake
def ingest_file(db: Session, batch: Batch, filename: str, data: bytes) -> tuple[Document, bool]:
    """Save the file and register it. Returns (document, is_new). A file seen before returns the
    existing document and creates no work (dedupe layer 1: same bytes, same file)."""
    file_hash = fingerprint(data)
    existing = db.scalars(select(Document).where(Document.file_hash == file_hash)).first()
    if existing:
        return existing, False
    path = get_storage().put(raw_path(file_hash, filename), data)
    doc = Document(batch_id=batch.id, file_hash=file_hash, filename=filename, storage_path=path,
                   status=DocStatus.queued)
    db.add(doc)
    try:
        with db.begin_nested():  # the unique index on file_hash decides a race between two uploads
            db.flush()
    except IntegrityError:
        return db.scalars(select(Document).where(Document.file_hash == file_hash)).one(), False
    return doc, True


# ============================================================================ claiming
def claim_document(doc_id: str, from_states: set[DocStatus], to_state: DocStatus) -> bool:
    """Move a document into a working state with ONE atomic UPDATE: only one worker can win. A claim
    older than the lease is treated as abandoned (the worker died) and may be taken again."""
    stale = now() - timedelta(seconds=settings.claim_lease_seconds)
    with session_scope() as db:
        won = db.execute(
            update(Document)
            .where(Document.id == doc_id,
                   or_(Document.status.in_(from_states),
                       and_(Document.status == to_state, Document.claimed_at < stale)))
            .values(status=to_state, claimed_at=now(), attempts=Document.attempts + 1)
            .returning(Document.id)
        ).first()
        return won is not None


MAX_ATTEMPTS = 3


def release_document(doc_id: str, error: str) -> None:
    """A read failed: give the claim back so a retry can take it, or mark the file failed after
    MAX_ATTEMPTS so the batch is not held up forever."""
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        if doc.attempts >= MAX_ATTEMPTS:
            doc.status, doc.error = DocStatus.failed, error[:2000]
        else:
            doc.status, doc.claimed_at = DocStatus.queued, None


def try_finish_batch(batch_id: str) -> bool:
    """True exactly once per batch: when its last document reaches a terminal state. The UPDATE only
    matches while the batch is still 'processing', so two workers finishing at once cannot both win."""
    terminal = [state.value for state in TERMINAL_DOC_STATES]
    with session_scope() as db:
        unfinished = select(Document.id).where(Document.batch_id == batch_id,
                                               Document.status.not_in(terminal)).exists()
        won = db.execute(update(Batch).where(Batch.id == batch_id, Batch.status == "processing", ~unfinished)
                         .values(status="grouping").returning(Batch.id)).first()
        return won is not None


# ============================================================================ read
# The title a page starts with decides what kind of paper starts there (checked in this order).
TITLES = [("quality_certificate", ["CERTIFICATE OF ANALYSIS"]), ("eway_bill", ["E-WAY BILL", "EWAY BILL"]),
          ("packing_list", ["PACKING LIST"]), ("lorry_receipt", ["LORRY RECEIPT", "CONSIGNMENT NOTE"]),
          ("invoice", ["TAX INVOICE", "INVOICE"])]


def page_texts(filename: str, data: bytes) -> list[str]:
    """The text of every page. Pages with a text layer are free; only scans go to the model."""
    result = read_document(filename, data)
    texts = list(result.page_texts)
    for i in result.pages_needing_vision:
        texts[i], _ = cached("vision", f"{fingerprint(data)}-p{i}",
                             lambda i=i: transcribe(render_page_png(filename, data, i)))
    return texts


def title_kind(text: str) -> str | None:
    """The kind of paper this page starts, or None if it continues the page before it."""
    head = [line.strip().upper() for line in text.splitlines() if line.strip()][:8]
    for kind, words in TITLES:
        for line in head:
            if any((line == w or line.startswith("TAX INVOICE")) if kind == "invoice" else (w in line) for w in words):
                return kind
    return None


def split_papers(pages: list[str]) -> list[dict]:
    """Walk the pages in order. A title starts a paper; no title continues the one before."""
    papers = []
    for number, text in enumerate(pages, start=1):
        kind = title_kind(text)
        if kind or not papers:
            papers.append({"kind": kind or "other", "start": number, "end": number})
        else:
            papers[-1]["end"] = number
    return papers


def read_papers(filename: str, data: bytes) -> list[dict]:
    """Every paper inside one uploaded file: its kind, its filled-in form, and what the checks found."""
    result = read_document(filename, data)
    if result.structured:  # government JSON: copied by code, certain
        kind, form = result.structured["doc_type"], result.structured["data"]
        return [{"kind": kind, "form": form, "issues": validate(kind, form), "by": "code"}]
    pages = page_texts(filename, data)
    papers = []
    for paper in split_papers(pages):
        kind = paper["kind"]
        if kind not in FORMS:
            continue
        text = "\n\n".join(pages[paper["start"] - 1: paper["end"]])
        form, saved = cached("forms", f"{fingerprint(data)}-{paper['start']}-{kind}", lambda: fill_form(kind, text))
        papers.append({"kind": kind, "form": form, "issues": validate(kind, form), "by": "saved" if saved else "model"})
    return papers


# ============================================================================ group
def group(papers: list[dict]) -> list[list[dict]]:
    """Papers that share a strong key (PO number, invoice number, batch, ...) belong to one shipment."""
    return group_documents(papers)


# ============================================================================ match
# The snapshot the match engine reads (PO, goods receipts, products, tolerances, duplicate hits) is
# built from the database tables by app/services/packs.py: build_snapshot(db, pack).


# Code has the last word: the agent may only move a shipment to a stricter route, never a looser one.
STRICTER = {"auto_approve": 0, "wait": 1, "human_review": 2, "investigate": 2}


def stricter_route(code_route: str, agent_route: str) -> str:
    return agent_route if STRICTER.get(agent_route, 0) > STRICTER.get(code_route, 0) else code_route


def finalize_batch(batch_id: str) -> None:
    """Group the batch's papers into shipments, match each one, ask the supervisor agent to explain
    any shipment that is not a clean auto_approve, and save it to wait for a person.

    Safe to run twice: the batch row is locked for the whole job, and a second run that waits on the
    lock finds the batch already 'grouped' and stops."""
    with session_scope() as db:
        batch = db.scalars(select(Batch).where(Batch.id == batch_id).with_for_update()).one()
        if batch.status == "grouped":
            log.info("batch_already_grouped")
            return
        docs = db.scalars(select(Document).where(Document.batch_id == batch_id)).all()
        papers: list[dict] = []
        for doc in docs:
            for ex in db.scalars(select(Extraction).where(Extraction.document_id == doc.id)).all():
                papers.append({"kind": ex.doc_type, "form": ex.data, "filename": doc.filename, "document_id": doc.id})

        for members in group(papers):
            invoice = next((m["form"] for m in members if m["kind"] == "invoice"), {})
            po_number = norm_po(invoice.get("po_number", "")) or None
            shipment = ShipmentPack(batch_id=batch_id, po_number=po_number, status=PackStatus.open)
            db.add(shipment)
            db.flush()
            for document_id in dict.fromkeys(m["document_id"] for m in members):
                db.add(PackDocument(pack_id=shipment.id, document_id=document_id, linked_by="key"))
            db.flush()

            result = run_match(build_snapshot(db, shipment))
            code_finding = "; ".join(i.message for i in result.issues) or "No issue found."
            route, finding = result.route, code_finding
            if result.route != "auto_approve":
                decision = supervise(po_number, result.route, result.issue_codes, code_finding,
                                     result.invoice_total, result.payable_amount, result.debit_note_amount)
                route = stricter_route(result.route, decision.route)
                finding = f"{code_finding} Agent: {decision.summary} (confidence {decision.confidence:.2f})"

            shipment.status = PackStatus.auto_approved if route == "auto_approve" else PackStatus.awaiting_approval
            shipment.route = route
            shipment.match_result = {"issues": [{"code": i.code, "message": i.message} for i in result.issues],
                                     "debit_note_amount": str(result.debit_note_amount)}
            shipment.issue_codes = result.issue_codes
            shipment.invoice_total = result.invoice_total
            shipment.payable_amount = result.payable_amount
            shipment.finding = finding

        batch.status = "grouped"
        batch.grouped_at = now()


# ============================================================================ housekeeping
def reap_stale() -> dict[str, list[str]]:
    """Find work that has gone quiet for longer than the lease and put it back. Returns what the
    reaper task must queue again:

      read    files whose reader died mid-read (claim expired), or whose queue message was lost
      finish  batches whose files are all read but nobody queued the grouping step

    Re-running is safe: claim_document lets only one worker take each file, and cached model answers
    make a second read free."""
    stale = now() - timedelta(seconds=settings.claim_lease_seconds)
    with session_scope() as db:
        abandoned = list(db.scalars(select(Document.id).where(
            Document.status == DocStatus.reading, Document.claimed_at < stale)).all())
        if abandoned:
            db.execute(update(Document).where(Document.id.in_(abandoned))
                       .values(status=DocStatus.queued, claimed_at=None))
        lost = list(db.scalars(select(Document.id).where(
            Document.status == DocStatus.queued, Document.updated_at < stale)).all())
        finish = list(db.scalars(select(Batch.id).where(
            Batch.status == "processing", Batch.created_at < stale)).all())
    return {"read": abandoned + [i for i in lost if i not in abandoned], "finish": finish}
