"""Settings and libraries stored in SQLite (edited on the Settings page).

Lookup order for a setting: stored value, environment fallback from `config`, `DEFAULTS`.
"""

import re
import sqlite3
from typing import Any

from app.config import config
from app.db import connect, utc_str

DEFAULTS = {
    "ignore_shorts": "1",
    "ignore_live": "1",
    "sponsorblock_enabled": "1",
    "sponsorblock_categories": "sponsor,intro",
    "subtitles_langs": "de,en",
}
# Settings with an environment variable fallback (same name on `config`)
ENV_KEYS = (
    "default_format",
    "default_max_height",
    "format_sort",
    "throttled_rate_bytes",
    "retention_days",
    "retention_count",
    "rss_poll_interval",
)

LIBRARY_NAME_PATTERN = re.compile(r"^[a-z0-9_-]{1,32}$")
RESERVED_LIBRARY_NAMES = ("all", "api")


def all_settings() -> dict[str, str]:
    """Effective value of every known setting."""
    values = dict(DEFAULTS)
    values |= {k: str(v) for k in ENV_KEYS if (v := getattr(config, k)) is not None}
    with connect() as conn:
        rows = conn.execute("SELECT key, value FROM settings WHERE value != ''").fetchall()
    return values | {row["key"]: row["value"] for row in rows}


def get(key: str) -> str:
    """Effective setting; empty string when unset."""
    return all_settings().get(key, "")


def get_int(key: str) -> int | None:
    value = get(key).strip()
    return int(value) if value.isdigit() else None


def get_bool(key: str) -> bool:
    return get(key).strip().lower() in ("1", "true", "yes", "on")


def get_list(key: str) -> list[str]:
    """Comma-separated setting as a list."""
    return [item.strip() for item in get(key).split(",") if item.strip()]


def save(items: dict[str, Any]) -> None:
    """Store settings in one transaction; an empty value restores the fallback."""
    with connect() as conn:
        conn.executemany(
            """
            INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value, updated_at = excluded.updated_at
            """,
            [(key, str(value or "").strip(), utc_str()) for key, value in items.items()],
        )


def get_libraries() -> list[dict[str, Any]]:
    """Libraries with label and channel/video counts ('default' first).

    The `LIBRARIES` environment variable, when set, replaces the list managed in the UI.
    """
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT l.name, l.label,
                   COUNT(DISTINCT c.id) AS channel_count,
                   COUNT(DISTINCT v.id) AS video_count
            FROM libraries l
            LEFT JOIN channels c ON c.library = l.name
            LEFT JOIN videos v ON v.channel_id = c.id
            GROUP BY l.name
            ORDER BY l.name != 'default', l.name
            """
        ).fetchall()
    libraries = [dict(row) for row in rows]
    if not config.libraries:
        return libraries
    known = {library["name"]: library for library in libraries}
    return [
        known.get(name)
        or {"name": name, "label": name.capitalize(), "channel_count": 0, "video_count": 0}
        for name in config.libraries
    ]


def add_library(name: str, label: str = "") -> bool:
    """Create a library; False for an invalid, reserved or existing name."""
    name = name.strip().lower()
    if not LIBRARY_NAME_PATTERN.match(name) or name in RESERVED_LIBRARY_NAMES:
        return False
    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO libraries (name, label) VALUES (?, ?)",
                (name, label.strip() or name.capitalize()),
            )
    except sqlite3.IntegrityError:
        return False
    return True


def delete_library(name: str) -> bool:
    """Delete an empty library; 'default' and libraries with channels are kept."""
    name = name.strip().lower()
    if name == "default":
        return False
    with connect() as conn:
        cursor = conn.execute(
            """
            DELETE FROM libraries
            WHERE name = ? AND NOT EXISTS (SELECT 1 FROM channels WHERE library = ?)
            """,
            (name, name),
        )
        return cursor.rowcount > 0
