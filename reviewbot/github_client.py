"""Small GitHub REST client: fetch a PR's diff and post a review with inline comments."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

import httpx

from .models import ReviewResult

API = "https://api.github.com"


def api_url() -> str:
    """GITHUB_API_URL lets you point at GitHub Enterprise Server or a local fake for testing."""
    return os.getenv("GITHUB_API_URL", API).rstrip("/")

PR_URL_RE = re.compile(r"github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)")
PR_SHORT_RE = re.compile(r"^([^/\s]+)/([^/#\s]+)#(\d+)$")


class GitHubAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code

    @property
    def is_transient(self) -> bool:
        """Worth retrying: GitHub hiccups and secondary rate limits."""
        return self.status_code >= 500 or self.status_code == 429


@dataclass
class PRRef:
    owner: str
    repo: str
    number: int

    def __str__(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"


def parse_pr_ref(value: str) -> PRRef:
    """Accept 'https://github.com/owner/repo/pull/12' or 'owner/repo#12'."""
    m = PR_URL_RE.search(value) or PR_SHORT_RE.match(value.strip())
    if not m:
        raise ValueError(f"Not a PR reference: {value!r}. Use a PR URL or owner/repo#123.")
    return PRRef(m.group(1), m.group(2), int(m.group(3)))


class GitHubClient:
    def __init__(
        self,
        token: str | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ):
        token = token or os.getenv("GITHUB_TOKEN")
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "reviewbot",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.has_token = bool(token)
        self._client = httpx.Client(
            base_url=api_url(), headers=headers, timeout=timeout, transport=transport
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _check(self, r: httpx.Response) -> httpx.Response:
        if r.status_code >= 400:
            hint = ""
            if r.status_code in (401, 403, 404) and not self.has_token:
                hint = " (set GITHUB_TOKEN for private repos and higher rate limits)"
            raise GitHubAPIError(r.status_code, f"GitHub API {r.status_code}: {r.text[:300]}{hint}")
        return r

    def get_pr(self, pr: PRRef) -> dict:
        return self._check(self._client.get(f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}")).json()

    def get_pr_diff(self, pr: PRRef) -> str:
        r = self._client.get(
            f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}",
            headers={"Accept": "application/vnd.github.v3.diff"},
        )
        return self._check(r).text

    def get_file(self, pr: PRRef, path: str, ref: str) -> str | None:
        """Fetch a file's raw content at a ref (e.g. to read .reviewbot.yml from the PR branch)."""
        r = self._client.get(
            f"/repos/{pr.owner}/{pr.repo}/contents/{path}",
            params={"ref": ref},
            headers={"Accept": "application/vnd.github.raw+json"},
        )
        if r.status_code == 404:
            return None
        return self._check(r).text

    def post_review(self, pr: PRRef, commit_sha: str, result: ReviewResult, body: str) -> dict:
        """Post one review: a summary body plus inline comments on exact lines."""
        comments = [
            {
                "path": f.path,
                "line": f.line,
                "side": "RIGHT",
                "body": format_inline_comment(f),
            }
            for f in result.inline
        ]
        payload = {"commit_id": commit_sha, "body": body, "event": "COMMENT", "comments": comments}
        r = self._client.post(f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/reviews", json=payload)
        if r.status_code == 422 and comments:
            # A comment pointed at a line GitHub won't accept. Fall back to summary-only
            # so the review still lands, and list the findings in the body instead.
            payload["comments"] = []
            payload["body"] = body + "\n\n_(Inline comments could not be attached; see list above.)_"
            r = self._client.post(
                f"/repos/{pr.owner}/{pr.repo}/pulls/{pr.number}/reviews", json=payload
            )
        return self._check(r).json()


SEVERITY_EMOJI = {"critical": "🛑", "high": "🔴", "medium": "🟠", "low": "🔵"}


def format_inline_comment(f) -> str:
    sev = f.severity.value
    text = f"{SEVERITY_EMOJI.get(sev, '')} **{sev.upper()} · {f.title}** _({f.reviewer})_\n\n{f.message}"
    if f.suggestion:
        text += f"\n\n**Suggested fix:**\n{f.suggestion}"
    return text
