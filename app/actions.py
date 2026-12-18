"""POST endpoints (forms redirect back with a flash message) and media files."""

import asyncio
import logging
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel

from app import downloader, importer, jellyfin, jobs, poller, retention, settings
from app.config import config
from app.db import get_conn
from app.downloader import extract_youtube_video_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api")

CHANNEL_ID_RE = re.compile(r"^UC[\w-]+$")
CHANNEL_URL_ID_RE = re.compile(r"/channel/(UC[\w-]+)")

# Settings forms: section -> (text fields, checkbox fields, flash message)
SETTINGS_FORMS = {
    "retention": (("retention_days", "retention_count"), (), "retention_saved"),
    "download": (
        ("default_max_height", "format_sort", "subtitles_langs", "throttled_rate_bytes"),
        (),
        "download_settings_saved",
    ),
    "filters": (
        ("sponsorblock_categories",),
        ("ignore_shorts", "ignore_live", "sponsorblock_enabled"),
        "filter_settings_saved",
    ),
    "schedule": (("rss_poll_interval",), (), "schedule_saved"),
    "jellyfin": (("jellyfin_url", "jellyfin_api_key"), (), "jellyfin_saved"),
}


def redirect_to(path: str, lib: str | None = None, **params: Any) -> RedirectResponse:
    """303 redirect keeping the active library; `msg`/`n` select a flash message."""
    query = {"lib": lib} if lib and lib != "all" else {}
    query.update({k: v for k, v in params.items() if v is not None})
    return RedirectResponse(f"{path}?{urlencode(query)}" if query else path, status_code=303)


@router.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok"}


# --- Downloads and jobs ---------------------------------------------------------------


async def fetch_youtube_oembed(url: str) -> dict[str, str]:
    """Title, channel and thumbnail via oEmbed for the queue view; {} on any error."""
    try:
        async with httpx.AsyncClient(timeout=1.0) as client:
            resp = await client.get(
                "https://www.youtube.com/oembed", params={"url": url, "format": "json"}
            )
        data = resp.json() if resp.status_code == 200 else {}
    except Exception:
        return {}
    keys = {"title": "title", "author_name": "channel_name", "thumbnail_url": "thumbnail"}
    return {ours: str(data[theirs]) for theirs, ours in keys.items() if data.get(theirs)}


@router.post("/downloads")
async def create_download_job(
    url: str = Form(...),
    library: str = Form("default"),
    target_library: str | None = Form(None),
    max_height: str | None = Form(None),
    sponsorblock: str | None = Form(None),
) -> RedirectResponse:
    """Enqueue a video/playlist download."""
    library = target_library or library or "default"
    url, is_radio_mix = downloader.sanitize_youtube_radio_url(url)
    video_id = extract_youtube_video_id(url)
    if is_radio_mix and not video_id:
        return redirect_to("/", library, msg="radio_mix_rejected")

    payload: dict[str, Any] = {"url": url, "library": library}
    if max_height and max_height.strip().isdigit():
        payload["max_height"] = int(max_height)
    if sponsorblock:
        payload["sponsorblock_remove"] = settings.get_list("sponsorblock_categories")
    if video_id:
        payload["video_id"] = video_id
        payload["thumbnail"] = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    if "youtube.com" in url or "youtu.be" in url:
        payload.update(await fetch_youtube_oembed(url))

    jobs.enqueue("download_video", payload)
    msg = "download_queued_single_from_mix" if is_radio_mix else "download_queued"
    return redirect_to("/", library, msg=msg)


@router.post("/jobs/{job_id}/{action}")
async def change_job(
    job_id: str,
    action: str,
    lib: str | None = Form(None),
    hx_request: str | None = Header(None),
) -> RedirectResponse:
    """Retry or remove a failed/cancelled job, or confirm/cancel a pending one."""
    handlers = {
        "retry": jobs.retry,
        "cancel": jobs.cancel,
        "remove": jobs.remove,
        "confirm": jobs.confirm,
    }
    if action not in handlers:
        raise HTTPException(status_code=404)
    done = handlers[action](job_id)
    if hx_request:
        if not done:
            raise HTTPException(status_code=409, detail=f"Job cannot {action} in its state")
        return redirect_to("/partials/queue", lib)
    messages = {
        ("retry", True): "job_retried",
        ("retry", False): "job_not_retryable",
        ("cancel", True): "job_cancelled",
        ("cancel", False): "job_not_cancellable",
        ("remove", True): "job_removed",
        ("remove", False): "job_not_removable",
        ("confirm", True): "job_confirmed",
        ("confirm", False): "job_not_confirmable",
    }
    return redirect_to("/", lib, msg=messages[action, bool(done)])


# --- Videos ---------------------------------------------------------------------------


class BulkDeleteRequest(BaseModel):
    video_ids: list[str]


class BulkPinRequest(BaseModel):
    video_ids: list[str]
    is_pinned: bool


def _video_channel(conn: sqlite3.Connection, video_id: str) -> str | None:
    """Channel of a video, used to redirect back to it in the browser."""
    row = conn.execute("SELECT channel_id FROM videos WHERE id = ?", (video_id,)).fetchone()
    return row["channel_id"] if row else None


@router.post("/videos/pin")
async def pin_video(
    video_id: str = Form(...),
    is_pinned: int = Form(...),
    lib: str | None = Form(None),
    conn=Depends(get_conn),
) -> RedirectResponse:
    retention.set_pin(video_id, bool(is_pinned))
    msg = "video_pinned" if is_pinned else "video_unpinned"
    return redirect_to("/browser", lib, channel_id=_video_channel(conn, video_id), msg=msg)


@router.post("/videos/delete")
async def delete_single_video(
    video_id: str = Form(...),
    lib: str | None = Form(None),
    return_to: str | None = Form(None),
    conn=Depends(get_conn),
) -> RedirectResponse:
    """Delete a video; redirects to its channel, or to the download page for `return_to=/`."""
    channel_id = _video_channel(conn, video_id)
    deleted = retention.delete_video(video_id, force=True)
    msg = "video_deleted" if deleted else "video_delete_failed"
    if return_to == "/":
        return redirect_to("/", lib, msg=msg)
    return redirect_to("/browser", lib, channel_id=channel_id, msg=msg)


@router.post("/channels/delete-videos")
async def delete_channel_videos(
    channel_id: str = Form(...),
    lib: str | None = Form(None),
    conn=Depends(get_conn),
) -> RedirectResponse:
    """Delete all unpinned videos of a channel; the channel and its subscription stay."""
    rows = conn.execute(
        "SELECT id FROM videos WHERE channel_id = ? AND status = 'completed' AND is_pinned = 0",
        (channel_id,),
    ).fetchall()
    deleted = sum(retention.delete_video(row["id"]) for row in rows)
    return redirect_to(
        "/browser", lib, channel_id=channel_id, msg="channel_videos_deleted", n=deleted
    )


@router.post("/videos/bulk-delete")
async def bulk_delete_videos(req: BulkDeleteRequest) -> dict[str, int]:
    return {"deleted": sum(retention.delete_video(vid, force=True) for vid in req.video_ids)}


@router.post("/videos/bulk-pin")
async def bulk_pin_videos(req: BulkPinRequest) -> dict[str, int]:
    return {"updated": sum(retention.set_pin(vid, req.is_pinned) for vid in req.video_ids)}


@router.get("/media/thumb")
async def get_video_thumbnail(video_id: str, conn=Depends(get_conn)) -> FileResponse:
    row = conn.execute("SELECT thumbnail_path FROM videos WHERE id = ?", (video_id,)).fetchone()
    if not row or not row["thumbnail_path"] or not Path(row["thumbnail_path"]).is_file():
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    return FileResponse(row["thumbnail_path"])


def channel_poster_path(channel: Any) -> Path | None:
    """Existing poster.jpg of a channel folder (by folder_name, then fallback to name)."""
    for folder in (channel["folder_name"], channel["name"]):
        if folder:
            path = jellyfin.channel_dir(folder, channel["library"]) / "poster.jpg"
            if path.is_file():
                return path
    return None


@router.get("/media/poster")
async def get_channel_poster(channel_id: str, conn=Depends(get_conn)) -> FileResponse:
    row = conn.execute(
        "SELECT name, folder_name, library FROM channels WHERE id = ?", (channel_id,)
    ).fetchone()
    path = channel_poster_path(row) if row else None
    if not path:
        raise HTTPException(status_code=404, detail="Poster not found")
    return FileResponse(path)


# --- Subscriptions --------------------------------------------------------------------


def _positive_int_or_none(value: str | None) -> int | None:
    """Parse a retention form value; empty or 0 means unlimited (stored as NULL)."""
    value = (value or "").strip()
    return int(value) if value.isdigit() and int(value) > 0 else None


def channel_lookup_url(channel_input: str) -> str:
    """Turn a UC id, @handle, channel path or URL into a YouTube URL for yt-dlp."""
    value = channel_input.strip()
    if value.startswith(("http://", "https://")):
        return value
    if CHANNEL_ID_RE.match(value):
        return f"https://www.youtube.com/channel/{value}"
    value = value.lstrip("/")
    if value.startswith(("youtube.com/", "www.youtube.com/", "m.youtube.com/")):
        return f"https://{value}"
    if value.startswith(("@", "channel/", "c/", "user/")):
        return f"https://www.youtube.com/{value}"
    return f"https://www.youtube.com/@{value}"


def resolve_channel(channel_input: str) -> tuple[str, str]:
    """Resolve any channel reference to (channel_id, name) via yt-dlp (blocking)."""
    info = downloader.extract_channel_info(channel_lookup_url(channel_input))
    channel_id = str(info.get("channel_id") or info.get("id") or "")
    if not CHANNEL_ID_RE.match(channel_id):
        raise ValueError(f"No channel ID found for {channel_input!r}")
    name = str(info.get("channel") or info.get("uploader") or info.get("title") or "")
    return channel_id, name.strip()


@router.post("/subscriptions")
async def add_subscription(
    channel_input: str = Form(...),
    name: str = Form(""),
    library: str = Form("default"),
    retention_count: str | None = Form(None),
    retention_days: str | None = Form(None),
    initial_download: str = Form("feed"),
    return_to: str | None = Form(None),
    channel_id_redirect: str | None = Form(None),
    conn=Depends(get_conn),
) -> RedirectResponse:
    """Subscribe to a channel (UC id, @handle or channel URL; name optional).

    `initial_download`: "feed" queues everything in the feed, a number queues that many
    of the newest videos and skips the rest.
    """
    channel_input = channel_input.strip()
    name = name.strip()
    # Fixed allow-list: never redirect to a caller-supplied URL (open redirect)
    target_path = return_to if return_to in ("/browser", "/subscriptions") else "/subscriptions"

    known_id = CHANNEL_URL_ID_RE.search(channel_input)
    if CHANNEL_ID_RE.match(channel_input) and name:
        channel_id = channel_input
    elif known_id and name:
        channel_id = known_id.group(1)
    else:
        try:
            channel_id, resolved_name = await asyncio.to_thread(resolve_channel, channel_input)
        except Exception as exc:
            logger.warning("Could not resolve channel %r: %s", channel_input, exc)
            return redirect_to(
                target_path, library, channel_id=channel_id_redirect, msg="sub_failed"
            )
        name = name or resolved_name or channel_id

    conn.execute(
        """
        INSERT INTO channels (
            id, name, url, feed_url, folder_name, library,
            retention_count, retention_days, auto_download
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(id) DO UPDATE SET
            name = COALESCE(NULLIF(excluded.name, ''), channels.name),
            feed_url = excluded.feed_url,
            library = excluded.library,
            retention_count = excluded.retention_count,
            retention_days = excluded.retention_days,
            auto_download = 1,
            updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
        """,
        (
            channel_id,
            name,
            f"https://www.youtube.com/channel/{channel_id}",
            poller.feed_url(channel_id),
            name,
            library or "default",
            _positive_int_or_none(retention_count),
            _positive_int_or_none(retention_days),
        ),
    )
    conn.commit()  # the poller reads the channel on its own connection

    limit = int(initial_download) if initial_download.isdigit() else None
    queued = await asyncio.to_thread(poller.poll_channel, channel_id, limit)
    return redirect_to(
        target_path,
        library,
        channel_id=channel_id_redirect,
        msg="sub_added_queued" if queued else "sub_added",
        n=len(queued) or None,
    )


@router.post("/subscriptions/update")
async def update_subscription(
    channel_id: str = Form(...),
    library: str = Form("default"),
    retention_count: str | None = Form(None),
    retention_days: str | None = Form(None),
    auto_download: str | None = Form(None),
    lib: str | None = Form(None),
    conn=Depends(get_conn),
) -> RedirectResponse:
    """Edit a subscription's library, retention rules and auto-download flag."""
    conn.execute(
        """
        UPDATE channels
        SET library = ?, retention_count = ?, retention_days = ?, auto_download = ?,
            updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
        WHERE id = ?
        """,
        (
            library or "default",
            _positive_int_or_none(retention_count),
            _positive_int_or_none(retention_days),
            int(auto_download == "1"),
            channel_id,
        ),
    )
    return redirect_to("/subscriptions", lib, msg="sub_updated")


@router.post("/subscriptions/sync")
async def sync_single_subscription(
    channel_id: str = Form(...), lib: str | None = Form(None)
) -> RedirectResponse:
    queued = await asyncio.to_thread(poller.poll_channel, channel_id)
    return redirect_to("/subscriptions", lib, msg="synced", n=len(queued))


@router.post("/subscriptions/sync-all")
async def sync_all_subscriptions(lib: str | None = Form(None)) -> RedirectResponse:
    results = await asyncio.to_thread(poller.poll_all_channels)
    return redirect_to("/subscriptions", lib, msg="synced", n=sum(map(len, results.values())))


@router.post("/subscriptions/delete")
async def delete_subscription(
    channel_id: str = Form(...),
    mode: str = Form("delete_all"),
    delete_files: str | None = Form(None),
    lib: str | None = Form(None),
    conn=Depends(get_conn),
) -> RedirectResponse:
    """Remove a channel: `unsubscribe` keeps channel and videos, `delete_all` drops them
    from the database (and with `delete_files` from disk)."""
    channel = conn.execute(
        """
        SELECT c.name, c.folder_name, c.library, COUNT(v.id) AS video_count
        FROM channels c LEFT JOIN videos v ON v.channel_id = c.id AND v.status = 'completed'
        WHERE c.id = ? GROUP BY c.id
        """,
        (channel_id,),
    ).fetchone()
    if not channel:
        return redirect_to("/subscriptions", lib, msg="sub_not_found")

    # Without videos there is nothing to keep: unsubscribing removes the channel
    if mode == "unsubscribe" and channel["video_count"]:
        conn.execute(
            """
            UPDATE channels
            SET auto_download = 0, updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
            WHERE id = ?
            """,
            (channel_id,),
        )
        return redirect_to("/subscriptions", lib, msg="sub_unsubscribed")

    if delete_files == "1":
        directory = jellyfin.channel_dir(
            channel["folder_name"] or channel["name"], channel["library"]
        )
        # Never delete outside (or all of) the media folder
        if config.media_dir.resolve() in directory.resolve().parents:
            shutil.rmtree(directory, ignore_errors=True)
            logger.info("Deleted channel directory from disk: %s", directory)
    conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
    return redirect_to("/subscriptions", lib, msg="sub_deleted")


@router.post("/subscriptions/import")
async def import_subscriptions(
    subscriptions_file: UploadFile | None = File(None),
    ta_url: str | None = Form(None),
    ta_token: str | None = Form(None),
    library: str = Form("default"),
) -> RedirectResponse:
    """Import subscriptions from an OPML/JSON file or the TubeArchivist API."""
    if subscriptions_file and subscriptions_file.filename:
        channels = importer.parse_subscriptions(await subscriptions_file.read())
    elif ta_url and ta_token:
        try:
            channels = await asyncio.to_thread(
                importer.fetch_from_tubearchivist_api, ta_url, ta_token
            )
        except Exception as exc:
            logger.warning("TubeArchivist import failed: %s", exc)
            return redirect_to("/settings", library, msg="ta_failed")
    else:
        return redirect_to("/settings", library, msg="import_missing")

    imported = await asyncio.to_thread(importer.import_channels, channels, library)
    return redirect_to("/subscriptions", library, msg="imported", n=imported)


# --- Settings -------------------------------------------------------------------------


def _test_result(request: Request, library: str | None, kind: str, ok: bool, message: str):
    """Result of a connection test: HTML fragment for HTMX, flash redirect otherwise."""
    if request.headers.get("HX-Request") == "true":
        status = "completed" if ok else "failed"
        return HTMLResponse(
            f'<div class="test-result-box badge-status-{status}"><span>{message}</span></div>'
        )
    return redirect_to(
        "/settings", library, msg=f"{kind}_test_{'ok' if ok else 'err'}", info=message
    )


@router.post("/settings/cookies")
async def update_cookies(
    file: UploadFile | None = File(None),
    cookies: str = Form(""),
    library: str | None = Form(None),
) -> RedirectResponse:
    """Save cookies.txt from a file upload or the textarea."""
    try:
        content = (await file.read(2_000_000)).decode() if file and file.filename else cookies
        if not content.strip():
            return redirect_to("/settings", library, msg="cookies_empty")
        downloader.import_cookies(content)
    except UnicodeDecodeError, downloader.CookieError:
        return redirect_to("/settings", library, msg="cookies_invalid")
    return redirect_to("/settings", library, msg="cookies_saved")


@router.post("/settings/cookies/delete")
async def delete_cookies(library: str | None = Form(None)) -> RedirectResponse:
    config.cookies_path.unlink(missing_ok=True)
    return redirect_to("/settings", library, msg="cookies_deleted")


@router.post("/settings/cookies/test")
async def test_cookies_action(request: Request, library: str | None = Form(None)) -> Response:
    ok, message = await asyncio.to_thread(downloader.test_cookies)
    return _test_result(request, library, "cookie", ok, message)


@router.post("/settings/jellyfin/test")
async def test_jellyfin_action(
    request: Request,
    jellyfin_url: str = Form(""),
    jellyfin_api_key: str = Form(""),
    library: str | None = Form(None),
) -> Response:
    ok, message = await jellyfin.test_connection(
        jellyfin_url or settings.get("jellyfin_url"),
        jellyfin_api_key or settings.get("jellyfin_api_key"),
    )
    return _test_result(request, library, "jellyfin", ok, message)


@router.post("/settings/libraries")
async def add_library(
    name: str = Form(...), label: str = Form(""), library: str | None = Form(None)
) -> RedirectResponse:
    ok = settings.add_library(name, label)
    return redirect_to("/settings", library, msg="library_added" if ok else "library_invalid")


@router.post("/settings/libraries/{name}/delete")
async def delete_library(name: str, library: str | None = Form(None)) -> RedirectResponse:
    ok = settings.delete_library(name)
    return redirect_to(
        "/settings", library, msg="library_deleted" if ok else "library_delete_forbidden"
    )


@router.post("/settings/{job_type}/run")
async def trigger_job(job_type: str, library: str | None = Form(None)) -> RedirectResponse:
    """Manually enqueue a retention cleanup or a check for new videos."""
    job_types = {"retention": "retention", "poller": "poll_channels"}
    if job_type not in job_types:
        raise HTTPException(status_code=404)
    jobs.enqueue(job_types[job_type], {}, unique=True)
    return redirect_to("/settings", library, msg=f"{job_type}_triggered")


@router.post("/settings/{section}")
async def save_settings(section: str, request: Request) -> RedirectResponse:
    """Save one section of the Settings page; unchecked checkboxes are stored as "0"."""
    if section not in SETTINGS_FORMS:
        raise HTTPException(status_code=404)
    text_fields, checkboxes, message = SETTINGS_FORMS[section]
    form = await request.form()
    values = {key: str(form[key]) for key in text_fields if key in form}
    values |= {key: "1" if form.get(key) else "0" for key in checkboxes}
    settings.save(values)
    return redirect_to("/settings", form.get("library"), msg=message)
