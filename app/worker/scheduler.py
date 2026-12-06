"""Periodic scheduler: enqueues disk reconcile, RSS polling and retention jobs for the worker."""

import asyncio
import logging

from app.core.config import settings
from app.core.settings_service import settings_service
from app.worker.queue import JobQueue

logger = logging.getLogger(__name__)

# Finished jobs (completed/failed/cancelled) are kept this long for the queue view
JOB_RETENTION_DAYS = 30


class Scheduler:
    """Every `interval_seconds`, enqueue one `reconcile`, `poll_channels` and `retention` job
    and remove old finished jobs. `reconcile` runs first so retention never counts videos
    whose files are already gone."""

    def __init__(
        self,
        queue: JobQueue | None = None,
        interval_seconds: float | None = None,
    ) -> None:
        self.queue = queue or JobQueue()
        self.interval_seconds = (
            interval_seconds if interval_seconds is not None else settings.rss_poll_interval_seconds
        )
        self._task: asyncio.Task | None = None

    def tick(self) -> None:
        """Enqueue periodic jobs (at most one pending/running of each type), prune old jobs."""
        for job_type in ("reconcile", "poll_channels", "retention"):
            self.queue.enqueue(job_type, {}, unique=True)
        self.queue.cleanup_finished(older_than_days=JOB_RETENTION_DAYS)

    def start(self) -> None:
        """Start the scheduler loop as an asyncio task (first tick after one interval)."""
        if self._task is None:
            self._task = asyncio.create_task(self._run_loop())
            logger.info("Scheduler started with interval=%ss", self.interval_seconds)

    async def stop(self) -> None:
        """Cancel the scheduler loop."""
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run_loop(self) -> None:
        while True:
            interval = settings_service.get_setting_int(
                "rss_poll_interval", int(self.interval_seconds)
            )
            sleep_duration = interval if interval and interval > 0 else self.interval_seconds
            await asyncio.sleep(sleep_duration)
            try:
                await asyncio.to_thread(self.tick)
            except Exception as exc:
                logger.error("Scheduler tick failed: %s", exc)
