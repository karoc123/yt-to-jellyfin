"""Video lifecycle: pinning, deletion, retention rules and reconciling with the disk."""

import glob
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from app import jellyfin, settings
from app.config import config
from app.db import connect, utc_str

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".m4v", ".mov"}

# Reconcile is skipped when more than this share of videos is missing at once ...
MAX_MISSING_RATIO = 0.5
# ... unless only a handful are missing (a small library would otherwise never reconcile)
MISSING_RATIO_MIN_COUNT = 3
ORPHAN_LOG_LIMIT = 10


def parse_published(value: str | None) -> datetime | None:
    """Parse ISO 8601 (`2026-01-01T12:00:00Z`), `2026-01-01` or `20260101` as UTC datetime."""
    try:
        moment = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def age_days(published: str | None) -> float | None:
    moment = parse_published(published)
    return (datetime.now(UTC) - moment).total_seconds() / 86400 if moment else None


def effective_rules(channel: sqlite3.Row) -> tuple[int, int]:
    """(max age in days, max video count) for a channel; 0 means unlimited.

    A channel rule wins over the global setting.
    """

    def rule(key: str) -> int:
        value = channel[key] if channel[key] is not None else settings.get_int(key)
        return max(value or 0, 0)

    return rule("retention_days"), rule("retention_count")


def set_pin(video_id: str, pinned: bool) -> bool:
    """Pin a video (protects it from retention); False if the video is unknown."""
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE videos SET is_pinned = ?, updated_at = ? WHERE id = ?",
            (int(pinned), utc_str(), video_id),
        )
        return cursor.rowcount > 0


def delete_video_files(video_path: str | None, *extra_paths: str | None) -> None:
    """Delete a video with every file sharing its stem (.nfo, -thumb.jpg, subtitles),
    the given extra paths and the season folder if it ends up empty."""
    paths = [Path(p) for p in extra_paths if p]
    if video_path:
        video = Path(video_path)
        paths += video.parent.glob(f"{glob.escape(video.stem)}*")
    for path in paths:
        try:
            if path.is_file():
                path.unlink()
        except OSError as exc:
            logger.warning("Failed to delete %s: %s", path, exc)
    if video_path:
        try:
            Path(video_path).parent.rmdir()  # only succeeds when empty
        except OSError:
            pass


def delete_video(video_id: str, force: bool = False) -> bool:
    """Delete a video's files and keep its row as tombstone (`status='deleted'`).

    The tombstone stops the poller from downloading the video again. A pinned video is
    only deleted with `force=True`. Returns False if nothing was deleted.
    """
    with connect() as conn:
        row = conn.execute(
            """
            SELECT file_path, nfo_path, thumbnail_path, is_pinned
            FROM videos WHERE id = ? AND status != 'deleted'
            """,
            (video_id,),
        ).fetchone()
        if not row or (row["is_pinned"] and not force):
            return False
        delete_video_files(row["file_path"], row["nfo_path"], row["thumbnail_path"])
        conn.execute(
            """
            UPDATE videos
            SET status = 'deleted', file_path = NULL, nfo_path = NULL,
                thumbnail_path = NULL, file_size = 0, updated_at = ?
            WHERE id = ?
            """,
            (utc_str(), video_id),
        )
    logger.info("Deleted video %s", video_id)
    return True


def apply_retention(channel_id: str) -> list[str]:
    """Delete a channel's unpinned videos that exceed its age or count rule; returns IDs."""
    with connect() as conn:
        channel = conn.execute(
            "SELECT retention_days, retention_count FROM channels WHERE id = ?", (channel_id,)
        ).fetchone()
        if not channel:
            return []
        max_days, max_count = effective_rules(channel)
        if not max_days and not max_count:
            return []
        videos = conn.execute(
            """
            SELECT id, published_at FROM videos
            WHERE channel_id = ? AND is_pinned = 0 AND status = 'completed'
            ORDER BY published_at DESC, created_at DESC
            """,
            (channel_id,),
        ).fetchall()

    expired = [
        video["id"]
        for position, video in enumerate(videos)
        if (max_count and position >= max_count)
        or (max_days and (age_days(video["published_at"]) or 0) > max_days)
    ]
    return [video_id for video_id in expired if delete_video(video_id)]


def apply_retention_all() -> dict[str, list[str]]:
    """Apply retention to every channel; returns deleted video IDs per channel."""
    with connect() as conn:
        channel_ids = [row["id"] for row in conn.execute("SELECT id FROM channels")]
    results = {channel_id: apply_retention(channel_id) for channel_id in channel_ids}
    return {channel_id: deleted for channel_id, deleted in results.items() if deleted}


# --- Reconcile ------------------------------------------------------------------------


@dataclass
class ReconcileResult:
    skipped: bool = False
    reason: str = ""
    tombstoned: list[str] = field(default_factory=list)
    nfo_rewritten: list[str] = field(default_factory=list)
    orphans: list[Path] = field(default_factory=list)


def reconcile() -> ReconcileResult:
    """Align the video table with what is actually on disk.

    - Video file gone (deleted in Jellyfin or by hand): the row becomes a tombstone, so the
      poller never downloads it again; leftover .nfo/thumbnail are removed.
    - Video file present but its episode .nfo missing: the .nfo is rewritten.
    - Video files on disk the database does not know: only logged.

    Safety brake: the run is skipped when the media root is missing or empty (e.g. an
    unmounted NAS share) or when a large share of all videos would vanish at once.
    """
    root = config.media_dir
    if not root.is_dir() or not any(root.iterdir()):
        logger.warning("Reconcile skipped: media folder %s is missing or empty", root)
        return ReconcileResult(skipped=True, reason="media folder missing or empty")

    with connect() as conn:
        rows = conn.execute(
            """
            SELECT v.id, v.channel_id, v.title, v.description, v.published_at,
                   v.duration, v.file_path, v.nfo_path, c.name AS channel_name
            FROM videos v JOIN channels c ON c.id = v.channel_id
            WHERE v.status = 'completed'
            """
        ).fetchall()

    missing = [r for r in rows if not r["file_path"] or not Path(r["file_path"]).is_file()]
    if len(missing) > MISSING_RATIO_MIN_COUNT and len(missing) > len(rows) * MAX_MISSING_RATIO:
        logger.error(
            "Reconcile skipped: %d of %d videos missing on disk. Check that the media "
            "folder %s is mounted correctly.",
            len(missing),
            len(rows),
            root,
        )
        return ReconcileResult(skipped=True, reason="too many videos missing")

    result = ReconcileResult()
    for row in missing:
        if delete_video(row["id"], force=True):
            result.tombstoned.append(row["id"])
            logger.info("Video file gone, marked as deleted: %s (%s)", row["title"], row["id"])

    missing_ids = {row["id"] for row in missing}
    for row in rows:
        if row["id"] in missing_ids:
            continue
        nfo_path = Path(row["file_path"]).with_suffix(".nfo")
        if nfo_path.is_file() or (row["nfo_path"] and Path(row["nfo_path"]).is_file()):
            continue
        _rewrite_nfo(row, nfo_path)
        result.nfo_rewritten.append(row["id"])

    known = {Path(r["file_path"]) for r in rows if r["file_path"]}
    result.orphans = [
        p
        for p in sorted(root.rglob("*"))
        if p.suffix.lower() in VIDEO_EXTENSIONS and p.is_file() and p not in known
    ]
    if result.orphans:
        logger.warning(
            "%d video file(s) on disk are not in the database (left untouched): %s",
            len(result.orphans),
            ", ".join(str(p) for p in result.orphans[:ORPHAN_LOG_LIMIT]),
        )
    return result


def _rewrite_nfo(row: sqlite3.Row, nfo_path: Path) -> None:
    published = row["published_at"] or ""
    with connect() as conn:
        episode = jellyfin.assign_episode(conn, row["id"], row["channel_id"], published)
        jellyfin.write_episode_nfo(
            nfo_path,
            title=row["title"],
            plot=row["description"] or "",
            aired=published[:10],
            season=jellyfin.season_number(published),
            episode=episode,
            duration_seconds=row["duration"] or 0,
            video_id=row["id"],
            channel_name=row["channel_name"],
            webpage_url=f"https://www.youtube.com/watch?v={row['id']}",
        )
        conn.execute(
            "UPDATE videos SET nfo_path = ?, episode = COALESCE(episode, ?) WHERE id = ?",
            (str(nfo_path), episode, row["id"]),
        )
    logger.info("Rewrote missing episode .nfo: %s", nfo_path)
