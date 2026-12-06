"""Row builders and an HTML collector shared by the HTTP-layer tests."""

import json
from html.parser import HTMLParser
from typing import Any

from app.db import connect

CHANNEL_ID = "UCsynthWeb000000000001"


def _insert(table: str, row: dict[str, Any]) -> None:
    columns = ", ".join(row)
    marks = ", ".join("?" * len(row))
    with connect() as conn:
        conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", list(row.values()))


def add_channel(channel_id: str = CHANNEL_ID, name: str = "Synth Channel", **columns: Any) -> None:
    _insert(
        "channels",
        {
            "id": channel_id,
            "name": name,
            "url": "https://youtube.invalid/c",
            "folder_name": name,
            **columns,
        },
    )


def add_video(video_id: str, title: str = "", channel_id: str = CHANNEL_ID, **columns: Any) -> None:
    """A completed video (60 s, published 2024-03-15) unless columns say otherwise."""
    _insert(
        "videos",
        {
            "id": video_id,
            "channel_id": channel_id,
            "title": title or f"Synthetic {video_id}",
            "published_at": "2024-03-15T00:00:00Z",
            "duration": 60,
            **columns,
        },
    )


def add_job(
    job_id: str,
    payload: dict[str, Any] | None = None,
    job_type: str = "download_video",
    **columns: Any,
) -> None:
    _insert(
        "jobs",
        {
            "id": job_id,
            "type": job_type,
            "payload": json.dumps(payload or {}),
            "created_at": "2026-01-01T00:00:00Z",
            **columns,
        },
    )


def scalar(sql: str, *params: Any) -> Any:
    """First column of the first row, None when there is no row."""
    with connect() as conn:
        row = conn.execute(sql, params).fetchone()
    return row[0] if row else None


def video_status(video_id: str) -> str | None:
    return scalar("SELECT status FROM videos WHERE id = ?", video_id)


class HtmlCollector(HTMLParser):
    """Collects nav links, buttons and flash notices from rendered HTML."""

    VOID = {"input", "img", "br", "hr", "meta", "link", "source", "wbr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.nav_links: list[dict[str, str]] = []
        self.buttons: list[dict[str, Any]] = []
        self.notices: list[str] = []
        self.has_html_tag = False
        self._button: dict[str, Any] | None = None
        self._nav: dict[str, str] | None = None
        self._notice_depth = 0
        self._notice_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "html":
            self.has_html_tag = True
        classes = a.get("class", "").split()
        if tag == "a" and "nav-link" in classes:
            self._nav = {"href": a.get("href", ""), "text": ""}
        if tag == "button":
            self._button = {"attrs": a, "text": ""}
        if tag in self.VOID:
            return
        if self._notice_depth:
            self._notice_depth += 1
        elif "flash" in classes or a.get("role") in ("status", "alert"):
            self._notice_depth = 1
            self._notice_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._nav is not None:
            self.nav_links.append(self._nav)
            self._nav = None
        if tag == "button" and self._button is not None:
            self.buttons.append(self._button)
            self._button = None
        if tag in self.VOID:
            return
        if self._notice_depth:
            self._notice_depth -= 1
            if not self._notice_depth:
                self.notices.append(" ".join("".join(self._notice_text).split()))

    def handle_data(self, data: str) -> None:
        if self._nav is not None:
            self._nav["text"] += data
        if self._button is not None:
            self._button["text"] += data
        if self._notice_depth:
            self._notice_text.append(data)


def parse_html(html: str) -> HtmlCollector:
    parser = HtmlCollector()
    parser.feed(html)
    return parser
