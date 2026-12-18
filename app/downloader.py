"""yt-dlp: metadata extraction, downloads, channel artwork and cookie handling."""

import glob
import logging
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import yt_dlp
from yt_dlp.utils import DownloadError, ExtractorError, parse_duration

from app.config import config

logger = logging.getLogger(__name__)

UNAVAILABLE_INDICATORS = (
    "private video",
    "video unavailable",
    "this video has been removed",
    "sign in if you've been granted access",
    "blocked in your country",
    "copyright",
    "members-only",
    "not available",
    "has not granted access",
)
LOGIN_COOKIES = {"LOGIN_INFO", "SID", "SSID", "SAPISID", "HSID"}
YT_ID_RE = re.compile(
    r"(?:v=|\/shorts\/|\/embed\/|\/live\/|youtu\.be\/|\/v\/|^)([a-zA-Z0-9_-]{11})(?:[?&/]|$|\s)"
)


def extract_youtube_video_id(url: str) -> str | None:
    """11-character video ID if the URL looks like a YouTube video."""
    match = YT_ID_RE.search(url.strip())
    return match.group(1) if match else None


def sanitize_youtube_radio_url(url: str) -> tuple[str, bool]:
    """Strip YouTube Radio/Mix parameters (`list=RD...`, `start_radio=1`) when a video ID exists.

    Returns `(cleaned_url, is_radio_mix)`. Pure Radio/Mix URLs without a video ID are
    returned unchanged with `is_radio_mix=True` so callers can reject them.
    """
    cleaned = url.strip()
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    if host != "youtu.be" and host != "youtube.com" and not host.endswith(".youtube.com"):
        return cleaned, False

    query = parse_qs(parts.query, keep_blank_values=True)
    has_rd_list = any(v.upper().startswith("RD") for v in query.get("list", []))
    start_radio = any(v.lower() in ("1", "true") for v in query.get("start_radio", []))
    if not (has_rd_list or start_radio):
        return cleaned, False

    if not extract_youtube_video_id(cleaned):
        return cleaned, True

    for param in ("list", "start_radio", "index"):
        query.pop(param, None)
    new_query = urlencode(query, doseq=True)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment)), True


class YtDlpError(Exception):
    """Base class for all download errors."""


class VideoUnavailableError(YtDlpError):
    """The video is private, removed, region-restricted or does not exist (permanent)."""


class VideoUpcomingError(YtDlpError):
    """YouTube has announced the video but it has not started yet."""

    def __init__(self, retry_after_seconds: float | None = None) -> None:
        super().__init__("Waiting for release")
        self.retry_after_seconds = retry_after_seconds


class DownloadFailedError(YtDlpError):
    """Extraction or download failed for another (possibly temporary) reason."""


class CookieError(YtDlpError):
    """cookies.txt is invalid, or YouTube asks for a login."""


@dataclass
class DownloadOptions:
    """User-configurable download options (job payload or settings)."""

    max_height: int | None = None
    format_selector: str | None = None
    format_sort: str | None = None
    subtitles_langs: list[str] = field(default_factory=lambda: ["en", "de"])
    sponsorblock_remove: list[str] = field(default_factory=list)
    throttled_rate_bytes: int | None = None


@dataclass
class VideoMetadata:
    """Normalized video metadata; `raw_info` is the yt-dlp info dict it came from."""

    id: str
    title: str
    channel: str
    channel_id: str
    channel_url: str
    upload_date: str  # YYYY-MM-DD, empty when unknown
    duration: int
    description: str = ""
    thumbnail_url: str = ""
    webpage_url: str = ""
    tags: list[str] = field(default_factory=list)
    raw_info: dict = field(default_factory=dict)

    @property
    def is_playlist(self) -> bool:
        return self.raw_info.get("_type") in ("playlist", "multi_video") or (
            "entries" in self.raw_info
        )


@dataclass
class DownloadResult:
    video_path: Path
    thumbnail_path: Path | None
    file_size: int


def parse_metadata(info: dict[str, Any]) -> VideoMetadata:
    """Normalize a yt-dlp info dict."""
    upload_date = str(info.get("upload_date") or "")
    if len(upload_date) == 8 and upload_date.isdigit():
        upload_date = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}"
    channel = (
        info.get("uploader") or info.get("channel") or info.get("uploader_id") or "Unknown Channel"
    )
    channel_id = info.get("channel_id") or info.get("uploader_id") or channel
    return VideoMetadata(
        id=str(info.get("id") or ""),
        title=str(info.get("title") or "Untitled Video"),
        channel=str(channel),
        channel_id=str(channel_id),
        channel_url=str(
            info.get("channel_url")
            or info.get("uploader_url")
            or f"https://www.youtube.com/channel/{channel_id}"
        ),
        upload_date=upload_date,
        duration=int(info.get("duration") or 0),
        description=str(info.get("description") or ""),
        thumbnail_url=str(info.get("thumbnail") or ""),
        webpage_url=str(
            info.get("webpage_url") or f"https://www.youtube.com/watch?v={info.get('id')}"
        ),
        tags=list(info.get("tags") or []),
        raw_info=info,
    )


def classify_error(exc: Exception, url: str) -> YtDlpError:
    """Map a yt-dlp error message onto our error types."""
    msg = str(exc).lower()
    premiere = re.match(
        r"^(?:error: )?(?:\[youtube\] [\w-]+: )?premieres (in|on|at)\b([^\r\n]*)", msg
    )
    if premiere:
        when, detail = premiere.groups()
        return VideoUpcomingError(parse_duration(detail) if when == "in" else None)
    if any(indicator in msg for indicator in UNAVAILABLE_INDICATORS):
        return VideoUnavailableError(f"Video unavailable ({url}): {exc}")
    if "cookie" in msg or "login" in msg:
        return CookieError(f"Authentication/Cookie failure for {url}: {exc}")
    return DownloadFailedError(f"Download pipeline failed for {url}: {exc}")


def _base_params() -> dict[str, Any]:
    """Params shared by every yt-dlp call; cookies only when the file exists."""
    params: dict[str, Any] = {"quiet": True, "no_warnings": True}
    if config.cookies_path.is_file():
        params["cookiefile"] = str(config.cookies_path)
    return params


def build_ydl_opts(
    options: DownloadOptions, output_dir: Path | str = ".", stem: str = "%(title)s [%(id)s]"
) -> dict[str, Any]:
    """yt-dlp params for a video: mp4 + .vtt subtitles + `-thumb.jpg` in `output_dir`.

    `stem` is an output template without extension; `output_dir` is taken literally.
    """
    # The directory is literal text (e.g. channel "100% Wolf"): escape % for outtmpl
    base = str(Path(str(output_dir).replace("%", "%%")) / stem)
    height = options.max_height
    params = _base_params() | {
        "outtmpl": {
            "default": f"{base}.%(ext)s",
            "thumbnail": f"{base}-thumb.%(ext)s",
            "subtitle": f"{base}.%(ext)s",
        },
        "format": (
            f"bestvideo*[height<={height}]+bestaudio/best[height<={height}]/best"
            if height
            else options.format_selector or "bestvideo*+bestaudio/best"
        ),
        "merge_output_format": "mp4",
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitlesformat": "vtt",
        "subtitleslangs": options.subtitles_langs,
        "writethumbnail": True,
        # Companion downloads (subtitles, thumbnail) must not fail the video
        "ignoreerrors": True,
    }
    if options.format_sort:
        params["format_sort"] = [s.strip() for s in options.format_sort.split(",") if s.strip()]
    if options.sponsorblock_remove:
        params["sponsorblock_remove"] = options.sponsorblock_remove
    if options.throttled_rate_bytes:
        params["throttledratelimit"] = options.throttled_rate_bytes
    if ffmpeg := shutil.which("ffmpeg"):
        params["ffmpeg_location"] = ffmpeg
        params["postprocessors"] = [
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
            {"key": "FFmpegSubtitlesConvertor", "format": "vtt"},
        ]
    return params


def extract_info(url: str, options: DownloadOptions | None = None) -> VideoMetadata:
    """Extract metadata without downloading.

    Playlist entries are extracted flat (`_type: url`), so a playlist URL is enumerated
    cheaply; a single video is extracted fully. YouTube Radio/Mix URLs are restricted to
    their single video (or rejected when no video ID is present).
    """
    url, is_radio_mix = sanitize_youtube_radio_url(url)
    if is_radio_mix and not extract_youtube_video_id(url):
        raise VideoUnavailableError("YouTube Radio/Mix playlists cannot be downloaded.")
    params = build_ydl_opts(options or DownloadOptions()) | {
        "extract_flat": "in_playlist",
        "ignoreerrors": False,  # strict, so unavailable videos and cookie problems surface
    }
    if is_radio_mix:
        params["noplaylist"] = True
    try:
        with yt_dlp.YoutubeDL(params) as ydl:
            info = ydl.extract_info(url, download=False)
    except (DownloadError, ExtractorError) as exc:
        raise classify_error(exc, url) from exc
    except Exception as exc:
        raise DownloadFailedError(
            f"Unexpected error extracting metadata from {url}: {exc}"
        ) from exc
    if not info:
        raise DownloadFailedError(f"No metadata returned for {url}")
    if info.get("live_status") == "is_upcoming":
        release = info.get("release_timestamp")
        raise VideoUpcomingError(release - time.time() if release else None)
    return parse_metadata(info)


def download(
    meta: VideoMetadata,
    options: DownloadOptions,
    output_dir: Path,
    stem: str,
    on_progress: Callable[[int], None] | None = None,
) -> DownloadResult:
    """Download the video described by `meta` to `<output_dir>/<stem>.mp4` with companions.

    Reuses the already extracted info (no second extraction). `on_progress` receives the
    download percentage.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    # Literal stem: escape % so yt-dlp does not interpolate titles like "100%"
    params = build_ydl_opts(options, output_dir, stem.replace("%", "%%"))

    def hook(status: dict[str, Any]) -> None:
        total = status.get("total_bytes") or status.get("total_bytes_estimate")
        if status.get("status") == "downloading" and total:
            on_progress(int((status.get("downloaded_bytes") or 0) / total * 100))

    if on_progress:
        params["progress_hooks"] = [hook]

    try:
        with yt_dlp.YoutubeDL(params) as ydl:
            info = ydl.process_ie_result(meta.raw_info, download=True)
    except (DownloadError, ExtractorError) as exc:
        raise classify_error(exc, meta.webpage_url) from exc
    except Exception as exc:
        raise DownloadFailedError(
            f"Unexpected error downloading {meta.webpage_url}: {exc}"
        ) from exc

    paths = [d.get("filepath") for d in (info or {}).get("requested_downloads") or []]
    video_path = next(
        (Path(p) for p in [*paths, output_dir / f"{stem}.mp4"] if p and Path(p).is_file()), None
    )
    if not video_path:
        raise DownloadFailedError(f"Download finished but no video file was found in {output_dir}")

    # "-thumb.jpg" with ffmpeg; without it the thumbnail keeps its original format
    thumbs = sorted(video_path.parent.glob(f"{glob.escape(video_path.stem)}-thumb.*"))
    thumbnail = next((t for t in thumbs if t.suffix == ".jpg"), thumbs[0] if thumbs else None)
    return DownloadResult(video_path, thumbnail, video_path.stat().st_size)


# --- Channels -------------------------------------------------------------------------


def extract_channel_info(channel_url: str) -> dict[str, Any]:
    """Fetch channel metadata (id, name, thumbnails) without enumerating its videos."""
    params = _base_params() | {"skip_download": True, "extract_flat": True, "playlist_items": "0"}
    try:
        with yt_dlp.YoutubeDL(params) as ydl:
            info = ydl.extract_info(channel_url, download=False)
    except (DownloadError, ExtractorError) as exc:
        raise classify_error(exc, channel_url) from exc
    if not info:
        raise DownloadFailedError(f"No channel metadata returned for {channel_url}")
    return info


def fetch_channel_artwork(channel_url: str, target_dir: Path) -> str:
    """Write the channel avatar to `poster.jpg` and banner to `fanart.jpg` if missing.

    Returns the channel description. Errors on individual images are logged, not raised.
    """
    info = extract_channel_info(channel_url)
    thumbs = {t.get("id"): t.get("url") for t in info.get("thumbnails") or [] if t}
    target_dir.mkdir(parents=True, exist_ok=True)
    # yt-dlp's opener honours cookies and proxy settings
    with yt_dlp.YoutubeDL(_base_params()) as ydl:
        for filename, ids in (
            ("poster.jpg", ("avatar_uncropped", "avatar")),
            ("fanart.jpg", ("banner_uncropped", "banner")),
        ):
            dest = target_dir / filename
            url = next((thumbs[i] for i in ids if thumbs.get(i)), None)
            if dest.exists() or not url:
                continue
            try:
                dest.write_bytes(ydl.urlopen(url).read())
            except Exception as exc:
                logger.warning("Could not fetch %s for %s: %s", filename, channel_url, exc)
    return str(info.get("description") or "")


# --- Cookies --------------------------------------------------------------------------


def _looks_like_cookies(text: str) -> bool:
    """Netscape cookie file: comment lines or tab-separated entries."""
    return any("\t" in line or line.startswith("#") for line in text.splitlines())


def import_cookies(content: str) -> Path:
    """Save cookies.txt (owner-only permissions); raises CookieError when invalid."""
    content = content.strip()
    if not _looks_like_cookies(content):
        raise CookieError("No valid lines found in cookies content.")
    path = config.cookies_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def cookies_file_valid() -> bool:
    try:
        return _looks_like_cookies(config.cookies_path.read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError:
        return False


def test_cookies() -> tuple[bool, str]:
    """Load the saved cookies into yt-dlp's cookie jar and look for a YouTube login."""
    if not config.cookies_path.is_file():
        return False, "No cookie file found."
    try:
        with yt_dlp.YoutubeDL(_base_params()) as ydl:
            names = {c.name for c in ydl.cookiejar if c.domain and "youtube.com" in c.domain}
    except Exception as exc:
        return False, f"Error checking cookies: {exc}"
    if not names:
        return False, "No YouTube cookies found in file."
    if login := sorted(names & LOGIN_COOKIES):
        return True, f"Cookies valid: YouTube login active ({', '.join(login)})."
    return True, f"Cookies loaded: {len(names)} YouTube cookies present."
