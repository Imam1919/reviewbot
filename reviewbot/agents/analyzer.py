"""Agent 1 - Analyzer.

Turns a raw diff into review-ready work:
  * drops noise (lockfiles, generated files, deletions, binaries)
  * splits big files into chunks that fit in one LLM call
  * renders each chunk with real line numbers so reviewers can point at exact lines
  * routes each chunk to the reviewers that should see it

It's deterministic on purpose: cheap, fast and testable. A good later upgrade is an
LLM step that also writes a one-line "intent" of the PR to give reviewers context.
"""

from __future__ import annotations

from fnmatch import fnmatch
from pathlib import PurePosixPath

from ..config import ReviewConfig
from ..diff_parser import parse_diff, render_with_line_numbers
from ..models import AnalysisResult, Chunk, DiffLine, FileDiff

LANGUAGES = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript", ".ts": "typescript",
    ".tsx": "typescript", ".go": "go", ".java": "java", ".rb": "ruby", ".php": "php",
    ".rs": "rust", ".cs": "csharp", ".cpp": "cpp", ".c": "c", ".kt": "kotlin",
    ".swift": "swift", ".sql": "sql", ".sh": "shell", ".html": "html", ".css": "css",
    ".yml": "yaml", ".yaml": "yaml", ".json": "json", ".toml": "toml", ".md": "markdown",
    ".tf": "terraform",
}
CONFIG_LANGS = {"yaml", "json", "toml", "terraform", "dockerfile", "env"}
DOC_LANGS = {"markdown", "text"}


def detect_language(path: str) -> str:
    p = PurePosixPath(path)
    if p.name == "Dockerfile":
        return "dockerfile"
    if p.name.startswith(".env"):
        return "env"
    return LANGUAGES.get(p.suffix.lower(), "text")


class Analyzer:
    name = "analyzer"

    def __init__(self, config: ReviewConfig):
        self.config = config

    def _ignored(self, path: str) -> bool:
        name = PurePosixPath(path).name
        return any(fnmatch(path, pat) or fnmatch(name, pat) for pat in self.config.ignore)

    def _chunk_file(self, f: FileDiff) -> list[Chunk]:
        """Group whole hunks into chunks; split a single huge hunk by lines."""
        lang = detect_language(f.path)
        limit = self.config.max_lines_per_chunk

        # Each group is a list of "segments" (runs of consecutive diff lines).
        groups: list[list[list[DiffLine]]] = []
        current: list[list[DiffLine]] = []
        size = 0
        for hunk in f.hunks:
            lines = hunk.lines
            if len(lines) > limit:
                if current:
                    groups.append(current)
                    current, size = [], 0
                groups.extend([lines[i : i + limit]] for i in range(0, len(lines), limit))
                continue
            if current and size + len(lines) > limit:
                groups.append(current)
                current, size = [], 0
            current.append(lines)
            size += len(lines)
        if current:
            groups.append(current)

        chunks = []
        for segments in groups:
            all_lines = [ln for seg in segments for ln in seg]
            if not any(ln.kind == "+" for ln in all_lines):
                continue  # nothing added -> nothing to review
            nums = [ln.new_lineno for ln in all_lines if ln.new_lineno is not None]
            body = "\n      ...\n".join(render_with_line_numbers(seg) for seg in segments)
            chunks.append(
                Chunk(
                    path=f.path,
                    language=lang,
                    text=body,
                    line_range=(min(nums) if nums else 0, max(nums) if nums else 0),
                )
            )
        return chunks

    def run(self, diff_text: str, enabled_reviewers: list[str]) -> AnalysisResult:
        files = parse_diff(diff_text)
        kept, skipped = [], []
        for f in files:
            if f.status == "deleted":
                skipped.append(f"{f.path} (deleted)")
            elif not f.hunks:
                skipped.append(f"{f.path} (binary or no text changes)")
            elif self._ignored(f.path):
                skipped.append(f"{f.path} (ignored by config)")
            else:
                kept.append(f)

        chunks = [c for f in kept for c in self._chunk_file(f)]

        routing: dict[str, list[Chunk]] = {name: [] for name in enabled_reviewers}
        for c in chunks:
            for name in enabled_reviewers:
                if name == "security" and c.language not in DOC_LANGS:
                    routing[name].append(c)  # code AND config files (leaked secrets live there)
                elif name == "style" and c.language not in DOC_LANGS | CONFIG_LANGS:
                    routing[name].append(c)  # code only
                elif name == "generalist" and c.language not in DOC_LANGS:
                    routing[name].append(c)

        return AnalysisResult(files=kept, skipped=skipped, chunks=chunks, routing=routing)
