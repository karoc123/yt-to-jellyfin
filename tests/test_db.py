"""SQLite connection pragmas, migrations and schema constraints."""

import sqlite3
from pathlib import Path

import pytest

from app import db
from app.config import config
from app.db import connect


def user_version() -> int:
    with connect() as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


def test_connection_enables_foreign_keys_and_wal() -> None:
    with connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_connect_uses_configured_database_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "nested" / "other.db"
    monkeypatch.setattr(config, "database_path", path)
    with connect():
        pass
    assert path.is_file()


def test_migrations_apply_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(config, "database_path", tmp_path / "fresh.db")
    assert user_version() == 0

    assert db.run_migrations() == [1, 2, 3, 4, 5, 6]
    assert user_version() == 6

    assert db.run_migrations() == []
    assert user_version() == 6


def test_connect_rolls_back_on_error() -> None:
    with pytest.raises(RuntimeError), connect() as conn:
        conn.execute("INSERT INTO settings (key, value) VALUES ('synthetic', 'x')")
        raise RuntimeError("boom")
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0


def test_channel_and_video_constraints() -> None:
    """Library default, foreign key enforcement and cascade delete."""
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO channels (id, name, url, folder_name, retention_days, retention_count)
            VALUES ('UC12345', 'Test Channel', 'https://youtube.com/@test', 'Test Channel', 30, 10)
            """
        )
        conn.execute(
            """
            INSERT INTO channels (id, name, url, folder_name, library)
            VALUES ('UCkids', 'Kids Channel', 'https://youtube.com/@kids', 'Kids Channel', 'kids')
            """
        )
        libraries = dict(conn.execute("SELECT id, library FROM channels").fetchall())
        assert libraries == {"UC12345": "default", "UCkids": "kids"}

        conn.execute(
            """
            INSERT INTO videos (id, channel_id, title, published_at, duration, is_pinned)
            VALUES ('vid999', 'UC12345', 'First Video', '2026-11-08T12:00:00Z', 120, 1)
            """
        )
        video = conn.execute("SELECT * FROM videos WHERE id = 'vid999'").fetchone()
        assert video["title"] == "First Video"
        assert video["is_pinned"] == 1

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO videos (id, channel_id, title, published_at)
                VALUES ('vid_orphan', 'non_existent', 'Orphan', '2026-11-08')
                """
            )

        conn.execute("DELETE FROM channels WHERE id = 'UC12345'")
        assert conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 0


def test_jobs_and_settings_tables() -> None:
    with connect() as conn:
        conn.execute("INSERT INTO settings (key, value) VALUES ('download_path', '/media/youtube')")
        row = conn.execute("SELECT value FROM settings WHERE key = 'download_path'").fetchone()
        assert row["value"] == "/media/youtube"

        conn.execute(
            """
            INSERT INTO jobs (id, type, payload, status, progress)
            VALUES ('job-1', 'download_video', '{"url": "https://youtu.be/xxx"}', 'pending', 0)
            """
        )
        job = conn.execute("SELECT status, progress FROM jobs WHERE id = 'job-1'").fetchone()
        assert (job["status"], job["progress"]) == ("pending", 0)

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO jobs (id, type, status) VALUES ('job-2', 'x', 'invalid')")
