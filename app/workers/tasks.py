"""Celery tasks: thin wrappers around app/services/pipeline.py. One small task per step, so one slow
page or one slow paper never holds up the rest of the batch.

    POST /batches --> read_document        (reader.*, one per uploaded file)
                         | scans: one page task each        | text/JSON: straight on
                         v                                   v
                      transcribe_page      (reader.*)     classify_document (agent.*, one per file)
                         | last page done                    | one paper, or one child per paper
                         +-------------------------------->  v
                                                          extract_document (agent.*, one per paper)
                         | when the batch's last paper is done
                         v
                      group_batch (agent.*, one per batch) --> process_pack (agent.*, one per shipment)
                                                                        | route = investigate
                                                                        v
                                      investigate_pack (agent.*) <--> resume_pack (after a person decides)

Every task is safe to run twice: each step claims its file first (one atomic UPDATE), so a redelivered
or duplicated message does nothing; reap_stale (run by celery beat) gives abandoned work back to the queue.

A bundle scan holds several papers in one file. Its Document row becomes the *parent* of one child
Document per paper the classifier finds inside it (DocStatus.split), and each child is extracted on its own.
"""
from __future__ import annotations

import time
from contextlib import contextmanager

import httpx
import redis

from app.config import settings
from app.db.models import DocStatus
from app.observability.logging import bind, clear, get_logger
from app.services import pipeline
from app.workers.celery_app import celery_app, queue_for

# Transient: network blips and the model API dropping a connection (httpx.RemoteProtocolError, ReadTimeout, ...).
RETRYABLE = (ConnectionError, OSError, TimeoutError, httpx.TransportError)

log = get_logger(__name__)
_redis = redis.Redis.from_url(settings.redis_url)
DAY = 86400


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


def enqueue_document(document_id: str, priority: str = "normal") -> None:
    read_document.apply_async((document_id,), queue=queue_for("reader", priority))


# ------------------------------------------------------------------------------- reading
@celery_app.task(bind=True, max_retries=3, autoretry_for=RETRYABLE, retry_backoff=True, retry_jitter=True)
def read_document(self, document_id: str) -> None:
    """Detect the format and get each page's text. Scans fan out to one transcribe_page task per page."""
    with _observe("read_document", document_id=document_id):
        try:
            out = pipeline.read_step(document_id)
        except Exception as exc:
            pipeline.release_document(document_id, str(exc))  # so the retry (or the reaper) can claim it again
            _after_terminal(document_id)  # if that was the last attempt, the batch must not wait for it
            raise
        prio = pipeline.priority_of_doc(document_id)
        if out["next"] == "skip":
            log.info("claim_not_won")  # another worker has it, or it is already read: nothing to do
        elif out["next"] == "vision":
            _redis.delete(f"pages_done:{document_id}", f"classify_queued:{document_id}")
            _redis.set(f"pages_total:{document_id}", len(out["pages"]), ex=DAY)
            log.info("pages_to_transcribe", count=len(out["pages"]))
            for page_index in out["pages"]:
                transcribe_page.apply_async((document_id, page_index), queue=queue_for("reader", prio))
        elif out["next"] == "classify":
            classify_document.apply_async((document_id,), queue=queue_for("agent", prio))
        else:  # "done": government JSON, nothing left to read
            _after_terminal(document_id)


@celery_app.task(bind=True, max_retries=5, autoretry_for=RETRYABLE, retry_backoff=True, retry_jitter=True)
def transcribe_page(self, document_id: str, page_index: int) -> None:
    """One scanned page per task, so a 40-page bundle is read by many workers at once. The last page to
    finish (counted in a Redis set, so a redelivered page counts once) queues the classifier, once."""
    with _observe("transcribe_page", document_id=document_id, page=page_index):
        pipeline.transcribe_step(document_id, page_index)
        _redis.sadd(f"pages_done:{document_id}", page_index)
        _redis.expire(f"pages_done:{document_id}", DAY)
        total = int(_redis.get(f"pages_total:{document_id}") or 0)
        if _redis.scard(f"pages_done:{document_id}") >= total and _redis.set(
                f"classify_queued:{document_id}", 1, nx=True, ex=DAY):
            pipeline.mark_read(document_id)
            log.info("all_pages_read", pages=total)
            classify_document.apply_async((document_id,),
                                          queue=queue_for("agent", pipeline.priority_of_doc(document_id)))


# ------------------------------------------------------------------------------- agents
@celery_app.task(bind=True, max_retries=3, autoretry_for=RETRYABLE, retry_backoff=True, retry_jitter=True)
def classify_document(self, document_id: str) -> None:
    """The classifier agent splits the file into papers. Each paper then goes to extract_document."""
    with _observe("classify_document", document_id=document_id):
        try:
            ready = pipeline.classify_step(document_id)
        except Exception as exc:
            pipeline.release_document(document_id, str(exc), back_to=DocStatus.read)
            _after_terminal(document_id)  # if that was the last attempt, the batch must not wait for it
            raise
        prio = pipeline.priority_of_doc(document_id)
        for child_id in ready:
            extract_document.apply_async((child_id,), queue=queue_for("agent", prio))
        if not ready:  # nothing to extract (cover letter), or another worker already did this
            _after_terminal(document_id)


@celery_app.task(bind=True, max_retries=3, autoretry_for=RETRYABLE, retry_backoff=True, retry_jitter=True)
def extract_document(self, document_id: str) -> None:
    """The extractor agent fills the paper's form; code checks it; one retry with a stronger model."""
    with _observe("extract_document", document_id=document_id):
        try:
            pipeline.extract_step(document_id)
        except Exception as exc:
            pipeline.release_document(document_id, str(exc), back_to=DocStatus.ready)
            _after_terminal(document_id)  # if that was the last attempt, the batch must not wait for it
            raise
        _after_terminal(document_id)


def _after_terminal(document_id: str) -> None:
    """A paper reached a final state: if it was the batch's last, queue the grouping step."""
    batch_id = pipeline.batch_of(document_id)
    if batch_id:
        _queue_group_if_last(batch_id)


def _queue_group_if_last(batch_id: str) -> None:
    if pipeline.try_finish_batch(batch_id):  # true for exactly one worker, however many finish together
        log.info("batch_read", batch_id=batch_id)
        group_batch.apply_async((batch_id,), queue=queue_for("agent", "urgent"))


@celery_app.task(bind=True, max_retries=3, autoretry_for=RETRYABLE, retry_backoff=True)
def group_batch(self, batch_id: str) -> None:
    """Group the batch's papers into shipments (plain code), then match each shipment on its own task."""
    with _observe("group_batch", batch_id=batch_id):
        for pack_id in pipeline.group_step(batch_id):
            process_pack.apply_async((pack_id,),
                                     queue=queue_for("agent", pipeline.priority_of_pack(pack_id)))


@celery_app.task(bind=True, max_retries=3, autoretry_for=RETRYABLE, retry_backoff=True, retry_jitter=True)
def process_pack(self, pack_id: str) -> None:
    """Match one shipment; the supervisor explains it if it is not a clean auto_approve."""
    with _observe("process_pack", pack_id=pack_id):
        route = pipeline.process_pack_step(pack_id)
        if route == "investigate":
            investigate_pack.apply_async((pack_id,), queue=queue_for("agent", pipeline.priority_of_pack(pack_id)))


@celery_app.task(bind=True, max_retries=4, autoretry_for=RETRYABLE, retry_backoff=True, retry_jitter=True)
def investigate_pack(self, pack_id: str) -> None:
    """The exception agent investigates one shipment, then stops at its proposed actions until a person decides."""
    with _observe("investigate_pack", pack_id=pack_id):
        pipeline.investigate_step(pack_id)


@celery_app.task(bind=True, max_retries=4, autoretry_for=RETRYABLE, retry_backoff=True, retry_jitter=True)
def resume_pack(self, pack_id: str, resume: dict) -> None:
    """A person decided: continue the agent from its saved checkpoint (any worker can do this)."""
    with _observe("resume_pack", pack_id=pack_id):
        pipeline.resume_step(pack_id, resume)


# ------------------------------------------------------------------------------- housekeeping
@celery_app.task
def reap_stale() -> dict:
    """Run by celery beat every minute: put back work whose worker went quiet for longer than the lease."""
    with _observe("reap_stale"):
        found = pipeline.reap_stale()
        for document_id in found["read"]:
            read_document.apply_async((document_id,), queue=queue_for("reader", "urgent"))
        for document_id in found["classify"]:
            classify_document.apply_async((document_id,), queue=queue_for("agent", "urgent"))
        for document_id in found["extract"]:
            extract_document.apply_async((document_id,), queue=queue_for("agent", "urgent"))
        for pack_id in found["process"]:
            process_pack.apply_async((pack_id,), queue=queue_for("agent", "urgent"))
        for pack_id in found["investigate"]:
            investigate_pack.apply_async((pack_id,), queue=queue_for("agent", "urgent"))
        for batch_id in found["finish"]:
            _queue_group_if_last(batch_id)
        counts = {kind: len(ids) for kind, ids in found.items()}
        if any(counts.values()):
            log.warning("requeued_stale_work", **counts)
        return counts
