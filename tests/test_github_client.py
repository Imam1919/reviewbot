import json

import httpx
import pytest

from reviewbot.github_client import API, GitHubClient, parse_pr_ref
from reviewbot.models import Finding, ReviewResult


def test_parse_pr_ref_formats():
    for value in ("https://github.com/octo/app/pull/42", "octo/app#42",
                  "https://github.com/octo/app/pull/42/files"):
        ref = parse_pr_ref(value)
        assert (ref.owner, ref.repo, ref.number) == ("octo", "app", 42)
    with pytest.raises(ValueError):
        parse_pr_ref("not a pr")


def _client(handler) -> GitHubClient:
    gh = GitHubClient(token="test-token")
    gh._client = httpx.Client(base_url=API, transport=httpx.MockTransport(handler),
                              headers=gh._client.headers)
    return gh


def _result():
    f = Finding(path="app.py", line=3, title="Hardcoded secret", message="m",
                severity="high", reviewer="security", suggestion="use env vars")
    return ReviewResult(summary="s", inline=[f])


def test_post_review_payload():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"html_url": "https://github.com/x"})

    gh = _client(handler)
    out = gh.post_review(parse_pr_ref("octo/app#7"), "abc123", _result(), "body")
    assert out["html_url"]
    assert seen["url"].endswith("/repos/octo/app/pulls/7/reviews")
    assert seen["auth"] == "Bearer test-token"
    body = seen["body"]
    assert body["commit_id"] == "abc123" and body["event"] == "COMMENT"
    c = body["comments"][0]
    assert (c["path"], c["line"], c["side"]) == ("app.py", 3, "RIGHT")
    assert "Hardcoded secret" in c["body"] and "use env vars" in c["body"]


def test_post_review_falls_back_when_github_rejects_a_line():
    calls = []

    def handler(request: httpx.Request):
        payload = json.loads(request.content)
        calls.append(payload)
        if payload["comments"]:
            return httpx.Response(422, json={"message": "line must be part of the diff"})
        return httpx.Response(200, json={"html_url": "ok"})

    gh = _client(handler)
    gh.post_review(parse_pr_ref("octo/app#7"), "abc123", _result(), "body")
    assert len(calls) == 2 and calls[1]["comments"] == []


def test_get_pr_diff_uses_diff_media_type():
    def handler(request: httpx.Request):
        assert request.headers["accept"] == "application/vnd.github.v3.diff"
        return httpx.Response(200, text="diff --git a/x b/x\n")

    assert _client(handler).get_pr_diff(parse_pr_ref("o/r#1")).startswith("diff --git")
