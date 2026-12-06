"""Disk reconcile, recently downloaded list and channel-wide deletion."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db.database import Database
from app.jellyfin import JellyfinLayout, NfoGenerator
from app.retention.reconcile import LibraryReconciler
from tests.test_review_slice_fg import (  # noqa: F401 (fixtures)
    CHANNEL_ID,
    _add_channel,
    _add_job,
    _add_video,
    client,
    temp_db,
)


def _video_on_disk(db: Database, root: Path, video_id: str, pinned: int = 0) -> Path:
    season = root / "default" / "Synth" / "Season 2024"
    season.mkdir(parents=True, exist_ok=True)
    video = season / f"2024-03-15 - Synthetic [{video_id}].mp4"
    video.write_bytes(b"synthetic")
    nfo = video.with_suffix(".nfo")
    nfo.write_text("<episodedetails/>")
    _add_video(db, video_id)
    with db.connection() as conn:
        conn.execute(
            "UPDATE videos SET file_path = ?, nfo_path = ?, is_pinned = ? WHERE id = ?",
            (str(video), str(nfo), pinned, video_id),
        )
    return video


def _status(db: Database, video_id: str) -> str:
    with db.connection() as conn:
        return conn.execute("SELECT status FROM videos WHERE id = ?", (video_id,)).fetchone()[0]


def _reconciler(db: Database, root: Path) -> LibraryReconciler:
    return LibraryReconciler(database=db, layout=JellyfinLayout(root), nfo=NfoGenerator())


@pytest.fixture
def media(tmp_path: Path, temp_db: Database) -> Path:  # noqa: F811
    root = tmp_path / "media"
    root.mkdir()
    _add_channel(temp_db)
    return root


def test_missing_file_becomes_tombstone_and_leftovers_removed(
    temp_db: Database,  # noqa: F811
    media: Path,
) -> None:
    keep = [_video_on_disk(temp_db, media, f"vidKeep{i:04d}") for i in range(3)]
    gone = _video_on_disk(temp_db, media, "vidGone0001", pinned=1)
    gone.unlink()

    result = _reconciler(temp_db, media).run()

    assert not result.skipped
    assert result.tombstoned == ["vidGone0001"]
    assert _status(temp_db, "vidGone0001") == "deleted"
    assert not gone.with_suffix(".nfo").exists()
    assert all(_status(temp_db, p.stem[-12:-1]) == "completed" for p in keep)


def test_missing_nfo_is_rewritten(temp_db: Database, media: Path) -> None:  # noqa: F811
    video = _video_on_disk(temp_db, media, "vidNoNfo001")
    video.with_suffix(".nfo").unlink()

    result = _reconciler(temp_db, media).run()

    assert result.nfo_rewritten == ["vidNoNfo001"]
    nfo = video.with_suffix(".nfo").read_text(encoding="utf-8")
    assert "<uniqueid" in nfo and "vidNoNfo001" in nfo
    assert "<season>2024</season>" in nfo
    assert _status(temp_db, "vidNoNfo001") == "completed"


def test_orphan_files_are_only_reported(temp_db: Database, media: Path) -> None:  # noqa: F811
    _video_on_disk(temp_db, media, "vidKnown001")
    orphan = media / "default" / "Other" / "Season 2024" / "2024-01-01 - X [vidOrphan01].mp4"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"orphan")

    result = _reconciler(temp_db, media).run()

    assert result.orphans == [orphan]
    assert orphan.exists()


def test_skip_when_media_root_empty(tmp_path: Path, temp_db: Database) -> None:  # noqa: F811
    _add_channel(temp_db)
    _add_video(temp_db, "vidOffline1")
    root = tmp_path / "unmounted"
    root.mkdir()

    result = _reconciler(temp_db, root).run()

    assert result.skipped
    assert _status(temp_db, "vidOffline1") == "completed"


def test_skip_when_most_videos_missing(temp_db: Database, media: Path) -> None:  # noqa: F811
    videos = [_video_on_disk(temp_db, media, f"vidMass{i:04d}") for i in range(10)]
    for video in videos[:6]:
        video.unlink()

    result = _reconciler(temp_db, media).run()

    assert result.skipped
    assert result.tombstoned == []
    assert _status(temp_db, "vidMass0000") == "completed"


def test_download_page_lists_recent_videos_not_completed_jobs(
    client: TestClient,  # noqa: F811
    temp_db: Database,  # noqa: F811
) -> None:
    _add_channel(temp_db)
    _add_video(temp_db, "vidRecent01", title="Synthetic recent video")
    _add_job(
        temp_db, "job_done", payload='{"url": "https://youtu.be/synthDone01"}', status="completed"
    )

    html = client.get("/").text

    assert "Recently downloaded" in html
    assert "Synthetic recent video" in html
    assert "synthDone01" not in html


def test_delete_from_download_page_returns_there(
    client: TestClient,  # noqa: F811
    temp_db: Database,  # noqa: F811
) -> None:
    _add_channel(temp_db)
    _add_video(temp_db, "vidDelHome1")

    response = client.post(
        "/api/videos/delete",
        data={"video_id": "vidDelHome1", "return_to": "/"},
        follow_redirects=False,
    )

    assert response.headers["location"].startswith("/?")
    assert _status(temp_db, "vidDelHome1") == "deleted"


def test_delete_ignores_foreign_return_to(
    client: TestClient,  # noqa: F811
    temp_db: Database,  # noqa: F811
) -> None:
    _add_channel(temp_db)
    _add_video(temp_db, "vidDelEvil1")

    response = client.post(
        "/api/videos/delete",
        data={"video_id": "vidDelEvil1", "return_to": "//evil.invalid"},
        follow_redirects=False,
    )

    assert response.headers["location"].startswith("/browser?")


def test_delete_all_channel_videos_keeps_pinned(
    client: TestClient,  # noqa: F811
    temp_db: Database,  # noqa: F811
) -> None:
    _add_channel(temp_db)
    _add_video(temp_db, "vidChanA001")
    _add_video(temp_db, "vidChanB001")
    _add_video(temp_db, "vidChanPin1")
    with temp_db.connection() as conn:
        conn.execute("UPDATE videos SET is_pinned = 1 WHERE id = 'vidChanPin1'")

    page = client.get(f"/browser?channel_id={CHANNEL_ID}").text
    assert "Delete all videos" in page and "Delete 2 unpinned videos" in page

    response = client.post(
        "/api/channels/delete-videos", data={"channel_id": CHANNEL_ID}, follow_redirects=False
    )

    assert "n=2" in response.headers["location"]
    assert _status(temp_db, "vidChanA001") == "deleted"
    assert _status(temp_db, "vidChanB001") == "deleted"
    assert _status(temp_db, "vidChanPin1") == "completed"
    with temp_db.connection() as conn:
        assert conn.execute("SELECT 1 FROM channels WHERE id = ?", (CHANNEL_ID,)).fetchone()


def test_subscribe_ignores_foreign_return_to(client: TestClient) -> None:  # noqa: F811
    response = client.post(
        "/api/subscriptions",
        data={
            "channel_input": "UCsynthRedirect0000000x",
            "name": "Synth Redirect",
            "initial_download": "0",
            "return_to": "//evil.invalid",
        },
        follow_redirects=False,
    )

    assert response.headers["location"].startswith("/subscriptions")
