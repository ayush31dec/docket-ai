"""Celery: bulk orchestration.

Two worker pools consume different queues, so each one scales for its own reason:
  reader.*  - read an uploaded file: pick a reader, split a bundle, fill and check each paper
  agent.*   - group a batch into shipments, match them, run the supervisor agent

Each pool listens to urgent, normal and bulk queues in that order. With the Redis broker a worker
pops from the first non-empty queue in its list, so urgent work is never stuck behind a backlog.

Stage 2 adds the observability hooks main has here (worker_process_init / worker_ready). Stage 3
adds the beat schedule (reap stale work).
"""
from __future__ import annotations

from celery import Celery

from app.config import settings

PRIORITIES = ("urgent", "normal", "bulk")
READER_QUEUES = [f"reader.{p}" for p in PRIORITIES]
AGENT_QUEUES = [f"agent.{p}" for p in PRIORITIES]

celery_app = Celery("docket-ai", broker=settings.redis_url, include=["app.workers.tasks"])
celery_app.conf.update(
    task_ignore_result=True,  # results live in PostgreSQL, not in the broker
    task_acks_late=True,  # a task is removed from the queue only after it finishes...
    task_reject_on_worker_lost=True,  # ...so a killed worker's task is redelivered
    worker_prefetch_multiplier=1,
    broker_transport_options={"visibility_timeout": 3600},
    broker_connection_retry_on_startup=True,
    task_default_queue="agent.normal",
    task_serializer="json",
    accept_content=["json"],
    timezone="UTC",
)


def queue_for(kind: str, priority: str = "normal") -> str:
    p = priority if priority in PRIORITIES else "normal"
    return f"{kind}.{p}"
