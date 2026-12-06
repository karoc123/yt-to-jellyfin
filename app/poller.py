"""YouTube RSS feeds: find new videos of subscribed channels and enqueue their download."""

import logging
from dataclasses import dataclass
from typing import Any

import defusedxml.ElementTree as DefusedET
import httpx

from app import jobs, settings
from app.db import connect, utc_str
from app.retention import age_days, effective_rules, parse_published

logger = logging.getLogger(__name__)

# Automatic download attempts per video before the poller gives up
MAX_VIDEO_ATTEMPTS = 3

NAMESPACES = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}


@dataclass
class RssEntry:
    video_id: str
    title: str
    link: str
    published: str
    thumbnail_url: str = ""
    is_short: bool = False
    is_live: bool = False


def feed_url(channel_id: str) -> str:
    return f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"


def fetch_feed(url: str) -> str | None:
    """Fetch the feed XML; None on any error."""
    try:
        resp = httpx.get(url, timeout=15.0)
        resp.raise_for_status()
        return resp.text
    except Exception as exc:
        logger.warning("Error fetching RSS feed %s: %s", url, exc)
        return None


def parse_feed(xml_content: str | bytes) -> list[RssEntry]:
    """Parse a YouTube channel feed (newest first, as YouTube delivers it)."""
    try:
        root = DefusedET.fromstring(xml_content)
    except Exception as exc:
        logger.error("Failed to parse RSS XML: %s", exc)
        return []

    entries: list[RssEntry] = []
    for el in root.findall("atom:entry", NAMESPACES):
        video_id = (el.findtext("yt:videoId", "", NAMESPACES) or "").strip()
        if not video_id:
            continue
        title = (el.findtext("atom:title", "", NAMESPACES) or "").strip()
        link_el = el.find("atom:link", NAMESPACES)
        link = link_el.get("href", "") if link_el is not None else ""
        thumb_el = el.find("media:group/media:thumbnail", NAMESPACES)
        entries.append(
            RssEntry(
                video_id=video_id,
                title=title,
                link=link or f"https://www.youtube.com/watch?v={video_id}",
                published=(el.findtext("atom:published", "", NAMESPACES) or "").strip(),
                thumbnail_url=thumb_el.get("url", "") if thumb_el is not None else "",
                # Heuristics: the feed does not flag Shorts or live streams
                is_short="/shorts/" in link or "#short" in title.lower(),
                is_live="live" in title.lower() and "stream" in title.lower(),
            )
        )
    return entries


def poll_channel(channel_id: str, limit: int | None = None) -> list[str]:
    """Enqueue downloads for a channel's new feed videos; returns the enqueued video IDs.

    With `limit` (initial sync of a new subscription) at most that many videos are
    enqueued and all other feed videos are marked `skipped`, so later polls ignore them.
    """
    with connect() as conn:
        channel = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
    if not channel or not channel["auto_download"]:
        return []
    content = fetch_feed(channel["feed_url"] or feed_url(channel_id))
    if not content:
        return []

    entries = parse_feed(content)
    ignore_shorts = settings.get_bool("ignore_shorts")
    ignore_live = settings.get_bool("ignore_live")
    max_days, max_count = effective_rules(channel)
    now = utc_str()

    with connect() as conn:
        # Known videos (completed, deleted, skipped, failed) are skipped, unless it is a
        # failed download whose retry backoff has elapsed
        known = {
            row["id"]
            for row in conn.execute(
                """
                SELECT id FROM videos
                WHERE channel_id = ? AND NOT (
                    status = 'failed' AND attempts < ?
                    AND next_attempt_at IS NOT NULL AND next_attempt_at <= ?
                )
                """,
                (channel_id, MAX_VIDEO_ATTEMPTS, now),
            )
        }
        candidates = [
            entry
            for entry in entries
            if entry.video_id not in known
            and not (ignore_shorts and entry.is_short)
            and not (ignore_live and entry.is_live)
            # Do not download what retention would delete right away
            and not (max_days and (age_days(entry.published) or 0) > max_days)
        ]
        if max_count:
            candidates = _newest_within_count(conn, channel_id, candidates, max_count)

        if limit is not None:
            candidates = candidates[:limit]
            keep = {entry.video_id for entry in candidates}
            conn.executemany(
                """
                INSERT OR IGNORE INTO videos (
                    id, channel_id, title, published_at, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, 'skipped', ?, ?)
                """,
                [
                    (e.video_id, channel_id, e.title or e.video_id, e.published or now, now, now)
                    for e in entries
                    if e.video_id not in keep
                ],
            )

    sponsorblock = (
        settings.get_list("sponsorblock_categories")
        if settings.get_bool("sponsorblock_enabled")
        else None
    )
    enqueued: list[str] = []
    for entry in candidates:
        payload: dict[str, Any] = {
            "video_id": entry.video_id,
            "url": entry.link,
            "title": entry.title,
            "thumbnail": entry.thumbnail_url
            or f"https://i.ytimg.com/vi/{entry.video_id}/hqdefault.jpg",
            "channel_id": channel_id,
            "channel_name": channel["name"],
            "library": channel["library"] or "default",
            "published_at": entry.published,
        }
        if sponsorblock is not None:
            payload["sponsorblock_remove"] = sponsorblock
        if jobs.enqueue("download_video", payload, deduplicate_key="video_id"):
            enqueued.append(entry.video_id)
    return enqueued


def _newest_within_count(
    conn: Any, channel_id: str, candidates: list[RssEntry], max_count: int
) -> list[RssEntry]:
    """Keep only candidates that rank among the `max_count` newest videos.

    Ranking pool: the channel's completed unpinned videos (what retention counts) plus
    the candidates. Anything outside the top N would be deleted by retention right away.
    Candidates without a parseable date are kept.
    """
    rows = conn.execute(
        """
        SELECT id, published_at FROM videos
        WHERE channel_id = ? AND status = 'completed' AND is_pinned = 0
        """,
        (channel_id,),
    ).fetchall()
    pool = {row["id"]: parse_published(row["published_at"]) for row in rows}
    pool |= {entry.video_id: parse_published(entry.published) for entry in candidates}
    dated = sorted(((date, vid) for vid, date in pool.items() if date), reverse=True)
    newest = {vid for _, vid in dated[:max_count]}
    return [e for e in candidates if e.video_id in newest or pool[e.video_id] is None]


def poll_all_channels() -> dict[str, list[str]]:
    """Poll every subscribed channel; returns enqueued video IDs per channel."""
    with connect() as conn:
        rows = conn.execute("SELECT id FROM channels WHERE auto_download = 1").fetchall()
    return {row["id"]: poll_channel(row["id"]) for row in rows}
