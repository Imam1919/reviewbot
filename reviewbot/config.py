"""Settings from environment variables (.env) and the per-repo .reviewbot.yml file."""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from .models import Severity


def load_dotenv(path: str | Path = ".env") -> None:
    """Tiny .env loader so we don't need another dependency. Real env vars win."""
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


class LLMSettings(BaseModel):
    provider: str = "mock"  # "mock" or "openai_compatible"
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    max_concurrency: int = 2
    temperature: float = 0.1

    @classmethod
    def from_env(cls) -> LLMSettings:
        return cls(
            provider=os.getenv("LLM_PROVIDER", "mock"),
            base_url=os.getenv("LLM_BASE_URL") or None,
            api_key=os.getenv("LLM_API_KEY") or None,
            model=os.getenv("LLM_MODEL") or None,
            max_concurrency=int(os.getenv("LLM_MAX_CONCURRENCY", "2")),
        )


class ReviewConfig(BaseModel):
    reviewers: dict[str, bool] = Field(default_factory=lambda: {"security": True, "style": True})
    min_severity: Severity = Severity.low
    min_confidence: float = 0.5
    max_inline_comments: int = 15
    ignore: list[str] = Field(
        default_factory=lambda: ["*.lock", "package-lock.json", "poetry.lock", "*.min.js"]
    )
    max_lines_per_chunk: int = 300

    @classmethod
    def load(cls, path: str | Path | None = None) -> ReviewConfig:
        p = Path(path) if path else Path(".reviewbot.yml")
        if not p.is_file():
            return cls()
        data = yaml.safe_load(p.read_text()) or {}
        return cls(**data)

    @classmethod
    def from_yaml_text(cls, text: str) -> ReviewConfig:
        return cls(**(yaml.safe_load(text) or {}))
