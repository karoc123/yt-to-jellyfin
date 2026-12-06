"""`migrate-tubearchivist`: move a TubeArchivist archive into the Jellyfin layout.

TubeArchivist stores media as `<source>/<channel_id>/<video_id>.mp4`; metadata comes from a
companion `.info.json` or from the TubeArchivist REST API (mocked here, no network).
"""

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest

from app import tubearchivist
from app.config import config
from app.db import connect
from app.tubearchivist import TubeArchivistMigrator

CHANNEL_ID = "UCsynthE0000000000000001"
CHANNEL_NAME = "Synth E Channel"
VIDEO_ID = "synthE1vid1"
ORPHAN_ID = "synthE1vid2"
TITLE = "Synthetic Episode"
STEM = f"2024-03-15 - {TITLE} [{VIDEO_ID}]"
TA_URL = "http://ta.invalid:8000"
TA_TOKEN = "synthetic-test-token"  # placeholder, not a real secret


@pytest.fixture
def info_json_source(tmp_path: Path) -> Path:
    """One video with `.info.json` and thumbnail, one video without any metadata."""
    source = tmp_path / "tubearchivist" / "youtube"
    channel_dir = source / CHANNEL_ID
    channel_dir.mkdir(parents=True)
    (channel_dir / f"{VIDEO_ID}.mp4").write_bytes(b"synthetic video bytes")
    (channel_dir / f"{VIDEO_ID}.jpg").write_bytes(b"synthetic thumbnail")
    info = {
        "id": VIDEO_ID,
        "title": TITLE,
        "channel": CHANNEL_NAME,
        "channel_id": CHANNEL_ID,
        "upload_date": "20240315",
        "duration": 321,
        "description": "Synthetic description.",
    }
    (channel_dir / f"{VIDEO_ID}.info.json").write_text(json.dumps(info), encoding="utf-8")
    (channel_dir / f"{ORPHAN_ID}.mkv").write_bytes(b"synthetic orphan bytes")
    return source


@pytest.fixture
def bare_source(tmp_path: Path) -> Path:
    """TubeArchivist-typical tree: a single video file without companions."""
    source = tmp_path / "youtube"
    (source / CHANNEL_ID).mkdir(parents=True)
    (source / CHANNEL_ID / f"{VIDEO_ID}.mp4").write_bytes(b"synthetic video bytes")
    return source


@pytest.fixture
def ta_api(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Serve the TubeArchivist REST API at the httpx transport level; returns the requests."""
    video = {
        "youtube_id": VIDEO_ID,
        "title": TITLE,
        "published": getattr(request, "param", "2024-03-15"),
        "description": "Synthetic description.",
        "channel": {"channel_id": CHANNEL_ID, "channel_name": CHANNEL_NAME},
        "player": {"duration": 321},
    }
    channel = {"channel_id": CHANNEL_ID, "channel_name": CHANNEL_NAME, "channel_subscribed": False}
    listing = {"paginate": {"last_page": 1}}
    routes = {
        "/api/video": {"data": [video], **listing},
        f"/api/video/{VIDEO_ID}": {"data": video},
        "/api/channel": {"data": [channel], **listing},
        f"/api/channel/{CHANNEL_ID}": {"data": channel},
    }
    calls: list[httpx.Request] = []

    def fake_send(self: httpx.Client, req: httpx.Request, **kwargs: object) -> httpx.Response:
        calls.append(req)
        assert str(req.url).startswith(TA_URL), f"unexpected network call: {req.url}"
        if req.headers.get("Authorization") != f"Token {TA_TOKEN}":
            return httpx.Response(403, json={"detail": "forbidden"}, request=req)
        body = routes.get(req.url.path.rstrip("/"))
        if body is None:
            return httpx.Response(404, json={"detail": "not found"}, request=req)
        return httpx.Response(200, json=body, request=req)

    monkeypatch.setattr(httpx.Client, "send", fake_send)
    return calls


def media_files() -> list[Path]:
    return [p for p in config.media_dir.rglob("*") if p.is_file()]


def assert_video_migrated(library: str = "default", thumbnail: bool = False) -> None:
    """The video sits in the Jellyfin layout with NFOs and a matching catalog entry."""
    channel_dir = config.media_dir / library / CHANNEL_NAME
    video = channel_dir / "Season 2024" / f"{STEM}.mp4"
    assert video.is_file(), sorted(str(p.relative_to(config.media_dir)) for p in media_files())
    assert video.read_bytes() == b"synthetic video bytes"
    assert (channel_dir / "tvshow.nfo").is_file()
    assert not (config.media_dir / library / CHANNEL_ID).exists()

    nfo = ET.parse(video.with_suffix(".nfo")).getroot()
    assert nfo.findtext("title") == TITLE
    assert nfo.findtext("aired") == "2024-03-15"
    assert nfo.findtext("season") == "2024"
    unique_id = nfo.find("uniqueid[@type='youtube']")
    assert unique_id is not None
    assert unique_id.text == VIDEO_ID
    assert unique_id.get("default") == "true"

    thumb = video.with_name(f"{STEM}-thumb.jpg")
    assert thumb.is_file() == thumbnail

    with connect() as conn:
        row = conn.execute("SELECT * FROM videos WHERE id = ?", (VIDEO_ID,)).fetchone()
        channel = conn.execute("SELECT * FROM channels WHERE id = ?", (CHANNEL_ID,)).fetchone()
    assert row is not None
    assert row["status"] == "completed"
    assert row["title"] == TITLE
    assert row["channel_id"] == CHANNEL_ID
    assert row["published_at"] == "2024-03-15"
    assert row["duration"] == 321
    assert row["file_path"] == str(video)
    assert row["nfo_path"] == str(video.with_suffix(".nfo"))
    assert row["thumbnail_path"] == (str(thumb) if thumbnail else None)
    assert channel is not None
    assert channel["name"] == CHANNEL_NAME
    assert channel["library"] == library


def test_scan_reads_info_json_and_leaves_other_videos_unidentified(info_json_source: Path) -> None:
    candidates = {c.video_id: c for c in TubeArchivistMigrator(info_json_source).scan_source()}
    assert set(candidates) == {VIDEO_ID, ORPHAN_ID}

    video = candidates[VIDEO_ID]
    assert video.title == TITLE
    assert video.channel_name == CHANNEL_NAME
    assert video.published_at == "2024-03-15"
    assert video.duration == 321
    assert video.thumbnail_path is not None
    assert video.metadata_source == "info_json"

    orphan = candidates[ORPHAN_ID]
    assert orphan.channel_id == CHANNEL_ID
    assert orphan.metadata_source == ""


def test_copy_mode_builds_jellyfin_layout_and_catalog(info_json_source: Path) -> None:
    result = TubeArchivistMigrator(info_json_source, library="dokus", mode="copy").migrate()

    assert result.scanned_count == 2
    assert result.migrated_count == 1
    assert result.skipped_count == 1
    assert result.failed_count == 0
    assert result.channels_created == 1
    assert_video_migrated(library="dokus", thumbnail=True)
    assert (info_json_source / CHANNEL_ID / f"{VIDEO_ID}.mp4").is_file()
    with connect() as conn:
        # Channels discovered in the archive are not subscribed unless requested
        assert conn.execute("SELECT auto_download FROM channels").fetchone()[0] == 0


def test_video_without_metadata_is_skipped_and_reported(bare_source: Path) -> None:
    """Never migrate as `<channel_id>/Season <mtime-year>/<date> - <id> [<id>].mp4`."""
    result = TubeArchivistMigrator(bare_source, mode="copy").migrate()

    assert result.migrated_count == 0
    assert result.skipped_count == 1
    assert any(VIDEO_ID in error for error in result.errors), result.errors
    assert media_files() == []
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 0
    assert (bare_source / CHANNEL_ID / f"{VIDEO_ID}.mp4").is_file()


def test_dry_run_writes_no_files_and_no_catalog_entries(info_json_source: Path) -> None:
    result = TubeArchivistMigrator(info_json_source, mode="copy", dry_run=True).migrate()

    assert result.scanned_count == 2
    assert result.migrated_count == 1
    assert result.skipped_count == 1
    assert not config.media_dir.exists()
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0] == 0


def test_move_mode_removes_the_source_file(info_json_source: Path) -> None:
    TubeArchivistMigrator(info_json_source, mode="move").migrate()

    assert not (info_json_source / CHANNEL_ID / f"{VIDEO_ID}.mp4").exists()
    assert_video_migrated(thumbnail=True)


def test_auto_subscribe_discovered_subscribes_the_channel(info_json_source: Path) -> None:
    TubeArchivistMigrator(info_json_source, auto_subscribe_discovered=True).migrate()

    with connect() as conn:
        row = conn.execute("SELECT auto_download FROM channels WHERE id = ?", (CHANNEL_ID,))
        assert row.fetchone()[0] == 1


@pytest.mark.parametrize(
    "ta_api",
    ["2024-03-15", "2024-03-15T12:34:56+00:00"],
    ids=["date", "iso-datetime"],
    indirect=True,
)
def test_metadata_comes_from_tubearchivist_api_without_info_json(
    bare_source: Path, ta_api: list[httpx.Request]
) -> None:
    result = TubeArchivistMigrator(
        bare_source, mode="copy", ta_url=TA_URL, ta_token=TA_TOKEN
    ).migrate()

    assert result.migrated_count == 1, result.errors
    assert result.failed_count == 0
    assert ta_api, "TubeArchivist API was never queried"
    assert_video_migrated()


def test_cli_uses_ta_credentials_for_media_metadata(
    bare_source: Path,
    tmp_path: Path,
    ta_api: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--dest` and `--db` select the media root and database the migration writes to."""
    dest = tmp_path / "cli-media"
    database = tmp_path / "cli.db"
    argv = ["migrate-tubearchivist", "--source", str(bare_source), "--dest", str(dest)]
    argv += ["--db", str(database), "--ta-url", TA_URL, "--ta-token", TA_TOKEN, "--mode", "copy"]
    monkeypatch.setattr(sys, "argv", argv)

    tubearchivist.main()

    assert any(r.url.path.startswith("/api/video") for r in ta_api), [str(r.url) for r in ta_api]
    assert config.media_dir == dest
    assert config.database_path == database
    assert_video_migrated()
