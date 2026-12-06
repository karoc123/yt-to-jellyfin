"""Environment configuration: documented variable names and their effect on the app."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import downloader, jobs, settings, worker
from app.config import Config, config
from app.db import connect

ISOLATED_FIELDS = ("database_path", "media_dir", "cookies_path")


def apply_env(monkeypatch: pytest.MonkeyPatch, **env: str) -> None:
    """Set environment variables and reload `config` from them (test paths stay isolated)."""
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for name, value in vars(Config()).items():
        if name not in ISOLATED_FIELDS:
            monkeypatch.setattr(config, name, value)


def test_paths_use_documented_variable_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path / "ignored"))
    monkeypatch.setenv("MEDIA_PATH", str(tmp_path / "jellyfin-media"))
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "data" / "app.db"))
    monkeypatch.setenv("COOKIES_PATH", str(tmp_path / "data" / "cookies.txt"))

    fresh = Config()
    assert fresh.media_dir == tmp_path / "jellyfin-media"
    assert fresh.database_path == tmp_path / "data" / "app.db"
    assert fresh.cookies_path == tmp_path / "data" / "cookies.txt"


def test_libraries_variable_is_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LIBRARIES", raising=False)
    assert Config().libraries == []

    monkeypatch.setenv("LIBRARIES", " default, musik ,,default")
    assert Config().libraries == ["default", "musik"]


def test_settings_fall_back_to_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lookup order: stored value, environment, built-in default."""
    apply_env(monkeypatch, FORMAT_SORT="res:1080,fps", RETENTION_DAYS="7")
    assert settings.get("format_sort") == "res:1080,fps"
    assert settings.get_int("retention_days") == 7

    settings.save({"retention_days": "14"})
    assert settings.get_int("retention_days") == 14

    settings.save({"retention_days": ""})
    assert settings.get_int("retention_days") == 7


@pytest.mark.parametrize("path", ["/", "/subscriptions"])
def test_pages_offer_libraries_from_environment(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, path: str
) -> None:
    apply_env(monkeypatch, LIBRARIES="default,musik")

    response = client.get(path)
    assert response.status_code == 200
    assert "musik" in response.text
    assert "dokus" not in response.text
    assert "kids" not in response.text


# --- Environment values reach yt-dlp through the worker -------------------------------


class FakeYoutubeDL:
    """Stands in for `yt_dlp.YoutubeDL`: records its params and "downloads" a small file."""

    calls: list[dict[str, Any]]
    info = {
        "id": "vidConfig01",
        "title": "Synthetic Config Video",
        "uploader": "Config Channel",
        "channel_id": "UCconfig00001",
        "upload_date": "20260315",
        "duration": 60,
    }

    def __init__(self, params: dict[str, Any]) -> None:
        self.params = params
        self.calls.append(params)

    def __enter__(self) -> FakeYoutubeDL:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
        return dict(self.info)

    def process_ie_result(self, info: dict[str, Any], download: bool = True) -> dict[str, Any]:
        template = self.params["outtmpl"]["default"]
        video_path = Path(template.replace("%(ext)s", "mp4").replace("%%", "%"))
        video_path.write_bytes(b"dummy mp4")
        return {**info, "requested_downloads": [{"filepath": str(video_path)}]}


def run_worker_download(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Run one download_video job against a fake yt-dlp; return the params of every call."""
    monkeypatch.setattr(FakeYoutubeDL, "calls", [], raising=False)
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL)

    job = jobs.enqueue("download_video", {"video_id": FakeYoutubeDL.info["id"]})
    assert job is not None
    assert asyncio.run(worker.process_next_job()) is True
    finished = jobs.get(job.id)
    assert finished.status == "completed", finished.error_message

    with connect() as conn:
        video = conn.execute("SELECT file_path FROM videos WHERE id = 'vidConfig01'").fetchone()
    assert Path(video["file_path"]).is_relative_to(config.media_dir)
    return FakeYoutubeDL.calls


def test_worker_passes_cookie_file_to_yt_dlp(monkeypatch: pytest.MonkeyPatch) -> None:
    config.cookies_path.write_text(
        "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tX\tsynthetic\n"
    )

    calls = run_worker_download(monkeypatch)
    assert calls
    assert all(params.get("cookiefile") == str(config.cookies_path) for params in calls)


def test_worker_uses_format_sort_and_throttle_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apply_env(monkeypatch, FORMAT_SORT="res:1080,fps", THROTTLED_RATE_BYTES="5242880")

    calls = run_worker_download(monkeypatch)
    video_calls = [params for params in calls if "outtmpl" in params]
    assert len(video_calls) == 2  # metadata extraction and download
    for params in video_calls:
        assert params["format_sort"] == ["res:1080", "fps"]
        assert params["throttledratelimit"] == 5242880
