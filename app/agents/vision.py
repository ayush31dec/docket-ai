"""Page transcription with a vision model (our 'OCR'). Runs on the reader workers, one task per
page, so a 40-page bundle is read by many workers at once. Answers are cached in LLMCache."""

from __future__ import annotations

import base64
import hashlib

from langchain_core.messages import HumanMessage, SystemMessage

from app.agents import prompts
from app.agents.context import AgentContext
from app.agents.llm import get_chat_model, model_name
from app.config import settings
from app.db.models import LLMCache
from app.db.session import session_scope

def transcribe_page(png: bytes, *, file_hash: str, page_index: int, ctx: AgentContext) -> str:
    model = get_chat_model("vision")
    name = model_name(model)
    key = hashlib.sha256(f"ocr|{file_hash}|{page_index}|{name}|{settings.prompt_version}".encode()).hexdigest()
    with session_scope() as s:
        cached = s.get(LLMCache, key)
        if cached is not None:
            return cached.value["text"]

    b64 = base64.b64encode(png).decode()
    messages = [
        SystemMessage(prompts.TRANSCRIBE),
        HumanMessage(content=[
            {"type": "text", "text": f"Transcribe page {page_index + 1}."},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
        ]),
    ]
    if settings.llm_provider != "fake":
        from app.workers.ratelimit import acquire

        acquire()
    response = model.invoke(messages, config=ctx.run_config(["vision"]))
    text = response.content if isinstance(response.content, str) else "".join(
        b.get("text", "") for b in response.content if isinstance(b, dict))
    with session_scope() as s:
        s.merge(LLMCache(key=key, value={"text": text}))
    return text
