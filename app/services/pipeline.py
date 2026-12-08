"""The pipeline's steps as plain functions. Celery tasks (app/workers/tasks.py) are thin wrappers
around these, so the whole flow reads top to bottom in one file (and every step can be tested
without a broker):

    read_step        detect the format, get each page's text (free text layer; scans need vision)
    transcribe_step  one scanned page -> its text (vision model), one task per page
    classify_step    all pages of a file -> where each paper starts and ends (classifier agent)
    extract_step     one paper's text -> its form (extractor agent), checked by code, escalated once
    group_step       all papers of a batch -> shipments (plain code)
    process_pack_step  one shipment -> match engine -> supervisor explains if not auto_approve
    investigate_step / resume_step  one 'investigate' shipment -> exception agent, held for a person's approval

The model is called in four places, all in app/agents (vision, classify, extract, supervise).
Everything else -- which reader to use, whether a form is valid, which papers belong together,
what to pay -- is plain code.

Every step is safe to run twice (stage 3):
  1. files are deduplicated by content hash on intake (ingest_file),
  2. work is *claimed* with one atomic UPDATE before it starts (claim_document); the claim carries a
     lease, so if a worker dies the reaper (reap_stale) puts the work back after the lease runs out,
  3. model answers are cached in the LLMCache table, so a rerun never pays for the same page twice,
  4. a batch is finished exactly once (try_finish_batch) and grouped exactly once (a row lock).
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta

from decimal import Decimal

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.agents import classify, extract, run_exception_agent, supervise
from app.agents.context import AgentContext
from app.agents.vision import transcribe_page
from app.config import settings
from app.db.models import (TERMINAL_DOC_STATES, Batch, DocStatus, Document, ExportRecord, Extraction, LLMCache, PackDocument,
                           PackStatus, PendingAction, ReviewAction, ShipmentPack)
from app.db.session import session_scope
from app.ingestion.readers import read_document, render_page_png
from app.ingestion.storage import get_storage, raw_path
from app.observability.logging import bind, get_logger
from app.rules.match_engine import run_match
from app.rules.normalize import norm_invoice_no, norm_po
from app.rules.validation import validate
from app.schemas import DocType
from app.services.grouping import group_documents
from app.services.packs import build_snapshot, pack_documents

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
            .values(status=to_state, claimed_at=now())
            .returning(Document.id)
        ).first()
        return won is not None


def claim_pack(pack_id: str, from_states: set[PackStatus], to_state: PackStatus) -> bool:
    """Same idea as claim_document, for a shipment: one atomic UPDATE, with a lease."""
    stale = now() - timedelta(seconds=settings.claim_lease_seconds)
    with session_scope() as db:
        won = db.execute(
            update(ShipmentPack)
            .where(ShipmentPack.id == pack_id,
                   or_(ShipmentPack.status.in_(from_states),
                       and_(ShipmentPack.status == to_state, ShipmentPack.claimed_at < stale)))
            .values(status=to_state, claimed_at=now())
            .returning(ShipmentPack.id)
        ).first()
        return won is not None


MAX_ATTEMPTS = 3


def release_document(doc_id: str, error: str, back_to: DocStatus = DocStatus.queued) -> None:
    """A step failed: count the failure and give the claim back (to the state before the step) so a
    retry can take it, or mark the file failed after MAX_ATTEMPTS failures so the batch is not held up
    forever. Only failures count: a claim is not an attempt, because one file is claimed once per step
    (read, classify, extract) even when nothing goes wrong."""
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        doc.attempts += 1
        if doc.attempts >= MAX_ATTEMPTS:
            doc.status, doc.error = DocStatus.failed, error[:2000]
        else:
            doc.status, doc.claimed_at = back_to, None


def fail_document(doc_id: str, error: str) -> None:
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        doc.status, doc.error = DocStatus.failed, error[:2000]


def ctx_for_document(doc: Document, agent: str) -> AgentContext:
    return AgentContext(agent=agent, batch_id=doc.batch_id, document_id=doc.id)


def priority_of_doc(doc_id: str) -> str:
    with session_scope() as db:
        return db.get(Batch, db.get(Document, doc_id).batch_id).priority.value


def priority_of_pack(pack_id: str) -> str:
    with session_scope() as db:
        return db.get(ShipmentPack, pack_id).priority.value


def batch_of(doc_id: str) -> str | None:
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        return doc.batch_id if doc else None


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


# ============================================================================ step 1: read
def content_id(doc: Document) -> str:
    """What identifies this document's content in the cache: its file hash, or (for a paper cut out
    of a bundle, which has no hash of its own) its parent and first page."""
    return doc.file_hash or f"{doc.parent_id}:{doc.page_start}"


def read_step(doc_id: str) -> dict:
    """Claim the file, detect its format and get the text of every page.
    Returns {"next": "skip"} (lost the claim), {"next": "vision", "pages": [...]} (scans: one task per
    page), {"next": "classify"} (text is ready) or {"next": "done"} (government JSON: no model at all)."""
    if not claim_document(doc_id, {DocStatus.queued}, DocStatus.reading):
        return {"next": "skip"}
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        data = get_storage().get(doc.storage_path)
        bind(batch_id=doc.batch_id, filename=doc.filename)
        result = read_document(doc.filename, data, settings.max_pages_per_document)
        doc.source_format = result.fmt
        if result.structured is not None:  # government JSON: copied by code, certain
            kind, form = result.structured["doc_type"], result.structured["data"]
            doc.doc_type, doc.page_texts = kind, []
            _save_extraction(db, doc, kind, form, 1.0, model="none:gov-json", escalated=False,
                             issues=validate(kind, form))
            doc.status = DocStatus.extracted
            return {"next": "done"}
        doc.page_texts = result.page_texts
        if result.pages_needing_vision:
            return {"next": "vision", "pages": result.pages_needing_vision}
        doc.status = DocStatus.read
        return {"next": "classify"}


def transcribe_step(doc_id: str, page_index: int) -> None:
    """Read one scanned page with the vision model and put its text in the document's page list."""
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        data = get_storage().get(doc.storage_path)
        file_hash, filename, ctx = content_id(doc), doc.filename, ctx_for_document(doc, "vision")
    text = transcribe_page(render_page_png(filename, data, page_index), file_hash=file_hash,
                           page_index=page_index, ctx=ctx)
    with session_scope() as db:
        # Row lock: the page tasks of one file run at the same time and must not overwrite each other.
        doc = db.scalars(select(Document).where(Document.id == doc_id).with_for_update()).one()
        pages = list(doc.page_texts or [])
        pages[page_index] = text
        doc.page_texts = pages


def mark_read(doc_id: str) -> None:
    """All pages are transcribed: the file is ready for the classifier."""
    with session_scope() as db:
        db.execute(update(Document).where(Document.id == doc_id, Document.status == DocStatus.reading)
                   .values(status=DocStatus.read, claimed_at=None))


# ============================================================================ step 2: classify and split
def classify_step(doc_id: str) -> list[str]:
    """Ask the classifier where each paper in the file starts and ends. One paper: the file itself is
    ready to extract. Several: one child Document per paper, and the file becomes their parent.
    Returns the ids ready for extraction."""
    if not claim_document(doc_id, {DocStatus.read}, DocStatus.classifying):
        return []
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        pages, filename, cid = list(doc.page_texts or []), doc.filename, content_id(doc)
        ctx = ctx_for_document(doc, "classifier")
        bind(batch_id=doc.batch_id, filename=filename)

    pages_hash = hashlib.sha256("\n".join(pages).encode()).hexdigest()[:16]
    segments, saved = cached("classify", f"{cid}|{pages_hash}",
                             lambda: [seg.model_dump(mode="json") for seg in classify(pages, filename, ctx).segments])
    log.info("classified", segments=[(s["doc_type"], s["start_page"], s["end_page"]) for s in segments],
             from_cache=saved)

    other = DocType.other.value
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        doc.flags = sorted(set(doc.flags or []) | set(ctx.flags))  # raised by the safety middleware
        if len(segments) == 1:
            doc.doc_type = segments[0]["doc_type"]
            if doc.doc_type == other:
                doc.status = DocStatus.extracted  # nothing to extract (cover letter etc.)
                return []
            doc.status, doc.claimed_at = DocStatus.ready, None
            return [doc.id]
        children = []
        for seg in segments:
            if seg["doc_type"] == other:
                continue
            child_id = _child_id(doc.id, seg["start_page"])
            if db.get(Document, child_id) is None:  # deterministic ids: running twice never duplicates a paper
                db.add(Document(id=child_id, batch_id=doc.batch_id, parent_id=doc.id,
                                filename=f"{doc.filename} [p{seg['start_page']}-{seg['end_page']}]",
                                storage_path=doc.storage_path, source_format=doc.source_format,
                                page_start=seg["start_page"], page_end=seg["end_page"],
                                page_texts=pages[seg["start_page"] - 1: seg["end_page"]],
                                doc_type=seg["doc_type"], status=DocStatus.ready))
            children.append(child_id)
        doc.status = DocStatus.split  # parent of the papers cut out of it; terminal for itself
        return children


def _child_id(parent_id: str, start_page: int) -> str:
    h = hashlib.sha256(f"{parent_id}:{start_page}".encode()).hexdigest()[:32]
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


# ============================================================================ step 3: extract and check
def extract_step(doc_id: str) -> None:
    """Fill the paper's form with the small model, check it with code, and if the checks fail read it
    once more with the strong model, telling it what failed. Keeps the better of the two readings."""
    if not claim_document(doc_id, {DocStatus.ready}, DocStatus.extracting):
        return
    with session_scope() as db:
        doc = db.get(Document, doc_id)
        if db.scalars(select(Extraction).where(Extraction.document_id == doc_id,
                                               Extraction.prompt_version == settings.prompt_version)).first():
            doc.status = DocStatus.extracted  # an earlier attempt already saved it
            return
        kind, filename, cid = doc.doc_type, doc.filename, content_id(doc)
        text = "\n\n".join(f"=== PAGE {i + 1} ===\n{t}" for i, t in enumerate(doc.page_texts or []))
        ctx = ctx_for_document(doc, f"extractor_{kind}")
        bind(batch_id=doc.batch_id, filename=filename)

    def read(tier: str, feedback: list[str] | None = None) -> dict:
        data, confidence, model = extract(kind, text, filename, ctx, tier=tier, feedback=feedback)
        return {"data": data, "confidence": confidence, "model": model}

    best, _ = cached("extract", f"{cid}|{kind}|small", lambda: read("small"))
    issues, escalated = validate(kind, best["data"]), False
    if issues:
        second, _ = cached("extract", f"{cid}|{kind}|strong", lambda: read("strong", issues))
        second_issues, escalated = validate(kind, second["data"]), True
        if len(second_issues) <= len(issues):
            best, issues = second, second_issues
    confidence = best["confidence"]
    if issues:  # still failing: keep the reading, but make sure the match engine sends it to a person
        confidence = min(confidence, settings.confidence_threshold - 0.01)
    log.info("extracted", doc_type=kind, escalated=escalated, issues=issues, confidence=round(confidence, 2))

    with session_scope() as db:
        doc = db.get(Document, doc_id)
        _save_extraction(db, doc, kind, best["data"], confidence, best["model"], escalated, issues)
        doc.flags = sorted(set(doc.flags or []) | set(ctx.flags))  # raised by the safety middleware
        doc.status = DocStatus.extracted


def _save_extraction(db: Session, doc: Document, kind: str, data: dict, confidence: float, model: str,
                     escalated: bool, issues: list[str]) -> None:
    """One Extraction per (document, prompt version): saving twice overwrites, never duplicates."""
    row = db.scalars(select(Extraction).where(Extraction.document_id == doc.id,
                                              Extraction.prompt_version == settings.prompt_version)).first()
    row = row or Extraction(document_id=doc.id, prompt_version=settings.prompt_version)
    row.doc_type, row.data, row.confidence, row.model = kind, data, confidence, model
    row.escalated, row.validation_issues = escalated, issues
    db.add(row)


# ============================================================================ step 4: group
def group_step(batch_id: str) -> list[str]:
    """Group the batch's papers into shipments by the identifiers they share (plain code). Returns the
    new shipments' ids, each to be matched by process_pack_step.

    Safe to run twice: the batch row is locked for the whole job, and a second run that waits on the
    lock finds the batch already 'grouped' and stops."""
    with session_scope() as db:
        batch = db.scalars(select(Batch).where(Batch.id == batch_id).with_for_update()).one()
        if batch.status == "grouped":
            log.info("batch_already_grouped")
            return []
        papers: list[dict] = []
        for doc in db.scalars(select(Document).where(Document.batch_id == batch_id)).all():
            for ex in db.scalars(select(Extraction).where(Extraction.document_id == doc.id)).all():
                papers.append({"kind": ex.doc_type, "form": ex.data, "filename": doc.filename,
                               "document_id": doc.id, "confidence": ex.confidence})
        pack_ids = []
        for members in group_documents(papers):
            strong_keys = set().union(*(m["strong"] for m in members))
            weak_keys = set().union(*(m["weak"] for m in members))
            anchored = any(m["kind"] in ("invoice", "packing_list", "eway_bill") for m in members)
            if not strong_keys and not anchored:
                # An orphan: nothing links it to a shipment for certain. It stays out of every pack, and
                # the reconciler agent may link it later (link_documents checks the evidence).
                log.info("orphan_left_unlinked", documents=[m["document_id"] for m in members])
                continue
            invoice = next((m["form"] for m in members if m["kind"] == "invoice"), {})
            pack = ShipmentPack(batch_id=batch_id, po_number=norm_po(invoice.get("po_number", "")) or None,
                                priority=batch.priority, status=PackStatus.open,
                                keys=sorted(strong_keys | weak_keys))
            db.add(pack)
            db.flush()
            for document_id in dict.fromkeys(m["document_id"] for m in members):
                db.add(PackDocument(pack_id=pack.id, document_id=document_id, linked_by="key"))
            pack_ids.append(pack.id)
        batch.status, batch.grouped_at = "grouped", now()
        return pack_ids


def link_documents(pack_id: str, document_ids: list[str]) -> list[str]:
    """Link the papers the reconciler agent proposed, but only those that really share an identifier
    with the pack and are not in another pack already. The agent proposes; code verifies.
    Returns the ids that were linked."""
    from app.services.grouping import doc_keys

    linked: list[str] = []
    with session_scope() as db:
        pack = db.get(ShipmentPack, pack_id)
        keys = set(pack.keys or [])
        for document_id in dict.fromkeys(document_ids):
            ex = db.scalars(select(Extraction).where(Extraction.document_id == document_id)).first()
            taken = db.scalars(select(PackDocument).where(PackDocument.document_id == document_id)).first()
            if ex is None or taken is not None:
                continue
            strong, weak = doc_keys(ex.doc_type, ex.data)
            if (strong | weak) & keys:
                db.add(PackDocument(pack_id=pack_id, document_id=document_id, linked_by="agent"))
                keys |= strong | weak
                linked.append(document_id)
        pack.keys = sorted(keys)
    log.info("reconciler_linked", pack_id=pack_id, linked=linked, proposed=document_ids)
    return linked


# ============================================================================ match
# The snapshot the match engine reads (PO, goods receipts, products, tolerances, duplicate hits) is
# built from the database tables by app/services/packs.py: build_snapshot(db, pack).


# Code has the last word: the agent may only move a shipment to a stricter route, never a looser one.
STRICTER = {"auto_approve": 0, "wait": 1, "human_review": 2, "investigate": 2}


def stricter_route(code_route: str, agent_route: str) -> str:
    return agent_route if STRICTER.get(agent_route, 0) > STRICTER.get(code_route, 0) else code_route


def process_pack_step(pack_id: str) -> str:
    """Match one shipment, ask the supervisor agent to decide it if it is not a clean auto_approve, and
    save the route: auto_approved, investigating (the exception agent is next), needs_review or
    waiting_for_invoice. Returns the route.

    Safe to run twice, in three short steps. 1: read the shipment and match it. 2: run the agent with
    NO row lock held (its tools read and the reconciler writes `pack_documents` and `keys` in their own
    sessions, which a lock would block). 3: lock the row, and save only if it is still 'open', so a
    second run that got this far finds it already saved and stops."""
    with session_scope() as db:
        shipment = db.get(ShipmentPack, pack_id)
        if shipment.status != PackStatus.open:
            log.info("pack_already_processed")
            return "skip"
        result = run_match(build_snapshot(db, shipment))
        batch_id = shipment.batch_id
    decision, ctx = None, AgentContext(agent="supervisor", batch_id=batch_id, pack_id=pack_id)
    if result.route != "auto_approve":
        decision = supervise(ctx)

    with session_scope() as db:
        shipment = db.scalars(select(ShipmentPack).where(ShipmentPack.id == pack_id).with_for_update()).one()
        if shipment.status != PackStatus.open:
            log.info("pack_already_processed")
            return "skip"
        if decision is not None:  # the reconciler may have linked papers: match again before deciding
            result = run_match(build_snapshot(db, shipment))
        code_finding = "; ".join(i.message for i in result.issues) or "No issue found."
        route, finding = result.route, code_finding
        if decision is not None:
            route = stricter_route(result.route, decision.route)
            paper_flags = {f for d, _ in pack_documents(db, pack_id) for f in d.flags or []}
            if "possible_injection" in (set(ctx.flags) | paper_flags):
                route = "human_review"  # text in a paper tried to instruct the AI: a person looks
            finding = f"{code_finding} Agent: {decision.summary} (confidence {decision.confidence:.2f})"
        shipment.flags = sorted(set((shipment.flags or []) + ctx.flags))

        # investigate -> the exception agent works on it next (investigate_pack task); wait -> no invoice yet;
        # human_review -> a person decides with no agent proposal; auto_approve -> done.
        shipment.status = {"auto_approve": PackStatus.auto_approved, "investigate": PackStatus.investigating,
                           "wait": PackStatus.waiting_for_invoice}.get(route, PackStatus.needs_review)
        shipment.route = route
        shipment.match_result = {"issues": [{"code": i.code, "message": i.message} for i in result.issues],
                                 "debit_note_amount": str(result.debit_note_amount)}
        shipment.issue_codes = result.issue_codes
        shipment.invoice_total = result.invoice_total
        shipment.payable_amount = result.payable_amount
        shipment.finding = finding
        return route


def thread_id_for(pack_id: str) -> str:
    return f"pack-{pack_id}"


def investigate_step(pack_id: str) -> str:
    if not claim_pack(pack_id, {PackStatus.investigating}, PackStatus.investigating):
        return "skip"
    with session_scope() as s:
        pack = s.get(ShipmentPack, pack_id)
        ctx = AgentContext(agent="exception_resolver", batch_id=pack.batch_id, pack_id=pack.id)
        thread_id = pack.agent_thread_id or thread_id_for(pack_id)
        pack.agent_thread_id = thread_id
    outcome = run_exception_agent(ctx, thread_id)
    return _handle_agent_outcome(pack_id, outcome, ctx)


def _handle_agent_outcome(pack_id: str, outcome: dict, ctx: AgentContext) -> str:
    with session_scope() as s:
        pack = s.get(ShipmentPack, pack_id)
        pack.flags = sorted(set((pack.flags or []) + ctx.flags))
        if "interrupt" in outcome:
            s.execute(update(PendingAction).where(PendingAction.pack_id == pack_id,
                                                  PendingAction.status == "pending").values(status="superseded"))
            for i, req in enumerate(outcome["interrupt"]):
                args = dict(req.get("args", {}))
                if req["name"] == "propose_fix":
                    pack.finding = args.get("finding") or pack.finding
                    pack.proposal = args
                    engine_pay = Decimal(str(pack.payable_amount or 0))
                    if abs(Decimal(str(args.get("pay_amount", 0))) - engine_pay) > Decimal("1"):
                        args["_warning"] = (f"Agent's pay amount differs from the match engine's "
                                            f"({engine_pay}). Edit before approving.")
                needs_manager = max(Decimal(str(pack.invoice_total or 0)),
                                    Decimal(str(args.get("pay_amount", 0) or 0))) > settings.manager_approval_threshold_inr
                s.add(PendingAction(pack_id=pack_id, position=i, tool_name=req["name"], args=args,
                                    description=req.get("description", ""),
                                    requires_role="finance_manager" if needs_manager else "ap_executive"))
            pack.status = PackStatus.awaiting_approval
            pack.claimed_at = None
            return "awaiting_approval"
        finding = outcome.get("finding")
        if pack.status in (PackStatus.approved, PackStatus.rejected):
            pack.claimed_at = None
            return pack.status.value  # propose_fix ran after approval and set the outcome
        pack.status = PackStatus.needs_review
        pack.claimed_at = None
        if finding is not None:
            pack.finding = f"{finding.finding} Recommended: {finding.recommended_action}"
        return "needs_review"


def record_decisions(pack_id: str, decisions: list[dict], actor: str, role: str) -> dict:
    """Validate a person's decisions on the pending actions and build the HITL resume
    payload. Raises PermissionError / ValueError on invalid input."""
    with session_scope() as s:
        pack = s.get(ShipmentPack, pack_id)
        if pack is None or pack.status != PackStatus.awaiting_approval:
            raise ValueError("This pack is not waiting for approval.")
        pending = s.scalars(select(PendingAction).where(PendingAction.pack_id == pack_id,
                                                        PendingAction.status == "pending")
                            .order_by(PendingAction.position)).all()
        by_id = {d["action_id"]: d for d in decisions}
        if set(by_id) != {p.id for p in pending}:
            raise ValueError("Every pending action needs exactly one decision.")
        hitl = []
        for p in pending:
            d = by_id[p.id]
            if d["type"] in ("approve", "edit") and p.requires_role == "finance_manager" and role != "finance_manager":
                raise PermissionError("Amounts above the approval limit need the finance manager.")
            if d["type"] == "approve":
                hitl.append({"type": "approve"})
                p.status = "approved"
            elif d["type"] == "edit":
                args = {k: v for k, v in (d.get("args") or p.args).items() if not k.startswith("_")}
                hitl.append({"type": "edit", "edited_action": {"name": p.tool_name, "args": args}})
                p.status, p.args = "edited", args
            elif d["type"] == "reject":
                hitl.append({"type": "reject", "message": d.get("message") or "Rejected by reviewer."})
                p.status = "rejected"
            else:
                raise ValueError(f"Unknown decision {d['type']}")
            p.decided_by, p.decided_at = actor, now()
            s.add(ReviewAction(pack_id=pack_id, actor=actor, role=role, action=f"{d['type']}:{p.tool_name}",
                               detail={"args": d.get("args"), "message": d.get("message")}))
        pack.status = PackStatus.investigating
        pack.claimed_at = None
        return {"decisions": hitl}


def resume_step(pack_id: str, resume: dict) -> str:
    if not claim_pack(pack_id, {PackStatus.investigating}, PackStatus.investigating):
        return "skip"
    with session_scope() as s:
        pack = s.get(ShipmentPack, pack_id)
        ctx = AgentContext(agent="exception_resolver", batch_id=pack.batch_id, pack_id=pack.id)
        thread_id = pack.agent_thread_id
    outcome = run_exception_agent(ctx, thread_id, resume=resume)
    return _handle_agent_outcome(pack_id, outcome, ctx)


def manual_decision(pack_id: str, decision: str, actor: str, role: str, comment: str = "") -> None:
    """For packs in needs_review (no agent proposal): a person approves or rejects directly."""
    with session_scope() as s:
        pack = s.get(ShipmentPack, pack_id)
        if pack.status not in (PackStatus.needs_review, PackStatus.awaiting_approval, PackStatus.waiting_for_invoice):
            raise ValueError(f"Pack is {pack.status.value}; nothing to decide.")
        if decision == "approve" and Decimal(str(pack.invoice_total or 0)) > settings.manager_approval_threshold_inr \
                and role != "finance_manager":
            raise PermissionError("Amounts above the approval limit need the finance manager.")
        pack.status = PackStatus.approved if decision == "approve" else PackStatus.rejected
        s.execute(update(PendingAction).where(PendingAction.pack_id == pack_id, PendingAction.status == "pending")
                  .values(status="superseded"))
        s.add(ReviewAction(pack_id=pack_id, actor=actor, role=role, action=f"manual_{decision}",
                           detail={"comment": comment}))


# ============================================================================ export (code only, never an agent)
def export_approved(actor: str) -> dict:
    """Record approved invoices as exported (rows in export_records, nothing leaves the system).
    Each invoice can only ever be exported once (unique invoice key), so re-running is harmless."""
    export_id = str(uuid.uuid4())
    exported: list[dict] = []
    with session_scope() as s:
        packs = s.scalars(select(ShipmentPack).where(
            ShipmentPack.status.in_([PackStatus.approved, PackStatus.auto_approved]))).all()
        for pack in packs:
            exported_any = False
            for doc, ext in pack_documents(s, pack.id):
                if ext is None or ext.doc_type != "invoice" or doc.duplicate_of:
                    continue
                key = f"{(ext.data.get('supplier_gstin') or '').upper()}:{norm_invoice_no(ext.data.get('invoice_number', ''))}"
                if s.scalars(select(ExportRecord).where(ExportRecord.invoice_key == key)).first():
                    continue
                amount = pack.payable_amount if pack.payable_amount is not None else Decimal(str(ext.data.get("total", 0)))
                s.add(ExportRecord(invoice_key=key, pack_id=pack.id, export_id=export_id, amount=amount,
                                   exported_by=actor))
                exported.append({"invoice_key": key, "po_number": pack.po_number, "pay_amount": str(amount),
                                 "pack_id": pack.id})
                exported_any = True
            if exported_any:
                pack.status = PackStatus.exported
                s.add(ReviewAction(pack_id=pack.id, actor=actor, role="system", action="export",
                                   detail={"export_id": export_id}))
    return {"export_id": export_id, "exported": len(exported), "invoices": exported}


# ============================================================================ housekeeping
def reap_stale() -> dict[str, list[str]]:
    """Find work that has gone quiet for longer than the lease and put it back. Returns what the
    reaper task must queue again:

      read      files whose reader died mid-read (claim expired), or whose queue message was lost
      classify  files whose pages are read but whose classifier died or was never queued
      extract   papers that are ready but whose extractor died or was never queued
      process   shipments still 'open' (their worker died or the message was lost)
      investigate  shipments the exception agent was working on when its worker died (not the ones
                waiting for a person: those hold a pending action)
      finish    batches whose files are all done but nobody queued the grouping step

    Re-running is safe: claim_document lets only one worker take each file, and cached model answers
    make a second read free."""
    stale = now() - timedelta(seconds=settings.claim_lease_seconds)
    out: dict[str, list[str]] = {"read": [], "classify": [], "extract": [], "process": [], "investigate": [],
                                 "finish": []}
    # (state a worker died in) -> (state to give back, what to queue), then (waiting state, what to queue)
    died_in = {DocStatus.reading: (DocStatus.queued, "read"), DocStatus.classifying: (DocStatus.read, "classify"),
               DocStatus.extracting: (DocStatus.ready, "extract")}
    waiting = {DocStatus.queued: "read", DocStatus.read: "classify", DocStatus.ready: "extract"}
    with session_scope() as db:
        for status, (back_to, stage) in died_in.items():
            ids = list(db.scalars(select(Document.id).where(Document.status == status,
                                                            Document.claimed_at < stale)).all())
            if ids:  # a worker died holding these: that counts as a failed attempt
                db.execute(update(Document).where(Document.id.in_(ids))
                           .values(status=back_to, claimed_at=None, attempts=Document.attempts + 1))
            out[stage] += ids
        for status, stage in waiting.items():
            lost = db.scalars(select(Document.id).where(Document.status == status, Document.updated_at < stale)).all()
            out[stage] += [i for i in lost if i not in out[stage]]
        out["process"] = list(db.scalars(select(ShipmentPack.id).where(
            ShipmentPack.status == PackStatus.open, ShipmentPack.updated_at < stale)).all())
        waiting = select(PendingAction.pack_id).where(PendingAction.status == "pending")
        out["investigate"] = list(db.scalars(select(ShipmentPack.id).where(
            ShipmentPack.status == PackStatus.investigating, ShipmentPack.updated_at < stale,
            ShipmentPack.id.not_in(waiting))).all())
        out["finish"] = list(db.scalars(select(Batch.id).where(
            Batch.status == "processing", Batch.created_at < stale)).all())
    return out
