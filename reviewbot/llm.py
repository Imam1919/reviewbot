"""LLM access behind one small interface.

Any OpenAI-compatible endpoint works (Ollama, Groq, Gemini, OpenAI, ...), so switching
provider is a config change. `MockLLM` runs fully offline using pattern rules, which is
handy for tests, demos and building the rest of the app before you pick a model.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field

from .config import LLMSettings


class LLMError(RuntimeError):
    pass


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    failures: int = 0
    by_role: dict = field(default_factory=dict)

    def add(self, role: str, prompt: int, completion: int) -> None:
        self.calls += 1
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        r = self.by_role.setdefault(role, {"calls": 0, "tokens": 0})
        r["calls"] += 1
        r["tokens"] += prompt + completion


def extract_json(text: str) -> dict:
    """Models sometimes wrap JSON in prose or ```json fences. Pull out the object."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass
    raise LLMError(f"Model did not return valid JSON: {text[:200]!r}")


class LLMClient:
    """Base interface. `role` is the agent name, used for usage stats (and by MockLLM)."""

    def __init__(self, settings: LLMSettings):
        self.settings = settings
        self.usage = Usage()
        self._sem = asyncio.Semaphore(max(1, settings.max_concurrency))

    async def chat_json(self, system: str, user: str, role: str) -> dict:
        async with self._sem:
            return await self._chat_json(system, user, role)

    async def chat_text(self, system: str, user: str, role: str) -> str:
        async with self._sem:
            return await self._chat_text(system, user, role)

    async def _chat_json(self, system: str, user: str, role: str) -> dict:  # pragma: no cover
        raise NotImplementedError

    async def _chat_text(self, system: str, user: str, role: str) -> str:  # pragma: no cover
        raise NotImplementedError

    @property
    def label(self) -> str:
        return self.settings.provider


class OpenAICompatibleLLM(LLMClient):
    def __init__(self, settings: LLMSettings):
        super().__init__(settings)
        if not settings.base_url or not settings.model:
            raise LLMError("Set LLM_BASE_URL and LLM_MODEL (see .env.example).")
        from openai import AsyncOpenAI

        # max_retries gives exponential backoff on 429 rate limits and 5xx errors
        self._client = AsyncOpenAI(
            base_url=settings.base_url, api_key=settings.api_key or "none", max_retries=4
        )

    @property
    def label(self) -> str:
        return f"{self.settings.model} @ {self.settings.base_url}"

    async def _complete(self, system: str, user: str, role: str) -> str:
        resp = await self._client.chat.completions.create(
            model=self.settings.model,
            temperature=self.settings.temperature,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        )
        if resp.usage:
            self.usage.add(role, resp.usage.prompt_tokens or 0, resp.usage.completion_tokens or 0)
        else:
            self.usage.add(role, 0, 0)
        return resp.choices[0].message.content or ""

    async def _chat_json(self, system: str, user: str, role: str) -> dict:
        text = await self._complete(system, user, role)
        try:
            return extract_json(text)
        except LLMError:
            # One repair attempt: show the model its output and ask for JSON only.
            self.usage.failures += 1
            repair = (
                user
                + "\n\nYour previous reply was not valid JSON:\n"
                + text[:2000]
                + "\n\nReply again with ONLY the JSON object, no other text."
            )
            return extract_json(await self._complete(system, repair, role))

    async def _chat_text(self, system: str, user: str, role: str) -> str:
        return (await self._complete(system, user, role)).strip()


# --------------------------------------------------------------------------------------
# Offline mock
# --------------------------------------------------------------------------------------

_LINE_RE = re.compile(r"^L(\d+)\s+\+ (.*)$")
_FILE_RE = re.compile(r"^FILE: (.+)$", re.MULTILINE)

# (pattern, severity, category, title, message, suggestion)
_SECURITY_RULES = [
    (
        r"(execute|raw|query)\(\s*f[\"']|(execute|query)\(.*(\+|%)\s*\w",
        "critical",
        "sql-injection",
        "Possible SQL injection",
        "User-controlled values appear to be built into a SQL string. An attacker could change the query.",
        "Use parameterised queries, e.g. cursor.execute('... WHERE id = %s', (user_id,)).",
    ),
    (
        r"(api[_-]?key|secret|password|token)\s*=\s*[\"'][^\"']{6,}[\"']",
        "high",
        "hardcoded-secret",
        "Hardcoded secret",
        "A credential is written directly in the code, so anyone with repo access can read it.",
        "Load it from an environment variable or a secrets manager and rotate the leaked value.",
    ),
    (
        r"\beval\(|\bexec\(",
        "high",
        "code-injection",
        "Use of eval/exec",
        "eval/exec runs arbitrary code. If any part of the input comes from a user, this is remote code execution.",
        "Parse the input explicitly (e.g. json.loads or ast.literal_eval) instead.",
    ),
    (
        r"subprocess\.\w+\(.*shell\s*=\s*True|os\.system\(",
        "high",
        "command-injection",
        "Shell command built from input",
        "Running commands through a shell lets special characters in input run extra commands.",
        "Pass an argument list to subprocess.run without shell=True.",
    ),
    (
        r"pickle\.loads?\(|yaml\.load\((?!.*Loader=yaml\.SafeLoader)",
        "high",
        "unsafe-deserialization",
        "Unsafe deserialization",
        "Deserializing untrusted data with pickle or yaml.load can execute code.",
        "Use json, or yaml.safe_load.",
    ),
    (
        r"verify\s*=\s*False",
        "medium",
        "tls",
        "TLS verification disabled",
        "Turning off certificate checks allows man-in-the-middle attacks.",
        "Remove verify=False, or point verify at the right CA bundle.",
    ),
]

_STYLE_RULES = [
    (
        r"^\s*for .+ in .+:\s*$",
        None,  # needs a follow-up check, see below
        "performance",
        "Query inside a loop (N+1)",
        "A database or network call runs once per loop iteration, which gets slow as data grows.",
        "Fetch everything in one query before the loop (e.g. WHERE id IN (...)) or use a join.",
    ),
    (
        r"except\s*:\s*$|except Exception\s*:\s*pass",
        "medium",
        "error-handling",
        "Error silently swallowed",
        "A bare or empty except hides real failures and makes bugs hard to find.",
        "Catch the specific exception and log or re-raise it.",
    ),
    (
        r"^\s*print\(",
        "low",
        "logging",
        "print() left in code",
        "Debug prints end up in production output.",
        "Use the logging module, or remove it.",
    ),
    (
        r"#\s*(TODO|FIXME|HACK)\b",
        "low",
        "maintainability",
        "Unresolved TODO",
        "This change adds a TODO/FIXME. Consider an issue so it isn't forgotten.",
        None,
    ),
    (
        r"def \w+\(.*=\s*(\[\]|\{\})",
        "medium",
        "bug-risk",
        "Mutable default argument",
        "Default lists/dicts are shared between calls, so changes leak from one call to the next.",
        "Default to None and create the list/dict inside the function.",
    ),
]

_QUERY_CALL = re.compile(r"\.(execute|query|get|filter|find|fetch\w*|objects\.)|requests\.\w+\(")


class MockLLM(LLMClient):
    """Pattern-based stand-in for a real model. Same inputs and outputs as the real thing."""

    async def _chat_json(self, system: str, user: str, role: str) -> dict:
        await asyncio.sleep(0)  # behave like an async call
        self.usage.add(role, len(user) // 4, 50)
        path_m = _FILE_RE.search(user)
        path = path_m.group(1).strip() if path_m else "unknown"
        added = [
            (int(m.group(1)), m.group(2))
            for m in (_LINE_RE.match(ln) for ln in user.splitlines())
            if m
        ]
        if role in ("security", "style"):
            rules = _SECURITY_RULES if role == "security" else _STYLE_RULES
            return {"findings": self._apply(rules, added, path)}
        if role == "generalist":
            return {
                "findings": self._apply(_SECURITY_RULES, added, path)
                + self._apply(_STYLE_RULES, added, path)
            }
        return {"findings": []}

    def _apply(self, rules, added, path) -> list[dict]:
        findings = []
        for idx, (lineno, code) in enumerate(added):
            for pattern, sev, cat, title, msg, fix in rules:
                if not re.search(pattern, code, re.IGNORECASE):
                    continue
                if cat == "performance":
                    # Only flag a loop if a query/HTTP call appears in the next few lines
                    body = [c for _, c in added[idx + 1 : idx + 5]]
                    if not any(_QUERY_CALL.search(c) for c in body):
                        continue
                    sev = "medium"
                findings.append(
                    {
                        "path": path,
                        "line": lineno,
                        "severity": sev,
                        "category": cat,
                        "title": title,
                        "message": msg,
                        "suggestion": fix,
                        "confidence": 0.8,
                    }
                )
        return findings

    async def _chat_text(self, system: str, user: str, role: str) -> str:
        self.usage.add(role, len(user) // 4, 40)
        return ""  # the summarizer falls back to its template summary


def make_llm(settings: LLMSettings) -> LLMClient:
    if settings.provider == "mock":
        return MockLLM(settings)
    if settings.provider in ("openai_compatible", "openai", "ollama", "groq", "gemini"):
        return OpenAICompatibleLLM(settings)
    raise LLMError(f"Unknown LLM_PROVIDER {settings.provider!r}. Use 'mock' or 'openai_compatible'.")
