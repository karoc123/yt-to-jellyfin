"""Reconcile the video table with what is actually on disk.

- Video file gone (deleted in Jellyfin or by hand): the row becomes a tombstone, so the
  poller never downloads it again; leftover .nfo/thumbnail are removed.
- Video file present but its episode .nfo missing: the .nfo is rewritten from the database.
- Video files on disk the database does not know: only logged.

Safety brake: the run is skipped when the media root is missing or empty (e.g. an
unmounted NAS share) or when a large share of all videos would vanish at once.
"""

import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from app.db.database import Database, db
from app.jellyfin import JellyfinLayout, NfoGenerator, jellyfin_layout, nfo_generator
from app.jellyfin.episodes import assign_episode
from app.retention.engine import RetentionEngine

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".m4v", ".mov"}

# Skip tombstoning when more than this share of videos is missing at once ...
MAX_MISSING_RATIO = 0.5
# ... unless only a handful are missing (a small library would otherwise never reconcile)
MISSING_RATIO_MIN_COUNT = 3

# Orphan paths named in the log per run
ORPHAN_LOG_LIMIT = 10


@dataclass
class ReconcileResult:
    """Summary of one reconciliation run."""

    skipped: bool = False
    reason: str = ""
    tombstoned: list[str] = field(default_factory=list)
    nfo_rewritten: list[str] = field(default_factory=list)
    orphans: list[Path] = field(default_factory=list)


class LibraryReconciler:
    """Compares completed videos in the database with the media folder."""

    def __init__(
        self,
        database: Database | None = None,
        layout: JellyfinLayout = jellyfin_layout,
        nfo: NfoGenerator = nfo_generator,
    ) -> None:
        self.db = database if database is not None else db
        self.layout = layout
        self.nfo = nfo

    def run(self) -> ReconcileResult:
        root = self.layout.media_root
        if not root.is_dir() or not any(root.iterdir()):
            logger.warning("Reconcile skipped: media folder %s is missing or empty", root)
            return ReconcileResult(skipped=True, reason="media folder missing or empty")

        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT v.id, v.channel_id, v.title, v.description, v.published_at,
                       v.duration, v.file_path, v.nfo_path, v.episode, c.name AS channel_name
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
        engine = RetentionEngine(database=self.db)
        for row in missing:
            if engine.delete_video(row["id"], force=True).success:
                result.tombstoned.append(row["id"])
                logger.info("Video file gone, marked as deleted: %s (%s)", row["title"], row["id"])

        missing_ids = {r["id"] for r in missing}
        for row in rows:
            if row["id"] in missing_ids:
                continue
            nfo_path = self.layout.get_episode_nfo_path(row["file_path"])
            if row["nfo_path"] and Path(row["nfo_path"]).is_file():
                continue
            if nfo_path.is_file():
                continue
            self._rewrite_nfo(row, nfo_path)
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

    def _rewrite_nfo(self, row: sqlite3.Row, nfo_path: Path) -> None:
        published = row["published_at"] or ""
        year = published[:4]
        with self.db.connection() as conn:
            episode = assign_episode(conn, row["id"], row["channel_id"], published)
            self.nfo.write_episode_nfo(
                dest_path=nfo_path,
                title=row["title"],
                plot=row["description"] or "",
                aired=published[:10],
                season=int(year) if year.isdigit() else 1,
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
