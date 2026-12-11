"""Agents 2 and 3 - specialist reviewers (plus a single-agent baseline for evaluation).

Each reviewer sees only the chunks the Analyzer routed to it, reviews them concurrently,
and returns structured findings. Prompts live here so they're easy to tune.
"""

from __future__ import annotations

import asyncio
import logging

from pydantic import ValidationError

from ..llm import LLMClient
from ..models import Chunk, Finding

log = logging.getLogger(__name__)

OUTPUT_RULES = """
How to read the diff:
- Lines look like "L42 + code" (added), "L43   code" (unchanged context) or "      - code" (removed).
- The number after L is the line number in the NEW file.

Rules:
- Only report problems in ADDED lines (marked "+"). Use that line's L-number as "line".
- Report real problems only. No praise, no restating what the code does, no nitpicks
  a linter would auto-fix. If nothing is wrong, return an empty list.
- confidence is 0.0-1.0: how sure you are this is a real problem in this code.
- Keep "message" to 1-3 sentences. "suggestion" is a concrete fix (code is welcome).

Reply with ONLY this JSON, nothing else:
{"findings": [{"line": 42, "severity": "low|medium|high|critical", "category": "short-slug",
  "title": "short title", "message": "...", "suggestion": "... or null", "confidence": 0.8}]}
"""


class ReviewerAgent:
    name = "reviewer"
    system_prompt = ""

    def __init__(self, llm: LLMClient):
        self.llm = llm

    def build_user_prompt(self, chunk: Chunk) -> str:
        return (
            f"FILE: {chunk.path}\nLANGUAGE: {chunk.language}\n\n"
            f"DIFF:\n{chunk.text}\n"
        )

    async def review_chunk(self, chunk: Chunk) -> list[Finding]:
        try:
            data = await self.llm.chat_json(
                self.system_prompt + OUTPUT_RULES, self.build_user_prompt(chunk), role=self.name
            )
        except Exception as e:  # noqa: BLE001 - one bad chunk shouldn't sink the whole review
            log.warning("%s failed on %s: %s", self.name, chunk.path, e)
            self.llm.usage.failures += 1
            return []

        findings = []
        for raw in data.get("findings", []) or []:
            if not isinstance(raw, dict):
                continue
            raw = {**raw, "path": chunk.path, "reviewer": self.name}
            try:
                findings.append(Finding(**raw))
            except ValidationError as e:
                log.debug("Dropping malformed finding from %s: %s", self.name, e)
        return findings

    async def run(self, chunks: list[Chunk]) -> list[Finding]:
        results = await asyncio.gather(*(self.review_chunk(c) for c in chunks))
        return [f for batch in results for f in batch]


class SecurityReviewer(ReviewerAgent):
    name = "security"
    system_prompt = """You are a senior application security engineer reviewing a pull request.
Focus ONLY on security:
- injection (SQL, command, template, path traversal, XSS)
- hardcoded secrets, keys, tokens, passwords
- missing or broken authentication / authorization checks
- unsafe deserialization, eval/exec, insecure crypto or randomness
- sensitive data in logs, disabled TLS verification, overly permissive CORS
- SSRF and unvalidated redirects
Ignore style and performance; another reviewer handles those.
"""


class StyleReviewer(ReviewerAgent):
    name = "style"
    system_prompt = """You are a senior software engineer reviewing a pull request.
Focus ONLY on correctness, performance and maintainability:
- bugs and edge cases (off-by-one, None/null handling, wrong conditions)
- performance (N+1 queries, work inside loops that could be done once, needless copies)
- error handling (swallowed exceptions, missing cleanup)
- readability (unclear names, overly complex functions, duplicated logic)
- missing tests for new behaviour
Ignore security; another reviewer handles that.
"""


class GeneralistReviewer(ReviewerAgent):
    """Single-agent baseline: one prompt covers everything. Used to measure whether the
    multi-agent team actually does better (run with --single)."""

    name = "generalist"
    system_prompt = """You are a senior software engineer reviewing a pull request.
Report security problems, bugs, performance issues and maintainability problems.
"""


REVIEWERS = {"security": SecurityReviewer, "style": StyleReviewer}
