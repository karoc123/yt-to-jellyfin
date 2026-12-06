"""SQLite access: WAL mode, foreign keys and `PRAGMA user_version` migrations."""

import logging
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from app.config import config

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def utc_str(moment: datetime | None = None) -> str:
    """ISO 8601 UTC timestamp as stored in the database (default: now)."""
    return (moment or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def connect() -> Generator[sqlite3.Connection]:
    """Connection to `config.database_path`; commits on success, rolls back on error."""
    config.database_path.parent.mkdir(parents=True, exist_ok=True)
    # FastAPI opens the dependency in a threadpool thread and uses it on the event loop
    conn = sqlite3.connect(config.database_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def get_conn() -> Generator[sqlite3.Connection]:
    """FastAPI dependency: one transaction per request."""
    with connect() as conn:
        yield conn


def run_migrations() -> list[int]:
    """Apply all `NNN_name.sql` files newer than `PRAGMA user_version`; returns their numbers."""
    applied: list[int] = []
    with connect() as conn:
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        for path in sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
            version = int(path.name[:3])
            if version <= current:
                continue
            logger.info("Applying migration %s", path.name)
            conn.executescript(path.read_text(encoding="utf-8"))
            conn.execute(f"PRAGMA user_version = {version}")
            applied.append(version)
    return applied


def upsert_completed_video(conn: sqlite3.Connection, **video: object) -> None:
    """Insert or update a downloaded video; keeps `is_pinned`, `created_at` and `episode`."""
    now = utc_str()
    conn.execute(
        """
        INSERT INTO videos (
            id, channel_id, title, description, published_at, duration,
            file_path, nfo_path, thumbnail_path, file_size, episode, status,
            created_at, updated_at
        )
        VALUES (
            :id, :channel_id, :title, :description, :published_at, :duration,
            :file_path, :nfo_path, :thumbnail_path, :file_size, :episode, 'completed',
            :now, :now
        )
        ON CONFLICT(id) DO UPDATE SET
            channel_id = excluded.channel_id,
            title = excluded.title,
            description = excluded.description,
            published_at = excluded.published_at,
            duration = excluded.duration,
            file_path = excluded.file_path,
            nfo_path = excluded.nfo_path,
            thumbnail_path = excluded.thumbnail_path,
            file_size = excluded.file_size,
            episode = COALESCE(videos.episode, excluded.episode),
            status = 'completed',
            attempts = 0,
            last_error = NULL,
            next_attempt_at = NULL,
            updated_at = excluded.updated_at
        """,
        {**video, "now": now},
    )
