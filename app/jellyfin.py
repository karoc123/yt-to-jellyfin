"""Jellyfin TV Show layout, NFO files, episode numbers and the optional server API.

Layout: `<media>/<library>/<Channel>/Season <Year>/<Date> - <Title> [<ID>].mp4` with
`tvshow.nfo`/`poster.jpg` per channel and `<stem>.nfo`/`<stem>-thumb.jpg` per episode.
"""

import logging
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import httpx

from app import settings
from app.config import config

logger = logging.getLogger(__name__)

# Filesystem name limit (ext4, btrfs, ...) and room for the longest companion/temp suffix
# appended to a video stem (e.g. ".f399.mp4.part", ".zh-Hans.vtt", "-thumb.jpg")
MAX_FILENAME_BYTES = 255
COMPANION_SUFFIX_RESERVE = 32

MAX_DAILY_COUNTER = 99


# --- Paths --------------------------------------------------------------------------


def sanitize_filename(name: str) -> str:
    r"""Replace characters invalid in file names (: / \ * ? " < > |) and tidy whitespace."""
    cleaned = re.sub(r'[\\/*?:"<>|]', "-", name or "")
    cleaned = re.sub(r"[\s-]+", " ", cleaned).strip(". ")
    return cleaned or "Unknown"


def truncate_utf8(text: str, max_bytes: int) -> str:
    """Cut `text` to at most `max_bytes` UTF-8 bytes without splitting a character."""
    return text.encode()[: max(max_bytes, 0)].decode(errors="ignore")


def channel_dir(folder_name: str, library: str | None = "default") -> Path:
    return (
        config.media_dir / sanitize_filename(library or "default") / sanitize_filename(folder_name)
    )


def season_dir(folder_name: str, year: int | str, library: str | None = "default") -> Path:
    year = str(year).strip()
    return channel_dir(folder_name, library) / f"Season {year if year.isdigit() else 'Unknown'}"


def video_filename(date_str: str, title: str, video_id: str, extension: str = "mp4") -> str:
    """`<Date> - <Title> [<ID>].<ext>`; long titles are cut so companions still fit."""
    date_str = str(date_str).strip()
    if len(date_str) == 8 and date_str.isdigit():
        date_str = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
    prefix = f"{date_str} - " if date_str else ""
    tail = f" [{sanitize_filename(video_id)}]"
    budget = MAX_FILENAME_BYTES - COMPANION_SUFFIX_RESERVE - len((prefix + tail).encode())
    safe_title = truncate_utf8(sanitize_filename(title), budget).rstrip(". ") or "Unknown"
    return f"{prefix}{safe_title}{tail}.{extension.lstrip('.')}"


# --- Episode numbers ------------------------------------------------------------------
# Stable numbers: MMDD + per-channel, per-day counter (e.g. 15 March #1 -> 31501).


def episode_date(date_str: str | None) -> str:
    """Normalize `YYYY-MM-DD`, `YYYYMMDD` or ISO timestamps to `YYYY-MM-DD` (fallback: today)."""
    match = re.match(r"^(\d{4})-?(\d{2})-?(\d{2})", str(date_str or "").strip())
    return "-".join(match.groups()) if match else datetime.now(UTC).strftime("%Y-%m-%d")


def episode_number(date_str: str, counter: int) -> int:
    """Episode number for the `counter`-th video (1-based) of a day."""
    day = episode_date(date_str)
    return int(f"{int(day[5:7])}{day[8:10]}{min(counter, MAX_DAILY_COUNTER):02d}")


def season_number(date_str: str | None) -> int:
    """Season = publish year; 1 when the date is unknown."""
    year = str(date_str or "")[:4]
    return int(year) if year.isdigit() else 1


def assign_episode(
    conn: sqlite3.Connection, video_id: str, channel_id: str, date_str: str | None
) -> int:
    """Return the video's stored episode number, or the next free one of its channel and day.

    The number is only persisted by the caller's video upsert; once stored it never changes,
    so deleting or re-downloading siblings does not renumber anything.
    """
    row = conn.execute("SELECT episode FROM videos WHERE id = ?", (video_id,)).fetchone()
    if row and row[0]:
        return int(row[0])

    day = episode_date(date_str)
    first = episode_number(day, 1)
    last = episode_number(day, MAX_DAILY_COUNTER)
    highest = conn.execute(
        """
        SELECT MAX(episode) FROM videos
        WHERE channel_id = ? AND substr(published_at, 1, 10) = ?
          AND episode BETWEEN ? AND ? AND id != ?
        """,
        (channel_id, day, first, last, video_id),
    ).fetchone()[0]
    return min(highest + 1, last) if highest else first


# --- NFO files ------------------------------------------------------------------------


def _write_nfo(path: Path | str, root_tag: str, fields: dict[str, Any], youtube_id: str) -> Path:
    """Write a Kodi/Jellyfin NFO; `None` fields are left out, list values repeat the tag."""
    root = ET.Element(root_tag)
    for tag, value in fields.items():
        for item in value if isinstance(value, list) else [value]:
            if item is not None:
                ET.SubElement(root, tag).text = str(item)
    if youtube_id:
        ET.SubElement(root, "uniqueid", type="youtube", default="true").text = youtube_id
    # Lock metadata so Jellyfin does not overwrite it with false online matches
    ET.SubElement(root, "lockdata").text = "true"
    ET.indent(root)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n")
    return path


def write_tvshow_nfo(path: Path | str, title: str, plot: str = "", channel_id: str = "") -> Path:
    fields = {
        "title": title,
        "originaltitle": title,
        "plot": plot,
        "outline": plot[:300],
        "studio": "YouTube",
        "genre": "YouTube",
    }
    return _write_nfo(path, "tvshow", fields, channel_id)


def write_episode_nfo(
    path: Path | str,
    *,
    title: str,
    plot: str = "",
    aired: str = "",
    season: int,
    episode: int = 1,
    duration_seconds: int = 0,
    video_id: str = "",
    channel_name: str = "",
    webpage_url: str = "",
    thumbnail_url: str = "",
    tags: list[str] | None = None,
) -> Path:
    fields = {
        "title": title,
        "showtitle": channel_name or "YouTube",
        "season": season,
        "episode": episode,
        "plot": plot,
        "outline": plot[:300],
        "aired": aired or None,
        "year": aired[:4] or None,
        "runtime": max(1, round(duration_seconds / 60)) if duration_seconds > 0 else None,
        "website": webpage_url or None,
        "thumb": thumbnail_url or None,
        "tag": [tag.strip() for tag in tags or [] if tag and tag.strip()],
    }
    return _write_nfo(path, "episodedetails", fields, video_id)


# --- Jellyfin server API (optional) ---------------------------------------------------


async def test_connection(url: str, api_key: str) -> tuple[bool, str]:
    """Check that the Jellyfin server answers and accepts the API key."""
    url = url.strip().rstrip("/")
    if not url:
        return False, "No Jellyfin server URL provided."
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(f"{url}/System/Info", headers={"X-Emby-Token": api_key.strip()})
    except Exception as exc:
        return False, f"Connection failed: {exc}"
    if resp.status_code == 200:
        data = resp.json()
        return True, (
            f"Connection successful! Server: {data.get('ServerName', 'Jellyfin')} "
            f"(v{data.get('Version', 'unknown')})"
        )
    if resp.status_code in (401, 403):
        return False, f"Authentication failed (HTTP {resp.status_code}). Check API key."
    return False, f"Jellyfin returned HTTP status {resp.status_code}."


async def notify_refresh() -> bool:
    """Trigger a Jellyfin library scan if a server is configured. Never raises."""
    url = settings.get("jellyfin_url").strip().rstrip("/")
    if not url:
        return False
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                f"{url}/Library/Refresh",
                headers={"X-Emby-Token": settings.get("jellyfin_api_key").strip()},
            )
    except Exception as exc:
        logger.warning("Failed to trigger Jellyfin library refresh: %s", exc)
        return False
    if resp.status_code not in (200, 204):
        logger.warning("Jellyfin library refresh returned HTTP %s", resp.status_code)
        return False
    return True
