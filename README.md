# reviewbot 🤖

A multi-agent AI code reviewer for GitHub pull requests. Four agents work together:
one prepares the diff, two specialists review it in parallel, and one merges their
findings into a single review with inline comments on the exact lines.

```
                ┌──────────────────────┐
  PR diff ───►  │  1. Analyzer          │  filters noise, chunks files, adds line numbers,
                │  (deterministic)      │  routes chunks to the right reviewers
                └─────────┬────────────┘
                ┌─────────┴─────────┐        run concurrently (asyncio.gather)
                ▼                   ▼
   ┌───────────────────┐ ┌───────────────────┐
   │ 2. Security       │ │ 3. Style / perf   │  each returns structured JSON findings
   │    reviewer (LLM) │ │    reviewer (LLM) │
   └─────────┬─────────┘ └─────────┬─────────┘
             └─────────┬───────────┘
                       ▼
             ┌───────────────────┐
             │ 4. Summarizer     │  filter → dedupe → rank → validate line numbers
             │                   │  → LLM overview → post to GitHub
             └───────────────────┘
```

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp .env.example .env

# Works right away, offline, no API key (pattern-based "mock" model):
reviewbot review --diff-file tests/fixtures/sample.diff

# Review a real PR (public repos work without a token):
reviewbot review https://github.com/OWNER/REPO/pull/123

# Review your own branch before opening a PR:
git diff main | reviewbot review --diff-file -

# Post the review on the PR (needs GITHUB_TOKEN in .env):
reviewbot review OWNER/REPO#123 --post

pytest -q
```

### Use a real model

Edit `.env` and pick a provider. Any OpenAI-compatible API works, so switching is a config change:

| Provider | Cost | Notes |
|---|---|---|
| Ollama | free, local | Your code never leaves your machine. Needs a decent computer. |
| Groq | free tier | Fast. Rate limited, so keep `LLM_MAX_CONCURRENCY` low. |
| Gemini | free tier | Free-tier data may be used for training: don't send private code. |

### Run it on every PR automatically

`.github/workflows/reviewbot.yml` reviews each PR and posts comments. Add `LLM_API_KEY` as a
repo secret and `LLM_BASE_URL` / `LLM_MODEL` as repo variables. Without them it runs in mock mode.
(The workflow installs the bot from the PR's own code, which is fine for your own repos.
For a public repo that accepts outside PRs, pin it to a released version instead.)

## CLI options

| Flag | What it does |
|---|---|
| `--post` | Post the review on the PR |
| `--single` | Use one generalist agent instead of the team (baseline for evaluation) |
| `--json out.json` | Save every finding, stats and timings (for evaluation) |
| `--markdown out.md` | Save the review body |
| `--config path` | Use a specific `.reviewbot.yml` (default: the PR's own, then `./`) |
| `--fail-on high` | Exit 1 if there's a finding at that severity or above (CI gate) |
| `--provider mock` | Force offline mode |

## Design decisions

- **Analyzer is deterministic.** Filtering and chunking don't need an LLM, so they're fast, free and unit-tested.
- **Line numbers are rendered into the prompt** (`L42 + code`) so the model can cite exact lines, and the
  Summarizer **checks every line against the diff** before posting. Findings on lines GitHub won't accept
  move to the summary instead of breaking the review. If GitHub still rejects a comment, the review is
  re-posted without inline comments.
- **Specialists run in parallel**, and a semaphore in the LLM client caps concurrent calls to stay under
  free-tier rate limits. The OpenAI client retries 429s with backoff.
- **Structured output with validation.** Model output is parsed with Pydantic; malformed JSON gets one
  repair attempt; one failing chunk never fails the whole review.
- **Noise control** is configurable per repo in `.reviewbot.yml` (severity, confidence, max comments, ignored files).

## Project layout

```
reviewbot/
  agents/analyzer.py     # agent 1
  agents/reviewers.py    # agents 2 & 3 (+ single-agent baseline) and their prompts
  agents/summarizer.py   # agent 4 + markdown rendering
  pipeline.py            # orchestration and timings
  llm.py                 # provider-agnostic LLM client + offline mock
  github_client.py       # fetch PR diff, post review
  diff_parser.py         # unified diff -> files/hunks/line numbers
  cli.py
tests/                   # pytest suite, runs offline
```

## Roadmap

- [x] **Week 1-2:** CLI, four agents, parallel review, structured output, post to GitHub, GitHub Action
- [ ] **Week 3:** GitHub App: FastAPI webhook server (verify `X-Hub-Signature-256`), Redis job queue,
      PostgreSQL for repos / reviews / findings, idempotency (never review the same commit twice).
      Use smee.io to forward webhooks to your laptop during development.
- [ ] **Week 4:** React dashboard: review history per repo, findings by severity, 👍/👎 feedback on
      each comment, per-repo settings, token usage per review.
- [ ] **Week 5:** Evaluation + polish: a test repo with ~20 planted bugs, compare `--single` vs multi-agent
      (bugs caught, false positives, tokens), feed Semgrep / linter output to the reviewers, Docker, deploy.

## Evaluation (fill in with your results)

| Mode | Planted bugs caught | False positives | Avg tokens / PR |
|---|---|---|---|
| Single agent | ? / 20 | ? | ? |
| Multi-agent | ? / 20 | ? | ? |
