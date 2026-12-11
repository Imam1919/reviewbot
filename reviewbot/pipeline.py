"""Orchestration: Analyzer -> reviewers in parallel -> Summarizer."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from .agents import Analyzer, GeneralistReviewer, Summarizer
from .agents.reviewers import REVIEWERS
from .config import ReviewConfig
from .llm import LLMClient
from .models import AnalysisResult, Finding, ReviewResult


@dataclass
class PipelineRun:
    result: ReviewResult
    analysis: AnalysisResult
    mode: str
    timings: dict = field(default_factory=dict)
    raw_findings: list[Finding] = field(default_factory=list)


async def run_review(
    diff_text: str, config: ReviewConfig, llm: LLMClient, single: bool = False
) -> PipelineRun:
    timings: dict[str, float] = {}
    t0 = time.perf_counter()

    if single:
        mode = "single-agent baseline"
        agents = [GeneralistReviewer(llm)]
    else:
        mode = "multi-agent"
        agents = [cls(llm) for name, cls in REVIEWERS.items() if config.reviewers.get(name, True)]

    # 1. Analyzer
    analysis = Analyzer(config).run(diff_text, [a.name for a in agents])
    timings["analyzer"] = time.perf_counter() - t0

    # 2. Reviewers run at the same time (each also reviews its chunks concurrently;
    #    the LLM client's semaphore keeps us under the provider's rate limit)
    async def timed(agent):
        start = time.perf_counter()
        out = await agent.run(analysis.routing.get(agent.name, []))
        timings[agent.name] = time.perf_counter() - start
        return out

    t1 = time.perf_counter()
    batches = await asyncio.gather(*(timed(a) for a in agents))
    timings["reviewers_wall_clock"] = time.perf_counter() - t1
    findings = [f for batch in batches for f in batch]

    # 3. Summarizer
    t2 = time.perf_counter()
    result = await Summarizer(llm, config).run(findings, analysis)
    timings["summarizer"] = time.perf_counter() - t2
    timings["total"] = time.perf_counter() - t0

    result.stats["llm_calls"] = llm.usage.calls
    result.stats["llm_failures"] = llm.usage.failures
    result.stats["tokens"] = llm.usage.prompt_tokens + llm.usage.completion_tokens
    result.stats["tokens_by_agent"] = llm.usage.by_role
    return PipelineRun(result=result, analysis=analysis, mode=mode, timings=timings,
                       raw_findings=findings)
