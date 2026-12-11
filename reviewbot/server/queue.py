"""Job queues.

* ArqQueue: jobs go to Redis and a separate worker process runs them (production).
* InlineQueue: jobs run as background tasks inside the web process. No Redis needed,
  handy on Windows and for trying things out; jobs are lost if the server restarts.
"""

from __future__ import annotations

import asyncio
import logging

from .jobs import MAX_ATTEMPTS, JobContext, TransientError, run_review_job

log = logging.getLogger(__name__)


class InlineQueue:
    def __init__(self, ctx: JobContext, retry_delay: float = 10.0):
        self.ctx = ctx
        self.retry_delay = retry_delay
        self._tasks: set[asyncio.Task] = set()

    async def enqueue_review(self, review_id: int) -> None:
        task = asyncio.create_task(self._run(review_id))
        self._tasks.add(task)  # keep a reference so the task isn't garbage-collected
        task.add_done_callback(self._tasks.discard)

    async def _run(self, review_id: int) -> None:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                await run_review_job(self.ctx, review_id, attempt=attempt)
                return
            except TransientError:
                await asyncio.sleep(self.retry_delay * attempt)
            except Exception:
                log.exception("Inline job for review %s crashed", review_id)
                return

    async def drain(self) -> None:
        """Wait for all running jobs (used by tests and on shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        await self.drain()


class ArqQueue:
    def __init__(self, redis_url: str):
        self.redis_url = redis_url
        self._pool = None

    async def _get_pool(self):
        if self._pool is None:
            from arq import create_pool
            from arq.connections import RedisSettings

            self._pool = await create_pool(RedisSettings.from_dsn(self.redis_url))
        return self._pool

    async def enqueue_review(self, review_id: int) -> None:
        pool = await self._get_pool()
        # _job_id makes enqueueing idempotent at the Redis level too
        await pool.enqueue_job("review_job", review_id, _job_id=f"review-{review_id}")

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.aclose()
