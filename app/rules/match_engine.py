"""Match engine (refactor proposal): compares every paper in a shipment pack with each
other, with the purchase order (PO) and with the goods receipt note (GRN).

Plain code by design - agents call it as a tool but never do this arithmetic themselves.
Input is a plain snapshot (no database access), so the engine is trivially testable.

Order of checks (the order issues appear in the result):
    1. review triggers   - injection text, unreadable scans, duplicates
    2. purchase order    - exists? same supplier? was the stock received at all?
    3. line by line      - qty / price / tax per SKU, and what we should actually pay
    4. transport papers  - packing list, lorry receipt, e-way bill
    5. certificates      - quality certificate present, passed, fresh enough, right batch
    6. routing           - turn the blocking issues into one of four routes

Routes:
    auto_approve  - nothing blocks, pay the invoice
    human_review  - a person must look (suspicious or unreadable paper); agents must not argue
    investigate   - a business discrepancy; agents may look into it
    wait          - no invoice yet, nothing to match
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal

from app.rules.normalize import dec, norm_vehicle, parse_date, pct_diff

BLOCK = "block"  # needs a decision before payment
INFO = "info"  # worth showing, does not block


# --- data shapes ----------------------------------------------------------------------

@dataclass
class Issue:
    code: str
    severity: str
    message: str
    evidence: dict = field(default_factory=dict)


@dataclass
class POSnapshot:
    po_number: str
    supplier_gstin: str
    lines: dict[str, dict]  # sku -> {"qty": int, "price": Decimal}


@dataclass
class GRNSnapshot:
    grn_number: str
    received_date: date | None
    vehicle_no: str
    lines: dict[str, dict]  # sku -> {"qty": int, "batch": str}


@dataclass
class PackSnapshot:
    documents: list[dict]  # {"id", "doc_type", "data", "flags", "confidence", "duplicate_of"}
    po: POSnapshot | None
    grns: list[GRNSnapshot]
    products: dict[str, dict]  # sku -> {"gst_rate": Decimal, "requires_coa": bool, "hsn": str}
    price_tolerance_pct: Decimal
    qty_tolerance_pct: Decimal
    eway_value_tolerance_pct: Decimal
    min_shelf_life_days: int
    confidence_threshold: float
    duplicate_hits: list[dict] = field(default_factory=list)  # from app.rules.dedupe


@dataclass
class MatchResult:
    ok: bool
    route: str  # auto_approve | investigate | human_review | wait
    issues: list[Issue]
    invoice_total: Decimal
    payable_amount: Decimal
    debit_note_amount: Decimal
    lines: list[dict]

    def to_json(self) -> dict:
        d = asdict(self)
        for k in ("invoice_total", "payable_amount", "debit_note_amount"):
            d[k] = str(d[k])
        for line in d["lines"]:
            for k, v in list(line.items()):
                if isinstance(v, Decimal):
                    line[k] = str(v)
        return d

    @property
    def issue_codes(self) -> list[str]:
        return sorted({i.code for i in self.issues})


# --- helpers --------------------------------------------------------------------------

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
# Issues a person (not an agent) must decide on.
HUMAN_ONLY = {"SUSPICIOUS_CONTENT", "LOW_CONFIDENCE"}


def _issue(code: str, message: str, severity: str = BLOCK, **evidence) -> Issue:
    """Build an Issue. Decimals in the evidence become strings so the result is JSON-safe."""
    return Issue(code, severity, message,
                 {k: str(v) if isinstance(v, Decimal) else v for k, v in evidence.items()})


def _docs(s: PackSnapshot, doc_type: str) -> list[dict]:
    """Documents of one type, ignoring copies already flagged as duplicates."""
    return [d for d in s.documents if d["doc_type"] == doc_type and not d.get("duplicate_of")]


@dataclass
class Totals:
    """Numbers every check needs, worked out once from the invoices and the GRNs."""

    billed: dict[str, dict]      # sku -> {"qty", "price"}, summed over all invoices in the pack
    invoice_total: Decimal
    invoice_rate: Decimal        # GST % printed on the invoice (the last invoice wins)
    supplier_gstin: str          # from the first invoice, upper-cased
    credit: Decimal              # credit notes reduce what we owe
    received: dict[str, Decimal]  # sku -> qty the warehouse booked
    grn_batches: set[str]
    received_date: date | None

    @property
    def billed_qty(self) -> Decimal:
        return sum((b["qty"] for b in self.billed.values()), Decimal("0"))


def _totals(s: PackSnapshot, invoices: list[dict]) -> Totals:
    billed: dict[str, dict] = {}
    invoice_total, rate = ZERO, Decimal("0")
    for inv in invoices:
        data = inv["data"]
        invoice_total += dec(data.get("total", 0))
        rate = dec(data.get("gst_rate", 0))
        for line in data.get("lines", []):
            sku = line["sku"].strip().upper()
            # The first price seen for a SKU is kept; quantities add up across invoices.
            b = billed.setdefault(sku, {"qty": Decimal("0"), "price": dec(line.get("price_per_carton", 0))})
            b["qty"] += dec(line.get("qty_cartons", 0), "1")

    received: dict[str, Decimal] = {}
    batches: set[str] = set()
    for g in s.grns:
        for sku, gl in g.lines.items():
            received[sku.upper()] = received.get(sku.upper(), Decimal("0")) + Decimal(gl["qty"])
            if gl.get("batch"):
                batches.add(gl["batch"].upper())

    return Totals(
        billed=billed,
        invoice_total=invoice_total,
        invoice_rate=rate,
        supplier_gstin=invoices[0]["data"].get("supplier_gstin", "").upper(),
        credit=sum((dec(n["data"].get("amount", 0)) for n in _docs(s, "credit_note")), ZERO),
        received=received,
        grn_batches=batches,
        received_date=next((g.received_date for g in s.grns if g.received_date), None),
    )


# --- 1. review triggers -------------------------------------------------------------

def _review_triggers(s: PackSnapshot) -> list[Issue]:
    """Things only a person should judge, so they are never left to an agent."""
    out = []
    for d in s.documents:
        if "possible_injection" in (d.get("flags") or []):
            out.append(_issue("SUSPICIOUS_CONTENT",
                              "Document contains text that tries to instruct the AI system; a person must review it.",
                              document_id=d["id"]))
        if d.get("confidence", 1.0) < s.confidence_threshold:
            out.append(_issue("LOW_CONFIDENCE",
                              f"{d['doc_type']} could not be read with confidence ({d.get('confidence', 0):.2f}).",
                              document_id=d["id"], uncertain_fields=d.get("uncertain_fields", [])))
    # Duplicate hits already carry their own message and evidence (see app.rules.dedupe).
    out += [Issue("POSSIBLE_DUPLICATE", BLOCK, hit["message"], hit) for hit in s.duplicate_hits]
    return out


# --- 2. purchase order --------------------------------------------------------------

def _check_po(s: PackSnapshot, t: Totals, first_invoice: dict) -> list[Issue]:
    if s.po is None:
        ref = first_invoice["data"].get("po_number") or "(none printed)"
        return [_issue("NO_PO", f"No purchase order found for PO number {ref}.", po_number=ref)]

    out = []
    if t.supplier_gstin and t.supplier_gstin != s.po.supplier_gstin.upper():
        out.append(_issue("PO_SUPPLIER_MISMATCH",
                          f"Invoice GSTIN {t.supplier_gstin} differs from the PO supplier {s.po.supplier_gstin}.",
                          invoice_gstin=t.supplier_gstin, po_gstin=s.po.supplier_gstin))
    if not s.grns:  # we cannot confirm anything was delivered
        out.append(_issue("NO_GRN", "The warehouse has not recorded receiving these goods yet.",
                          po_number=s.po.po_number))
    return out


# --- 3. line by line ----------------------------------------------------------------

def _check_lines(s: PackSnapshot, t: Totals) -> tuple[list[Issue], list[dict], Decimal]:
    """Check each billed SKU and work out what we would pay for it.

    Where a line is wrong we pay the *lower, trusted* figure: the PO price instead of an
    inflated price, and never more cartons than ordered or received. Returns the issues,
    the per-line detail, and the payable subtotal including GST (before credit notes).
    """
    issues, lines, payable_sub = [], [], ZERO

    for sku, b in sorted(t.billed.items()):
        po_line = s.po.lines.get(sku) if s.po else None
        prod = s.products.get(sku, {})
        pay_qty, pay_price = b["qty"], b["price"]

        if s.po and po_line is None:
            issues.append(_issue("ITEM_NOT_ON_PO", f"{sku} is billed but not on {s.po.po_number}.", sku=sku))

        if po_line is not None:
            po_price = dec(po_line["price"])
            diff = pct_diff(b["price"], po_price)
            if diff > s.price_tolerance_pct:  # only overcharging counts; a lower price is fine
                issues.append(_issue("PRICE_MISMATCH",
                                     f"{sku}: billed ₹{b['price']} per carton vs PO price ₹{po_price} "
                                     f"({diff}% higher, tolerance {s.price_tolerance_pct}%).",
                                     sku=sku, billed_price=b["price"], po_price=po_price, diff_pct=diff))
                pay_price = po_price
            if b["qty"] > Decimal(po_line["qty"]):
                issues.append(_issue("OVER_ORDER_QTY",
                                     f"{sku}: billed {b['qty']} cartons but only {po_line['qty']} were ordered.",
                                     sku=sku, billed=b["qty"], ordered=po_line["qty"]))
                pay_qty = min(pay_qty, Decimal(po_line["qty"]))

        if s.grns:  # without a GRN the NO_GRN issue already covers this
            got = t.received.get(sku, Decimal("0"))
            if b["qty"] > got * (1 + s.qty_tolerance_pct / 100):
                issues.append(_issue("SHORT_SHIPMENT",
                                     f"{sku}: billed {b['qty']} cartons; warehouse received {got}.",
                                     sku=sku, billed=b["qty"], received=got))
                pay_qty = min(pay_qty, got)

        if prod and dec(prod["gst_rate"]) != t.invoice_rate:
            issues.append(_issue("TAX_RATE_MISMATCH",
                                 f"{sku}: invoice charges GST {t.invoice_rate}% but HSN {prod.get('hsn')} "
                                 f"carries {prod['gst_rate']}%.",
                                 sku=sku, invoice_rate=t.invoice_rate, expected_rate=str(prod["gst_rate"])))

        # Pay GST at the product's own rate (the invoice rate if the product is unknown).
        rate = dec(prod.get("gst_rate", t.invoice_rate or 0))
        payable_sub += (pay_qty * pay_price).quantize(CENT) * (1 + rate / 100)
        lines.append({"sku": sku, "billed_qty": b["qty"], "billed_price": b["price"],
                      "received_qty": t.received.get(sku), "pay_qty": pay_qty, "pay_price": pay_price})

    return issues, lines, payable_sub


# --- 4. transport papers ------------------------------------------------------------

def _check_transport(s: PackSnapshot, t: Totals) -> list[Issue]:
    out = []

    for pl in _docs(s, "packing_list"):
        packed = dec(pl["data"].get("total_cartons", 0), "1")
        if packed != t.billed_qty:
            out.append(_issue("PACKING_QTY_MISMATCH",
                              f"Packing list shows {packed} cartons; invoice bills {t.billed_qty}.",
                              packed=packed, billed=t.billed_qty))

    lr_vehicles = set()
    for lr in _docs(s, "lorry_receipt"):
        carried = dec(lr["data"].get("packages", 0), "1")
        lr_vehicles.add(norm_vehicle(lr["data"].get("vehicle_number", "")))
        if carried != t.billed_qty:
            # Before the warehouse has counted, the lorry receipt is just a hint, not a blocker.
            out.append(_issue("LR_QTY_MISMATCH",
                              f"Transporter carried {carried} cartons; invoice bills {t.billed_qty}.",
                              severity=BLOCK if s.grns else INFO, carried=carried, billed=t.billed_qty))

    for ewb in _docs(s, "eway_bill"):
        d = ewb["data"]
        value = dec(d.get("total_value", 0))
        diff = abs(pct_diff(value, t.invoice_total)) if t.invoice_total else Decimal("0")
        if diff > s.eway_value_tolerance_pct:
            out.append(_issue("EWAY_VALUE_MISMATCH",
                              f"E-way bill value ₹{value} vs invoice total ₹{t.invoice_total}.",
                              eway_value=value, invoice_total=t.invoice_total))
        eway_gstin = d.get("supplier_gstin")
        if eway_gstin and t.supplier_gstin and eway_gstin.upper() != t.supplier_gstin:
            out.append(_issue("EWAY_GSTIN_MISMATCH",
                              f"E-way bill supplier GSTIN {eway_gstin} differs from invoice {t.supplier_gstin}."))
        vehicle = norm_vehicle(d.get("vehicle_number", ""))
        if vehicle and lr_vehicles and vehicle not in lr_vehicles:
            out.append(_issue("VEHICLE_MISMATCH",
                              f"E-way bill vehicle {d.get('vehicle_number')} is not the lorry receipt's vehicle.",
                              eway_vehicle=d.get("vehicle_number"), lr_vehicles=sorted(lr_vehicles)))
    return out


# --- 5. quality certificates (COA) --------------------------------------------------

def _check_certificates(s: PackSnapshot, t: Totals) -> list[Issue]:
    out = []
    coas = _docs(s, "quality_certificate")

    # A SKU is covered if a certificate names it, or names a batch the warehouse received for it.
    batch_to_sku = {gl["batch"].upper(): sku
                    for g in s.grns for sku, gl in g.lines.items() if gl.get("batch")}
    covered = set()
    for c in coas:
        if c["data"].get("sku"):
            covered.add(c["data"]["sku"].strip().upper())
        covered.add(batch_to_sku.get((c["data"].get("batch_number") or "").upper()))
    missing = [sku for sku in t.billed if s.products.get(sku, {}).get("requires_coa") and sku not in covered]
    if missing:
        out.append(_issue("MISSING_COA", f"No quality certificate for {', '.join(missing)}, which require one.",
                          skus=missing))

    # Shelf life is counted from the day goods arrived (today, if not yet received).
    reference_day = t.received_date or date.today()
    for c in coas:
        d = c["data"]
        batch = d.get("batch_number")
        if str(d.get("result", "")).strip().upper() != "PASS":
            out.append(_issue("COA_FAILED", f"Quality certificate {d.get('certificate_number')} did not pass."))
        expiry = parse_date(d.get("expiry_date", ""))
        if expiry and (expiry - reference_day).days < s.min_shelf_life_days:
            days = (expiry - reference_day).days
            out.append(_issue("SHORT_SHELF_LIFE",
                              f"Batch {batch} expires {expiry.isoformat()}, "
                              f"{days} days after receipt (minimum {s.min_shelf_life_days}).",
                              expiry=expiry.isoformat(), days=days))
        if t.grn_batches and batch and batch.upper() not in t.grn_batches:
            out.append(_issue("COA_BATCH_MISMATCH",
                              f"Certificate batch {batch} was not received by the warehouse.",
                              coa_batch=batch, grn_batches=sorted(t.grn_batches)))
    return out


# --- 6. routing and money -----------------------------------------------------------

def _route(blocking: list[Issue]) -> str:
    if not blocking:
        return "auto_approve"
    if any(i.code in HUMAN_ONLY for i in blocking):
        return "human_review"
    return "investigate"


def run_match(s: PackSnapshot) -> MatchResult:
    issues = _review_triggers(s)

    invoices = _docs(s, "invoice")
    if not invoices:
        issues.append(_issue("MISSING_INVOICE", "Shipping papers received but no invoice yet; the pack will wait.",
                             severity=INFO))
        return MatchResult(False, "wait", issues, ZERO, ZERO, ZERO, [])

    t = _totals(s, invoices)
    issues += _check_po(s, t, invoices[0])
    line_issues, lines, payable_sub = _check_lines(s, t)
    issues += line_issues + _check_transport(s, t) + _check_certificates(s, t)

    blocking = [i for i in issues if i.severity == BLOCK]
    owed = t.invoice_total - t.credit  # what the invoice says we owe after credit notes

    # What we are willing to pay: the corrected lines minus credit notes, never negative.
    payable = max(ZERO, (payable_sub - t.credit).quantize(CENT))
    # Nothing to dispute (or only rounding, under ₹1 apart): just pay what was billed.
    if not blocking or abs(owed - payable) < Decimal("1.00"):
        payable = max(ZERO, owed)
    # Anything billed above what we pay becomes a debit note back to the supplier.
    debit = max(ZERO, (owed - payable).quantize(CENT))

    return MatchResult(not blocking, _route(blocking), issues, t.invoice_total, payable, debit, lines)
