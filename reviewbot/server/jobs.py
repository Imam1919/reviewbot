"""The review job: what the worker does for one queued review.

Kept independent of the queue library (arq) so it can run inline in the web process
during local development, and be tested without Redis.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
import yaml
from pydantic import ValidationError
from sqlalchemy.orm import selectinload

from ..agents.summarizer import render_markdown
from ..config import LLMSettings, ReviewConfig
from ..github_client import GitHubAPIError, GitHubClient, PRRef
from ..llm import LLMClient, make_llm
from ..pipeline import run_review
from .db import Database, FindingRow, Repository, Review, ReviewStatus, utcnow
from .github_app import GitHubAppAuth
from .settings import ServerSettings

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
FINAL_STATES = {ReviewStatus.DONE, ReviewStatus.SUPERSEDED, ReviewStatus.SKIPPED}


class TransientError(Exception):
    """A failure worth retrying later (GitHub 5xx, network blip, LLM provider outage)."""


@dataclass
class JobContext:
    db: Database
    auth: GitHubAppAuth
    settings: ServerSettings
    github_factory: Callable[[str], GitHubClient] = lambda token: GitHubClient(token=token)
    llm_factory: Callable[[], LLMClient] = lambda: make_llm(LLMSettings.from_env())


def build_config(repo_settings: dict | None, yaml_text: str | None) -> ReviewConfig:
    """Dashboard settings are the defaults; a .reviewbot.yml in the repo overrides them."""
    data = dict(repo_settings or {})
    if yaml_text:
        try:
            data.update(yaml.safe_load(yaml_text) or {})
        except yaml.YAMLError as e:
            log.warning("Ignoring invalid .reviewbot.yml: %s", e)
    try:
        return ReviewConfig(**data)
    except ValidationError as e:
        log.warning("Invalid review settings, using defaults: %s", e)
        return ReviewConfig()


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, GitHubAPIError):
        return exc.is_transient
    if isinstance(exc, (httpx.TransportError, TimeoutError, ConnectionError)):
        return True
    try:  # LLM provider connection problems / outages
        import openai

        if isinstance(exc, (openai.APIConnectionError, openai.InternalServerError,
                            openai.RateLimitError)):
            return True
    except ImportError:  # pragma: no cover
        pass
    return False


async def _finish(db: Database, review_id: int, status: str, **fields) -> str:
    async with db.session() as s:
        review = await s.get(Review, review_id)
        review.status = status
        review.finished_at = utcnow()
        for k, v in fields.items():
            setattr(review, k, v)
        await s.commit()
    return status


async def run_review_job(ctx: JobContext, review_id: int, attempt: int = 1) -> str:
    db = ctx.db

    # 1. Claim the review
    async with db.session() as s:
        review = await s.get(
            Review,
            review_id,
            options=[selectinload(Review.repository).selectinload(Repository.installation)],
        )
        if review is None:
            log.warning("Review %s not found", review_id)
            return "missing"
        if review.status in FINAL_STATES:
            return review.status  # already handled - a re-run does nothing
        review.status = ReviewStatus.RUNNING
        review.started_at = utcnow()
        review.attempts = (review.attempts or 0) + 1
        repo_name = review.repository.full_name
        installation_id = review.repository.installation.github_id
        repo_settings = dict(review.repository.settings or {})
        pr_number, head_sha = review.pr_number, review.head_sha
        already_posted = review.github_review_id
        await s.commit()

    started = time.perf_counter()
    owner, name = repo_name.split("/", 1)
    pr = PRRef(owner, name, pr_number)

    try:
        token = await ctx.auth.installation_token(installation_id)

        # 2. Fetch from GitHub (the client is synchronous, so run it in a thread)
        def fetch():
            with ctx.github_factory(token) as gh:
                info = gh.get_pr(pr)
                if info.get("state") != "open":
                    return "closed", None, None
                if info["head"]["sha"] != head_sha:
                    return "superseded", None, None
                return "ok", gh.get_pr_diff(pr), gh.get_file(pr, ".reviewbot.yml", head_sha)

        outcome, diff, config_text = await asyncio.to_thread(fetch)
        if outcome == "superseded":
            return await _finish(db, review_id, ReviewStatus.SUPERSEDED,
                                 error="A newer commit was pushed before this review ran.")
        if outcome == "closed":
            return await _finish(db, review_id, ReviewStatus.SKIPPED, error="PR is closed.")
        if len(diff.encode()) > ctx.settings.max_diff_bytes:
            return await _finish(db, review_id, ReviewStatus.SKIPPED,
                                 error=f"Diff larger than {ctx.settings.max_diff_bytes} bytes.")

        # 3. Run the agents
        config = build_config(repo_settings, config_text)
        llm = ctx.llm_factory()
        run = await run_review(diff, config, llm)
        if not any(run.analysis.routing.values()):  # nothing any reviewer should look at
            return await _finish(db, review_id, ReviewStatus.SKIPPED, mode=run.mode,
                                 error="No reviewable code changes (only docs, lockfiles, etc.).")
        body = render_markdown(run.result, run.analysis, run.mode)

        # 4. Post to GitHub (skip if a previous attempt already posted)
        github_review_id, github_review_url = already_posted, None
        if already_posted is None:
            def post():
                with ctx.github_factory(token) as gh:
                    return gh.post_review(pr, head_sha, run.result, body)

            posted = await asyncio.to_thread(post)
            github_review_id = posted.get("id")
            github_review_url = posted.get("html_url")
            # Record it straight away so a crash below can't cause a double post
            async with db.session() as s:
                r = await s.get(Review, review_id)
                r.github_review_id, r.github_review_url = github_review_id, github_review_url
                await s.commit()

        # 5. Save results
        async with db.session() as s:
            r = await s.get(Review, review_id)
            for f in run.result.inline + run.result.general:
                s.add(FindingRow(
                    review_id=review_id, path=f.path, line=f.line, severity=f.severity.value,
                    category=f.category[:100], title=f.title[:300], message=f.message,
                    suggestion=f.suggestion, confidence=f.confidence, reviewer=f.reviewer,
                    is_inline=f in run.result.inline,
                ))
            r.status = ReviewStatus.DONE
            r.mode = run.mode
            r.summary = run.result.summary
            r.stats = run.result.stats
            r.llm_model = llm.label[:255]
            r.llm_calls = llm.usage.calls
            r.tokens = llm.usage.prompt_tokens + llm.usage.completion_tokens
            r.duration_ms = int((time.perf_counter() - started) * 1000)
            r.finished_at = utcnow()
            r.error = None
            await s.commit()
        log.info("Review %s done: %s findings", review_id, run.result.stats["final_findings"])
        return ReviewStatus.DONE

    except Exception as e:
        if _is_transient(e) and attempt < MAX_ATTEMPTS:
            log.warning("Review %s attempt %s failed (%s); will retry", review_id, attempt, e)
            async with db.session() as s:
                r = await s.get(Review, review_id)
                r.status, r.error = ReviewStatus.QUEUED, f"Retrying after: {e}"[:2000]
                await s.commit()
            raise TransientError(str(e)) from e
        log.exception("Review %s failed", review_id)
        return await _finish(db, review_id, ReviewStatus.FAILED,
                             error=f"{type(e).__name__}: {e}"[:2000],
                             duration_ms=int((time.perf_counter() - started) * 1000))
