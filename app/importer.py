"""Import channel subscriptions from OPML, JSON or a running TubeArchivist instance."""

import html
import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import defusedxml.ElementTree as DefusedET
import httpx

from app.db import connect, utc_str
from app.jellyfin import sanitize_filename
from app.poller import feed_url

logger = logging.getLogger(__name__)

CHANNEL_ID_PATTERNS = (r"channel_id=([\w-]+)", r"/channel/([\w-]+)", r"(UC[\w-]+)")


@dataclass
class SubscribedChannel:
    channel_id: str
    name: str


def extract_channel_id(text: str) -> str | None:
    """Find a channel ID in a feed URL, channel URL or plain text."""
    for pattern in CHANNEL_ID_PATTERNS:
        if match := re.search(pattern, text or ""):
            return match.group(1)
    return None


def parse_opml(content: str | bytes) -> list[SubscribedChannel]:
    """Parse OPML (YouTube Takeout, TubeArchivist, RSS readers); [] when it is not XML."""
    try:
        root = DefusedET.fromstring(content)
    except Exception as exc:
        logger.error("Failed to parse OPML XML: %s", exc)
        return []
    channels = []
    for outline in root.findall(".//outline"):
        title = outline.get("title") or outline.get("text") or ""
        channel_id = (
            extract_channel_id(outline.get("xmlUrl", ""))
            or extract_channel_id(outline.get("htmlUrl", ""))
            or extract_channel_id(title)
        )
        if channel_id:
            channels.append(
                SubscribedChannel(channel_id, html.unescape(title).strip() or channel_id)
            )
    return channels


def parse_json(content: str | bytes) -> list[SubscribedChannel]:
    """Parse a TubeArchivist API response or an Elasticsearch `ta_channel` dump."""
    try:
        data = json.loads(content)
    except ValueError as exc:
        logger.error("Failed to parse JSON: %s", exc)
        return []
    if isinstance(data, dict):
        if isinstance(data.get("data"), list):
            data = data["data"]
        elif "hits" in data.get("hits", {}):
            data = [hit.get("_source") for hit in data["hits"]["hits"] if isinstance(hit, dict)]
        else:
            data = [data]
    return _from_items(data)


def _from_items(items: list) -> list[SubscribedChannel]:
    return [
        SubscribedChannel(
            str(channel_id), str(item.get("channel_name") or item.get("name") or channel_id).strip()
        )
        for item in items
        if isinstance(item, dict)
        # Entries with an explicit channel_subscribed flag are only imported when subscribed
        and item.get("channel_subscribed", True)
        and (channel_id := item.get("channel_id") or item.get("id"))
    ]


def parse_subscriptions(content: bytes) -> list[SubscribedChannel]:
    """Parse an uploaded subscriptions file, JSON or OPML by its first character."""
    return parse_json(content) if content.lstrip()[:1] in (b"{", b"[") else parse_opml(content)


def tubearchivist_items(base_url: str, api_token: str, path: str) -> Iterator[Any]:
    """Every item of a paginated TubeArchivist list endpoint; raises on any HTTP error."""
    headers = {"Authorization": f"Token {api_token.strip()}"}
    with httpx.Client(timeout=30.0, headers=headers) as client:
        page = 1
        while True:
            resp = client.get(f"{base_url.rstrip('/')}{path}", params={"page": page})
            resp.raise_for_status()
            data = resp.json()
            items = data.get("data") or []
            yield from items
            if not items or page >= int((data.get("paginate") or {}).get("last_page") or 1):
                return
            page += 1


def fetch_from_tubearchivist_api(base_url: str, api_token: str) -> list[SubscribedChannel]:
    """All subscribed channels of a TubeArchivist instance."""
    return _from_items(list(tubearchivist_items(base_url, api_token, "/api/channel/")))


def import_channels(channels: list[SubscribedChannel], library: str = "default") -> int:
    """Subscribe to the channels (existing ones keep their retention rules); returns count."""
    now = utc_str()
    with connect() as conn:
        conn.executemany(
            """
            INSERT INTO channels (
                id, name, url, feed_url, folder_name, library, auto_download,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                feed_url = excluded.feed_url,
                folder_name = excluded.folder_name,
                library = excluded.library,
                auto_download = 1,
                updated_at = excluded.updated_at
            """,
            [
                (
                    ch.channel_id,
                    ch.name,
                    f"https://www.youtube.com/channel/{ch.channel_id}",
                    feed_url(ch.channel_id),
                    sanitize_filename(ch.name),
                    library or "default",
                    now,
                    now,
                )
                for ch in channels
            ],
        )
    logger.info("Imported %d channel subscription(s)", len(channels))
    return len(channels)
