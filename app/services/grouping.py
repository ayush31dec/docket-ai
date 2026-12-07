"""Which identifiers link documents into one shipment pack (refactor of grouping.py).

Strong keys (PO, e-way bill, supplier+invoice number, batch number) group documents
automatically. Vehicle numbers are weak - one lorry carries many shipments a month - so
they are never used to group on their own.

Weak keys are computed and stored on each paper (``p["weak"]``), but nothing consumes them yet:
the reconciler agent (``supervise``) does not receive them. Wiring them in is a separate change.
"""

from __future__ import annotations

from typing import Any

from app.rules.normalize import norm_invoice_no, norm_po, norm_vehicle

# Key prefixes, in one place so the producer and any future consumer agree.
PO, EWAY, INVOICE, BATCH = "po", "ewb", "inv", "batch"
VEHICLE, INVOICE_NO_ONLY = "vehicle", "invno"

# Which field on each document type refers to an invoice number.
INVOICE_REF_FIELD = {
    "invoice": "invoice_number",
    "packing_list": "invoice_number",
    "lorry_receipt": "invoice_number",
    "eway_bill": "invoice_number",
    "credit_note": "original_invoice_number",
    "debit_note": "original_invoice_number",
}


def _clean(value: Any) -> str:
    """Any extracted value as a stripped string; None and blanks become ''."""
    return "" if value is None else str(value).strip()


def _gstin(d: dict) -> str:
    return (_clean(d.get("supplier_gstin")) or _clean(d.get("consignor_gstin"))).upper()


def _batch_numbers(doc_type: str, d: dict) -> list[str]:
    """Batch numbers a document declares: per line on a packing list, one on a quality certificate."""
    if doc_type == "packing_list":
        raw = [line.get("batch_number") for line in d.get("lines") or [] if isinstance(line, dict)]
    elif doc_type == "quality_certificate":
        raw = [d.get("batch_number")]
    else:
        return []
    return [b.upper() for b in map(_clean, raw) if b]


def doc_keys(doc_type: str, d: dict) -> tuple[set[str], set[str]]:
    """Returns (strong_keys, weak_keys) for one extracted document."""
    strong: set[str] = set()
    weak: set[str] = set()

    if po := norm_po(_clean(d.get("po_number"))):
        strong.add(f"{PO}:{po}")
    if ewb := _clean(d.get("eway_bill_number")):
        strong.add(f"{EWAY}:{ewb}")
    if vehicle := norm_vehicle(_clean(d.get("vehicle_number"))):
        weak.add(f"{VEHICLE}:{vehicle}")

    ref_field = INVOICE_REF_FIELD.get(doc_type)
    if ref_field and (number := _clean(d.get(ref_field))):
        normalized = norm_invoice_no(number)
        if gstin := _gstin(d):
            strong.add(f"{INVOICE}:{gstin}:{normalized}")
        else:  # without the supplier an invoice number is not unique enough to group on
            weak.add(f"{INVOICE_NO_ONLY}:{normalized}")

    strong.update(f"{BATCH}:{b}" for b in _batch_numbers(doc_type, d))
    return strong, weak


class UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]  # path halving
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def group_documents(papers: list[dict]) -> list[list[dict]]:
    """Split papers into shipments: papers sharing a strong key (directly or through other papers)
    end up together. Sets ``p["strong"]`` and ``p["weak"]`` on every paper; keeps input order."""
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
