"""Authenticating as a GitHub App.

A GitHub App never uses a personal token. Instead:
  1. it signs a short-lived JWT (max 10 minutes) with its private key, proving "I am app X"
  2. it trades that JWT for an installation access token (valid 1 hour) that can act on
     the repos of one installation

Installation tokens are cached until shortly before they expire.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

import httpx
import jwt

from ..github_client import GitHubAPIError, api_url


class GitHubAppAuth:
    def __init__(
        self,
        app_id: str,
        private_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.app_id = str(app_id)
        self.private_key = private_key
        self._http = httpx.AsyncClient(
            base_url=api_url(),
            timeout=30.0,
            transport=transport,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "reviewbot",
            },
        )
        self._cache: dict[int, tuple[str, float]] = {}  # installation id -> (token, expires_at)
        self._lock = asyncio.Lock()

    def app_jwt(self) -> str:
        now = int(time.time())
        # iat is set 60s in the past to allow for clock drift; exp must be <= 10 minutes
        payload = {"iat": now - 60, "exp": now + 9 * 60, "iss": self.app_id}
        return jwt.encode(payload, self.private_key, algorithm="RS256")

    async def _get(self, path: str) -> dict | list:
        r = await self._http.get(path, headers={"Authorization": f"Bearer {self.app_jwt()}"})
        if r.status_code >= 400:
            raise GitHubAPIError(r.status_code, f"GitHub API {r.status_code}: {r.text[:300]}")
        return r.json()

    async def app_info(self) -> dict:
        """GET /app - useful to check the App ID and private key are right."""
        return await self._get("/app")

    async def list_installations(self) -> list[dict]:
        return await self._get("/app/installations")

    async def installation_token(self, installation_id: int) -> str:
        async with self._lock:
            cached = self._cache.get(installation_id)
            if cached and cached[1] - time.time() > 5 * 60:
                return cached[0]
            r = await self._http.post(
                f"/app/installations/{installation_id}/access_tokens",
                headers={"Authorization": f"Bearer {self.app_jwt()}"},
            )
            if r.status_code >= 400:
                raise GitHubAPIError(
                    r.status_code, f"Could not get installation token: {r.status_code} {r.text[:300]}"
                )
            data = r.json()
            expires = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")).timestamp()
            self._cache[installation_id] = (data["token"], expires)
            return data["token"]

    async def close(self) -> None:
        await self._http.aclose()
