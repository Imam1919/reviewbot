from pathlib import Path

import pytest

from reviewbot.agents import Analyzer, Summarizer
from reviewbot.config import LLMSettings, ReviewConfig
from reviewbot.llm import LLMError, MockLLM, extract_json
from reviewbot.models import Finding
from reviewbot.pipeline import run_review

SAMPLE = (Path(__file__).parent / "fixtures" / "sample.diff").read_text()


# ---------- Analyzer ----------

def test_analyzer_skips_noise_and_routes():
    a = Analyzer(ReviewConfig()).run(SAMPLE, ["security", "style"])
    kept = {f.path for f in a.files}
    assert kept == {"app/users.py", "app/utils.py", "README.md"}
    assert any("package-lock.json" in s for s in a.skipped)
    assert any("old_module.py" in s and "deleted" in s for s in a.skipped)
    # Docs aren't sent to either reviewer
    assert all(c.path != "README.md" for c in a.routing["security"] + a.routing["style"])
    assert {c.path for c in a.routing["style"]} == {"app/users.py", "app/utils.py"}


def test_analyzer_routes_config_files_to_security_only():
    diff = """diff --git a/config.yml b/config.yml
--- a/config.yml
+++ b/config.yml
@@ -1,1 +1,2 @@
 name: app
+db_password: "supersecret123"
"""
    a = Analyzer(ReviewConfig()).run(diff, ["security", "style"])
    assert len(a.routing["security"]) == 1
    assert a.routing["style"] == []


def test_analyzer_chunks_large_files():
    added = "\n".join(f"+line_{i} = {i}" for i in range(1, 51))
    diff = f"diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n@@ -0,0 +1,50 @@\n{added}\n"
    a = Analyzer(ReviewConfig(max_lines_per_chunk=20)).run(diff, ["style"])
    assert len(a.chunks) == 3
    assert a.chunks[0].line_range == (1, 20)
    assert a.chunks[-1].line_range == (41, 50)
    assert "L1    + line_1 = 1" in a.chunks[0].text


# ---------- Summarizer ----------

def _analysis():
    return Analyzer(ReviewConfig()).run(SAMPLE, ["security", "style"])


def _f(**kw):
    base = {"path": "app/users.py", "line": 6, "title": "Hardcoded secret", "message": "m",
                "category": "hardcoded-secret", "severity": "high", "confidence": 0.8, "reviewer": "security"}
    base.update(kw)
    return Finding(**base)


async def test_summarizer_merges_duplicates_from_two_agents():
    s = Summarizer(MockLLM(LLMSettings()), ReviewConfig())
    findings = [_f(), _f(line=7, reviewer="style", severity="medium")]
    inline, general, stats = s.merge(findings, _analysis())
    assert stats["duplicates_merged"] == 1
    merged = (inline + general)[0]
    assert merged.severity.value == "high"  # keeps the most serious
    assert merged.reviewer == "security+style"


async def test_summarizer_filters_low_signal():
    cfg = ReviewConfig(min_severity="medium", min_confidence=0.6)
    s = Summarizer(MockLLM(LLMSettings()), cfg)
    findings = [_f(), _f(line=2, severity="low", category="x", title="a b"),
                _f(line=4, confidence=0.3, category="y", title="c d")]
    inline, general, stats = s.merge(findings, _analysis())
    assert stats["filtered_low_signal"] == 2
    assert len(inline + general) == 1


async def test_summarizer_moves_bad_line_numbers_to_summary():
    s = Summarizer(MockLLM(LLMSettings()), ReviewConfig())
    inline, general, _ = s.merge([_f(line=999)], _analysis())
    assert inline == [] and len(general) == 1


async def test_summarizer_caps_inline_comments():
    s = Summarizer(MockLLM(LLMSettings()), ReviewConfig(max_inline_comments=1))
    findings = [_f(line=2, category="a", title="one x"), _f(line=12, category="b", title="two y")]
    inline, general, _ = s.merge(findings, _analysis())
    assert len(inline) == 1 and len(general) == 1


# ---------- LLM helpers ----------

def test_extract_json_handles_fences_and_prose():
    assert extract_json('```json\n{"findings": []}\n```') == {"findings": []}
    assert extract_json('Sure! Here you go: {"a": 1} hope that helps') == {"a": 1}
    with pytest.raises(LLMError):
        extract_json("no json here")


def test_finding_normalises_model_output():
    f = Finding(path="a.py", line=1, title="t", message="m", severity="MAJOR", confidence="1.7")
    assert f.severity.value == "high" and f.confidence == 1.0


# ---------- Full pipeline (offline) ----------

async def test_pipeline_finds_planted_bugs():
    run = await run_review(SAMPLE, ReviewConfig(), MockLLM(LLMSettings()))
    cats = {f.category for f in run.result.inline + run.result.general}
    for expected in ("sql-injection", "hardcoded-secret", "command-injection",
                     "code-injection", "performance", "error-handling", "bug-risk"):
        assert expected in cats, f"missed {expected}"
    # Nothing reported for the README (docs are skipped) or the lockfile
    assert all(f.path.startswith("app/") for f in run.result.inline + run.result.general)
    # Every inline comment is on a line GitHub will accept
    lines = {fd.path: fd.commentable_lines() for fd in run.analysis.files}
    assert all(f.line in lines[f.path] for f in run.result.inline)
    assert run.result.stats["llm_calls"] > 0


async def test_single_agent_mode_runs():
    run = await run_review(SAMPLE, ReviewConfig(), MockLLM(LLMSettings()), single=True)
    assert run.mode == "single-agent baseline"
    assert run.result.inline
