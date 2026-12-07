"""Every model call in the system lives in this file. Everything else is plain code.

Stage 1 has three model jobs, carried over unchanged from step 6:
  transcribe   one scanned page picture -> its text           (copy, never interpret)
  fill_form    one paper's text -> its typed form              (InvoiceData, PackingListData, ...)
  supervise    one shipment the match engine flagged -> a plain-language finding (SupervisorDecision)

Code has the last word: the supervisor's route can only make a shipment stricter, never looser.
That rule is enforced in app/services/pipeline.py (stricter_route), not here.

Later stages replace transcribe/fill_form with main's classifier, extractor and vision agents
(stage 4), wrap every agent in the safety middleware (stage 5), and add the reconciler and the
resumable exception agent (stage 6).
"""
from __future__ import annotations

import base64

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import HumanMessage, SystemMessage

from app.agents import prompts
from app.agents.context import AgentContext
from app.agents.llm import get_chat_model
from app.config import settings
from app.workers.ratelimit import acquire
from app.schemas import (
    EwayBillData,
    InvoiceData,
    LorryReceiptData,
    PackingListData,
    QualityCertificateData,
    SupervisorDecision,
)

FORMS = {"invoice": InvoiceData, "packing_list": PackingListData, "lorry_receipt": LorryReceiptData,
         "eway_bill": EwayBillData, "quality_certificate": QualityCertificateData}


def _reader_model():
    """The model that reads papers. Built directly (not via get_chat_model) so the client keeps its
    own retries, as in step 6; stage 5 moves retries into visible middleware."""
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(model=settings.model_small, google_api_key=settings.google_api_key or None)


# ----------------------------------------------------------------------------- reading
def transcribe(png: bytes) -> str:
    """One page picture in, its text out. The model's whole job here: copy, do not interpret."""
    acquire()  # every model call takes a token from the one shared Redis bucket first
    image = "data:image/png;base64," + base64.b64encode(png).decode()
    reply = _reader_model().invoke([SystemMessage(prompts.TRANSCRIBE),
                                    HumanMessage(content=[{"type": "text", "text": "Transcribe this page."},
                                                          {"type": "image_url", "image_url": {"url": image}}])])
    return reply.content if isinstance(reply.content, str) else "".join(
        b.get("text", "") for b in reply.content if isinstance(b, dict))


def fill_form(kind: str, text: str) -> dict:
    """One paper's text in, its typed form out (the schema for `kind`, from app/schemas.py)."""
    acquire()
    agent = create_agent(_reader_model(), tools=[], system_prompt=prompts.FILL,
                         response_format=ToolStrategy(FORMS[kind]))
    return agent.invoke({"messages": [HumanMessage(content=text)]})["structured_response"].model_dump()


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
