"""Jellyfin folder layout, NFO files and episode numbers."""

from pathlib import Path

import defusedxml.ElementTree as DefusedET
import pytest

from app import jellyfin
from app.config import config
from app.db import connect


def read_nfo(path: Path):
    text = path.read_text(encoding="utf-8")
    assert text.startswith("<?xml")
    return DefusedET.fromstring(text)


def test_sanitize_filename() -> None:
    assert jellyfin.sanitize_filename("Normal Title") == "Normal Title"
    assert jellyfin.sanitize_filename('Dangerous: / * ? " < > | Name') == "Dangerous Name"
    assert (
        jellyfin.sanitize_filename("   Trailing spaces and dots...   ")
        == "Trailing spaces and dots"
    )
    assert jellyfin.sanitize_filename("") == "Unknown"


def test_channel_and_season_dirs() -> None:
    media = config.media_dir
    assert jellyfin.channel_dir("Kurzgesagt") == media / "default" / "Kurzgesagt"
    assert (
        jellyfin.season_dir("Kurzgesagt", 2024) == media / "default" / "Kurzgesagt" / "Season 2024"
    )
    assert jellyfin.channel_dir("Sesamstrasse", library="kids") == media / "kids" / "Sesamstrasse"
    assert (
        jellyfin.season_dir("Sesamstrasse", 2023, library="kids")
        == media / "kids" / "Sesamstrasse" / "Season 2023"
    )


@pytest.mark.parametrize("date_str", ["2024-05-12", "20240512"])
def test_video_filename(date_str: str) -> None:
    name = jellyfin.video_filename(date_str, "What if the Moon hit Earth?", "abc123xyz")
    assert name == "2024-05-12 - What if the Moon hit Earth [abc123xyz].mp4"


def test_write_tvshow_nfo(tmp_path: Path) -> None:
    path = jellyfin.write_tvshow_nfo(
        tmp_path / "Veritasium" / "tvshow.nfo",
        title="Veritasium",
        plot="An element of truth - videos about science, education, and anything interesting.",
        channel_id="UCHnyfMqiRRG1u-2MsSQLbXA",
    )

    root = read_nfo(path)
    assert root.tag == "tvshow"
    assert root.find("title").text == "Veritasium"
    assert "science" in root.find("plot").text
    assert root.find("studio").text == "YouTube"
    assert root.find("lockdata").text == "true"

    uniqueid = root.find("uniqueid")
    assert uniqueid.text == "UCHnyfMqiRRG1u-2MsSQLbXA"
    assert uniqueid.attrib == {"type": "youtube", "default": "true"}


def test_write_episode_nfo(tmp_path: Path) -> None:
    path = jellyfin.write_episode_nfo(
        tmp_path / "episode.nfo",
        title="Why the Speed of Light Cannot Be Measured",
        plot="The one-way speed of light has never been measured.",
        aired="2020-10-31",
        season=2020,
        episode=1,
        duration_seconds=1054,
        video_id="pTn6Ewhb27k",
        channel_name="Veritasium",
        webpage_url="https://www.youtube.com/watch?v=pTn6Ewhb27k",
        thumbnail_url="https://i.ytimg.com/vi/pTn6Ewhb27k/maxresdefault.jpg",
        tags=["physics", "relativity", "light"],
    )

    root = read_nfo(path)
    assert root.tag == "episodedetails"
    assert root.find("title").text == "Why the Speed of Light Cannot Be Measured"
    assert root.find("showtitle").text == "Veritasium"
    assert root.find("aired").text == "2020-10-31"
    assert root.find("season").text == "2020"
    assert root.find("episode").text == "1"
    assert root.find("runtime").text == "18"  # 1054 / 60 rounded
    assert root.find("lockdata").text == "true"

    uniqueid = root.find("uniqueid")
    assert uniqueid.text == "pTn6Ewhb27k"
    assert uniqueid.attrib == {"type": "youtube", "default": "true"}
    assert [tag.text for tag in root.findall("tag")] == ["physics", "relativity", "light"]


def test_write_episode_nfo_runtime_and_season(tmp_path: Path) -> None:
    path = jellyfin.write_episode_nfo(
        tmp_path / "ep.nfo",
        title="Heat Pumps: The Future of Heating",
        aired="2022-01-15",
        season=jellyfin.season_number("2022-01-15"),
        duration_seconds=1800,
        video_id="xyz999",
        channel_name="Technology Connections",
    )

    root = read_nfo(path)
    assert root.find("runtime").text == "30"
    assert root.find("season").text == "2022"


def test_assign_episode_is_stable() -> None:
    """Episode numbers: MMDD + daily counter, never reused or renumbered."""
    assert jellyfin.episode_number("2024-03-15", 1) == 31501
    assert jellyfin.episode_number("20241231T10:00:00Z", 2) == 123102

    with connect() as conn:
        conn.execute(
            "INSERT INTO channels (id, name, url, folder_name) VALUES ('UCep', 'Ep', 'u', 'Ep')"
        )
        for vid in ("vidEp1", "vidEp2"):
            ep = jellyfin.assign_episode(conn, vid, "UCep", "2024-03-15")
            conn.execute(
                "INSERT INTO videos (id, channel_id, title, published_at, episode)"
                " VALUES (?, 'UCep', 't', '2024-03-15', ?)",
                (vid, ep),
            )
        assert jellyfin.assign_episode(conn, "vidEp1", "UCep", "2024-03-15") == 31501
        assert jellyfin.assign_episode(conn, "vidEp2", "UCep", "2024-03-15") == 31502
        # Tombstoned sibling keeps its number; a new video does not reuse it
        conn.execute("UPDATE videos SET status = 'deleted' WHERE id = 'vidEp1'")
        assert jellyfin.assign_episode(conn, "vidEp3", "UCep", "2024-03-15") == 31503
        assert jellyfin.assign_episode(conn, "vidEp3", "UCep", "2024-03-16") == 31601


# Longest suffixes yt-dlp and the worker append to a video stem
COMPANION_SUFFIXES = [".mp4", ".nfo", "-thumb.jpg", ".de.vtt", ".zh-Hans.vtt", ".f399.mp4.part"]


@pytest.mark.parametrize("char", ["字", "\U0001f600"], ids=["cjk", "emoji"])
def test_video_filename_with_companions_fits_255_bytes(char: str) -> None:
    name = jellyfin.video_filename("2024-03-15", char * 100, "synthD6id01")

    stem = Path(name).stem
    assert name.endswith(" [synthD6id01].mp4")
    assert stem.startswith("2024-03-15 - " + char)
    for suffix in COMPANION_SUFFIXES:
        assert len((stem + suffix).encode("utf-8")) <= 255, suffix
