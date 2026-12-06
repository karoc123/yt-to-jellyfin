"""Shared fixtures: every test gets its own database, media folder and cookie path."""

import copy
import io
import re
from pathlib import Path
from typing import Any

import pytest
import yt_dlp
from fastapi.testclient import TestClient

from app import actions, db, poller
from app.config import Config, config
from app.main import app


@pytest.fixture(autouse=True)
def isolated_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point `config` at tmp_path (environment defaults otherwise) and block the network."""
    for name, value in vars(Config()).items():
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(config, "database_path", tmp_path / "app.db")
    monkeypatch.setattr(config, "media_dir", tmp_path / "media")
    monkeypatch.setattr(config, "cookies_path", tmp_path / "cookies.txt")
    monkeypatch.setattr(config, "libraries", [])
    db.run_migrations()

    async def no_oembed(url: str) -> dict[str, str]:
        return {}

    monkeypatch.setattr(poller, "fetch_feed", lambda url: None)
    monkeypatch.setattr(actions, "fetch_youtube_oembed", no_oembed)


@pytest.fixture
def client() -> TestClient:
    """HTTP client; the lifespan (worker and scheduler loops) is not started."""
    return TestClient(app)


FAKE_JPEG = b"\xff\xd8\xff\xe0synthetic-jpeg\xff\xd9"
REAL_YDL = yt_dlp.YoutubeDL


class FakeYoutubeDL:
    """Stand-in for `yt_dlp.YoutubeDL`, installed by the `fake_ydl` fixture.

    `infos` maps video and playlist IDs to info dicts; channel URLs return `channel_info`.
    A download reports 50 % progress and writes a dummy file where real yt-dlp would put it.
    `calls` collects the params of every instance, `extract_calls` every extracted URL.
    """

    infos: dict[str, dict[str, Any]]
    calls: list[dict[str, Any]]
    extract_calls: list[str]
    channel_info = {
        "_type": "playlist",
        "entries": [],
        "thumbnails": [
            {"id": "banner_uncropped", "url": "https://synthetic.invalid/banner.jpg"},
            {"id": "avatar_uncropped", "url": "https://synthetic.invalid/avatar.jpg"},
        ],
    }

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        self.params = params or {}
        self.calls.append(self.params)

    def __enter__(self) -> FakeYoutubeDL:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
        assert download is False
        self.extract_calls.append(url)
        if match := re.search(r"[?&](?:v|list)=([\w-]+)", url):
            return copy.deepcopy(self.infos[match.group(1)])
        assert "/channel/" in url, f"FakeYoutubeDL: unexpected URL {url!r}"
        return copy.deepcopy(self.channel_info)

    def process_ie_result(self, info: dict[str, Any], download: bool = True) -> dict[str, Any]:
        assert download is True
        for hook in self.params.get("progress_hooks") or []:
            hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100})
        with REAL_YDL({"outtmpl": self.params["outtmpl"], "quiet": True}) as ydl:
            path = Path(ydl.prepare_filename({"ext": "mp4"} | info))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"dummy mp4")
        return info | {"requested_downloads": [{"filepath": str(path)}]}

    def urlopen(self, url: str) -> io.BytesIO:
        return io.BytesIO(FAKE_JPEG)


@pytest.fixture
def fake_ydl(monkeypatch: pytest.MonkeyPatch) -> type[FakeYoutubeDL]:
    fake = type("FakeYDL", (FakeYoutubeDL,), {"infos": {}, "calls": [], "extract_calls": []})
    monkeypatch.setattr(yt_dlp, "YoutubeDL", fake)
    return fake
