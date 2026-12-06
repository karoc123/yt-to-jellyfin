"""Retention rules (age, count), pinning and deletion of video files."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import retention, settings
from app.config import config
from app.db import connect, utc_str


def add_channel(channel_id: str, **rules: int) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO channels (id, name, url, folder_name, retention_days, retention_count)
            VALUES (?, 'Synthetic Channel', 'https://youtube.com/@synthetic', 'Synthetic', ?, ?)
            """,
            (channel_id, rules.get("retention_days"), rules.get("retention_count")),
        )


def add_video(
    video_id: str,
    channel_id: str,
    published_at: str,
    file_path: Path | None = None,
    pinned: bool = False,
) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO videos (id, channel_id, title, published_at, file_path, is_pinned)
            VALUES (?, ?, 'Synthetic Video', ?, ?, ?)
            """,
            (video_id, channel_id, published_at, str(file_path) if file_path else None, pinned),
        )


def completed_ids(channel_id: str) -> list[str]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id FROM videos WHERE channel_id = ? AND status = 'completed' ORDER BY id",
            (channel_id,),
        ).fetchall()
    return [row["id"] for row in rows]


def test_delete_video_files_removes_companions_and_empty_season(tmp_path: Path) -> None:
    season_dir = tmp_path / "Channel" / "Season 2026"
    season_dir.mkdir(parents=True)
    stem = "2026-11-08 - My Video [vid123]"
    video = season_dir / f"{stem}.mp4"
    for name in (f"{stem}.mp4", f"{stem}.nfo", f"{stem}-thumb.jpg", f"{stem}.en.vtt"):
        (season_dir / name).write_bytes(b"synthetic")
    extra = tmp_path / "elsewhere.nfo"
    extra.write_text("<episodedetails/>")

    retention.delete_video_files(str(video), str(extra), None)

    assert not extra.exists()
    assert not season_dir.exists()
    assert season_dir.parent.is_dir()


def test_delete_video_files_keeps_season_with_other_videos(tmp_path: Path) -> None:
    season_dir = tmp_path / "Channel" / "Season 2026"
    season_dir.mkdir(parents=True)
    video = season_dir / "2026-11-08 - My Video [vid123].mp4"
    video.write_bytes(b"synthetic")
    other = season_dir / "2026-11-09 - Other Video [vid456].mp4"
    other.write_bytes(b"synthetic")

    retention.delete_video_files(str(video))

    assert list(season_dir.iterdir()) == [other]


def test_pinned_video_is_protected_until_unpinned(tmp_path: Path) -> None:
    video_file = tmp_path / "pinned.mp4"
    video_file.write_bytes(b"synthetic")
    add_channel("UCpin")
    add_video("vid_pinned", "UCpin", "2026-11-01T12:00:00Z", video_file)

    assert retention.set_pin("vid_pinned", True) is True
    assert retention.set_pin("unknown_video", True) is False
    assert retention.delete_video("vid_pinned") is False
    assert video_file.exists()

    assert retention.set_pin("vid_pinned", False) is True
    assert retention.delete_video("vid_pinned") is True
    assert not video_file.exists()

    # The row stays as tombstone without file references
    with connect() as conn:
        row = conn.execute("SELECT status, file_path FROM videos WHERE id = 'vid_pinned'")
        assert tuple(row.fetchone()) == ("deleted", None)
    assert retention.delete_video("vid_pinned") is False


def test_force_deletes_pinned_video() -> None:
    add_channel("UCpin")
    add_video("vid_pinned", "UCpin", "2026-11-01T12:00:00Z", pinned=True)

    assert retention.delete_video("vid_pinned", force=True) is True
    assert completed_ids("UCpin") == []


def test_age_rule_deletes_old_unpinned_videos(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    old = utc_str(now - timedelta(days=40))
    recent = utc_str(now - timedelta(days=5))
    files = {name: tmp_path / f"{name}.mp4" for name in ("old", "recent", "pinned")}
    for path in files.values():
        path.write_bytes(b"synthetic")

    add_channel("UCttl", retention_days=30)
    add_video("vid_old", "UCttl", old, files["old"])
    add_video("vid_recent", "UCttl", recent, files["recent"])
    add_video("vid_pinned_old", "UCttl", old, files["pinned"], pinned=True)

    assert retention.apply_retention("UCttl") == ["vid_old"]
    assert not files["old"].exists()
    assert files["recent"].exists()
    assert files["pinned"].exists()


def test_count_rule_keeps_newest_videos() -> None:
    add_channel("UCcount", retention_count=2)
    for day in range(1, 5):
        add_video(f"v{day}", "UCcount", f"2026-11-0{day}T12:00:00Z")

    assert set(retention.apply_retention("UCcount")) == {"v1", "v2"}
    assert completed_ids("UCcount") == ["v3", "v4"]


def test_no_rule_deletes_nothing() -> None:
    add_channel("UCkeep")
    add_video("k1", "UCkeep", "2020-01-01T12:00:00Z")

    assert retention.apply_retention("UCkeep") == []
    assert retention.apply_retention("UCunknown") == []
    assert completed_ids("UCkeep") == ["k1"]


@pytest.mark.parametrize("source", ["setting", "environment"])
def test_global_rule_applies_to_channels_without_own_rule(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    add_channel("UCglobal")
    add_channel("UCown", retention_count=3)
    for channel_id, prefix in (("UCglobal", "g"), ("UCown", "o")):
        for day in range(1, 4):
            add_video(f"{prefix}{day}", channel_id, f"2026-11-0{day}T12:00:00Z")

    if source == "setting":
        settings.save({"retention_count": "1"})
    else:
        monkeypatch.setattr(config, "retention_count", 1)

    deleted = retention.apply_retention_all()
    assert {channel: set(ids) for channel, ids in deleted.items()} == {"UCglobal": {"g1", "g2"}}
    assert completed_ids("UCown") == ["o1", "o2", "o3"]


def test_channel_retention_count_zero_means_unlimited() -> None:
    add_channel("UCzero", retention_count=0)
    for i in range(3):
        add_video(f"z{i}", "UCzero", utc_str(datetime.now(UTC) - timedelta(days=i)))

    assert retention.apply_retention("UCzero") == []
    assert completed_ids("UCzero") == ["z0", "z1", "z2"]
