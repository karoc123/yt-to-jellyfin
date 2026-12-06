"""Worker: download pipeline, playlists, failure backoff, periodic jobs and the lifespan."""

import asyncio
import copy
import io
import json
import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pytest
import yt_dlp
from fastapi.testclient import TestClient

from app import downloader, jobs, poller, worker
from app.config import config
from app.db import connect, utc_str
from app.downloader import (
    DownloadOptions,
    DownloadResult,
    VideoMetadata,
    VideoUnavailableError,
    VideoUpcomingError,
)
from app.main import app

CHANNEL_ID = "UCworkertest000000000001"
CHANNEL_NAME = "Worker Channel"
FAKE_JPEG = b"\xff\xd8\xff\xe0synthetic-jpeg\xff\xd9"


def _process_next_job() -> bool:
    return asyncio.run(worker.process_next_job())


def _jobs(status: str) -> list[jobs.Job]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status = ? ORDER BY created_at, id", (status,)
        ).fetchall()
    return [jobs.Job.from_row(row) for row in rows]


def _insert_channel(**overrides: Any) -> None:
    channel = {
        "id": CHANNEL_ID,
        "name": CHANNEL_NAME,
        "url": "https://youtube.com/@worker",
        "folder_name": CHANNEL_NAME,
        "library": "default",
    } | overrides
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO channels (id, name, url, folder_name, library, auto_download)
            VALUES (:id, :name, :url, :folder_name, :library, 1)
            """,
            channel,
        )


def _insert_video(video_id: str, published: datetime) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO videos (id, channel_id, title, published_at) VALUES (?, ?, ?, ?)",
            (video_id, CHANNEL_ID, f"Synthetic {video_id}", utc_str(published)),
        )


def _serve_feed(monkeypatch: pytest.MonkeyPatch, video_id: str) -> None:
    """Let the channel feed contain one video published two hours ago."""
    published = utc_str(datetime.now(UTC) - timedelta(hours=2))
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
     <entry>
      <yt:videoId>{video_id}</yt:videoId>
      <title>Synthetic {video_id}</title>
      <link rel="alternate" href="https://www.youtube.com/watch?v={video_id}"/>
      <published>{published}</published>
     </entry>
    </feed>"""
    monkeypatch.setattr(poller, "fetch_feed", lambda url: xml)


# --- Download pipeline with a stubbed downloader module -------------------------------


class StubDownloader:
    """Replaces `downloader.extract_info/download/fetch_channel_artwork`.

    `download` writes a dummy file where the worker asks for it. `extract_error`, when
    set, is raised by `extract_info`.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, meta: VideoMetadata | None = None) -> None:
        self.meta = meta
        self.extract_error: Exception | None = None
        self.download_options: list[DownloadOptions] = []
        monkeypatch.setattr(downloader, "extract_info", self.extract_info)
        monkeypatch.setattr(downloader, "download", self.download)
        monkeypatch.setattr(downloader, "fetch_channel_artwork", lambda url, target_dir: "")

    def extract_info(self, url: str, options: DownloadOptions | None = None) -> VideoMetadata:
        if self.extract_error:
            raise self.extract_error
        assert self.meta is not None
        return self.meta

    def download(
        self,
        meta: VideoMetadata,
        options: DownloadOptions,
        output_dir: Path,
        stem: str,
        on_progress: Any = None,
    ) -> DownloadResult:
        self.download_options.append(options)
        output_dir.mkdir(parents=True, exist_ok=True)
        video_path = output_dir / f"{stem}.mp4"
        video_path.write_bytes(b"dummy mp4")
        return DownloadResult(video_path, None, video_path.stat().st_size)


def _tech_meta() -> VideoMetadata:
    return VideoMetadata(
        id="vid_worker_1",
        title="Worker Video Test",
        channel="Tech Channel",
        channel_id="UCtech",
        channel_url="https://youtube.com/@tech",
        upload_date="2026-11-08",
        duration=300,
        description="Detailed tech overview",
    )


def test_download_job_writes_jellyfin_layout_and_records_video(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = StubDownloader(monkeypatch, _tech_meta())
    job = jobs.enqueue(
        "download_video",
        {
            "video_id": "vid_worker_1",
            "channel_id": "UCtech",
            "channel_name": "Tech Channel",
            "library": "tech",
            "max_height": 1080,
            "sponsorblock_remove": ["sponsor"],
        },
    )
    assert job is not None

    assert _process_next_job() is True

    done = jobs.get(job.id)
    assert (done.status, done.progress, done.error_message) == ("completed", 100, None)
    assert done.payload["title"] == "Worker Video Test"
    assert [(o.max_height, o.sponsorblock_remove) for o in stub.download_options] == [
        (1080, ["sponsor"])
    ]

    channel_dir = config.media_dir / "tech" / "Tech Channel"
    video_path = channel_dir / "Season 2026" / "2026-11-08 - Worker Video Test [vid_worker_1].mp4"
    assert video_path.is_file()
    assert video_path.with_suffix(".nfo").is_file()
    assert (channel_dir / "tvshow.nfo").is_file()

    with connect() as conn:
        video = conn.execute("SELECT * FROM videos WHERE id = 'vid_worker_1'").fetchone()
        channel = conn.execute("SELECT * FROM channels WHERE id = 'UCtech'").fetchone()
    assert (video["title"], video["status"]) == ("Worker Video Test", "completed")
    assert video["file_path"] == str(video_path)
    # a one-off download must not subscribe to the channel
    assert channel["auto_download"] == 0


def test_upcoming_video_is_deferred_until_release(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubDownloader(monkeypatch, _tech_meta())
    stub.extract_error = VideoUpcomingError(7 * 3600)
    job = jobs.enqueue(
        "download_video", {"url": "https://www.youtube.com/watch?v=vid_worker_1", "library": "tech"}
    )
    assert job is not None

    assert _process_next_job() is True

    assert stub.download_options == []
    waiting = jobs.get(job.id)
    assert (waiting.status, waiting.error_message) == ("pending", None)
    delay = datetime.fromisoformat(waiting.next_attempt_at) - datetime.now(UTC)
    assert timedelta(hours=6, minutes=59) < delay <= timedelta(hours=7)

    # the waiting job is not claimable and does not block other jobs
    assert jobs.claim_next() is None
    other = jobs.enqueue("retention", {})
    assert jobs.claim_next().id == other.id

    # once the release time has passed, the same job downloads the video
    with connect() as conn:
        conn.execute("UPDATE jobs SET next_attempt_at = ? WHERE id = ?", (utc_str(), job.id))
    stub.extract_error = None
    assert _process_next_job() is True

    done = jobs.get(job.id)
    assert (done.status, done.next_attempt_at) == ("completed", None)
    assert done.payload["video_id"] == "vid_worker_1"
    assert list(config.media_dir.rglob("*[[]vid_worker_1[]].mp4"))


def test_channel_rename_keeps_existing_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    """A channel renamed on YouTube keeps downloading into its existing folder."""
    _insert_channel(name="Old Channel Name", folder_name="Old Folder Name", library="tech")
    StubDownloader(
        monkeypatch,
        VideoMetadata(
            id="vid_renamed_1",
            title="Video After Rename",
            channel="New Channel Name",
            channel_id=CHANNEL_ID,
            channel_url="https://youtube.com/@new",
            upload_date="2026-11-08",
            duration=120,
        ),
    )
    assert jobs.enqueue("download_video", {"video_id": "vid_renamed_1", "channel_id": CHANNEL_ID})

    assert _process_next_job() is True

    library_dir = config.media_dir / "tech"
    assert [p.name for p in library_dir.iterdir()] == ["Old Folder Name"]
    assert list((library_dir / "Old Folder Name").rglob("*[[]vid_renamed_1[]].mp4"))
    with connect() as conn:
        row = conn.execute(
            "SELECT name, folder_name FROM channels WHERE id = ?", (CHANNEL_ID,)
        ).fetchone()
    assert (row["name"], row["folder_name"]) == ("New Channel Name", "Old Folder Name")


# --- Failures: permanent errors are final, transient ones back off --------------------


def test_unavailable_video_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert_channel()
    StubDownloader(monkeypatch).extract_error = VideoUnavailableError("members-only")
    _serve_feed(monkeypatch, "vid_unavail")
    assert poller.poll_channel(CHANNEL_ID) == ["vid_unavail"]

    assert _process_next_job() is True

    assert [job.payload["video_id"] for job in _jobs("failed")] == ["vid_unavail"]
    assert poller.poll_channel(CHANNEL_ID) == []


def test_transient_failure_is_retried_after_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert_channel()
    StubDownloader(monkeypatch).extract_error = RuntimeError("HTTP 503")
    _serve_feed(monkeypatch, "vid_flaky")
    now = utc_str()
    assert poller.poll_channel(CHANNEL_ID) == ["vid_flaky"]

    assert _process_next_job() is True

    with connect() as conn:
        row = conn.execute("SELECT * FROM videos WHERE id = 'vid_flaky'").fetchone()
    assert (row["status"], row["attempts"], row["last_error"]) == ("failed", 1, "HTTP 503")
    assert row["next_attempt_at"] > now

    # backoff not elapsed: skipped
    assert poller.poll_channel(CHANNEL_ID) == []
    # backoff elapsed: retried
    with connect() as conn:
        conn.execute("UPDATE videos SET next_attempt_at = ? WHERE id = 'vid_flaky'", (now,))
    assert poller.poll_channel(CHANNEL_ID) == ["vid_flaky"]
    # maximum attempts reached: given up
    jobs.mark_completed(jobs.claim_next().id)
    with connect() as conn:
        conn.execute(
            "UPDATE videos SET attempts = ? WHERE id = 'vid_flaky'", (poller.MAX_VIDEO_ATTEMPTS,)
        )
    assert poller.poll_channel(CHANNEL_ID) == []


# --- Periodic jobs and the lifespan ---------------------------------------------------


def test_scheduler_enqueues_each_periodic_job_once() -> None:
    worker.schedule_periodic_jobs()
    worker.schedule_periodic_jobs()

    assert sorted(job.type for job in _jobs("pending")) == [
        "poll_channels",
        "reconcile",
        "retention",
    ]


def test_lifespan_runs_the_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    ticked = threading.Event()
    monkeypatch.setattr(worker, "schedule_periodic_jobs", ticked.set)
    monkeypatch.setattr(config, "rss_poll_interval", 1)  # shortest interval that can be set

    with TestClient(app):
        assert ticked.wait(timeout=5.0)


def test_worker_runs_poll_channels_job(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert_channel()
    _serve_feed(monkeypatch, "vid_polled")
    job = jobs.enqueue("poll_channels", {})
    assert job is not None

    assert _process_next_job() is True

    assert jobs.get(job.id).status == "completed"
    assert [(j.type, j.payload["video_id"]) for j in _jobs("pending")] == [
        ("download_video", "vid_polled")
    ]


def test_worker_runs_retention_job() -> None:
    _insert_channel()
    now = datetime.now(UTC)
    with connect() as conn:
        conn.execute("UPDATE channels SET retention_days = 7 WHERE id = ?", (CHANNEL_ID,))
    _insert_video("vid_keep01", now - timedelta(days=1))
    _insert_video("vid_old001", now - timedelta(days=10))
    job = jobs.enqueue("retention", {})
    assert job is not None

    assert _process_next_job() is True

    assert jobs.get(job.id).status == "completed"
    with connect() as conn:
        statuses = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM videos")}
    assert statuses == {"vid_keep01": "completed", "vid_old001": "deleted"}


# --- Download pipeline with the real downloader module and a faked yt-dlp ---------------


def _video_info(video_id: str, upload_date: str = "20240315") -> dict[str, Any]:
    return {
        "_type": "video",
        "id": video_id,
        "title": f"Synthetic {video_id}",
        "channel": CHANNEL_NAME,
        "uploader": CHANNEL_NAME,
        "channel_id": CHANNEL_ID,
        "channel_url": f"https://www.youtube.com/channel/{CHANNEL_ID}",
        "upload_date": upload_date,
        "duration": 60,
        "ext": "mp4",
        "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
    }


CHANNEL_INFO = {
    "_type": "playlist",
    "id": CHANNEL_ID,
    "channel_id": CHANNEL_ID,
    "channel": CHANNEL_NAME,
    "thumbnails": [
        {"id": "banner_uncropped", "url": "https://synthetic.invalid/banner.jpg"},
        {"id": "avatar_uncropped", "url": "https://synthetic.invalid/avatar.jpg"},
    ],
    "entries": [],
}


class FakeYoutubeDL:
    """Minimal stand-in for `yt_dlp.YoutubeDL`.

    `infos` maps video and playlist IDs to info dicts; channel URLs return CHANNEL_INFO.
    A download reports 50 % progress and writes a dummy file at the output template.
    """

    infos: dict[str, dict[str, Any]] = {}
    extract_calls: list[str] = []

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        self.params = params or {}

    def __enter__(self) -> FakeYoutubeDL:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
        assert download is False
        self.extract_calls.append(url)
        match = re.search(r"[?&](?:v|list)=([\w-]+)", url)
        if match:
            return copy.deepcopy(self.infos[match.group(1)])
        if "/channel/" in url:
            return copy.deepcopy(CHANNEL_INFO)
        raise AssertionError(f"FakeYoutubeDL: unexpected URL {url!r}")

    def process_ie_result(self, info: dict[str, Any], download: bool = True) -> dict[str, Any]:
        assert download is True
        for hook in self.params.get("progress_hooks") or []:
            hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100})
        path = Path(self.params["outtmpl"]["default"].replace("%(ext)s", info["ext"]))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"dummy mp4")
        return info | {"requested_downloads": [{"filepath": str(path)}]}

    def urlopen(self, url: str) -> io.BytesIO:
        return io.BytesIO(FAKE_JPEG)


@pytest.fixture
def fake_ydl(monkeypatch: pytest.MonkeyPatch) -> type[FakeYoutubeDL]:
    fake = type("FakeYDL", (FakeYoutubeDL,), {"infos": {}, "extract_calls": []})
    monkeypatch.setattr(yt_dlp, "YoutubeDL", fake)
    return fake


def _run_download(payload: dict[str, Any]) -> str:
    job = jobs.enqueue("download_video", payload)
    assert job is not None
    assert _process_next_job() is True
    done = jobs.get(job.id)
    assert done.status == "completed", done.error_message
    return job.id


def test_video_metadata_is_extracted_only_once(fake_ydl: type[FakeYoutubeDL]) -> None:
    fake_ydl.infos["synthvid001"] = _video_info("synthvid001")

    _run_download({"video_id": "synthvid001"})

    assert list(config.media_dir.rglob("*[[]synthvid001[]].mp4"))
    # the channel artwork lookup is a separate extraction and not counted
    assert len([url for url in fake_ydl.extract_calls if "synthvid001" in url]) == 1


def test_download_progress_is_written_to_job(fake_ydl: type[FakeYoutubeDL]) -> None:
    fake_ydl.infos["synthvid002"] = _video_info("synthvid002")
    # Record every progress write of a running job (completion sets 100 at the end)
    with connect() as conn:
        conn.execute("CREATE TABLE progress_log (job_id TEXT, progress INTEGER)")
        conn.execute(
            """
            CREATE TRIGGER log_progress AFTER UPDATE OF progress ON jobs
            WHEN NEW.status = 'running'
            BEGIN
                INSERT INTO progress_log VALUES (NEW.id, NEW.progress);
            END
            """
        )

    job_id = _run_download({"video_id": "synthvid002"})

    with connect() as conn:
        values = [
            row["progress"]
            for row in conn.execute("SELECT progress FROM progress_log WHERE job_id = ?", (job_id,))
        ]
    assert values == [50]


def test_playlist_enqueues_one_job_per_video(fake_ydl: type[FakeYoutubeDL]) -> None:
    ids = ["synthpl0001", "synthpl0002", "synthpl0003"]
    fake_ydl.infos["PLsynth"] = {
        "_type": "playlist",
        "id": "PLsynth",
        "title": "Synthetic Playlist",
        "entries": [
            {
                "_type": "url",
                "ie_key": "Youtube",
                "id": video_id,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "title": f"Synthetic {video_id}",
                "channel_id": CHANNEL_ID,
                "channel": CHANNEL_NAME,
            }
            for video_id in ids
        ],
    }

    playlist_job_id = _run_download(
        {"url": "https://www.youtube.com/playlist?list=PLsynth", "library": "kids"}
    )

    with connect() as conn:
        rows = conn.execute(
            "SELECT payload FROM jobs WHERE status = 'pending' AND id != ?", (playlist_job_id,)
        ).fetchall()
    payloads = sorted((json.loads(row["payload"]) for row in rows), key=lambda p: p["video_id"])
    assert [p["video_id"] for p in payloads] == ids
    assert {p["library"] for p in payloads} == {"kids"}
    assert not list(config.media_dir.rglob("*.mp4"))


def _episode_of(video_id: str) -> int:
    (nfo,) = config.media_dir.rglob(f"*[[]{video_id}[]].nfo")
    return int(ET.parse(nfo).getroot().findtext("episode"))


def test_episode_numbers_come_from_date_and_daily_counter(fake_ydl: type[FakeYoutubeDL]) -> None:
    fake_ydl.infos["synthjul001"] = _video_info("synthjul001", "20240704")
    fake_ydl.infos["synthmar001"] = _video_info("synthmar001", "20240315")
    fake_ydl.infos["synthjul002"] = _video_info("synthjul002", "20240704")

    # downloaded out of chronological order on purpose
    for video_id in ("synthjul001", "synthmar001", "synthjul002"):
        _run_download({"video_id": video_id})

    assert _episode_of("synthmar001") == 31501
    assert _episode_of("synthjul001") == 70401
    assert _episode_of("synthjul002") == 70402


def test_channel_poster_is_written_on_first_download(fake_ydl: type[FakeYoutubeDL]) -> None:
    fake_ydl.infos["synthvid005"] = _video_info("synthvid005")

    _run_download({"video_id": "synthvid005"})

    poster = config.media_dir / "default" / CHANNEL_NAME / "poster.jpg"
    assert poster.read_bytes() == FAKE_JPEG


# --- One-off downloads and re-downloads ---

SAMPLE_META = VideoMetadata(
    id="vidA0001",
    title="Synthetic Test Video",
    channel="Synthetic Channel",
    channel_id="UCsynthetic0001",
    channel_url="https://www.youtube.com/channel/UCsynthetic0001",
    upload_date="2026-03-15",
    duration=120,
    description="Synthetic description",
)


@pytest.fixture
def fake_downloader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Downloader that returns SAMPLE_META and writes a dummy file where the worker asks."""

    def download(
        meta: VideoMetadata, options: DownloadOptions, output_dir: Path, stem: str, on_progress: Any
    ) -> DownloadResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        video_path = output_dir / f"{stem}.mp4"
        video_path.write_bytes(b"dummy mp4")
        return DownloadResult(video_path, None, 9)

    monkeypatch.setattr(downloader, "extract_info", lambda url, options=None: SAMPLE_META)
    monkeypatch.setattr(downloader, "download", download)
    monkeypatch.setattr(downloader, "fetch_channel_artwork", lambda url, target_dir: "")


def run_download_job(payload: dict[str, Any]) -> jobs.Job:
    job = jobs.enqueue("download_video", payload)
    assert job is not None
    assert asyncio.run(worker.process_next_job()) is True
    finished = jobs.get(job.id)
    assert finished is not None
    return finished


@pytest.mark.usefixtures("fake_downloader")
def test_quick_download_uses_channel_from_metadata() -> None:
    """A job with only url + library files the video under the channel yt-dlp reports."""
    job = run_download_job(
        {"url": "https://www.youtube.com/watch?v=vidA0001", "library": "default"}
    )

    assert job.status == "completed", job.error_message
    season = config.media_dir / "default" / "Synthetic Channel" / "Season 2026"
    assert [p.name for p in season.glob("*.mp4")] == [
        "2026-03-15 - Synthetic Test Video [vidA0001].mp4"
    ]
    assert not (config.media_dir / "default" / "Unknown Channel").exists()
    with connect() as conn:
        row = conn.execute("SELECT channel_id FROM videos WHERE id = 'vidA0001'").fetchone()
    assert row["channel_id"] == "UCsynthetic0001"


@pytest.mark.usefixtures("fake_downloader")
def test_redownload_keeps_pin_and_created_at() -> None:
    payload = {
        "video_id": "vidA0001",
        "channel_id": "UCsynthetic0001",
        "channel_name": "Synthetic Channel",
        "library": "default",
    }
    assert run_download_job(payload).status == "completed"
    original_created = "2020-01-01T00:00:00Z"
    with connect() as conn:
        conn.execute(
            "UPDATE videos SET is_pinned = 1, created_at = ? WHERE id = 'vidA0001'",
            (original_created,),
        )

    assert run_download_job(payload).status == "completed"

    with connect() as conn:
        row = conn.execute(
            "SELECT is_pinned, created_at, status FROM videos WHERE id = 'vidA0001'"
        ).fetchone()
    assert row["status"] == "completed"
    assert row["is_pinned"] == 1
    assert row["created_at"] == original_created


def test_percent_in_title_is_kept_literally(monkeypatch: pytest.MonkeyPatch) -> None:
    """yt-dlp must not interpolate `%` sequences of a title in its output template."""
    real_ydl = downloader.yt_dlp.YoutubeDL
    title = "a%%b %(id)s"
    info = {
        "_type": "video",
        "id": "synthPct001",
        "title": title,
        "channel": "Synthetic Channel",
        "channel_id": "UCsynthetic0001",
        "upload_date": "20240315",
        "duration": 60,
        "ext": "mp4",
    }

    class FakeYoutubeDL:
        """Writes the "download" where real yt-dlp would, given the outtmpl it was handed."""

        def __init__(self, params: dict[str, Any]) -> None:
            self.params = params

        def __enter__(self) -> FakeYoutubeDL:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            return dict(info)

        def process_ie_result(self, ie_result: dict[str, Any], download: bool) -> dict[str, Any]:
            with real_ydl({"outtmpl": self.params["outtmpl"], "quiet": True}) as ydl:
                path = Path(ydl.prepare_filename(ie_result))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"dummy mp4")
            return {**ie_result, "requested_downloads": [{"filepath": str(path)}]}

    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(downloader, "fetch_channel_artwork", lambda url, target_dir: "")

    job = run_download_job({"video_id": "synthPct001"})

    assert job.status == "completed", job.error_message
    names = [p.name for p in config.media_dir.rglob("*.mp4")]
    assert names == [f"2024-03-15 - {title} [synthPct001].mp4"]
