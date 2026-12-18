"""Background loops: the job worker and the periodic scheduler."""

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app import downloader, jellyfin, jobs, poller, retention, settings
from app.db import connect, upsert_completed_video, utc_str
from app.downloader import DownloadOptions, VideoMetadata, VideoUnavailableError, VideoUpcomingError
from app.jobs import Job

logger = logging.getLogger(__name__)

# Seconds the worker sleeps when the queue is empty
IDLE_SLEEP = 2.0
# Minimum seconds between two progress writes of the same job
PROGRESS_WRITE_INTERVAL = 1.0
# Finished jobs (completed/failed/cancelled) are kept this long for the queue view
JOB_RETENTION_DAYS = 30
# Maintenance jobs enqueued every interval. `reconcile` runs first so retention never
# counts videos whose files are already gone.
PERIODIC_JOBS = {
    "reconcile": retention.reconcile,
    "poll_channels": poller.poll_all_channels,
    "retention": retention.apply_retention_all,
}
# Payload keys a playlist job hands down to its per-video jobs
INHERITED_PAYLOAD_KEYS = ("library", "max_height", "sponsorblock_remove")
# Playlists above this queueable video count pause for explicit confirmation in the UI
PLAYLIST_CONFIRM_LIMIT = 50
CONFIRM_DEFER_AT = "9999-12-31T23:59:59Z"


class _PlaylistConfirmationRequired(Exception):
    """Raised when a playlist exceeds PLAYLIST_CONFIRM_LIMIT without user confirmation."""

    def __init__(self, count: int) -> None:
        super().__init__(f"Playlist has {count} videos and requires confirmation")
        self.count = count


async def run_worker() -> None:
    """Process jobs forever (cancelled on shutdown)."""
    jobs.recover_crashed()
    while True:
        try:
            if await process_next_job():
                continue
        except Exception as exc:
            logger.error("Unexpected error in worker loop: %s", exc)
        await asyncio.sleep(IDLE_SLEEP)


async def run_scheduler() -> None:
    """Every poll interval: enqueue the maintenance jobs and prune old finished jobs."""
    while True:
        await asyncio.sleep(settings.get_int("rss_poll_interval") or 900)
        try:
            await asyncio.to_thread(schedule_periodic_jobs)
        except Exception as exc:
            logger.error("Scheduler tick failed: %s", exc)


def schedule_periodic_jobs() -> None:
    for job_type in PERIODIC_JOBS:
        jobs.enqueue(job_type, {}, unique=True)
    jobs.cleanup_finished(older_than_days=JOB_RETENTION_DAYS)


async def process_next_job() -> bool:
    """Claim and run the next ready job. Returns False when the queue is empty."""
    job = jobs.claim_next()
    if not job:
        return False

    logger.info("Processing job %s (type: %s)", job.id, job.type)
    try:
        if job.type == "download_video":
            await download_video(job)
        elif job.type in PERIODIC_JOBS:
            await asyncio.to_thread(PERIODIC_JOBS[job.type])
        else:
            raise ValueError(f"Unknown job type: {job.type}")
        jobs.mark_completed(job.id)
    except VideoUpcomingError as exc:
        delay = 1800 if exc.retry_after_seconds is None else max(300, exc.retry_after_seconds)
        next_attempt = utc_str(datetime.now(UTC) + timedelta(seconds=delay))
        jobs.defer(job.id, next_attempt)
        logger.info("Job %s is waiting for release. Next check at %s", job.id, next_attempt)
    except _PlaylistConfirmationRequired as exc:
        jobs.update_payload(job.id, {"needs_confirmation": True, "playlist_count": exc.count})
        jobs.defer(job.id, CONFIRM_DEFER_AT)
        logger.info(
            "Playlist job %s has %d videos (> %d); waiting for confirmation",
            job.id,
            exc.count,
            PLAYLIST_CONFIRM_LIMIT,
        )
    except Exception as exc:
        logger.error("Job %s failed: %s", job.id, exc)
        jobs.mark_failed(job.id, str(exc))
        if job.type == "download_video":
            try:
                record_video_failure(job, exc)
            except Exception as record_exc:
                logger.error("Could not record failure for job %s: %s", job.id, record_exc)
    return True


def record_video_failure(job: Job, exc: Exception) -> None:
    """Mark the video row as failed so the poller does not retry it every cycle.

    `VideoUnavailableError` is permanent. Other errors get a backoff (1h, 4h, ...) until
    MAX_VIDEO_ATTEMPTS is reached. `next_attempt_at = NULL` means no automatic retry.
    """
    payload = job.payload
    video_id = payload.get("video_id")
    if not video_id:
        return  # e.g. quick download by URL: no ID known, nothing to track

    now = utc_str()
    with connect() as conn:
        row = conn.execute(
            "SELECT status, attempts FROM videos WHERE id = ?", (video_id,)
        ).fetchone()
        if row and row["status"] == "completed":
            return  # files of an earlier download are still in place

        attempts = (row["attempts"] if row else 0) + 1
        retry = not isinstance(exc, VideoUnavailableError) and attempts < poller.MAX_VIDEO_ATTEMPTS
        next_attempt_at = (
            utc_str(datetime.now(UTC) + timedelta(hours=4 ** (attempts - 1))) if retry else None
        )
        values = {
            "id": video_id,
            "channel_id": payload.get("channel_id"),
            "title": payload.get("title") or video_id,
            "published_at": payload.get("published_at") or now,
            "attempts": attempts,
            "error": str(exc),
            "next_attempt_at": next_attempt_at,
            "now": now,
        }
        if row:
            conn.execute(
                """
                UPDATE videos
                SET status = 'failed', attempts = :attempts, last_error = :error,
                    next_attempt_at = :next_attempt_at, updated_at = :now
                WHERE id = :id
                """,
                values,
            )
        else:
            # Minimal row; only possible when the channel is known (foreign key)
            conn.execute(
                """
                INSERT INTO videos (
                    id, channel_id, title, published_at, status,
                    attempts, last_error, next_attempt_at, created_at, updated_at
                )
                SELECT :id, :channel_id, :title, :published_at, 'failed',
                       :attempts, :error, :next_attempt_at, :now, :now
                WHERE EXISTS (SELECT 1 FROM channels WHERE id = :channel_id)
                """,
                values,
            )


def _pending_playlist_entries(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Return flat playlist entries that are not already downloaded or duplicated."""
    with connect() as conn:
        completed = {
            row["id"] for row in conn.execute("SELECT id FROM videos WHERE status = 'completed'")
        }
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in info.get("entries") or []:
        if not isinstance(entry, dict) or entry.get("ie_key") == "YoutubeTab":
            continue  # nested playlists / channel tabs are not fanned out
        video_id = str(entry.get("id") or "")
        if not video_id or video_id in completed or video_id in seen:
            continue
        seen.add(video_id)
        entries.append(entry)
    return entries


def enqueue_playlist_entries(
    job: Job, info: dict[str, Any], entries: list[dict[str, Any]] | None = None
) -> int:
    """Enqueue one `download_video` job per (flat) playlist entry; returns the count.

    Entries already downloaded (`completed`) or already queued are skipped.
    """
    inherited = {k: job.payload[k] for k in INHERITED_PAYLOAD_KEYS if k in job.payload}
    if entries is None:
        entries = _pending_playlist_entries(info)
    count = 0
    for entry in entries:
        video_id = str(entry.get("id") or "")
        url = str(entry.get("url") or "")
        thumbnails = entry.get("thumbnails") or [{}]
        payload = {
            **inherited,
            "video_id": video_id,
            "url": url if url.startswith("http") else f"https://www.youtube.com/watch?v={video_id}",
            "title": entry.get("title"),
            "channel_id": entry.get("channel_id"),
            "channel_name": entry.get("channel") or entry.get("uploader"),
            "thumbnail": entry.get("thumbnail")
            or thumbnails[-1].get("url")
            or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        }
        payload = {key: value for key, value in payload.items() if value}
        if jobs.enqueue("download_video", payload, deduplicate_key="video_id"):
            count += 1
    return count


def download_options(payload: dict[str, Any]) -> DownloadOptions:
    """Download options of a job: the settings, with per-job resolution and SponsorBlock."""
    options = DownloadOptions(
        max_height=payload.get("max_height") or settings.get_int("default_max_height"),
        format_selector=settings.get("default_format") or None,
        format_sort=settings.get("format_sort") or None,
        sponsorblock_remove=payload.get("sponsorblock_remove") or [],
        throttled_rate_bytes=settings.get_int("throttled_rate_bytes"),
    )
    if langs := settings.get_list("subtitles_langs"):
        options.subtitles_langs = langs
    return options


def _progress_writer(job_id: str):
    """Progress callback (runs in the download thread) with throttled database writes."""
    last = {"pct": -1, "ts": 0.0}

    def on_progress(pct: int) -> None:
        now = time.monotonic()
        if pct == last["pct"] or now - last["ts"] < PROGRESS_WRITE_INTERVAL:
            return
        last.update(pct=pct, ts=now)
        try:
            jobs.update_progress(job_id, pct)
        except Exception as exc:
            logger.debug("Could not write progress for job %s: %s", job_id, exc)

    return on_progress


async def download_video(job: Job) -> None:
    """Download one video into the Jellyfin layout, write its NFOs and record it.

    A playlist URL is fanned out into one job per video instead.
    """
    payload = job.payload
    url = payload.get("url") or f"https://www.youtube.com/watch?v={payload.get('video_id')}"
    options = download_options(payload)

    meta: VideoMetadata = await asyncio.to_thread(downloader.extract_info, url, options)

    # Show what was found in the queue view
    found = {"title": meta.title}
    if not meta.is_playlist:
        found |= {
            "thumbnail": meta.thumbnail_url,
            "video_id": meta.id,
            "channel_name": meta.channel,
        }
    updates = {k: v for k, v in found.items() if v and payload.get(k) != v}
    if updates:
        payload.update(updates)
        jobs.update_payload(job.id, updates)

    if meta.is_playlist:
        entries = _pending_playlist_entries(meta.raw_info)
        if not payload.get("confirmed") and len(entries) > PLAYLIST_CONFIRM_LIMIT:
            raise _PlaylistConfirmationRequired(len(entries))
        count = enqueue_playlist_entries(job, meta.raw_info, entries=entries)
        logger.info("Playlist job %s fanned out into %d video job(s)", job.id, count)
        return

    channel_id = payload.get("channel_id") or meta.channel_id or "unknown_channel"
    channel_name = meta.channel or "Unknown Channel"
    published = meta.upload_date or payload.get("published_at") or ""
    with connect() as conn:
        channel = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()

    # A known channel keeps its folder (across renames on YouTube) and its library
    folder_name = (channel and (channel["folder_name"] or channel["name"])) or channel_name
    library = payload.get("library") or (channel and channel["library"]) or "default"
    channel_dir = jellyfin.channel_dir(folder_name, library)
    channel_dir.mkdir(parents=True, exist_ok=True)

    # Channel artwork and tvshow.nfo on the first download
    channel_plot = ""
    if not (channel_dir / "poster.jpg").exists():
        channel_url = (
            f"https://www.youtube.com/channel/{channel_id}"
            if channel_id.startswith("UC")
            else meta.channel_url
        )
        try:
            channel_plot = await asyncio.to_thread(
                downloader.fetch_channel_artwork, channel_url, channel_dir
            )
        except Exception as exc:
            logger.warning("Channel artwork for %s failed: %s", channel_url, exc)
    if not (channel_dir / "tvshow.nfo").exists():
        jellyfin.write_tvshow_nfo(
            channel_dir / "tvshow.nfo", channel_name, channel_plot, channel_id
        )

    stem = Path(jellyfin.video_filename(published, meta.title, meta.id)).stem
    result = await asyncio.to_thread(
        downloader.download,
        meta,
        options,
        jellyfin.season_dir(folder_name, published[:4], library),
        stem,
        _progress_writer(job.id),
    )

    # Episode .nfo with a stable episode number, then the database records
    now = utc_str()
    nfo_path = result.video_path.with_suffix(".nfo")
    with connect() as conn:
        episode = jellyfin.assign_episode(conn, meta.id, channel_id, meta.upload_date or now)
        jellyfin.write_episode_nfo(
            nfo_path,
            title=meta.title,
            plot=meta.description,
            aired=meta.upload_date,
            season=jellyfin.season_number(published),
            episode=episode,
            duration_seconds=meta.duration,
            video_id=meta.id,
            channel_name=channel_name,
            webpage_url=meta.webpage_url,
            thumbnail_url=meta.thumbnail_url,
            tags=meta.tags,
        )
        if channel:
            conn.execute(
                "UPDATE channels SET name = ?, updated_at = ? WHERE id = ? AND name != ?",
                (channel_name, now, channel_id, channel_name),
            )
        else:
            # One-off downloads never subscribe to the channel
            conn.execute(
                """
                INSERT OR IGNORE INTO channels (id, name, url, folder_name, library, auto_download)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (
                    channel_id,
                    channel_name,
                    meta.channel_url or f"https://www.youtube.com/channel/{channel_id}",
                    folder_name,
                    library,
                ),
            )
        upsert_completed_video(
            conn,
            id=meta.id,
            channel_id=channel_id,
            title=meta.title,
            description=meta.description,
            published_at=meta.upload_date or now,
            duration=meta.duration,
            file_path=str(result.video_path),
            nfo_path=str(nfo_path),
            thumbnail_path=str(result.thumbnail_path) if result.thumbnail_path else None,
            file_size=result.file_size,
            episode=episode,
        )

    await jellyfin.notify_refresh()
