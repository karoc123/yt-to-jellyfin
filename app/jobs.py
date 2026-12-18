"""SQLite-backed job queue with atomic claims, deduplication and crash recovery."""

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.db import connect, utc_str

logger = logging.getLogger(__name__)


@dataclass
class Job:
    """Row of the jobs table. Status: pending, running, completed, failed, cancelled."""

    id: str
    type: str
    payload: dict[str, Any]
    status: str = "pending"
    progress: int = 0
    error_message: str | None = None
    created_at: str = ""
    started_at: str | None = None
    completed_at: str | None = None
    next_attempt_at: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> Job:
        return cls(**{**dict(row), "payload": json.loads(row["payload"] or "{}")})


def enqueue(
    job_type: str,
    payload: dict[str, Any],
    deduplicate_key: str | None = None,
    unique: bool = False,
) -> Job | None:
    """Add a pending job; returns None when an open (pending/running) duplicate exists.

    `deduplicate_key` names a payload key (e.g. "video_id") that must not match an open job
    of the same type. With `unique=True` any open job of the same type blocks the enqueue.
    """
    job = Job(
        id=f"job_{uuid.uuid4().hex[:12]}", type=job_type, payload=payload, created_at=utc_str()
    )
    duplicate = "SELECT 1 FROM jobs WHERE type = ? AND status IN ('pending', 'running')"
    with connect() as conn:
        if unique and conn.execute(duplicate, (job_type,)).fetchone():
            return None
        value = str(payload.get(deduplicate_key) or "") if deduplicate_key else ""
        if (
            value
            and conn.execute(
                duplicate + " AND CAST(json_extract(payload, '$.' || ?) AS TEXT) = ?",
                (job_type, deduplicate_key, value),
            ).fetchone()
        ):
            logger.info(
                "Not enqueued: %s for %s=%s is already open", job_type, deduplicate_key, value
            )
            return None
        conn.execute(
            "INSERT INTO jobs (id, type, payload, created_at) VALUES (?, ?, ?, ?)",
            (job.id, job.type, json.dumps(payload), job.created_at),
        )
    return job


def claim_next() -> Job | None:
    """Atomically mark the oldest ready pending job as running and return it."""
    now = utc_str()
    with connect() as conn:
        row = conn.execute(
            """
            UPDATE jobs SET status = 'running', started_at = ?, next_attempt_at = NULL
            WHERE id = (
                SELECT id FROM jobs
                WHERE status = 'pending' AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                ORDER BY created_at LIMIT 1
            )
            RETURNING *
            """,
            (now, now),
        ).fetchone()
    return Job.from_row(row) if row else None


def get(job_id: str) -> Job | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return Job.from_row(row) if row else None


def _update(sql: str, *params: Any) -> int:
    with connect() as conn:
        return conn.execute(sql, params).rowcount


def defer(job_id: str, next_attempt_at: str) -> None:
    """Return a running job to the queue for a later attempt."""
    _update(
        """
        UPDATE jobs
        SET status = 'pending', next_attempt_at = ?, started_at = NULL,
            progress = 0, error_message = NULL
        WHERE id = ? AND status = 'running'
        """,
        next_attempt_at,
        job_id,
    )


def update_progress(job_id: str, progress: int) -> None:
    _update("UPDATE jobs SET progress = ? WHERE id = ?", max(0, min(100, int(progress))), job_id)


def update_payload(job_id: str, updates: dict[str, Any]) -> None:
    """Merge keys into the job's payload JSON."""
    _update(
        "UPDATE jobs SET payload = json_patch(payload, ?) WHERE id = ?", json.dumps(updates), job_id
    )


def mark_completed(job_id: str) -> None:
    _update(
        "UPDATE jobs SET status = 'completed', progress = 100, completed_at = ? WHERE id = ?",
        utc_str(),
        job_id,
    )


def mark_failed(job_id: str, error_message: str) -> None:
    _update(
        "UPDATE jobs SET status = 'failed', error_message = ?, completed_at = ? WHERE id = ?",
        str(error_message),
        utc_str(),
        job_id,
    )


def retry(job_id: str) -> bool:
    """Put a failed/cancelled job back to pending; False if it is in another state.

    For video downloads the video's own retry backoff is cleared as well, so the poller
    does not schedule a second attempt.
    """
    with connect() as conn:
        retried = conn.execute(
            """
            UPDATE jobs
            SET status = 'pending', progress = 0, error_message = NULL,
                started_at = NULL, completed_at = NULL, next_attempt_at = NULL
            WHERE id = ? AND status IN ('failed', 'cancelled')
            """,
            (job_id,),
        ).rowcount
        if retried:
            conn.execute(
                """
                UPDATE videos SET next_attempt_at = NULL
                WHERE id = (
                    SELECT json_extract(payload, '$.video_id') FROM jobs
                    WHERE id = ? AND type = 'download_video'
                )
                """,
                (job_id,),
            )
    return bool(retried)


def confirm(job_id: str) -> bool:
    """Confirm a deferred large-playlist job so the worker claims it immediately."""
    return bool(
        _update(
            """
            UPDATE jobs
            SET payload = json_patch(payload, '{"confirmed": true, "needs_confirmation": null}'),
                next_attempt_at = NULL, started_at = NULL, progress = 0, error_message = NULL
            WHERE id = ? AND status = 'pending'
              AND json_extract(payload, '$.needs_confirmation') = 1
            """,
            job_id,
        )
    )


def cancel(job_id: str) -> bool:
    """Cancel a pending job; running jobs cannot be interrupted (returns False)."""
    return bool(
        _update(
            """
            UPDATE jobs SET status = 'cancelled', completed_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            utc_str(),
            job_id,
        )
    )


def remove(job_id: str) -> bool:
    """Delete a failed/cancelled job from the queue; False if it is in another state.

    For a failed video download the video's automatic retry is dropped as well, so the
    poller does not bring the dismissed download back.
    """
    with connect() as conn:
        row = conn.execute(
            """
            DELETE FROM jobs WHERE id = ? AND status IN ('failed', 'cancelled')
            RETURNING type, json_extract(payload, '$.video_id') AS video_id
            """,
            (job_id,),
        ).fetchone()
        if row and row["type"] == "download_video" and row["video_id"]:
            conn.execute(
                "UPDATE videos SET next_attempt_at = NULL WHERE id = ? AND status = 'failed'",
                (row["video_id"],),
            )
    return row is not None


def recover_crashed() -> int:
    """After a restart: reset jobs stuck in 'running' to 'pending'."""
    count = _update(
        """
        UPDATE jobs
        SET status = 'pending', started_at = NULL, error_message = 'Recovered after crash'
        WHERE status = 'running'
        """
    )
    if count:
        logger.warning("Recovered %d crashed job(s) back to pending", count)
    return count


def cleanup_finished(older_than_days: int) -> int:
    """Delete completed/failed/cancelled jobs finished more than N days ago."""
    return _update(
        """
        DELETE FROM jobs
        WHERE status IN ('completed', 'failed', 'cancelled')
          AND COALESCE(completed_at, created_at) < ?
        """,
        utc_str(datetime.now(UTC) - timedelta(days=older_than_days)),
    )
