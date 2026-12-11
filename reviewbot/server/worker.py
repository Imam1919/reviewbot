"""The arq worker process.

Run with:  arq reviewbot.server.worker.WorkerSettings
"""

from __future__ import annotations

import logging
from typing import ClassVar

from arq.connections import RedisSettings
from arq.worker import Retry

from .db import Database
from .github_app import GitHubAppAuth
from .jobs import MAX_ATTEMPTS, JobContext, TransientError, run_review_job
from .settings import ServerSettings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)


async def startup(ctx: dict) -> None:
    settings = ServerSettings.from_env()
    missing = settings.missing_app_settings()
    if missing:
        raise RuntimeError(f"Missing settings: {', '.join(missing)}")
    db = Database(settings.database_url)
    if settings.auto_create_tables:
        await db.create_all()
    ctx["job_ctx"] = JobContext(
        db=db, auth=GitHubAppAuth(settings.github_app_id, settings.github_private_key),
        settings=settings,
    )
    log.info("Worker ready")


async def shutdown(ctx: dict) -> None:
    job_ctx: JobContext | None = ctx.get("job_ctx")
    if job_ctx:
        await job_ctx.auth.close()
        await job_ctx.db.dispose()


async def review_job(ctx: dict, review_id: int) -> str:
    attempt = ctx.get("job_try", 1)
    try:
        return await run_review_job(ctx["job_ctx"], review_id, attempt=attempt)
    except TransientError:
        raise Retry(defer=10 * attempt) from None  # back off: 10s, 20s, ...


class WorkerSettings:
    functions: ClassVar[list] = [review_job]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(ServerSettings.from_env().redis_url)
    max_tries = MAX_ATTEMPTS
    job_timeout = 15 * 60  # big PRs on slow free tiers can take a while
    max_jobs = 4
