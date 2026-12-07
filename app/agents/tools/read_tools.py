"""Read-only tools the classifier and the extractors may call. They only query; none can change data.

Stage 4 has just these six. The reconciler / exception-agent tools (find_related_docs, match_engine,
po_grn_lookup, similar_cases, ...) arrive in stage 6.
"""

from __future__ import annotations

import json

from langchain.tools import ToolRuntime, tool
from sqlalchemy import func, select

from app.agents.context import AgentContext
from app.db.models import Document, Product, Supplier
from app.db.session import session_scope
from app.rules.normalize import gstin_is_valid
from app.schemas import DocType


def _j(obj) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False)


# ---------------------------------------------------------------- classifier tools
@tool
def page_text(page_number: int, runtime: ToolRuntime[AgentContext]) -> str:
    """Full text of one page (1-based) of the document being classified."""
    with session_scope() as s:
        doc = s.get(Document, runtime.context.document_id)
        pages = doc.page_texts or []
        if not 1 <= page_number <= len(pages):
            return f"Page {page_number} does not exist; the document has {len(pages)} pages."
        return pages[page_number - 1] or "(page is blank or unreadable)"


@tool
def page_image(page_number: int, runtime: ToolRuntime[AgentContext]) -> str:
    """Re-read one page (1-based) with the vision model. Use only when page_text looks
    garbled or empty, e.g. a stamp or handwriting covers key fields."""
    from app.agents.vision import transcribe_page
    from app.ingestion.readers import render_page_png
    from app.ingestion.storage import get_storage

    with session_scope() as s:
        doc = s.get(Document, runtime.context.document_id)
        root = s.get(Document, doc.parent_id) if doc.parent_id else doc
        offset = (doc.page_start or 1) - 1
        data = get_storage().get(root.storage_path)
        png = render_page_png(root.filename, data, offset + page_number - 1)
        return transcribe_page(png, file_hash=root.file_hash or root.id, page_index=offset + page_number - 1,
                               ctx=runtime.context)


@tool
def doc_type_catalog() -> str:
    """The document types this system handles and how to recognise each one."""
    return _j({
        DocType.invoice.value: "Title 'Tax Invoice'/'Invoice'; seller GSTIN, invoice no., line items with prices, GST, total.",
        DocType.packing_list.value: "Title 'Packing List'; cartons per item, batch numbers, weights; usually no prices.",
        DocType.lorry_receipt.value: "Transporter's 'Lorry Receipt', 'LR', 'Consignment Note' or 'Bill of Lading'; "
                                     "vehicle number, packages, consignor/consignee.",
        DocType.eway_bill.value: "'E-Way Bill'; 12-digit EWB number, GSTINs, HSN codes, vehicle, validity.",
        DocType.quality_certificate.value: "'Certificate of Analysis'/'Quality Certificate'; batch, test results, "
                                           "manufacture and expiry dates, PASS/FAIL.",
        DocType.credit_note.value: "'Credit Note'; reduces an earlier invoice; references the original invoice.",
        DocType.debit_note.value: "'Debit Note'; increases or disputes an earlier invoice.",
        DocType.other.value: "Anything else (cover letters, blank pages, advertisements).",
    })


# ---------------------------------------------------------------- extractor tools
@tool
def hsn_lookup(code: str) -> str:
    """Look up a product by SKU or HSN code: name, HSN, expected GST rate, units per carton."""
    with session_scope() as s:
        q = code.strip().upper()
        rows = s.scalars(select(Product).where((func.upper(Product.sku) == q) | (Product.hsn == q))).all()
        if not rows:
            return f"No product found for '{code}'."
        return _j([{"sku": p.sku, "name": p.name, "hsn": p.hsn, "gst_rate": p.gst_rate,
                    "units_per_carton": p.units_per_carton} for p in rows])


@tool
def gstin_check(gstin: str) -> str:
    """Validate a GSTIN's format and checksum, and look it up in the supplier master."""
    g = gstin.strip().upper()
    valid = gstin_is_valid(g)
    with session_scope() as s:
        sup = s.scalars(select(Supplier).where(Supplier.gstin == g)).first()
        return _j({"gstin": g, "format_and_checksum_valid": valid,
                   "known_supplier": sup.name if sup else None,
                   "hint": None if valid else "Check for misread characters (0/O, 1/I, 5/S, 8/B)."})


@tool
def unit_convert(quantity: float, from_unit: str, to_unit: str, sku: str) -> str:
    """Convert between units, cartons, cases and kg for a SKU (cartons and cases are the same)."""
    with session_scope() as s:
        p = s.scalars(select(Product).where(func.upper(Product.sku) == sku.strip().upper())).first()
        if not p:
            return f"Unknown SKU '{sku}'."
        per_carton = {"carton": 1, "case": 1, "unit": p.units_per_carton, "kg": float(p.carton_weight_kg)}
        f, t = from_unit.lower().rstrip("s"), to_unit.lower().rstrip("s")
        if f not in per_carton or t not in per_carton:
            return "Units must be one of: unit, carton, case, kg."
        cartons = quantity / float(per_carton[f])
        return _j({"quantity": round(cartons * float(per_carton[t]), 3), "unit": t})


CLASSIFIER_TOOLS = [page_text, page_image, doc_type_catalog]
EXTRACTOR_TOOLS = [hsn_lookup, gstin_check, unit_convert]
