"""The pipeline's steps as plain functions. Celery tasks (app/workers/tasks.py) are thin wrappers
around these, so the whole flow reads top to bottom in one file:

    read_papers      one uploaded file -> every paper inside it, its kind, its form, its issues
    finalize_batch   all papers of a batch -> shipments (group) -> match -> supervisor -> saved

The model is called in exactly three places, all in app/agents/agents.py: transcribe a scanned
page, fill one paper's form, and explain a flagged shipment. Everything else -- which reader to
use, where one paper ends and the next begins, whether a form is valid, which papers belong
together, what to pay -- is plain code.

Stage 1 is step 6 moved into this layout, unchanged in behaviour. Stage 3 replaces the file cache
with the LLMCache table and the master.json lookup with database tables (app/services/packs.py).
"""
from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select

from app.agents.agents import FORMS, fill_form, supervise, transcribe
from app.db.models import Batch, Document, Extraction, PackDocument, PackStatus, ShipmentPack
from app.db.session import session_scope
from app.ingestion.readers import read_document, render_page_png
from app.rules.match_engine import GRNSnapshot, PackSnapshot, POSnapshot, run_match
from app.rules.normalize import norm_po
from app.rules.validation import validate
from app.services.grouping import UnionFind, doc_keys

CACHE = Path("data/cache")  # git-ignored; delete it to make every paper call the model again
MASTER = json.loads(Path("demo-data/master.json").read_text())


# ============================================================================ small helpers
def fingerprint(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def cached(group: str, key: str, make):
    """The saved answer for `key`, or compute it once with make() and save it. A second run of the
    same paper is free and gives the same answer."""
    path = CACHE / group / f"{key}.json"
    if path.exists():
        return json.loads(path.read_text()), True
    value = make()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    return value, False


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
    """Papers that share a strong key (PO number, invoice number, vehicle, ...) belong to one shipment."""
    uf = UnionFind()
    for i, p in enumerate(papers):
        p["strong"], p["weak"] = doc_keys(p["kind"], p["form"])
        uf.find(f"paper:{i}")
        for key in p["strong"]:
            uf.union(f"paper:{i}", f"key:{key}")
    shipments: dict[str, list[dict]] = {}
    for i, p in enumerate(papers):
        shipments.setdefault(uf.find(f"paper:{i}"), []).append(p)
    return list(shipments.values())


# ============================================================================ match
def snapshot(members: list[dict]) -> PackSnapshot:
    """Everything the match engine needs, as plain data: the papers, the PO, its goods receipts."""
    invoice = next((m["form"] for m in members if m["kind"] == "invoice"), {})
    po = next((p for p in MASTER["purchase_orders"] if p["po_number"] == norm_po(invoice.get("po_number", ""))), None)
    suppliers = {s["code"]: s for s in MASTER["suppliers"]}
    po_snap, grns, tol = None, [], Decimal("2.0")
    if po:
        supplier = suppliers[po["supplier_code"]]
        tol = Decimal(str(supplier.get("price_tolerance_pct") or 2.0))
        po_snap = POSnapshot(po["po_number"], supplier["gstin"],
                             {l["sku"].upper(): {"qty": l["qty_cartons"], "price": Decimal(str(l["price_per_carton"]))}
                              for l in po["lines"]})
        grns = [GRNSnapshot(g["grn_number"], date.fromisoformat(g["received_date"]), g["vehicle_no"],
                            {l["sku"].upper(): {"qty": l["qty_cartons"], "batch": l["batch_no"]} for l in g["lines"]})
                for g in MASTER["goods_receipts"] if g["po_number"] == po["po_number"]]
    products = {p["sku"].upper(): {"gst_rate": Decimal(str(p["gst_rate"])), "requires_coa": p["requires_coa"], "hsn": p["hsn"]}
                for p in MASTER["products"]}
    documents = [{"id": f"{m['filename']}:{m['kind']}", "doc_type": m["kind"], "data": m["form"], "flags": [],
                  "confidence": m["form"].get("confidence", 1.0), "uncertain_fields": m["form"].get("uncertain_fields", []),
                  "duplicate_of": None, "filename": m["filename"]} for m in members]
    return PackSnapshot(documents=documents, po=po_snap, grns=grns, products=products, price_tolerance_pct=tol,
                        qty_tolerance_pct=Decimal("0.0"), eway_value_tolerance_pct=Decimal("1.0"),
                        min_shelf_life_days=180, confidence_threshold=0.8)


# Code has the last word: the agent may only move a shipment to a stricter route, never a looser one.
STRICTER = {"auto_approve": 0, "wait": 1, "human_review": 2, "investigate": 2}


def stricter_route(code_route: str, agent_route: str) -> str:
    return agent_route if STRICTER.get(agent_route, 0) > STRICTER.get(code_route, 0) else code_route


def finalize_batch(batch_id: str) -> None:
    """Group the batch's papers into shipments, match each one, ask the supervisor agent to explain
    any shipment that is not a clean auto_approve, and save it to wait for a person."""
    with session_scope() as db:
        docs = db.scalars(select(Document).where(Document.batch_id == batch_id)).all()
        papers: list[dict] = []
        for doc in docs:
            for ex in db.scalars(select(Extraction).where(Extraction.document_id == doc.id)).all():
                papers.append({"kind": ex.doc_type, "form": ex.data, "filename": doc.filename, "document_id": doc.id})

        for members in group(papers):
            result = run_match(snapshot(members))
            invoice = next((m["form"] for m in members if m["kind"] == "invoice"), {})
            po_number = norm_po(invoice.get("po_number", "")) or None
            code_finding = "; ".join(i.message for i in result.issues) or "No issue found."
            route, finding = result.route, code_finding

            if result.route != "auto_approve":
                decision = supervise(po_number, result.route, result.issue_codes, code_finding,
                                     result.invoice_total, result.payable_amount, result.debit_note_amount)
                route = stricter_route(result.route, decision.route)
                finding = f"{code_finding} Agent: {decision.summary} (confidence {decision.confidence:.2f})"

            shipment = ShipmentPack(
                batch_id=batch_id,
                po_number=po_number,
                status=PackStatus.auto_approved if route == "auto_approve" else PackStatus.awaiting_approval,
                route=route,
                match_result={"issues": [{"code": i.code, "message": i.message} for i in result.issues],
                              "debit_note_amount": str(result.debit_note_amount)},
                issue_codes=result.issue_codes,
                invoice_total=result.invoice_total,
                payable_amount=result.payable_amount,
                finding=finding,
            )
            db.add(shipment)
            db.flush()
            for document_id in dict.fromkeys(m["document_id"] for m in members):
                db.add(PackDocument(pack_id=shipment.id, document_id=document_id, linked_by="key"))

        db.get(Batch, batch_id).status = "grouped"
