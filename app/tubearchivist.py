"""`migrate-tubearchivist`: move a TubeArchivist archive into the Jellyfin layout and catalog.

TubeArchivist stores media as `<source>/<channel_id>/<video_id>.<ext>`. Metadata comes from a
companion `.info.json` or, as TubeArchivist keeps it in its index, from its REST API.
"""

import argparse
import json
import logging
import re
import shutil
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from app import importer, jellyfin
from app.config import config
from app.db import connect, run_migrations, upsert_completed_video, utc_str

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = (".mp4", ".mkv", ".webm", ".avi", ".mov")
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
MODES = ("copy", "move", "hardlink", "symlink")


@dataclass
class DiscoveredVideo:
    video_path: Path
    video_id: str
    channel_id: str
    channel_name: str
    title: str
    description: str = ""
    published_at: str = ""
    duration: int = 0
    thumbnail_path: Path | None = None
    # Where the metadata came from: "info_json", "ta_api" or "" (unidentified -> skipped)
    metadata_source: str = ""


@dataclass
class MigrationResult:
    scanned_count: int = 0
    migrated_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    channels_created: int = 0
    errors: list[str] = field(default_factory=list)


def normalize_date(value: Any) -> str:
    """`YYYY-MM-DD` from YYYYMMDD, ISO, epoch or "15 Mar, 2024"; empty when unparseable."""
    text = str(value or "").strip()
    try:
        if text.replace(".", "", 1).isdigit() and not (
            len(text) == 8 and text.startswith(("19", "20"))
        ):
            return datetime.fromtimestamp(float(text), tz=UTC).strftime("%Y-%m-%d")
        return datetime.fromisoformat(text).strftime("%Y-%m-%d")
    except ValueError, OverflowError, OSError:
        pass
    for fmt in ("%d %b, %Y", "%d %b %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    return "-".join(match.groups()) if match else ""


class TubeArchivist:
    """Cached metadata lookups against the TubeArchivist REST API."""

    def __init__(self, url: str, token: str) -> None:
        self.url, self.token = url.rstrip("/"), token.strip()
        self.videos: dict[str, dict[str, Any]] | None = None
        self.channel_names: dict[str, str] = {}
        self.available = True

    def _get(self, path: str) -> dict[str, Any]:
        """`data` object of a single-item endpoint; {} when the API is down or has no match."""
        if not self.available:
            return {}
        try:
            resp = httpx.get(
                f"{self.url}{path}", headers={"Authorization": f"Token {self.token}"}, timeout=20.0
            )
            resp.raise_for_status()
            data = resp.json().get("data")
        except Exception as exc:
            logger.warning("TubeArchivist API has no %s: %s", path, exc)
            return {}
        return data if isinstance(data, dict) else {}

    def video(self, video_id: str) -> dict[str, Any]:
        """Video document from the index (fetched once), else from `/api/video/<id>/`."""
        if self.videos is None:
            self.videos = {}
            try:
                for doc in importer.tubearchivist_items(self.url, self.token, "/api/video/"):
                    if isinstance(doc, dict) and doc.get("youtube_id"):
                        self.videos[str(doc["youtube_id"])] = doc
            except Exception as exc:
                logger.error("Could not fetch video index from TubeArchivist API: %s", exc)
                # Unreachable or unauthorized: do not ask again for every single video
                self.available = bool(self.videos)
            logger.info("Loaded %d video documents from TubeArchivist API", len(self.videos))
        return self.videos.get(video_id) or self._get(f"/api/video/{video_id}/")

    def metadata(self, video_id: str, fallback_channel_id: str) -> dict[str, Any] | None:
        """Our metadata fields for a video; None if TubeArchivist lacks the essentials."""
        doc = self.video(video_id)
        if not doc:
            return None
        channel = doc.get("channel") if isinstance(doc.get("channel"), dict) else {}
        player = doc.get("player") if isinstance(doc.get("player"), dict) else {}
        channel_id = str(channel.get("channel_id") or doc.get("channel_id") or fallback_channel_id)
        channel_name = str(channel.get("channel_name") or doc.get("channel_name") or "")
        if not channel_name and channel_id:
            if channel_id not in self.channel_names:
                found = self._get(f"/api/channel/{channel_id}/").get("channel_name")
                self.channel_names[channel_id] = str(found or "")
            channel_name = self.channel_names[channel_id]
        try:
            duration = int(float(player.get("duration") or doc.get("duration") or 0))
        except TypeError, ValueError:
            duration = 0
        meta = {
            "title": str(doc.get("title") or ""),
            "channel_id": channel_id,
            "channel_name": channel_name,
            "published_at": normalize_date(doc.get("published")),
        }
        if not all(meta.values()):
            return None
        return meta | {"description": str(doc.get("description") or ""), "duration": duration}


def discover(video_path: Path, ta: TubeArchivist | None = None) -> DiscoveredVideo:
    """Collect a video's metadata from companion files next to it, else from the API."""
    folder, stem = video_path.parent, video_path.stem
    # TubeArchivist names files `<video_id>.mp4`; yt-dlp style is `<title> [<video_id>].mp4`
    match = re.search(r"\[([\w-]{11})\]", stem)
    channel_id = folder.name if folder.name != "youtube" else "unknown_channel"
    video = DiscoveredVideo(
        video_path=video_path,
        video_id=match.group(1) if match else stem,
        channel_id=channel_id,
        channel_name=channel_id,
        title=stem,
    )

    def companion(*names: str) -> Path | None:
        return next((p for name in names if (p := folder / name).is_file()), None)

    if info_path := companion(f"{stem}.info.json", f"{video.video_id}.info.json"):
        try:
            data = json.loads(info_path.read_text(encoding="utf-8"))
            video = replace(
                video,
                video_id=str(data.get("id") or video.video_id),
                title=str(data.get("title") or stem),
                channel_name=str(
                    data.get("channel")
                    or data.get("uploader")
                    or data.get("channel_id")
                    or channel_id
                ),
                channel_id=str(data.get("channel_id") or data.get("uploader_id") or channel_id),
                description=str(data.get("description") or ""),
                duration=int(data.get("duration") or 0),
                # Without a date in the file: its modification time
                published_at=normalize_date(data.get("upload_date"))
                or normalize_date(data.get("timestamp"))
                or normalize_date(video_path.stat().st_mtime),
                metadata_source="info_json",
            )
        except Exception as exc:
            logger.warning("Error reading info.json %s: %s", info_path, exc)

    if not video.metadata_source and ta and (meta := ta.metadata(video.video_id, channel_id)):
        video = replace(video, **meta, metadata_source="ta_api")

    if video.channel_name == video.channel_id:
        for path in (folder / "channel.json", folder / f"{video.channel_id}.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                video.channel_name = str(
                    data.get("channel_name") or data.get("name") or data.get("title") or channel_id
                )
                break
            except Exception:
                continue
    if not video.description:
        try:
            video.description = (folder / f"{stem}.description").read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            pass
    video.thumbnail_path = companion(
        *(f"{name}{ext}" for ext in IMAGE_EXTENSIONS for name in (stem, video.video_id))
    )
    return video


def scan(source: Path | str, ta: TubeArchivist | None = None) -> list[DiscoveredVideo]:
    """Every video file below `source` with the metadata found for it."""
    source = Path(source)
    if not source.is_dir():
        logger.error("Source directory does not exist: %s", source)
        return []
    return [
        discover(path, ta)
        for path in sorted(source.rglob("*"))
        if path.suffix.lower() in VIDEO_EXTENSIONS and path.is_file()
    ]


def transfer(src: Path, dst: Path, mode: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if mode == "move":
        shutil.move(src, dst)
    elif mode == "symlink":
        dst.unlink(missing_ok=True)
        dst.symlink_to(src.resolve())
    elif mode == "hardlink":
        try:
            dst.hardlink_to(src)
        except OSError:  # e.g. across file systems
            shutil.copy2(src, dst)
    else:
        shutil.copy2(src, dst)


def store(
    item: DiscoveredVideo, video_path: Path, library: str, mode: str, subscribe: bool
) -> None:
    """Transfer one video to `video_path`, write its NFOs and record it in the catalog."""
    transfer(item.video_path, video_path, mode)
    thumb_path = None
    if item.thumbnail_path:
        thumb_path = video_path.with_name(f"{video_path.stem}-thumb.jpg")
        transfer(item.thumbnail_path, thumb_path, mode)
    tvshow_nfo = jellyfin.channel_dir(item.channel_name, library) / "tvshow.nfo"
    if not tvshow_nfo.exists():
        jellyfin.write_tvshow_nfo(tvshow_nfo, item.channel_name, channel_id=item.channel_id)

    nfo_path = video_path.with_suffix(".nfo")
    now = utc_str()
    with connect() as conn:
        episode = jellyfin.assign_episode(conn, item.video_id, item.channel_id, item.published_at)
        jellyfin.write_episode_nfo(
            nfo_path,
            title=item.title,
            plot=item.description,
            aired=item.published_at,
            season=jellyfin.season_number(item.published_at),
            episode=episode,
            duration_seconds=item.duration,
            video_id=item.video_id,
            channel_name=item.channel_name,
            webpage_url=f"https://www.youtube.com/watch?v={item.video_id}",
        )
        # Channels found in the archive are not subscribed unless requested
        conn.execute(
            """
            INSERT INTO channels (
                id, name, url, folder_name, library, auto_download, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                folder_name = excluded.folder_name,
                library = excluded.library,
                updated_at = excluded.updated_at
            """,
            (
                item.channel_id,
                item.channel_name,
                f"https://www.youtube.com/channel/{item.channel_id}",
                jellyfin.sanitize_filename(item.channel_name),
                library,
                int(subscribe),
                now,
                now,
            ),
        )
        upsert_completed_video(
            conn,
            id=item.video_id,
            channel_id=item.channel_id,
            title=item.title,
            description=item.description,
            published_at=item.published_at,
            duration=item.duration,
            file_path=str(video_path),
            nfo_path=str(nfo_path),
            thumbnail_path=str(thumb_path) if thumb_path else None,
            file_size=video_path.stat().st_size,
            episode=episode,
        )


def migrate(
    source: Path | str,
    library: str = "default",
    mode: str = "copy",
    dry_run: bool = False,
    auto_subscribe: bool = False,
    ta: TubeArchivist | None = None,
) -> MigrationResult:
    """Migrate every identified video below `source`; unidentified ones are reported."""
    candidates = scan(source, ta)
    result = MigrationResult(scanned_count=len(candidates))
    channels: set[str] = set()
    for item in candidates:
        if not item.metadata_source:
            msg = (
                f"Skipped video {item.video_id} ({item.video_path}): no metadata "
                "(no .info.json and not found via TubeArchivist API)"
            )
            logger.warning(msg)
            result.errors.append(msg)
            result.skipped_count += 1
            continue
        try:
            dest = jellyfin.season_dir(
                item.channel_name, item.published_at[:4], library
            ) / jellyfin.video_filename(
                item.published_at, item.title, item.video_id, item.video_path.suffix
            )
            if dry_run:
                logger.info("[DRY-RUN] Would %s %s -> %s", mode, item.video_path, dest)
            else:
                store(item, dest, library, mode, auto_subscribe)
                channels.add(item.channel_id)
                logger.info("Migrated: %s (%s) -> %s", item.title, item.video_id, dest.name)
            result.migrated_count += 1
        except Exception as exc:
            msg = f"Failed to migrate video {item.video_id} ({item.video_path}): {exc}"
            logger.error(msg)
            result.errors.append(msg)
            result.failed_count += 1
    result.channels_created = len(channels)
    return result


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    parser = argparse.ArgumentParser(
        description="Migrate TubeArchivist media directory and subscriptions to Jellyfin & SQLite."
    )
    arg = parser.add_argument
    arg("--source", "-s", help="Path to TubeArchivist media folder (e.g. /youtube)")
    arg("--subscriptions", "-sub", help="Path to TubeArchivist subscriptions file (JSON or OPML)")
    arg("--ta-url", help="TubeArchivist URL (e.g. http://tubearchivist:8000)")
    arg("--ta-token", help="TubeArchivist API token (Settings -> Application -> API Token)")
    arg(
        "--auto-subscribe-discovered",
        action="store_true",
        help="Subscribe (auto_download=1) to all channels found in video archive",
    )
    arg(
        "--dest",
        "-d",
        default=str(config.media_dir),
        help="Destination Jellyfin media root directory (default: MEDIA_PATH or /media)",
    )
    arg("--library", "-l", default="default", help="Target library folder (e.g. default, kids)")
    arg("--mode", "-m", choices=MODES, default="copy", help="File operation (default: copy)")
    arg("--dry-run", action="store_true", help="Preview without modifying files or database")
    arg("--db", help="Custom SQLite database file path")
    args = parser.parse_args()
    if not args.source and not args.subscriptions and not args.ta_url:
        parser.error("Specify at least --source, --subscriptions, or --ta-url.")

    config.media_dir = Path(args.dest)
    if args.db:
        config.database_path = Path(args.db)
    run_migrations()
    has_api = bool(args.ta_url and args.ta_token)

    sources = {}
    if args.subscriptions:
        sources[args.subscriptions] = lambda: importer.parse_subscriptions(
            Path(args.subscriptions).read_bytes()
        )
    if has_api:
        sources["the TubeArchivist API"] = lambda: importer.fetch_from_tubearchivist_api(
            args.ta_url, args.ta_token
        )
    for label, load in sources.items():
        if args.dry_run:
            print(f"[DRY-RUN] Would import subscriptions from {label}")
            continue
        try:
            count = importer.import_channels(load(), args.library)
            print(f"Imported {count} subscriptions from {label}")
        except Exception as exc:
            print(f"Failed to import subscriptions from {label}: {exc}")

    if not args.source:
        return
    result = migrate(
        args.source,
        library=args.library,
        mode=args.mode,
        dry_run=args.dry_run,
        auto_subscribe=args.auto_subscribe_discovered,
        ta=TubeArchivist(args.ta_url, args.ta_token) if has_api else None,
    )
    print(f"\n--- Media Migration Summary ({args.mode}{', dry run' if args.dry_run else ''}) ---")
    print(f"Scanned Videos:   {result.scanned_count}")
    print(f"Migrated Videos:  {result.migrated_count}")
    print(f"Skipped Videos:   {result.skipped_count} (no metadata)")
    print(f"Failed Videos:    {result.failed_count}")
    print(f"Channels Created: {result.channels_created}")
    for error in result.errors[:20]:
        print(f"  - {error}")
    if len(result.errors) > 20:
        print(f"  ... and {len(result.errors) - 20} more (see log)")
    if result.failed_count:
        sys.exit(1)


if __name__ == "__main__":
    main()
