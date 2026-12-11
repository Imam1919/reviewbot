"""FastAPI web server: receives GitHub webhooks.

Run locally:   uvicorn reviewbot.server.api:app --reload
API docs:      http://localhost:8000/docs
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import func, select, text

from .db import Database, Review
from .github_app import GitHubAppAuth
from .jobs import JobContext
from .queue import ArqQueue, InlineQueue
from .settings import ServerSettings
from .webhooks import handle_event, verify_signature

log = logging.getLogger("reviewbot.server")


def create_app(
    settings: ServerSettings | None = None,
    db: Database | None = None,
    queue=None,
) -> FastAPI:
    """Build the app. Tests pass their own db/queue; in production they come from settings."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = settings or ServerSettings.from_env()
        missing = s.missing_app_settings()
        if missing:
            raise RuntimeError(
                f"Missing settings: {', '.join(missing)}. See README > Phase 1 setup."
            )
        database = db or Database(s.database_url)
        if s.auto_create_tables:
            await database.create_all()

        auth = None
        q = queue
        if q is None:
            if s.queue_backend == "arq":
                q = ArqQueue(s.redis_url)
            else:
                auth = GitHubAppAuth(s.github_app_id, s.github_private_key)
                q = InlineQueue(JobContext(db=database, auth=auth, settings=s))
                log.warning("QUEUE_BACKEND=inline: reviews run inside the web process (dev only)")

        app.state.settings, app.state.db, app.state.queue = s, database, q
        yield
        if hasattr(q, "close"):
            await q.close()
        if auth:
            await auth.close()
        if db is None:
            await database.dispose()

    app = FastAPI(title="reviewbot", version="0.2.0", lifespan=lifespan)

    @app.get("/health")
    async def health(request: Request):
        """Liveness + database check (for Docker / hosting health checks)."""
        async with request.app.state.db.session() as s:
            await s.execute(text("SELECT 1"))
            queued = await s.scalar(
                select(func.count()).select_from(Review).where(Review.status == "queued")
            )
        return {"status": "ok", "queued_reviews": queued}

    @app.post("/webhooks/github", status_code=202)
    async def github_webhook(request: Request):
        body = await request.body()
        signature = request.headers.get("X-Hub-Signature-256")
        if not verify_signature(body, signature, request.app.state.settings.webhook_secret):
            raise HTTPException(status_code=401, detail="Invalid signature")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Body is not JSON") from None

        event = request.headers.get("X-GitHub-Event", "")
        delivery = request.headers.get("X-GitHub-Delivery")
        result = await handle_event(
            event, payload, delivery, request.app.state.db, request.app.state.queue
        )
        log.info("delivery=%s event=%s action=%s -> %s", delivery, event,
                 payload.get("action"), result.get("status"))
        return result

    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = create_app()
