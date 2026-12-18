"""HTML pages: download queue, library browser, subscriptions and settings."""

import re
import sqlite3
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app import downloader, settings
from app.actions import channel_poster_path
from app.config import config
from app.db import get_conn
from app.jobs import Job

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def filesize(num_bytes: int | None) -> str:
    """Human readable size with binary steps, e.g. "350 MB" or "1.2 GB"."""
    size = float(num_bytes or 0)
    units = ["B", "KB", "MB", "GB", "TB"]
    while size >= 1024 and len(units) > 1:
        size /= 1024
        units.pop(0)
    return f"{size:.0f} {units[0]}" if units[0] == "B" or size >= 10 else f"{size:.1f} {units[0]}"


def duration(seconds: float | None) -> str:
    """Clock-style video length, e.g. "38:12" or "1:02:44"; empty when unknown."""
    if not seconds:
        return ""
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def avatar_hue(name: str | None) -> int:
    """Stable colour slot (0-7) for a channel's letter avatar."""
    return zlib.crc32((name or "").encode()) % 8


# Flash messages selected by `?msg=<key>[&n=<count>]` after a redirect. Only these fixed
# texts are rendered (never text from the URL), `{n}` is an integer.
FLASH_MESSAGES = {
    "download_queued": ("status", "Download queued."),
    "download_queued_single_from_mix": (
        "status",
        "Radio/Mix link detected — queued only the single video.",
    ),
    "radio_mix_rejected": (
        "alert",
        "YouTube Radio/Mix playlists cannot be downloaded as a full playlist.",
    ),
    "job_retried": ("status", "Job retried."),
    "job_cancelled": ("status", "Job cancelled."),
    "job_confirmed": ("status", "Playlist confirmed and queued."),
    "job_not_retryable": ("alert", "Only failed or cancelled jobs can be retried."),
    "job_not_cancellable": ("alert", "Running jobs cannot be cancelled."),
    "job_not_confirmable": ("alert", "Only playlists awaiting confirmation can be confirmed."),
    "job_removed": ("status", "Job removed from the queue."),
    "job_not_removable": ("alert", "Only failed or cancelled jobs can be removed."),
    "video_pinned": ("status", "Video pinned and protected from retention."),
    "video_unpinned": ("status", "Video unpinned."),
    "video_deleted": ("status", "Video deleted."),
    "video_delete_failed": ("alert", "Failed to delete video."),
    "channel_videos_deleted": ("status", "{n} video(s) deleted. Pinned videos were kept."),
    "sub_added": ("status", "Channel subscribed."),
    "sub_added_queued": ("status", "Channel subscribed: {n} video(s) queued for download."),
    "sub_failed": ("alert", "Channel not found. Please check URL, @handle, or ID."),
    "sub_updated": ("status", "Subscription saved."),
    "sub_deleted": ("status", "Subscription removed."),
    "sub_unsubscribed": ("status", "Subscription ended. Videos kept in library."),
    "sub_not_found": ("alert", "Subscription not found."),
    "synced": ("status", "Synced: {n} new video(s) queued."),
    "imported": ("status", "Import complete: {n} channel(s) imported."),
    "import_missing": ("alert", "Please provide a file or TubeArchivist URL and token."),
    "ta_failed": ("alert", "TubeArchivist unreachable or token invalid."),
    "cookies_saved": ("status", "Cookies saved successfully."),
    "cookies_deleted": ("status", "Saved cookies deleted."),
    "cookies_empty": ("alert", "Please select a file or paste cookie text."),
    "cookies_invalid": (
        "alert",
        "Invalid cookie format. Expected Netscape HTTP Cookie File.",
    ),
    "library_added": ("status", "Library created successfully."),
    "library_deleted": ("status", "Library deleted."),
    "library_delete_forbidden": (
        "alert",
        "Library cannot be deleted (still contains channels or is 'default').",
    ),
    "library_invalid": ("alert", "Invalid library name or label."),
    "retention_saved": ("status", "Retention rules saved."),
    "retention_triggered": ("status", "Retention cleanup started."),
    "download_settings_saved": ("status", "Download and quality settings saved."),
    "filter_settings_saved": ("status", "Filter and SponsorBlock settings saved."),
    "poller_triggered": ("status", "Check for new videos started."),
    "schedule_saved": ("status", "Poll interval saved."),
    "jellyfin_saved": ("status", "Jellyfin settings saved."),
    "cookie_test_ok": ("status", "{info}"),
    "cookie_test_err": ("alert", "{info}"),
    "jellyfin_test_ok": ("status", "{info}"),
    "jellyfin_test_err": ("alert", "{info}"),
}


def flash_message(request: Request) -> dict[str, str] | None:
    """Flash notice for the current request's `msg`/`n`/`info` query parameters, if any."""
    entry = FLASH_MESSAGES.get(request.query_params.get("msg", ""))
    if not entry:
        return None
    role, text = entry
    count = request.query_params.get("n", "")
    info = request.query_params.get("info", "")
    try:
        formatted = text.format(n=int(count) if count.isdigit() else 0, info=info)
    except Exception:
        formatted = text
    return {"role": role, "text": formatted}


templates.env.filters |= {"filesize": filesize, "duration": duration, "avatar_hue": avatar_hue}
# Libraries are read at render time
templates.env.globals |= {"library_options": settings.get_libraries, "flash_message": flash_message}

router = APIRouter()

BROWSER_PAGE_SIZE = 24
RECENT_VIDEOS_LIMIT = 12


def _library_clause(lib: str | None, column: str = "c.library") -> tuple[str, list[str]]:
    """SQL condition and its parameters restricting a query to the active library."""
    return (f" AND {column} = ?", [lib]) if lib and lib != "all" else ("", [])


def _render(request: Request, name: str, lib: str | None, **context: Any) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request, name=name, context={"current_lib": lib or "all", **context}
    )


def _queue_context(conn: sqlite3.Connection, lib: str | None) -> dict[str, Any]:
    """Open download jobs and recently downloaded videos.

    Completed jobs are not listed: their result shows up as a video under "Recently
    downloaded", which reads from the videos table and so outlives job cleanup.
    """
    clause, params = _library_clause(lib, "COALESCE(json_extract(payload, '$.library'), 'default')")
    rows = conn.execute(
        f"""
        SELECT * FROM jobs
        WHERE type = 'download_video' AND status != 'completed' {clause}
        ORDER BY created_at DESC LIMIT 20
        """,
        params,
    )
    jobs = [Job.from_row(row) for row in rows]
    clause, params = _library_clause(lib)
    recent_videos = conn.execute(
        f"""
        SELECT v.id, v.title, v.duration, v.thumbnail_path, v.is_pinned, v.created_at,
               v.channel_id, c.name AS channel_name, c.library
        FROM videos v JOIN channels c ON c.id = v.channel_id
        WHERE v.status = 'completed' {clause}
        ORDER BY v.created_at DESC LIMIT ?
        """,
        [*params, RECENT_VIDEOS_LIMIT],
    ).fetchall()
    return {
        "jobs": jobs,
        "recent_videos": recent_videos,
        "queue_active": any(
            job.status == "running"
            or (job.status == "pending" and not job.payload.get("needs_confirmation"))
            for job in jobs
        ),
    }


@router.get("/")
async def view_home(request: Request, lib: str | None = None, conn=Depends(get_conn)):
    """Quick download form and the queue."""
    return _render(request, "index.html", lib, active_page="home", **_queue_context(conn, lib))


@router.get("/partials/queue")
async def view_queue_partial(request: Request, lib: str | None = None, conn=Depends(get_conn)):
    """Queue fragment for HTMX polling and swaps after retry/cancel."""
    return _render(request, "components/queue.html", lib, **_queue_context(conn, lib))


@router.get("/browser")
async def view_browser(
    request: Request,
    channel_id: str | None = None,
    lib: str | None = None,
    q: str = "",
    page: int = 1,
    conn=Depends(get_conn),
):
    """Library browser: the channel grid, or one channel's searchable, paged videos."""
    channel = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
    if not channel:
        clause, params = _library_clause(lib)
        rows = conn.execute(
            f"""
            SELECT c.*, COUNT(v.id) AS video_count, COALESCE(SUM(v.file_size), 0) AS total_size
            FROM channels c
            LEFT JOIN videos v ON v.channel_id = c.id AND v.status = 'completed'
            WHERE 1 {clause}
            GROUP BY c.id ORDER BY c.name
            """,
            params,
        )
        channels = [{**row, "has_poster": channel_poster_path(row) is not None} for row in rows]
        return _render(request, "browser.html", lib, active_page="browser", channels=channels)

    q = q.strip()
    where = "channel_id = ? AND status = 'completed'"
    params = [channel_id]
    unpinned_count = conn.execute(
        f"SELECT COUNT(*) FROM videos WHERE {where} AND is_pinned = 0", params
    ).fetchone()[0]
    if q:
        # The term's own LIKE wildcards are escaped
        where += " AND title LIKE ? ESCAPE '\\'"
        params.append("%" + re.sub(r"([\\%_])", r"\\\1", q) + "%")
    total = conn.execute(f"SELECT COUNT(*) FROM videos WHERE {where}", params).fetchone()[0]
    pages = max(1, -(-total // BROWSER_PAGE_SIZE))
    page = min(max(page, 1), pages)
    videos = conn.execute(
        f"""
        SELECT * FROM videos WHERE {where}
        ORDER BY published_at DESC, created_at DESC LIMIT ? OFFSET ?
        """,
        [*params, BROWSER_PAGE_SIZE, (page - 1) * BROWSER_PAGE_SIZE],
    ).fetchall()

    def page_url(number: int) -> str:
        query = {"channel_id": channel_id, "lib": lib if lib != "all" else None, "q": q}
        query["page"] = number if number > 1 else None
        return f"/browser?{urlencode({k: v for k, v in query.items() if v})}"

    return _render(
        request,
        "browser.html",
        lib,
        active_page="browser",
        active_channel=channel,
        videos=videos,
        q=q,
        unpinned_count=unpinned_count,
        pagination={
            "page": page,
            "pages": pages,
            "total": total,
            "prev_url": page_url(page - 1) if page > 1 else None,
            "next_url": page_url(page + 1) if page < pages else None,
        },
    )


@router.get("/subscriptions")
async def view_subscriptions(request: Request, lib: str | None = None, conn=Depends(get_conn)):
    clause, params = _library_clause(lib)
    channels = conn.execute(
        f"""
        SELECT c.*, COUNT(v.id) AS video_count
        FROM channels c
        LEFT JOIN videos v ON v.channel_id = c.id AND v.status = 'completed'
        WHERE c.auto_download = 1 {clause}
        GROUP BY c.id ORDER BY c.name
        """,
        params,
    ).fetchall()
    return _render(
        request, "subscriptions.html", lib, active_page="subscriptions", channels=channels
    )


@router.get("/settings")
async def view_settings(request: Request, lib: str | None = None):
    """Settings page; every setting is available to the template under its key."""
    return _render(
        request,
        "settings.html",
        lib,
        **settings.all_settings(),
        active_page="settings",
        cookies_saved=config.cookies_path.is_file(),
        cookies_valid=downloader.cookies_file_valid(),
        cookies_path=str(config.cookies_path),
        media_dir=str(config.media_dir),
        database_path=str(config.database_path),
        libraries=settings.get_libraries(),
        env_libraries_active=bool(config.libraries),
    )
