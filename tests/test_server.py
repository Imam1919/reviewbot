"""Tests for the GitHub App server: webhooks -> database -> queue -> worker -> GitHub.

Everything runs offline: SQLite instead of Postgres, the inline queue instead of Redis,
MockLLM instead of a real model, and a fake GitHub API.
"""

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import func, select

from reviewbot.config import LLMSettings
from reviewbot.github_client import GitHubClient
from reviewbot.llm import MockLLM
from reviewbot.server.api import create_app
from reviewbot.server.db import Database, FindingRow, Installation, Repository, Review
from reviewbot.server.github_app import GitHubAppAuth
from reviewbot.server.jobs import JobContext, build_config, run_review_job
from reviewbot.server.queue import InlineQueue
from reviewbot.server.settings import ServerSettings, normalize_database_url
from reviewbot.server.webhooks import verify_signature

SECRET = "test-webhook-secret"
SAMPLE_DIFF = (Path(__file__).parent / "fixtures" / "sample.diff").read_text()
SHA_A = "a" * 40
SHA_B = "b" * 40


@pytest.fixture(scope="session")
def private_key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


class FakeGitHub:
    """Just enough of the GitHub API for the worker."""

    def __init__(self):
        self.head_sha = SHA_A
        self.state = "open"
        self.diff = SAMPLE_DIFF
        self.config_yaml: str | None = None
        self.fail_diff_times = 0  # return 502 this many times before succeeding
        self.pr_status = 200
        self.posted: list[dict] = []
        self.token_requests = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/access_tokens"):
            self.token_requests += 1
            assert request.headers["authorization"].startswith("Bearer ")
            expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            return httpx.Response(201, json={"token": "ghs_test", "expires_at": expires})
        if request.method == "GET" and path == "/app":
            return httpx.Response(200, json={"name": "reviewbot-test"})
        if path.endswith("/contents/.reviewbot.yml"):
            if self.config_yaml is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, text=self.config_yaml)
        if request.method == "POST" and path.endswith("/reviews"):
            assert request.headers["authorization"] == "Bearer ghs_test"
            self.posted.append(json.loads(request.content))
            return httpx.Response(200, json={"id": 1000 + len(self.posted),
                                             "html_url": "https://github.com/o/r/pull/1#review"})
        if request.method == "GET" and "/pulls/" in path:
            if self.pr_status != 200:
                return httpx.Response(self.pr_status, json={"message": "nope"})
            if request.headers.get("accept") == "application/vnd.github.v3.diff":
                if self.fail_diff_times > 0:
                    self.fail_diff_times -= 1
                    return httpx.Response(502, text="Bad Gateway")
                return httpx.Response(200, text=self.diff)
            return httpx.Response(200, json={"state": self.state, "head": {"sha": self.head_sha},
                                             "title": "Test PR", "user": {"login": "dev"}})
        return httpx.Response(404, json={"message": f"unexpected {request.method} {path}"})


@pytest.fixture
def fake_github():
    return FakeGitHub()


@pytest.fixture
async def env(tmp_path, private_key, fake_github):
    settings = ServerSettings(
        github_app_id="12345", github_private_key=private_key, webhook_secret=SECRET,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}", queue_backend="inline",
        max_diff_bytes=500_000,
    )
    db = Database(settings.database_url)
    await db.create_all()
    transport = httpx.MockTransport(fake_github.handler)
    auth = GitHubAppAuth("12345", private_key, transport=transport)
    ctx = JobContext(
        db=db, auth=auth, settings=settings,
        github_factory=lambda token: GitHubClient(token=token, transport=transport),
        llm_factory=lambda: MockLLM(LLMSettings()),
    )
    queue = InlineQueue(ctx, retry_delay=0)
    app = create_app(settings=settings, db=db, queue=queue)
    async with app.router.lifespan_context(app):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        yield {"client": client, "db": db, "queue": queue, "ctx": ctx, "github": fake_github,
               "settings": settings}
        await client.aclose()
    await auth.close()
    await db.dispose()


# ---------- helpers ----------

def sign(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


async def deliver(client, event: str, payload: dict, delivery: str = "d-1", signature=None):
    body = json.dumps(payload).encode()
    return await client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery,
            "X-Hub-Signature-256": signature if signature is not None else sign(body),
            "Content-Type": "application/json",
        },
    )


REPO = {"id": 555, "full_name": "o/r", "private": False}
INSTALL = {"id": 777, "account": {"login": "o", "type": "User"}}


def pr_payload(action="opened", sha=SHA_A, draft=False, number=1):
    return {
        "action": action,
        "number": number,
        "pull_request": {"number": number, "head": {"sha": sha}, "title": "Add stuff",
                         "user": {"login": "dev"}, "draft": draft},
        "repository": REPO,
        "installation": INSTALL,
    }


async def count(db, model):
    async with db.session() as s:
        return await s.scalar(select(func.count()).select_from(model))


async def only_review(db) -> Review:
    async with db.session() as s:
        return (await s.scalars(select(Review))).one()


# ---------- signature ----------

def test_verify_signature():
    body = b'{"a": 1}'
    assert verify_signature(body, sign(body), SECRET)
    assert not verify_signature(body, sign(b"tampered"), SECRET)
    assert not verify_signature(body, None, SECRET)
    assert not verify_signature(body, sign(body), None)  # never accept when no secret set
    assert not verify_signature(body, "sha1=abc", SECRET)


async def test_rejects_bad_signature(env):
    r = await deliver(env["client"], "ping", {"zen": "hi"}, signature="sha256=deadbeef")
    assert r.status_code == 401


async def test_ping_and_health(env):
    r = await deliver(env["client"], "ping", {"zen": "Keep it simple"})
    assert r.status_code == 202 and r.json()["status"] == "pong"
    h = await env["client"].get("/health")
    assert h.json() == {"status": "ok", "queued_reviews": 0}


# ---------- installations ----------

async def test_installation_lifecycle(env):
    c, db = env["client"], env["db"]
    r = await deliver(c, "installation", {"action": "created", "installation": INSTALL,
                                          "repositories": [REPO]})
    assert r.json()["status"] == "installation_created"
    assert await count(db, Installation) == 1 and await count(db, Repository) == 1

    other = {"id": 556, "full_name": "o/other", "private": True}
    r = await deliver(c, "installation_repositories", {
        "action": "added", "installation": INSTALL, "repositories_added": [other],
        "repositories_removed": [REPO]})
    async with db.session() as s:
        names = (await s.scalars(select(Repository.full_name))).all()
    assert names == ["o/other"]

    # Deleting the installation cascades to its repos (and their reviews/findings)
    r = await deliver(c, "installation", {"action": "deleted", "installation": INSTALL})
    assert await count(db, Installation) == 0 and await count(db, Repository) == 0


# ---------- the main flow ----------

async def test_pr_opened_is_reviewed_end_to_end(env):
    c, db, gh = env["client"], env["db"], env["github"]
    r = await deliver(c, "pull_request", pr_payload())
    assert r.status_code == 202 and r.json()["status"] == "queued"
    await env["queue"].drain()

    review = await only_review(db)
    assert review.status == "done", review.error
    assert review.github_review_id == 1001
    assert review.llm_calls > 0 and review.duration_ms is not None
    assert review.pr_title == "Add stuff" and review.delivery_id == "d-1"

    # Posted once, on the right commit, with inline comments on real lines
    assert len(gh.posted) == 1
    posted = gh.posted[0]
    assert posted["commit_id"] == SHA_A and posted["event"] == "COMMENT"
    assert len(posted["comments"]) >= 5
    assert all(cm["side"] == "RIGHT" for cm in posted["comments"])

    # Findings stored for the dashboard
    async with db.session() as s:
        cats = set((await s.scalars(select(FindingRow.category))).all())
    assert {"sql-injection", "hardcoded-secret", "command-injection"} <= cats


async def test_duplicate_delivery_is_ignored(env):
    c, gh = env["client"], env["github"]
    first = await deliver(c, "pull_request", pr_payload(), delivery="d-1")
    again = await deliver(c, "pull_request", pr_payload(), delivery="d-1")
    reopened = await deliver(c, "pull_request", pr_payload("reopened"), delivery="d-2")
    await env["queue"].drain()
    assert first.json()["status"] == "queued"
    assert again.json()["status"] == "duplicate" and reopened.json()["status"] == "duplicate"
    assert await count(env["db"], Review) == 1
    assert len(gh.posted) == 1


async def test_new_commit_creates_new_review(env):
    c = env["client"]
    await deliver(c, "pull_request", pr_payload(sha=SHA_A))
    await env["queue"].drain()
    env["github"].head_sha = SHA_B
    r = await deliver(c, "pull_request", pr_payload("synchronize", sha=SHA_B), delivery="d-2")
    await env["queue"].drain()
    assert r.json()["status"] == "queued"
    assert await count(env["db"], Review) == 2
    assert [p["commit_id"] for p in env["github"].posted] == [SHA_A, SHA_B]


async def test_stale_commit_is_superseded(env):
    gh = env["github"]
    gh.head_sha = SHA_B  # someone pushed again before the worker got to SHA_A
    await deliver(env["client"], "pull_request", pr_payload(sha=SHA_A))
    await env["queue"].drain()
    review = await only_review(env["db"])
    assert review.status == "superseded"
    assert gh.posted == []


@pytest.mark.parametrize("payload", [
    pr_payload(draft=True),
    pr_payload("closed"),
    pr_payload("labeled"),
])
async def test_ignored_pr_events(env, payload):
    r = await deliver(env["client"], "pull_request", payload)
    assert r.json()["status"] == "ignored"
    assert await count(env["db"], Review) == 0


async def test_ready_for_review_on_draft_is_reviewed(env):
    r = await deliver(env["client"], "pull_request", pr_payload("ready_for_review", draft=True))
    assert r.json()["status"] == "queued"


async def test_disabled_repo_is_ignored(env):
    await deliver(env["client"], "installation", {"action": "created", "installation": INSTALL,
                                                  "repositories": [REPO]})
    async with env["db"].session() as s:
        repo = (await s.scalars(select(Repository))).one()
        repo.enabled = False
        await s.commit()
    r = await deliver(env["client"], "pull_request", pr_payload())
    assert r.json() == {"status": "ignored", "reason": "repository disabled"}


# ---------- failures and retries ----------

async def test_transient_github_error_is_retried(env):
    env["github"].fail_diff_times = 1
    await deliver(env["client"], "pull_request", pr_payload())
    await env["queue"].drain()
    review = await only_review(env["db"])
    assert review.status == "done" and review.attempts == 2
    assert len(env["github"].posted) == 1


async def test_permanent_error_marks_failed(env):
    env["github"].pr_status = 404
    await deliver(env["client"], "pull_request", pr_payload())
    await env["queue"].drain()
    review = await only_review(env["db"])
    assert review.status == "failed" and "404" in review.error and review.attempts == 1


async def test_too_large_and_docs_only_are_skipped(env):
    env["settings"].max_diff_bytes = 100
    await deliver(env["client"], "pull_request", pr_payload())
    await env["queue"].drain()
    review = await only_review(env["db"])
    assert review.status == "skipped" and "larger" in review.error

    env["settings"].max_diff_bytes = 500_000
    env["github"].diff = (
        "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n"
        "@@ -1 +1,2 @@\n # Title\n+More docs\n"
    )
    env["github"].head_sha = SHA_B
    await deliver(env["client"], "pull_request", pr_payload("synchronize", sha=SHA_B), "d-2")
    await env["queue"].drain()
    async with env["db"].session() as s:
        latest = (await s.scalars(select(Review).order_by(Review.id.desc()))).first()
    assert latest.status == "skipped" and env["github"].posted == []


async def test_rerunning_a_finished_job_does_nothing(env):
    await deliver(env["client"], "pull_request", pr_payload())
    await env["queue"].drain()
    review = await only_review(env["db"])
    assert await run_review_job(env["ctx"], review.id) == "done"
    assert len(env["github"].posted) == 1


async def test_repo_config_file_is_used(env):
    env["github"].config_yaml = "reviewers:\n  security: true\n  style: false\n"
    await deliver(env["client"], "pull_request", pr_payload())
    await env["queue"].drain()
    async with env["db"].session() as s:
        reviewers = set((await s.scalars(select(FindingRow.reviewer))).all())
    assert reviewers == {"security"}


# ---------- GitHub App auth ----------

async def test_app_jwt_and_token_cache(private_key, fake_github):
    auth = GitHubAppAuth("12345", private_key, transport=httpx.MockTransport(fake_github.handler))
    token = auth.app_jwt()
    public = serialization.load_pem_private_key(private_key.encode(), None).public_key()
    claims = jwt.decode(token, public, algorithms=["RS256"])
    assert claims["iss"] == "12345" and claims["exp"] - claims["iat"] <= 600

    assert await auth.installation_token(777) == "ghs_test"
    assert await auth.installation_token(777) == "ghs_test"
    assert fake_github.token_requests == 1  # second call served from cache
    await auth.close()


# ---------- small helpers ----------

def test_build_config_repo_file_overrides_dashboard():
    cfg = build_config({"min_severity": "high", "max_inline_comments": 5}, "min_severity: medium\n")
    assert cfg.min_severity.value == "medium" and cfg.max_inline_comments == 5
    assert build_config(None, ":: not yaml ::").min_severity.value == "low"  # bad file -> defaults


def test_normalize_database_url():
    assert normalize_database_url("postgres://u:p@h/db") == "postgresql+asyncpg://u:p@h/db"
    assert normalize_database_url("postgresql://u:p@h/db") == "postgresql+asyncpg://u:p@h/db"
    assert normalize_database_url("sqlite+aiosqlite:///x.db") == "sqlite+aiosqlite:///x.db"


def test_settings_read_private_key_from_file(tmp_path, monkeypatch, private_key):
    key_file = tmp_path / "app.pem"
    key_file.write_text(private_key)
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", str(key_file))
    monkeypatch.delenv("GITHUB_APP_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("GITHUB_APP_ID", "1")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s")
    s = ServerSettings.from_env()
    assert s.github_private_key.startswith("-----BEGIN") and s.missing_app_settings() == []


# ---------- worker + migrations ----------

async def test_worker_turns_transient_errors_into_arq_retries(monkeypatch):
    from arq.worker import Retry

    from reviewbot.server import worker
    from reviewbot.server.jobs import TransientError

    async def boom(ctx, review_id, attempt=1):
        raise TransientError("502")

    monkeypatch.setattr(worker, "run_review_job", boom)
    with pytest.raises(Retry):
        await worker.review_job({"job_ctx": object(), "job_try": 1}, 1)


def test_migrations_match_models(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from alembic.util.exc import AutogenerateDiffsDetected

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'mig.db'}")
    root = Path(__file__).parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    command.upgrade(cfg, "head")
    try:
        command.check(cfg)  # fails if db.py changed without a new migration
    except AutogenerateDiffsDetected as e:  # pragma: no cover
        pytest.fail(f"Models and migrations differ - run alembic revision --autogenerate: {e}")
    command.downgrade(cfg, "base")
