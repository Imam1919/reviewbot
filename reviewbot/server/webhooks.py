"""Turning GitHub webhook deliveries into database rows and queued jobs.

The HTTP layer (api.py) verifies the signature and then calls `handle_event`. This module
does no network calls and no reviewing - it must answer fast, because GitHub marks a
delivery as failed if the server takes longer than about 10 seconds.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .db import Database, Installation, Repository, Review, ReviewStatus

log = logging.getLogger(__name__)

PR_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


class JobQueue(Protocol):
    async def enqueue_review(self, review_id: int) -> None: ...


def verify_signature(body: bytes, signature_header: str | None, secret: str | None) -> bool:
    """Check X-Hub-Signature-256. Constant-time compare so timing can't leak the answer."""
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


# --------------------------------------------------------------------------------------
# Upserts
# --------------------------------------------------------------------------------------


async def upsert_installation(session: AsyncSession, inst: dict) -> Installation:
    row = await session.scalar(select(Installation).where(Installation.github_id == inst["id"]))
    account = inst.get("account") or {}
    if row is None:
        row = Installation(github_id=inst["id"], account_login=account.get("login", ""))
        session.add(row)
    if account:
        row.account_login = account.get("login", row.account_login)
        row.account_type = account.get("type", row.account_type or "User")
    await session.flush()
    return row


async def upsert_repository(
    session: AsyncSession, installation: Installation, repo: dict
) -> Repository:
    row = await session.scalar(select(Repository).where(Repository.github_id == repo["id"]))
    if row is None:
        row = Repository(
            github_id=repo["id"], installation_id=installation.id, full_name=repo["full_name"],
            settings={},
        )
        session.add(row)
    row.full_name = repo["full_name"]
    row.private = bool(repo.get("private", False))
    row.installation_id = installation.id
    await session.flush()
    return row


# --------------------------------------------------------------------------------------
# Event handlers
# --------------------------------------------------------------------------------------


async def _on_installation(session: AsyncSession, payload: dict) -> dict:
    action = payload.get("action")
    inst = payload["installation"]
    if action == "deleted":
        row = await session.scalar(select(Installation).where(Installation.github_id == inst["id"]))
        if row:
            await session.delete(row)  # cascades to repositories, reviews, findings
        return {"status": "installation_deleted"}

    row = await upsert_installation(session, inst)
    if action == "suspend":
        row.suspended = True
    elif action == "unsuspend":
        row.suspended = False
    for repo in payload.get("repositories") or []:
        await upsert_repository(session, row, repo)
    return {"status": f"installation_{action}", "repositories": len(payload.get("repositories") or [])}


async def _on_installation_repositories(session: AsyncSession, payload: dict) -> dict:
    inst = await upsert_installation(session, payload["installation"])
    for repo in payload.get("repositories_added") or []:
        await upsert_repository(session, inst, repo)
    removed = [r["id"] for r in payload.get("repositories_removed") or []]
    for repo_id in removed:
        row = await session.scalar(select(Repository).where(Repository.github_id == repo_id))
        if row:
            await session.delete(row)
    return {
        "status": "repositories_updated",
        "added": len(payload.get("repositories_added") or []),
        "removed": len(removed),
    }


async def _on_pull_request(
    db: Database, payload: dict, delivery_id: str | None, queue: JobQueue
) -> dict:
    action = payload.get("action")
    pr = payload["pull_request"]
    if action not in PR_ACTIONS:
        return {"status": "ignored", "reason": f"action {action}"}
    if pr.get("draft") and action != "ready_for_review":
        return {"status": "ignored", "reason": "draft PR"}
    if "installation" not in payload:
        return {"status": "ignored", "reason": "no installation in payload"}

    async with db.session() as session:
        inst = await upsert_installation(session, payload["installation"])
        if inst.suspended:
            await session.commit()
            return {"status": "ignored", "reason": "installation suspended"}
        repo = await upsert_repository(session, inst, payload["repository"])
        if not repo.enabled:
            await session.commit()
            return {"status": "ignored", "reason": "repository disabled"}

        review = Review(
            repository_id=repo.id,
            pr_number=pr["number"],
            head_sha=pr["head"]["sha"],
            pr_title=(pr.get("title") or "")[:500],
            pr_author=(pr.get("user") or {}).get("login", ""),
            delivery_id=delivery_id,
            status=ReviewStatus.QUEUED,
        )
        session.add(review)
        try:
            await session.commit()
        except IntegrityError:
            # Same repo + PR + commit already has a review: duplicate delivery or a
            # re-opened PR with no new commits. Idempotent: do nothing.
            await session.rollback()
            return {"status": "duplicate", "reason": "commit already reviewed or queued"}
        review_id = review.id

    await queue.enqueue_review(review_id)
    log.info("Queued review %s for %s#%s @ %s", review_id, payload["repository"]["full_name"],
             pr["number"], pr["head"]["sha"][:7])
    return {"status": "queued", "review_id": review_id}


async def handle_event(
    event: str, payload: dict, delivery_id: str | None, db: Database, queue: JobQueue
) -> dict:
    if event == "ping":
        return {"status": "pong", "zen": payload.get("zen")}
    if event == "pull_request":
        return await _on_pull_request(db, payload, delivery_id, queue)
    if event in ("installation", "installation_repositories"):
        async with db.session() as session:
            handler = (
                _on_installation if event == "installation" else _on_installation_repositories
            )
            result = await handler(session, payload)
            await session.commit()
            return result
    return {"status": "ignored", "reason": f"event {event}"}
