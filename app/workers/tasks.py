"""Celery tasks: thin wrappers around app/services/pipeline.py.

    POST /batches --> read_one (reader.*, one per uploaded file)
                         | when the batch's last file is read
                         v
                      finalize_batch_task (agent.*, one per batch)

Every task is safe to run twice: read_one claims its file first, so a redelivered or duplicated
message does nothing; reap_stale (run by celery beat) gives abandoned work back to the queue.

A bundle scan holds several papers in one file. Its Document row becomes the *parent* of one child
Document per paper found inside it (DocStatus.split), and each child gets its own Extraction row.

Stage 4 splits read_one into main's finer chain (read -> transcribe page -> classify -> extract)
and finalize_batch into group_batch -> process_pack, so one slow page never holds up a batch.
"""
from __future__ import annotations

import time
from contextlib import contextmanager

from app.db.models import Document, DocStatus, Extraction
from app.db.session import session_scope
from app.ingestion.storage import get_storage
from app.observability.logging import bind, clear, get_logger
from app.services.pipeline import (claim_document, finalize_batch, read_papers, reap_stale as find_stale_work,
                                   release_document, try_finish_batch)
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
    """Read one uploaded file and save one Extraction per paper inside it. When the batch's last
    file is done, queue finalize_batch_task on the agent pool."""
    with _observe("read_one", document_id=document_id):
        if not claim_document(document_id, {DocStatus.queued}, DocStatus.reading):
            log.info("claim_not_won")  # another worker has it, or it is already read: nothing to do
            return
        try:
            batch_id = _read_and_save(document_id)
        except Exception as exc:
            release_document(document_id, str(exc))  # so the retry (or the reaper) can claim it again
            raise
        _queue_finalize_if_last(batch_id)


def _read_and_save(document_id: str) -> str:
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
        return doc.batch_id


def _queue_finalize_if_last(batch_id: str) -> None:
    if try_finish_batch(batch_id):  # true for exactly one worker, however many finish together
        log.info("batch_read")
        finalize_batch_task.apply_async((batch_id,), queue=queue_for("agent"))


@celery_app.task(bind=True, max_retries=3)
def finalize_batch_task(self, batch_id: str) -> None:
    """Group the batch into shipments, match each one, let the supervisor explain the flagged ones."""
    with _observe("finalize_batch", batch_id=batch_id):
        finalize_batch(batch_id)


def enqueue_document(document_id: str, priority: str = "normal") -> None:
    read_one.apply_async((document_id,), queue=queue_for("reader", priority))


@celery_app.task
def reap_stale() -> dict:
    """Run by celery beat every minute: put back work whose worker went quiet for longer than the lease."""
    with _observe("reap_stale"):
        found = find_stale_work()
        for document_id in found["read"]:
            read_one.apply_async((document_id,), queue=queue_for("reader", "urgent"))
        for batch_id in found["finish"]:
            _queue_finalize_if_last(batch_id)
        counts = {kind: len(ids) for kind, ids in found.items()}
        if any(counts.values()):
            log.warning("requeued_stale_work", **counts)
        return counts
