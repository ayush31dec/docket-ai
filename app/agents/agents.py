"""Every model call in the system lives in this file. Everything else is plain code.

Four model jobs (stage 4 split "fill the form" into classify + extract):
  classify    one uploaded file's pages -> segments: where each paper starts and ends   (Classification)
  extract     one paper's text -> its typed form (InvoiceData, PackingListData, ...)    (small model,
              then once more with the strong model if the code checks fail)
  supervise   one shipment the match engine flagged -> a plain-language finding         (SupervisorDecision)
  (vision)    one scanned page picture -> its text, in app/agents/vision.py              (copy, never interpret)

Code has the last word: `_repair_segments` makes sure every page is covered exactly once, the
validation rules in app/rules/validation.py judge every form, and the supervisor's route can only
make a shipment stricter (stricter_route in app/services/pipeline.py).

Later stages wrap every agent in the safety middleware (stage 5) and add the reconciler and the
resumable exception agent (stage 6).
"""
from __future__ import annotations

from functools import lru_cache

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import HumanMessage

from app.agents import prompts
from app.agents.context import AgentContext
from app.agents.llm import get_chat_model, model_name
from app.agents.tools.read_tools import CLASSIFIER_TOOLS, EXTRACTOR_TOOLS
from app.schemas import DOC_FAMILY, SCHEMA_BY_TYPE, Classification, DocType, SupervisorDecision
from app.workers.ratelimit import acquire

MAX_DOC_CHARS = 60_000


def _document_message(header: str, text: str) -> HumanMessage:
    return HumanMessage(f"{header}\n<document>\n{text[:MAX_DOC_CHARS]}\n</document>")


# ----------------------------------------------------------------------------- classifier
def build_classifier():
    return create_agent(
        get_chat_model("small"), tools=CLASSIFIER_TOOLS, system_prompt=prompts.CLASSIFIER,
        response_format=ToolStrategy(Classification),
        context_schema=AgentContext, name="classifier",
    )


def classify(page_texts: list[str], filename: str, ctx: AgentContext) -> Classification:
    pages = "\n\n".join(f"=== PAGE {i + 1} ===\n{t[:3000]}" for i, t in enumerate(page_texts))
    msg = _document_message(f"File: {filename}\nPages: {len(page_texts)}", pages)
    acquire()  # every model call takes a token from the one shared Redis bucket first
    result = build_classifier().invoke({"messages": [msg]}, context=ctx, config=ctx.run_config())
    out: Classification = result["structured_response"]
    return _repair_segments(out, len(page_texts))


def _repair_segments(c: Classification, n_pages: int) -> Classification:
    """Code, not AI, guarantees every page is covered exactly once and in order."""
    segs = sorted(c.segments, key=lambda s: s.start_page)
    fixed = []
    expected = 1
    for seg in segs:
        start = max(seg.start_page, expected)
        end = min(max(seg.end_page, start), n_pages)
        if start > n_pages:
            break
        if start > expected and fixed:  # gap: extend the previous segment
            fixed[-1].end_page = start - 1
        elif start > expected:
            start = expected
        seg.start_page, seg.end_page = start, end
        fixed.append(seg)
        expected = end + 1
    if not fixed:
        from app.schemas import Segment

        fixed = [Segment(doc_type=DocType.other, start_page=1, end_page=n_pages, reason="unclassified")]
    if fixed[-1].end_page < n_pages:
        fixed[-1].end_page = n_pages
    c.segments = fixed
    return c


# ----------------------------------------------------------------------------- extractors
@lru_cache(maxsize=32)
def build_extractor(doc_type: str, tier: str):
    schema = SCHEMA_BY_TYPE[DocType(doc_type)]
    family = DOC_FAMILY[DocType(doc_type)]
    return create_agent(
        get_chat_model(tier), tools=EXTRACTOR_TOOLS,
        system_prompt=prompts.EXTRACTOR.format(family=family, schema=schema.__name__),
        response_format=ToolStrategy(schema),
        context_schema=AgentContext, name=f"extractor_{family}",
    )


def extract(doc_type: str, text: str, filename: str, ctx: AgentContext, tier: str = "small",
            feedback: list[str] | None = None) -> tuple[dict, float, str]:
    header = f"File: {filename}\nDocument type: {doc_type}"
    if feedback:
        header += ("\nA previous reading failed these checks - re-read carefully: " + ", ".join(feedback))
    acquire()
    agent = build_extractor(doc_type, tier)
    result = agent.invoke({"messages": [_document_message(header, text)]}, context=ctx,
                          config=ctx.run_config([doc_type, tier]))
    data = result["structured_response"].model_dump(mode="json")
    return data, float(data.get("confidence", 0.0)), model_name(get_chat_model(tier))


# ----------------------------------------------------------------------------- supervisor
def supervise(po_number: str | None, route: str, issue_codes: list[str], finding: str,
              billed, payable, debit_note) -> SupervisorDecision:
    """Explain, in plain words, a shipment the match engine did not auto-approve."""
    acquire()
    agent = create_agent(get_chat_model("small"), tools=[], system_prompt=prompts.SUPERVISOR,
                         response_format=ToolStrategy(SupervisorDecision), context_schema=AgentContext,
                         name="supervisor")
    ctx = AgentContext(agent="supervisor")
    user = (f"PO {po_number or '(none on this shipment)'}. Match engine route: {route}. "
            f"Issue codes: {issue_codes or 'none'}. Match engine's own finding: {finding}. "
            f"Billed {billed}, pay {payable}, debit note {debit_note}.")
    result = agent.invoke({"messages": [HumanMessage(user)]}, context=ctx, config=ctx.run_config())
    return result["structured_response"]
