"""HTML Web Views for Quick Download, Library Browser, and Subscriptions."""

import os
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.api.endpoints.actions import channel_poster_path
from app.core.config import settings
from app.core.settings_service import settings_service
from app.db import get_db
from app.downloader.service import YtDlpService
from app.worker.models import Job

templates_dir = Path(__file__).parent.parent.parent / "templates"
templates = Jinja2Templates(directory=str(templates_dir))


def library_options() -> list[dict[str, str]]:
    """Libraries from database (or LIBRARIES override) with icon and label, read at render time."""
    libs = settings_service.get_libraries()
    return [{"name": item["name"], "icon": item["icon"], "label": item["label"]} for item in libs]


templates.env.globals["library_options"] = library_options


def filesize(num_bytes: int | None) -> str:
    """Human readable size with binary steps, e.g. "350 MB" or "1.2 GB"."""
    size = float(num_bytes or 0)
    units = ("B", "KB", "MB", "GB", "TB")
    step = 0
    while size >= 1024 and step < len(units) - 1:
        size /= 1024
        step += 1
    unit = units[step]
    if unit == "B" or size >= 10:
        return f"{size:.0f} {unit}"
    return f"{size:.1f} {unit}"


templates.env.filters["filesize"] = filesize


def duration(seconds: float | None) -> str:
    """Clock-style video length, e.g. "38:12" or "1:02:44"; empty when unknown."""
    if not seconds:
        return ""
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def avatar_hue(name: str | None) -> int:
    """Stable colour slot (0-7) for a channel's letter avatar."""
    return zlib.crc32((name or "").encode("utf-8")) % 8


templates.env.filters["duration"] = duration
templates.env.filters["avatar_hue"] = avatar_hue

BROWSER_PAGE_SIZE = 24


def _like_pattern(term: str) -> str:
    """`%term%` for `LIKE ... ESCAPE '\\'` with the term's own wildcards escaped."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# Flash messages selected by `?msg=<key>[&n=<count>]` after a redirect. Only these fixed
# texts are rendered (never text from the URL), `{n}` is an integer.
FLASH_MESSAGES = {
    "download_queued": ("status", "Download queued."),
    "job_retried": ("status", "Job retried."),
    "job_cancelled": ("status", "Job cancelled."),
    "job_not_retryable": ("alert", "Only failed or cancelled jobs can be retried."),
    "job_not_cancellable": ("alert", "Running jobs cannot be cancelled."),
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


templates.env.globals["flash_message"] = flash_message

router = APIRouter(tags=["views"])


# Internal maintenance jobs are not shown in the download queue
_INTERNAL_JOB_TYPES = ("reconcile", "poll_channels", "retention")

JOB_STATUS_LABELS = {
    "pending": "Pending",
    "running": "Running",
    "completed": "Completed",
    "failed": "Failed",
    "cancelled": "Cancelled",
}
templates.env.globals["job_status_labels"] = JOB_STATUS_LABELS


RECENT_VIDEOS_LIMIT = 12


def _queue_context(db_conn: Any, lib: str | None) -> dict[str, Any]:
    """Open user-facing jobs and recently downloaded videos (optionally filtered by library).

    Completed jobs are not listed: their result shows up as a video under "Recently
    downloaded", which reads from the videos table and so outlives job cleanup.
    """
    query = f"""
        SELECT * FROM jobs
        WHERE type NOT IN ({", ".join("?" * len(_INTERNAL_JOB_TYPES))}) AND status != 'completed'
    """
    params: list[Any] = list(_INTERNAL_JOB_TYPES)
    if lib and lib != "all":
        query += " AND COALESCE(json_extract(payload, '$.library'), 'default') = ?"
        params.append(lib)
    query += " ORDER BY created_at DESC LIMIT 20"
    jobs = [Job.from_row(r) for r in db_conn.execute(query, params).fetchall()]

    recent_query = """
        SELECT v.id, v.title, v.duration, v.thumbnail_path, v.is_pinned, v.created_at,
               v.channel_id, c.name AS channel_name, c.library
        FROM videos v JOIN channels c ON c.id = v.channel_id
        WHERE v.status = 'completed'
    """
    recent_params: list[Any] = []
    if lib and lib != "all":
        recent_query += " AND c.library = ?"
        recent_params.append(lib)
    recent_query += " ORDER BY v.created_at DESC LIMIT ?"
    recent_params.append(RECENT_VIDEOS_LIMIT)
    recent_videos = [dict(r) for r in db_conn.execute(recent_query, recent_params).fetchall()]

    return {
        "current_lib": lib or "all",
        "jobs": jobs,
        "recent_videos": recent_videos,
        "queue_active": any(job.status in ("pending", "running") for job in jobs),
    }


@router.get("/", response_class=HTMLResponse)
async def view_home(
    request: Request,
    lib: str | None = None,
    db_conn=Depends(get_db),
) -> HTMLResponse:
    """Quick Download and active queue view."""
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"active_page": "home", **_queue_context(db_conn, lib)},
    )


@router.get("/partials/queue", response_class=HTMLResponse)
async def view_queue_partial(
    request: Request,
    lib: str | None = None,
    db_conn=Depends(get_db),
) -> HTMLResponse:
    """Queue fragment for HTMX polling and swaps after retry/cancel."""
    return templates.TemplateResponse(
        request=request, name="components/queue.html", context=_queue_context(db_conn, lib)
    )


@router.get("/browser", response_class=HTMLResponse)
async def view_browser(
    request: Request,
    channel_id: str | None = None,
    lib: str | None = None,
    q: str = "",
    page: int = 1,
    db_conn=Depends(get_db),
) -> HTMLResponse:
    """Two-tier library browser: channel grid or a channel's (searchable, paged) videos."""
    cursor = db_conn.cursor()

    active_channel = None
    videos: list[dict] = []
    channels: list[dict] = []
    pagination: dict[str, Any] = {}
    unpinned_count = 0
    q = q.strip()

    if channel_id:
        cursor.execute("SELECT * FROM channels WHERE id = ?", (channel_id,))
        active_channel = cursor.fetchone()
        unpinned_count = cursor.execute(
            """
            SELECT COUNT(*) FROM videos
            WHERE channel_id = ? AND status = 'completed' AND is_pinned = 0
            """,
            (channel_id,),
        ).fetchone()[0]

        where = "WHERE channel_id = ? AND status = 'completed'"
        params: list[Any] = [channel_id]
        if q:
            where += " AND title LIKE ? ESCAPE '\\'"
            params.append(_like_pattern(q))
        total = cursor.execute(f"SELECT COUNT(*) FROM videos {where}", params).fetchone()[0]
        pages = max(1, -(-total // BROWSER_PAGE_SIZE))
        page = min(max(page, 1), pages)
        cursor.execute(
            f"""
            SELECT * FROM videos {where}
            ORDER BY published_at DESC, created_at DESC
            LIMIT ? OFFSET ?
            """,
            [*params, BROWSER_PAGE_SIZE, (page - 1) * BROWSER_PAGE_SIZE],
        )
        videos = [dict(r) for r in cursor.fetchall()]

        def page_url(number: int) -> str:
            query: dict[str, Any] = {"channel_id": channel_id}
            if lib and lib != "all":
                query["lib"] = lib
            if q:
                query["q"] = q
            if number > 1:
                query["page"] = number
            return f"/browser?{urlencode(query)}"

        pagination = {
            "page": page,
            "pages": pages,
            "total": total,
            "prev_url": page_url(page - 1) if page > 1 else None,
            "next_url": page_url(page + 1) if page < pages else None,
        }
    else:
        # Channel grid with count and total size of completed videos
        query = """
            SELECT c.*, COUNT(v.id) AS video_count, COALESCE(SUM(v.file_size), 0) AS total_size
            FROM channels c
            LEFT JOIN videos v ON v.channel_id = c.id AND v.status = 'completed'
        """
        params = []
        if lib and lib != "all":
            query += " WHERE c.library = ?"
            params.append(lib)
        query += " GROUP BY c.id ORDER BY c.name ASC"
        cursor.execute(query, params)
        channels = [dict(r) for r in cursor.fetchall()]
        for ch in channels:
            ch["has_poster"] = channel_poster_path(ch) is not None

    return templates.TemplateResponse(
        request=request,
        name="browser.html",
        context={
            "active_page": "browser",
            "current_lib": lib or "all",
            "active_channel": dict(active_channel) if active_channel else None,
            "videos": videos,
            "channels": channels,
            "q": q,
            "pagination": pagination,
            "unpinned_count": unpinned_count,
        },
    )


@router.get("/subscriptions", response_class=HTMLResponse)
async def view_subscriptions(
    request: Request,
    lib: str | None = None,
    db_conn=Depends(get_db),
) -> HTMLResponse:
    """Channel subscriptions and queue management view."""
    cursor = db_conn.cursor()
    query = """
        SELECT c.*, COUNT(v.id) AS video_count
        FROM channels c
        LEFT JOIN videos v ON v.channel_id = c.id AND v.status = 'completed'
        WHERE c.auto_download = 1
    """
    params = []
    if lib and lib != "all":
        query += " AND c.library = ?"
        params.append(lib)
    query += " GROUP BY c.id ORDER BY c.name ASC"
    cursor.execute(query, params)

    channels = [dict(r) for r in cursor.fetchall()]

    return templates.TemplateResponse(
        request=request,
        name="subscriptions.html",
        context={
            "active_page": "subscriptions",
            "current_lib": lib or "all",
            "channels": channels,
        },
    )


@router.get("/settings", response_class=HTMLResponse)
async def view_settings(
    request: Request,
    lib: str | None = None,
) -> HTMLResponse:
    """Settings view for libraries, YouTube cookies, download quality, and retention."""
    cookies_path = Path(settings.cookies_path)
    cookies_saved = cookies_path.is_file()
    cookies_valid = YtDlpService.validate_cookies_file(cookies_path) if cookies_saved else False

    libraries_list = settings_service.get_libraries()
    all_settings = settings_service.get_all_settings()

    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "active_page": "settings",
            "current_lib": lib or "all",
            "cookies_saved": cookies_saved,
            "cookies_valid": cookies_valid,
            "cookies_path": str(settings.cookies_path),
            "media_dir": str(settings.media_dir),
            "database_path": str(settings.database_path),
            "libraries": libraries_list,
            "env_libraries_active": os.environ.get("LIBRARIES") is not None,
            "retention_days": all_settings.get(
                "retention_days",
                str(settings.retention_days) if settings.retention_days is not None else "",
            ),
            "retention_count": all_settings.get(
                "retention_count",
                str(settings.retention_count) if settings.retention_count is not None else "",
            ),
            "default_max_height": all_settings.get(
                "default_max_height",
                str(settings.default_max_height) if settings.default_max_height is not None else "",
            ),
            "format_sort": all_settings.get(
                "format_sort",
                str(settings.format_sort) if settings.format_sort is not None else "",
            ),
            "subtitles_langs": all_settings.get("subtitles_langs", "de,en"),
            "throttled_rate_bytes": all_settings.get(
                "throttled_rate_bytes",
                str(settings.throttled_rate_bytes)
                if settings.throttled_rate_bytes is not None
                else "",
            ),
            "ignore_shorts": settings_service.get_setting_bool("ignore_shorts", default=True),
            "ignore_live": settings_service.get_setting_bool("ignore_live", default=True),
            "sponsorblock_enabled": settings_service.get_setting_bool(
                "sponsorblock_enabled", default=True
            ),
            "sponsorblock_categories": all_settings.get("sponsorblock_categories", "sponsor,intro"),
            "rss_poll_interval": settings_service.get_setting_int(
                "rss_poll_interval", settings.rss_poll_interval_seconds
            ),
            "jellyfin_url": all_settings.get("jellyfin_url", ""),
            "jellyfin_api_key": all_settings.get("jellyfin_api_key", ""),
        },
    )
