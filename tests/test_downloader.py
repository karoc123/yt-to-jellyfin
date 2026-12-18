"""yt-dlp options, metadata extraction, download result resolution and cookies."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from yt_dlp.utils import DownloadError, ExtractorError

from app import downloader
from app.config import config
from app.downloader import (
    CookieError,
    DownloadFailedError,
    DownloadOptions,
    VideoUnavailableError,
    VideoUpcomingError,
)

COOKIES = (
    "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tLOGIN_INFO\tsynth\n"
)


@pytest.fixture
def ydl():
    """The `YoutubeDL` instance app.downloader gets; `ydl.cls` is the patched class."""
    with patch("yt_dlp.YoutubeDL") as cls:
        instance = cls.return_value.__enter__.return_value
        instance.cls = cls
        yield instance


def test_build_ydl_opts_defaults() -> None:
    opts = downloader.build_ydl_opts(DownloadOptions(), "/media/youtube")

    assert opts["outtmpl"]["default"].startswith("/media/youtube/")
    assert "-thumb" in opts["outtmpl"]["thumbnail"]
    assert opts["writesubtitles"] is True
    assert opts["subtitlesformat"] == "vtt"
    assert opts["subtitleslangs"] == ["en", "de"]
    assert opts["writethumbnail"] is True
    assert opts["format"] == "bestvideo*+bestaudio/best"
    assert opts["merge_output_format"] == "mp4"
    assert opts["ignoreerrors"] is True
    assert "cookiefile" not in opts


def test_build_ydl_opts_format_and_sponsorblock() -> None:
    options = DownloadOptions(
        max_height=1080,
        format_sort="res:1080,vcodec:avc,acodec:m4a",
        throttled_rate_bytes=100_000,
        sponsorblock_remove=["sponsor", "intro"],
    )
    opts = downloader.build_ydl_opts(options)

    assert "bestvideo*[height<=1080]" in opts["format"]
    assert opts["format_sort"] == ["res:1080", "vcodec:avc", "acodec:m4a"]
    assert opts["throttledratelimit"] == 100_000
    assert opts["sponsorblock_remove"] == ["sponsor", "intro"]


def test_build_ydl_opts_uses_cookie_file_when_present() -> None:
    config.cookies_path.write_text(COOKIES)

    assert downloader.build_ydl_opts(DownloadOptions())["cookiefile"] == str(config.cookies_path)


def test_parse_metadata() -> None:
    meta = downloader.parse_metadata(
        {
            "id": "dQw4w9WgXcQ",
            "title": "Never Gonna Give You Up",
            "uploader": "Rick Astley",
            "channel_id": "UCuAXFkgsw1L7xaCfnd5JJOw",
            "upload_date": "20091025",
            "duration": 213,
            "description": "The official video",
            "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
            "tags": ["Rick Astley", "Pop"],
        }
    )

    assert meta.id == "dQw4w9WgXcQ"
    assert meta.title == "Never Gonna Give You Up"
    assert meta.channel == "Rick Astley"
    assert meta.channel_id == "UCuAXFkgsw1L7xaCfnd5JJOw"
    assert meta.upload_date == "2009-10-25"
    assert meta.duration == 213
    assert meta.description == "The official video"
    assert meta.tags == ["Rick Astley", "Pop"]
    assert not meta.is_playlist


def test_extract_info_returns_metadata_and_is_strict(ydl: MagicMock) -> None:
    ydl.extract_info.return_value = {
        "id": "vid123",
        "title": "Sample Video",
        "uploader": "Sample Uploader",
        "channel_id": "UCsample",
        "upload_date": "20240101",
        "duration": 60,
    }

    meta = downloader.extract_info("https://youtube.com/watch?v=vid123")

    assert (meta.id, meta.title, meta.upload_date) == ("vid123", "Sample Video", "2024-01-01")
    # Strict, so unavailable videos and cookie problems surface as errors
    assert ydl.cls.call_args[0][0]["ignoreerrors"] is False
    ydl.extract_info.assert_called_once_with("https://youtube.com/watch?v=vid123", download=False)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (DownloadError("This video has been removed by the uploader"), VideoUnavailableError),
        (DownloadError("Please pass --cookies to bypass login"), CookieError),
        (ExtractorError("Failed to parse page"), DownloadFailedError),
    ],
)
def test_extract_info_classifies_errors(
    ydl: MagicMock, error: Exception, expected: type[Exception]
) -> None:
    ydl.extract_info.side_effect = error
    with pytest.raises(expected):
        downloader.extract_info("https://youtube.com/watch?v=broken")


def test_extract_info_reports_premiere_countdown(ydl: MagicMock) -> None:
    ydl.extract_info.side_effect = DownloadError(
        "ERROR: [youtube] GKSQYbELDzw: Premieres in 7 hours"
    )
    with pytest.raises(VideoUpcomingError) as exc:
        downloader.extract_info("https://www.youtube.com/watch?v=GKSQYbELDzw")

    assert exc.value.retry_after_seconds == 7 * 3600


@pytest.mark.parametrize("release_timestamp", [None, 1_800_025_200])
def test_extract_info_reports_upcoming_metadata(
    ydl: MagicMock, release_timestamp: int | None
) -> None:
    ydl.extract_info.return_value = {
        "id": "upcoming",
        "live_status": "is_upcoming",
        "release_timestamp": release_timestamp,
    }
    with (
        patch("app.downloader.time.time", return_value=1_800_000_000),
        pytest.raises(VideoUpcomingError) as exc,
    ):
        downloader.extract_info("https://www.youtube.com/watch?v=upcoming")

    assert exc.value.retry_after_seconds == (7 * 3600 if release_timestamp else None)


def test_download_resolves_video_and_thumbnail(ydl: MagicMock, tmp_path: Path) -> None:
    video_dir = tmp_path / "Channel Name" / "Season 2026"
    video_dir.mkdir(parents=True)
    stem = "2026-11-08 - Test Video [test_id]"
    video_file = video_dir / f"{stem}.mp4"
    video_file.write_bytes(b"dummy video data")
    thumb_file = video_dir / f"{stem}-thumb.jpg"
    thumb_file.write_bytes(b"dummy thumb data")
    (video_dir / f"{stem}.en.vtt").write_text("WEBVTT\n")

    meta = downloader.parse_metadata(
        {
            "id": "test_id",
            "title": "Test Video",
            "uploader": "Channel Name",
            "upload_date": "20261108",
            "duration": 120,
        }
    )
    ydl.process_ie_result.return_value = {
        **meta.raw_info,
        "requested_downloads": [{"filepath": str(video_file)}],
    }
    progress: list[int] = []

    result = downloader.download(meta, DownloadOptions(), video_dir, stem, progress.append)

    assert result.video_path == video_file
    assert result.thumbnail_path == thumb_file
    assert result.file_size == len(b"dummy video data")

    # The extracted info is reused (no second extraction) ...
    ydl.process_ie_result.assert_called_once_with(meta.raw_info, download=True)
    ydl.extract_info.assert_not_called()
    # ... and failing companions (subtitles, thumbnail) must not fail the video
    params = ydl.cls.call_args[0][0]
    assert params["ignoreerrors"] is True
    assert params["outtmpl"]["default"] == f"{video_dir / stem}.%(ext)s"

    params["progress_hooks"][0](
        {"status": "downloading", "downloaded_bytes": 5_000_000, "total_bytes": 10_000_000}
    )
    assert progress == [50]


def test_download_without_video_file_fails(ydl: MagicMock, tmp_path: Path) -> None:
    meta = downloader.parse_metadata({"id": "test_id", "title": "Test Video"})
    ydl.process_ie_result.return_value = None

    with pytest.raises(DownloadFailedError):
        downloader.download(meta, DownloadOptions(), tmp_path / "out", "stem")


def test_import_and_validate_cookies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dest = tmp_path / "data" / "cookies.txt"
    monkeypatch.setattr(config, "cookies_path", dest)
    assert downloader.cookies_file_valid() is False  # no file yet

    with pytest.raises(CookieError):
        downloader.import_cookies("   \n")
    assert not dest.exists()

    assert downloader.import_cookies(COOKIES) == dest
    assert dest.read_text() == COOKIES
    assert downloader.cookies_file_valid() is True


@pytest.mark.parametrize(
    ("raw_url", "expected_url", "expected_mix"),
    [
        (
            "https://m.youtube.com/watch?v=gIZHLHPZWHQ&list=RDgIZHLHPZWHQ&start_radio=1&pp=oAcB",
            "https://m.youtube.com/watch?v=gIZHLHPZWHQ&pp=oAcB",
            True,
        ),
        (
            "https://youtu.be/dQw4w9WgXcQ?list=RDMM",
            "https://youtu.be/dQw4w9WgXcQ",
            True,
        ),
        (
            "https://www.youtube.com/playlist?list=RDgIZHLHPZWHQ",
            "https://www.youtube.com/playlist?list=RDgIZHLHPZWHQ",
            True,
        ),
        (
            "https://www.youtube.com/playlist?list=PL1234567890",
            "https://www.youtube.com/playlist?list=PL1234567890",
            False,
        ),
    ],
)
def test_sanitize_youtube_radio_url(raw_url: str, expected_url: str, expected_mix: bool) -> None:
    cleaned, is_mix = downloader.sanitize_youtube_radio_url(raw_url)
    assert (cleaned, is_mix) == (expected_url, expected_mix)


def test_extract_info_forces_single_video_for_radio_mix(ydl: MagicMock) -> None:
    ydl.extract_info.return_value = {"id": "gIZHLHPZWHQ", "title": "Song"}

    meta = downloader.extract_info(
        "https://m.youtube.com/watch?v=gIZHLHPZWHQ&list=RDgIZHLHPZWHQ&start_radio=1"
    )

    assert meta.id == "gIZHLHPZWHQ"
    assert ydl.cls.call_args[0][0]["noplaylist"] is True
    ydl.extract_info.assert_called_once_with(
        "https://m.youtube.com/watch?v=gIZHLHPZWHQ", download=False
    )


def test_extract_info_rejects_pure_radio_mix_playlist(ydl: MagicMock) -> None:
    with pytest.raises(VideoUnavailableError):
        downloader.extract_info("https://www.youtube.com/playlist?list=RDgIZHLHPZWHQ")
    ydl.extract_info.assert_not_called()
