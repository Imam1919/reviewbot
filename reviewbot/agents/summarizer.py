"""Agent 4 - Summarizer.

Merges every reviewer's findings into one review a human wants to read:
  1. filter out low-severity / low-confidence noise (per .reviewbot.yml)
  2. de-duplicate findings that point at the same problem
  3. rank by severity, then confidence
  4. keep only findings on lines GitHub can comment on as inline comments; the rest go
     in the summary, so a review never fails because of a bad line number
  5. ask the LLM for a short human-friendly overview (with a template fallback)
"""

from __future__ import annotations

import logging
from collections import Counter

from ..config import ReviewConfig
from ..llm import LLMClient
from ..models import AnalysisResult, Finding, ReviewResult, Severity

log = logging.getLogger(__name__)

SUMMARY_SYSTEM = """You write the top comment of an automated code review.
Given the findings, write 2-4 plain sentences: the overall risk of the PR and what the
author should fix first. No headings, no bullet lists, no greeting. Don't invent findings."""


def _same_issue(a: Finding, b: Finding) -> bool:
    if a.path != b.path or abs(a.line - b.line) > 2:
        return False
    if a.category == b.category:
        return True
    ta, tb = set(a.title.lower().split()), set(b.title.lower().split())
    return len(ta & tb) >= max(2, min(len(ta), len(tb)) // 2)


class Summarizer:
    name = "summarizer"

    def __init__(self, llm: LLMClient, config: ReviewConfig):
        self.llm = llm
        self.config = config

    def merge(self, findings: list[Finding], analysis: AnalysisResult) -> tuple[list, list, dict]:
        cfg = self.config
        raw_count = len(findings)
        kept = [
            f
            for f in findings
            if f.severity.rank >= cfg.min_severity.rank and f.confidence >= cfg.min_confidence
        ]
        filtered_out = raw_count - len(kept)

        # Highest severity first so the "winner" of a duplicate group is the most serious one
        kept.sort(key=lambda f: (-f.severity.rank, -f.confidence))
        unique: list[Finding] = []
        for f in kept:
            dup = next((u for u in unique if _same_issue(u, f)), None)
            if dup is None:
                unique.append(f.model_copy())
            elif f.reviewer not in dup.reviewer.split("+"):
                dup.reviewer = f"{dup.reviewer}+{f.reviewer}"  # flagged by several agents
                dup.confidence = min(1.0, max(dup.confidence, f.confidence) + 0.1)

        commentable = {fd.path: fd.commentable_lines() for fd in analysis.files}
        inline, general = [], []
        for f in unique:
            if f.line in commentable.get(f.path, set()) and len(inline) < cfg.max_inline_comments:
                inline.append(f)
            else:
                general.append(f)

        stats = {
            "raw_findings": raw_count,
            "filtered_low_signal": filtered_out,
            "duplicates_merged": len(kept) - len(unique),
            "final_findings": len(unique),
            "by_severity": dict(Counter(f.severity.value for f in unique)),
        }
        return inline, general, stats

    def _template_summary(self, findings: list[Finding], analysis: AnalysisResult) -> str:
        if not findings:
            return (
                f"Reviewed {len(analysis.files)} file(s) and found no issues worth flagging."
            )
        top = findings[0]
        worst = top.severity.value
        return (
            f"Reviewed {len(analysis.files)} file(s) and found {len(findings)} issue(s); "
            f"the most serious is **{worst}**: {top.title} in `{top.path}` (line {top.line}). "
            "Fix critical and high items before merging."
        )

    async def run(self, findings: list[Finding], analysis: AnalysisResult) -> ReviewResult:
        inline, general, stats = self.merge(findings, analysis)
        everything = sorted(inline + general, key=lambda f: (-f.severity.rank, -f.confidence))

        summary = ""
        if everything:
            listing = "\n".join(
                f"- [{f.severity.value}] {f.title} ({f.path}:{f.line}) - {f.message}"
                for f in everything[:30]
            )
            try:
                summary = await self.llm.chat_text(SUMMARY_SYSTEM, listing, role=self.name)
            except Exception as e:  # noqa: BLE001 - summary is nice-to-have; never fail the review for it
                log.warning("Summary generation failed: %s", e)
        if not summary:
            summary = self._template_summary(everything, analysis)

        return ReviewResult(summary=summary, inline=inline, general=general, stats=stats)


def render_markdown(result: ReviewResult, analysis: AnalysisResult, mode: str) -> str:
    """The body of the GitHub review (and the --markdown output)."""
    sev = result.stats.get("by_severity", {})
    order = [s.value for s in sorted(Severity, key=lambda s: -s.rank)]
    counts = " · ".join(f"{s}: {sev[s]}" for s in order if sev.get(s)) or "no issues"
    lines = [
        "## 🤖 reviewbot",
        "",
        result.summary,
        "",
        f"**Findings:** {counts}  ",
        f"**Files reviewed:** {len(analysis.files)} · **mode:** {mode}",
    ]
    if result.general:
        lines += ["", "### Other findings", ""]
        for f in result.general:
            lines.append(f"- **[{f.severity.value}] {f.title}** `{f.path}:{f.line}` - {f.message}")
    if analysis.skipped:
        lines += ["", "<details><summary>Skipped files</summary>", ""]
        lines += [f"- {s}" for s in analysis.skipped]
        lines += ["", "</details>"]
    return "\n".join(lines)
