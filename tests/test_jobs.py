"""Job queue: claim, progress, deduplication, crash recovery and cleanup."""

from datetime import UTC, datetime, timedelta

from app import jobs
from app.db import connect, utc_str


def test_enqueue_claim_progress_and_completion() -> None:
    job = jobs.enqueue("download_video", {"video_id": "vid123", "title": "Test 1"})
    assert job is not None
    assert (job.status, job.progress) == ("pending", 0)

    claimed = jobs.claim_next()
    assert claimed is not None
    assert claimed.id == job.id
    assert claimed.status == "running"
    assert claimed.started_at is not None
    assert jobs.claim_next() is None

    jobs.update_progress(claimed.id, 45)
    assert jobs.get(claimed.id).progress == 45

    jobs.mark_completed(claimed.id)
    completed = jobs.get(claimed.id)
    assert (completed.status, completed.progress) == ("completed", 100)
    assert completed.completed_at is not None


def test_deduplicate_key_blocks_open_jobs_only() -> None:
    payload = {"video_id": "vid_dup01", "url": "https://www.youtube.com/watch?v=vid_dup01"}
    first = jobs.enqueue("download_video", payload, deduplicate_key="video_id")
    assert first is not None
    # pending duplicate is rejected, another video is not
    assert jobs.enqueue("download_video", payload, deduplicate_key="video_id") is None
    other = {"video_id": "vid_dup02"}
    assert jobs.enqueue("download_video", other, deduplicate_key="video_id") is not None

    # running duplicate is rejected
    claimed = jobs.claim_next()
    assert claimed is not None and claimed.id == first.id
    assert jobs.enqueue("download_video", payload, deduplicate_key="video_id") is None

    # a finished job no longer blocks
    jobs.mark_completed(first.id)
    assert jobs.enqueue("download_video", payload, deduplicate_key="video_id") is not None


def test_update_payload_merges_keys() -> None:
    job = jobs.enqueue("download_video", {"video_id": "vid_orig", "url": "http://example.com"})
    assert job is not None

    jobs.update_payload(
        job.id, {"title": "Updated Title", "thumbnail": "http://example.com/thumb.jpg"}
    )

    assert jobs.get(job.id).payload == {
        "video_id": "vid_orig",
        "url": "http://example.com",
        "title": "Updated Title",
        "thumbnail": "http://example.com/thumb.jpg",
    }


def test_recover_crashed_resets_running_jobs_to_pending() -> None:
    assert jobs.enqueue("download_video", {"video_id": "vid_crash"}) is not None
    claimed = jobs.claim_next()
    assert claimed is not None and claimed.status == "running"

    assert jobs.recover_crashed() == 1

    recovered = jobs.get(claimed.id)
    assert recovered.status == "pending"
    assert "Recovered" in (recovered.error_message or "")


def test_cleanup_removes_old_finished_jobs() -> None:
    now = datetime.now(UTC)
    old = utc_str(now - timedelta(days=40))
    recent = utc_str(now - timedelta(days=1))
    rows = [
        ("job_old_done", "completed", old),
        ("job_old_fail", "failed", old),
        ("job_old_cncl", "cancelled", old),
        ("job_new_done", "completed", recent),
        ("job_old_pend", "pending", None),
    ]
    with connect() as conn:
        conn.executemany(
            """
            INSERT INTO jobs (id, type, payload, status, created_at, completed_at)
            VALUES (?, 'download_video', '{}', ?, ?, ?)
            """,
            [(job_id, status, old, finished) for job_id, status, finished in rows],
        )

    assert jobs.cleanup_finished(older_than_days=30) == 3

    with connect() as conn:
        left = [row["id"] for row in conn.execute("SELECT id FROM jobs ORDER BY id")]
    assert left == ["job_new_done", "job_old_pend"]
