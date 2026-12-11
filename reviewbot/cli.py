"""Command line interface.

  reviewbot review https://github.com/owner/repo/pull/12      # review a PR, print results
  reviewbot review owner/repo#12 --post                       # ...and post it on the PR
  reviewbot review --diff-file my.diff                        # review a local diff file
  git diff main | reviewbot review --diff-file -              # review your branch before a PR
  reviewbot review owner/repo#12 --single                     # single-agent baseline
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from .agents.summarizer import render_markdown
from .config import LLMSettings, ReviewConfig, load_dotenv
from .github_client import GitHubClient, parse_pr_ref
from .llm import LLMError, make_llm
from .pipeline import PipelineRun, run_review

console = Console()
SEV_STYLE = {"critical": "bold white on red", "high": "bold red", "medium": "yellow", "low": "cyan"}


def print_run(run: PipelineRun, llm_label: str) -> None:
    r, a = run.result, run.analysis
    console.print(
        Panel.fit(
            f"[bold]mode[/] {run.mode}   [bold]model[/] {llm_label}\n"
            f"[bold]files[/] {len(a.files)} reviewed, {len(a.skipped)} skipped   "
            f"[bold]chunks[/] {len(a.chunks)}",
            title="reviewbot",
        )
    )
    console.print(f"\n{r.summary}\n")

    findings = r.inline + r.general
    if findings:
        t = Table(show_lines=False, header_style="bold")
        t.add_column("Severity")
        t.add_column("Where")
        t.add_column("Issue")
        t.add_column("Agent", style="dim")
        for f in findings:
            sev = f.severity.value
            where = f"{f.path}:{f.line}" + ("" if f in r.inline else " [dim](summary)[/]")
            t.add_row(f"[{SEV_STYLE[sev]}]{sev}[/]", where, f"[bold]{f.title}[/]\n{f.message}",
                      f.reviewer)
        console.print(t)

    s = r.stats
    tm = run.timings
    console.print(
        f"\n[dim]raw findings {s['raw_findings']} → filtered {s['filtered_low_signal']}, "
        f"merged {s['duplicates_merged']} duplicates → {s['final_findings']} final · "
        f"LLM calls {s['llm_calls']} ({s['llm_failures']} failed) · tokens ~{s['tokens']} · "
        f"{tm['total']:.1f}s[/]"
    )


async def _review(args) -> int:
    load_dotenv()
    settings = LLMSettings.from_env()
    if args.provider:
        settings.provider = args.provider
    try:
        llm = make_llm(settings)
    except LLMError as e:
        console.print(f"[red]{e}[/]")
        return 2

    pr = None
    head_sha = None
    gh = None
    config_text = None

    if args.diff_file:
        diff_text = sys.stdin.read() if args.diff_file == "-" else Path(args.diff_file).read_text()
    elif args.pr:
        pr = parse_pr_ref(args.pr)
        gh = GitHubClient()
        with console.status(f"Fetching {pr} from GitHub..."):
            info = gh.get_pr(pr)
            head_sha = info["head"]["sha"]
            diff_text = gh.get_pr_diff(pr)
            if not args.config:
                config_text = gh.get_file(pr, ".reviewbot.yml", head_sha)
        console.print(f"[bold]{info['title']}[/] [dim]by {info['user']['login']}[/]")
    else:
        console.print("[red]Give a PR (URL or owner/repo#123) or --diff-file.[/]")
        return 2

    if args.config:
        config = ReviewConfig.load(args.config)
    elif config_text:
        config = ReviewConfig.from_yaml_text(config_text)
    else:
        config = ReviewConfig.load()  # ./.reviewbot.yml if present, else defaults

    if not diff_text.strip():
        console.print("[yellow]The diff is empty - nothing to review.[/]")
        return 0

    with console.status("Agents reviewing..."):
        run = await run_review(diff_text, config, llm, single=args.single)

    print_run(run, llm.label)
    body = render_markdown(run.result, run.analysis, run.mode)

    if args.json:
        out = {
            "mode": run.mode,
            "summary": run.result.summary,
            "inline": [f.model_dump(mode="json") for f in run.result.inline],
            "general": [f.model_dump(mode="json") for f in run.result.general],
            "raw_findings": [f.model_dump(mode="json") for f in run.raw_findings],
            "stats": run.result.stats,
            "timings": run.timings,
        }
        Path(args.json).write_text(json.dumps(out, indent=2))
        console.print(f"[dim]Saved JSON to {args.json}[/]")
    if args.markdown:
        Path(args.markdown).write_text(body)
        console.print(f"[dim]Saved Markdown to {args.markdown}[/]")

    if args.post:
        if not pr or not gh:
            console.print("[red]--post needs a PR, not a diff file.[/]")
            return 2
        if not gh.has_token:
            console.print("[red]--post needs GITHUB_TOKEN with pull request write access.[/]")
            return 2
        review = gh.post_review(pr, head_sha, run.result, body)
        console.print(f"[green]Posted review:[/] {review.get('html_url', '')}")

    if gh:
        gh.close()

    if args.fail_on:
        threshold = ["low", "medium", "high", "critical"].index(args.fail_on)
        worst = max((f.severity.rank for f in run.result.inline + run.result.general), default=-1)
        if worst >= threshold:
            return 1
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="reviewbot", description="Multi-agent AI code review")
    sub = parser.add_subparsers(dest="command", required=True)

    rv = sub.add_parser("review", help="Review a pull request or a diff")
    rv.add_argument("pr", nargs="?", help="PR URL or owner/repo#123")
    rv.add_argument("--diff-file", help="Review a diff file instead ('-' reads stdin)")
    rv.add_argument("--post", action="store_true", help="Post the review on the PR")
    rv.add_argument("--single", action="store_true", help="Use one generalist agent (baseline)")
    rv.add_argument("--config", help="Path to a .reviewbot.yml (default: the PR's own, then ./)")
    rv.add_argument("--provider", help="Override LLM_PROVIDER (e.g. mock)")
    rv.add_argument("--json", help="Save full results as JSON (for evaluation)")
    rv.add_argument("--markdown", help="Save the review body as Markdown")
    rv.add_argument("--fail-on", choices=["low", "medium", "high", "critical"],
                    help="Exit with code 1 if a finding at this severity or above exists (for CI)")
    rv.add_argument("-v", "--verbose", action="store_true")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    if args.command == "review":
        try:
            sys.exit(asyncio.run(_review(args)))
        except (RuntimeError, ValueError) as e:
            console.print(f"[red]{e}[/]")
            sys.exit(2)


if __name__ == "__main__":
    main()
