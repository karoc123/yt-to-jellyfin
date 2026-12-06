"""`retention.reconcile()`: align the video table with the files on disk."""

from pathlib import Path

import pytest

from app import retention
from app.config import config
from tests.helpers import add_channel, add_video, scalar, video_status


def video_on_disk(video_id: str, pinned: int = 0) -> Path:
    """Completed video with a file and an episode .nfo in the media folder."""
    season = config.media_dir / "default" / "Synth" / "Season 2024"
    season.mkdir(parents=True, exist_ok=True)
    video = season / f"2024-03-15 - Synthetic [{video_id}].mp4"
    video.write_bytes(b"synthetic")
    nfo = video.with_suffix(".nfo")
    nfo.write_text("<episodedetails/>", encoding="utf-8")
    add_video(video_id, file_path=str(video), nfo_path=str(nfo), is_pinned=pinned)
    return video


@pytest.fixture(autouse=True)
def channel() -> None:
    add_channel(folder_name="Synth")


def test_missing_file_becomes_tombstone_and_leftovers_are_removed() -> None:
    kept = [f"vidKeep{i:04d}" for i in range(3)]
    for video_id in kept:
        video_on_disk(video_id)
    gone = video_on_disk("vidGone0001", pinned=1)
    gone.unlink()

    result = retention.reconcile()

    assert not result.skipped
    assert result.tombstoned == ["vidGone0001"]
    assert video_status("vidGone0001") == "deleted"
    assert not gone.with_suffix(".nfo").exists()
    assert all(video_status(video_id) == "completed" for video_id in kept)


def test_missing_nfo_is_rewritten() -> None:
    video = video_on_disk("vidNoNfo001")
    video.with_suffix(".nfo").unlink()

    result = retention.reconcile()

    assert result.nfo_rewritten == ["vidNoNfo001"]
    nfo = video.with_suffix(".nfo").read_text(encoding="utf-8")
    assert "<uniqueid" in nfo and "vidNoNfo001" in nfo
    assert "<season>2024</season>" in nfo
    assert video_status("vidNoNfo001") == "completed"


def test_orphan_files_are_only_reported() -> None:
    video_on_disk("vidKnown001")
    orphan = (
        config.media_dir / "default" / "Other" / "Season 2024" / "2024-01-01 - X [vidOrphan01].mp4"
    )
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"orphan")

    result = retention.reconcile()

    assert result.orphans == [orphan]
    assert orphan.exists()


@pytest.mark.parametrize("media_dir_exists", [True, False])
def test_skipped_when_media_folder_is_empty_or_missing(media_dir_exists: bool) -> None:
    """An unmounted share must not turn the whole library into tombstones."""
    add_video("vidOffline1", file_path=str(config.media_dir / "gone.mp4"))
    if media_dir_exists:
        config.media_dir.mkdir()

    result = retention.reconcile()

    assert result.skipped
    assert video_status("vidOffline1") == "completed"


def test_skipped_when_most_videos_are_missing() -> None:
    videos = [video_on_disk(f"vidMass{i:04d}") for i in range(10)]
    for video in videos[:6]:
        video.unlink()

    result = retention.reconcile()

    assert result.skipped
    assert result.tombstoned == []
    assert scalar("SELECT COUNT(*) FROM videos WHERE status = 'deleted'") == 0
