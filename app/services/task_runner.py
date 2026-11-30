"""
Task Runner — execute long operations outside the HTTP request.

Crawls, liveness sweeps and enrichment previously ran inside a single POST.
`/jobs/refresh` over ~230 sources can exceed any browser or proxy timeout, so
the UI hung on a request whose work continued invisibly server-side. There was
no task id, no progress, and no way to distinguish success from a dropped
connection.

Contract:
  1. The endpoint creates a task row, spawns the work, and returns a task_id
     immediately.
  2. The worker owns its OWN database session — the request-scoped session is
     closed the moment the endpoint returns.
  3. Progress is written to the row as the work proceeds; the UI polls
     GET /tasks/{id}.
  4. A crash marks the task failed with the error recorded. A task must never
     be left in "running" because something raised.

Single-process design, matching the current deployment. If this ever runs
multi-worker, tasks must move to a shared queue (Celery/RQ) — the DB row
schema here is deliberately compatible with that.
"""

import asyncio
import json
import logging
import traceback
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, Optional, Sequence, Union

from sqlalchemy.orm import Session

from app.models.database import BackgroundTask, SessionLocal

logger = logging.getLogger(__name__)

# Tasks currently in flight, so a duplicate request can be rejected rather than
# launching a second concurrent crawl over the same sources.
_running: Dict[int, asyncio.Task] = {}


class TaskHandle:
    """Passed to the worker so it can report progress without owning the row."""

    def __init__(self, task_id: int):
        self.task_id = task_id
        self._last_flush = 0.0

    def set_total(self, total: int) -> None:
        db = SessionLocal()
        try:
            row = db.query(BackgroundTask).filter(BackgroundTask.id == self.task_id).first()
            if row:
                row.total = total
                db.commit()
        finally:
            db.close()

    def progress(self, current: int, message: Optional[str] = None,
                 total: Optional[int] = None) -> None:
        """
        Record progress. Cheap enough to call per item — one small UPDATE.
        Uses a short-lived session so a long worker never holds a connection
        open across the whole run.
        """
        db = SessionLocal()
        try:
            row = db.query(BackgroundTask).filter(BackgroundTask.id == self.task_id).first()
            if not row:
                return
            row.current = current
            if total is not None:
                row.total = total
            if message:
                row.message = message[:500]
            db.commit()
        except Exception as e:
            logger.debug(f"progress update failed for task {self.task_id}: {e}")
        finally:
            db.close()


def create_task(db: Session, user_id: Optional[int], task_type: str,
                message: str = "Queued") -> BackgroundTask:
    row = BackgroundTask(
        user_id=user_id, task_type=task_type, status="pending",
        current=0, total=0, message=message,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def find_active(db: Session, user_id: Optional[int],
                task_type: Union[str, Sequence[str]]) -> Optional[BackgroundTask]:
    """Return an in-flight task of this type (or any of these types), if any.

    **`user_id` decides the scope, and it used to be ignored.** The signature
    took a `user_id` and the query never filtered on it, so every guard in the
    app was silently global: one user's batch auto-apply blocked every other
    user's, and handed them the first user's task id as "yours, already
    running". Harmless with one account; wrong the day there are two.

    * ``user_id=None`` — **global**: for work that writes shared tables
      (`ingest_jobs`, `enrich_jobs`, `liveness_sweep`, `rediscover_sources`),
      where two runs at once corrupt each other regardless of who started them.
    * ``user_id=<id>`` — **per user**: for work on that user's own rows and
      browser profile (`auto_apply`, `batch_apply`, `batch_prepare`).

    Callers must choose deliberately; the choice is the concurrency model.
    """
    types = [task_type] if isinstance(task_type, str) else list(task_type)
    q = db.query(BackgroundTask).filter(
        BackgroundTask.task_type.in_(types),
        BackgroundTask.status.in_(["pending", "running"]),
    )
    if user_id is not None:
        q = q.filter(BackgroundTask.user_id == user_id)
    return q.order_by(BackgroundTask.created_at.desc()).first()


def launch(task_id: int,
           worker: Callable[[TaskHandle, Session], Awaitable[Any]]) -> None:
    """
    Spawn `worker` on the event loop with its own DB session.

    The worker signature is (handle, db) -> awaitable result. Whatever it
    returns is JSON-serialised into the task's `result`.
    """

    async def _run() -> None:
        db = SessionLocal()
        handle = TaskHandle(task_id)
        try:
            row = db.query(BackgroundTask).filter(BackgroundTask.id == task_id).first()
            if row:
                row.status = "running"
                row.started_at = datetime.utcnow()
                row.message = "Started"
                db.commit()

            result = await worker(handle, db)

            row = db.query(BackgroundTask).filter(BackgroundTask.id == task_id).first()
            if row:
                row.status = "completed"
                row.finished_at = datetime.utcnow()
                row.message = "Completed"
                if row.total:
                    row.current = row.total
                try:
                    row.result = json.dumps(result, default=str)
                except Exception:
                    row.result = json.dumps({"result": str(result)})
                db.commit()
            logger.info(f"Task {task_id} completed")

        except asyncio.CancelledError:
            row = db.query(BackgroundTask).filter(BackgroundTask.id == task_id).first()
            if row:
                row.status = "cancelled"
                row.finished_at = datetime.utcnow()
                row.message = "Cancelled"
                db.commit()
            raise
        except Exception as e:
            # A task must never be left "running" because something raised.
            logger.error(f"Task {task_id} failed: {e}\n{traceback.format_exc()}")
            try:
                row = db.query(BackgroundTask).filter(BackgroundTask.id == task_id).first()
                if row:
                    row.status = "failed"
                    row.finished_at = datetime.utcnow()
                    row.error = f"{type(e).__name__}: {e}"[:2000]
                    row.message = "Failed"
                    db.commit()
            except Exception:
                logger.error(f"Could not record failure for task {task_id}")
        finally:
            db.close()
            _running.pop(task_id, None)

    _running[task_id] = asyncio.create_task(_run())


def serialize(row: BackgroundTask) -> Dict[str, Any]:
    """Shape returned by GET /tasks/{id} — what the UI polls."""
    result = None
    if row.result:
        try:
            result = json.loads(row.result)
        except Exception:
            result = {"raw": row.result}
    return {
        "id": row.id,
        "task_type": row.task_type,
        "status": row.status,
        "current": row.current or 0,
        "total": row.total or 0,
        "percent": row.percent,
        "message": row.message,
        "result": result,
        "error": row.error,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
    }


#: Task types owned by a SEPARATE process, which this process must never declare
#: dead. `weekly_capture` runs from Windows Task Scheduler via
#: scripts/weekly_capture.py and does its own stale-run reaping.
EXTERNALLY_OWNED_TASK_TYPES = ("weekly_capture", "validate_sources", "scheduled_batch_apply")


def reap_orphans() -> int:
    """
    Mark tasks left "running" by a restart of THIS process as failed.

    Without this a crash leaves a task running forever and the UI polls a
    spinner that can never resolve — the same invisible-hang failure the whole
    mechanism exists to remove.

    Scoped to tasks this process owns. A server restart says nothing about
    whether an external CLI is still working, and reaping its row is actively
    harmful: it was observed marking a live `weekly_capture` run "Interrupted by
    a server restart" while that run went on to capture another 400 postings.
    The row then said failed, the banner reported a failed capture, and the
    overlap guard would have let a second crawl start alongside the first.
    """
    db = SessionLocal()
    try:
        orphans = (
            db.query(BackgroundTask)
            .filter(
                BackgroundTask.status.in_(["pending", "running"]),
                BackgroundTask.task_type.notin_(EXTERNALLY_OWNED_TASK_TYPES),
            )
            .all()
        )
        for row in orphans:
            row.status = "failed"
            row.error = "Interrupted by a server restart"
            row.message = "Interrupted"
            row.finished_at = datetime.utcnow()

        # APP-1: an auto-apply runs in this process, so after a restart none
        # can still be going — but its application stays `applying`, which the
        # UI shows as a run in progress forever. Release them with the reason.
        # (`auto_apply` is deliberately not externally owned; if it ever moves
        # to a separate worker process this must move with it.)
        from app.models.database import JobApplication
        stuck = (
            db.query(JobApplication)
            .filter(JobApplication.status == "applying")
            .all()
        )
        for app in stuck:
            app.status = "requires_intervention"
            app.intervention_message = (
                "Auto-apply was interrupted by a server restart before it finished. "
                "Nothing is known to have been submitted — check the portal, then run it again."
            )
        db.commit()
        if orphans:
            logger.info(f"Reaped {len(orphans)} orphaned background task(s)")
        if stuck:
            logger.info(f"Released {len(stuck)} application(s) left 'applying' by a restart")
        return len(orphans)
    finally:
        db.close()
