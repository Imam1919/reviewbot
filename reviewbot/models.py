"""Data shapes passed between the agents."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field, field_validator


class Severity(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"

    @property
    def rank(self) -> int:
        return ["low", "medium", "high", "critical"].index(self.value)


class DiffLine(BaseModel):
    kind: str  # "+" added, "-" removed, " " context
    text: str
    new_lineno: int | None = None  # line number in the new file (None for removed lines)
    old_lineno: int | None = None


class Hunk(BaseModel):
    header: str
    lines: list[DiffLine] = Field(default_factory=list)


class FileDiff(BaseModel):
    path: str
    old_path: str | None = None
    status: str = "modified"  # added | modified | deleted | renamed
    hunks: list[Hunk] = Field(default_factory=list)

    @property
    def added_count(self) -> int:
        return sum(1 for h in self.hunks for ln in h.lines if ln.kind == "+")

    def commentable_lines(self) -> set[int]:
        """New-file line numbers GitHub lets us comment on (added or context lines)."""
        return {
            ln.new_lineno
            for h in self.hunks
            for ln in h.lines
            if ln.new_lineno is not None and ln.kind in {"+", " "}
        }


class Chunk(BaseModel):
    """A piece of one file's diff, sized for a single LLM call."""

    path: str
    language: str
    text: str  # diff rendered with new-file line numbers, e.g. "L42 + foo()"
    line_range: tuple[int, int]


class Finding(BaseModel):
    reviewer: str = ""
    path: str
    line: int
    severity: Severity = Severity.medium
    category: str = "general"
    title: str
    message: str
    suggestion: str | None = None
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)

    @field_validator("severity", mode="before")
    @classmethod
    def _normalise_severity(cls, v):
        if isinstance(v, str):
            v = v.strip().lower()
            aliases = {"info": "low", "minor": "low", "major": "high", "blocker": "critical"}
            v = aliases.get(v, v)
            if v not in {"low", "medium", "high", "critical"}:
                v = "medium"
        return v

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamp_confidence(cls, v):
        try:
            return max(0.0, min(1.0, float(v)))
        except (TypeError, ValueError):
            return 0.5


class AnalysisResult(BaseModel):
    files: list[FileDiff]
    skipped: list[str] = Field(default_factory=list)
    chunks: list[Chunk] = Field(default_factory=list)
    # reviewer name -> chunks that reviewer should look at
    routing: dict[str, list[Chunk]] = Field(default_factory=dict)


class ReviewResult(BaseModel):
    summary: str
    inline: list[Finding] = Field(default_factory=list)  # posted on exact lines
    general: list[Finding] = Field(default_factory=list)  # listed in the summary only
    stats: dict = Field(default_factory=dict)
