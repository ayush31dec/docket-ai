"""Celery tasks: thin wrappers around app/services/pipeline.py.

    POST /batches --> read_one (reader.*, one per uploaded file)
                         | when the batch's last file is read
                         v
                      finalize_batch_task (agent.*, one per batch)

A bundle scan holds several papers in one file. Its Document row becomes the *parent* of one child
Document per paper found inside it (DocStatus.split), and each child gets its own Extraction row.

Stage 4 splits read_one into main's finer chain (read -> transcribe page -> classify -> extract)
and finalize_batch into group_batch -> process_pack, so one slow page never holds up a batch.
"""
from __future__ import annotations

import time
from contextlib import contextmanager

from sqlalchemy import func, select

from app.db.models import Document, DocStatus, Extraction
from app.db.session import session_scope
from app.ingestion.storage import get_storage
from app.observability.logging import bind, clear, get_logger
from app.services.pipeline import finalize_batch, read_papers
from app.workers.celery_app import celery_app, queue_for

PROMPT_VERSION = "stage1-v1"
RETRYABLE = (ConnectionError, OSError, TimeoutError)

log = get_logger(__name__)


@contextmanager
def _observe(task: str, **ids):
    """Bind the task's ids into every log line it writes, and log how it ended and how long it took."""
    clear()
    bind(task=task, **ids)
    started = time.perf_counter()
    log.info("task_started")
    try:
        yield
        log.info("task_done", seconds=round(time.perf_counter() - started, 3))
    except Exception as exc:
        log.exception("task_failed", error=str(exc), seconds=round(time.perf_counter() - started, 3))
        raise
    finally:
        clear()


@celery_app.task(bind=True, max_retries=3, autoretry_for=RETRYABLE, retry_backoff=True)
def read_one(self, document_id: str) -> None:
    """Read one uploaded file and save one Extraction per paper inside it. When every document in
    the batch has been read, queue finalize_batch_task on the agent pool."""
    with _observe("read_one", document_id=document_id):
        with session_scope() as db:
            doc = db.get(Document, document_id)
            data = get_storage().get(doc.storage_path)
            bind(batch_id=doc.batch_id, filename=doc.filename)
            papers = read_papers(doc.filename, data)
            log.info("papers_found", count=len(papers), kinds=[p["kind"] for p in papers])

            if len(papers) == 1:
                targets = [(doc, papers[0])]
                doc.status = DocStatus.extracted
            else:
                doc.status = DocStatus.split  # parent of split children; terminal for the parent itself
                targets = []
                for i, p in enumerate(papers):
                    child = Document(batch_id=doc.batch_id, parent_id=doc.id, filename=f"{doc.filename}#{i + 1}",
                                     storage_path=doc.storage_path, status=DocStatus.extracted)
                    db.add(child)
                    db.flush()
                    targets.append((child, p))

            for target_doc, p in targets:
                db.add(Extraction(document_id=target_doc.id, doc_type=p["kind"], data=p["form"],
                                  confidence=p["form"].get("confidence", 1.0), model="gemini-3.5-flash-lite",
                                  prompt_version=PROMPT_VERSION, validation_issues=p["issues"]))

            batch_id = doc.batch_id
            remaining = db.scalar(select(func.count()).select_from(Document).where(
                Document.batch_id == batch_id, Document.parent_id.is_(None), Document.status == DocStatus.queued))

        if remaining == 0:
            log.info("batch_read", remaining=0)
            finalize_batch_task.apply_async((batch_id,), queue=queue_for("agent"))


@celery_app.task(bind=True, max_retries=3)
def finalize_batch_task(self, batch_id: str) -> None:
    """Group the batch into shipments, match each one, let the supervisor explain the flagged ones."""
    with _observe("finalize_batch", batch_id=batch_id):
        finalize_batch(batch_id)


def enqueue_document(document_id: str, priority: str = "normal") -> None:
    read_one.apply_async((document_id,), queue=queue_for("reader", priority))
