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

## Run it as a GitHub App (Phase 1)

As a GitHub App, reviewbot is a service: anyone can install it on their repos, and GitHub
calls your server whenever a PR is opened or updated. No workflow file needed per repo.

```
GitHub ──webhook──► FastAPI (/webhooks/github) ──► PostgreSQL (review row, status=queued)
                          │ verify HMAC signature           │
                          │ reply 202 in milliseconds       ▼
                          └──────────────────────────► Redis queue ──► arq worker
                                                                         │ installation token
                                                                         │ fetch diff + config
                                                                         │ run the 4 agents
                                                                         ▼
                                                             post review ─► GitHub, save findings
```

### 1. Install the server extras

```powershell
.venv\Scripts\activate
pip install -e ".[dev]"
```

### 2. Get a webhook URL for development (smee.io)

GitHub can't reach `localhost`, so smee.io forwards webhooks to your computer.

1. Open https://smee.io and click **Start a new channel**. Copy the URL (`https://smee.io/xxxx`).
2. Install the forwarder (needs Node.js): `npm install -g smee-client`

### 3. Create the GitHub App

GitHub → **Settings** → **Developer settings** → **GitHub Apps** → **New GitHub App**

| Field | Value |
|---|---|
| GitHub App name | anything unique, e.g. `reviewbot-yourname` |
| Homepage URL | your repo URL |
| Webhook → Active | ✅ |
| Webhook URL | your smee URL |
| Webhook secret | a long random string: `python -c "import secrets; print(secrets.token_hex(32))"` |
| Repository permissions | **Pull requests: Read and write**, **Contents: Read-only** (Metadata: Read-only is automatic) |
| Subscribe to events | ✅ **Pull request** |
| Where can this app be installed? | Only on this account (for now) |

Click **Create GitHub App**, then on the app's page:
1. Note the **App ID** near the top.
2. Scroll down → **Generate a private key**. A `.pem` file downloads. Move it to this
   project's `secrets\` folder and rename it `github-app.pem` (the folder is git-ignored).
3. Left menu → **Install App** → install it on your `reviewbot` repo (or any repos).

### 4. Fill in `.env`

```
GITHUB_APP_ID=123456
GITHUB_APP_PRIVATE_KEY_PATH=secrets/github-app.pem
GITHUB_WEBHOOK_SECRET=the-same-random-string
DATABASE_URL=sqlite+aiosqlite:///./reviewbot.db
QUEUE_BACKEND=inline
```

Check everything with:

```powershell
reviewbot app-check
```

### 5a. Run it without Docker (simplest, good for development)

SQLite database, and reviews run inside the web server (no Redis needed). Two terminals:

```powershell
# terminal 1 - create the database tables, then start the server
alembic upgrade head
uvicorn reviewbot.server.api:app --reload

# terminal 2 - forward webhooks from GitHub to your server
smee -u https://smee.io/xxxx -t http://localhost:8000/webhooks/github
```

Open a PR on a repo where the app is installed. Terminal 1 shows the webhook arrive, and the
review appears on the PR a little later. API docs: http://localhost:8000/docs ·
health: http://localhost:8000/health

### 5b. Run the full stack with Docker (PostgreSQL + Redis + worker)

Install [Docker Desktop](https://www.docker.com/products/docker-desktop/), then:

```powershell
docker compose up --build
smee -u https://smee.io/xxxx -t http://localhost:8000/webhooks/github   # second terminal
```

Compose starts PostgreSQL, Redis, runs the migrations, then starts the API and the worker.
If you use Ollama, set `LLM_BASE_URL=http://host.docker.internal:11434/v1` in `.env`.

### What the server handles

| Situation | What happens |
|---|---|
| Forged / unsigned request | `401`, nothing stored |
| `installation` / `installation_repositories` events | installations and repos saved, removed ones deleted |
| PR opened, new commits pushed, reopened, marked ready | review row queued, job enqueued, `202` returned at once |
| Same webhook delivered twice, or reopened with no new commits | `duplicate` - unique constraint on (repo, PR, commit) |
| Draft PR, closed PR, disabled repo | ignored |
| New commit pushed before the old one was reviewed | old review marked `superseded`, nothing posted |
| GitHub 5xx / network error / LLM outage | retried up to 3 times with back-off |
| Other errors (e.g. 404) | review marked `failed` with the error message |
| Huge diff, or only docs/lockfiles changed | `skipped` |
| Worker crashes after posting | the GitHub review id is saved first, so a retry never double-posts |

### Database

`installations ─< repositories ─< reviews ─< findings`. After changing `reviewbot/server/db.py`:

```powershell
alembic revision --autogenerate -m "describe the change"
alembic upgrade head
```

A test fails if the models and migrations ever drift apart.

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

Other commands: `reviewbot app-check` checks your GitHub App ID, private key, permissions and installations.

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
- **Webhooks answer in milliseconds.** The handler only verifies, stores and enqueues; the slow work runs in
  a worker, because GitHub gives up on deliveries that take longer than about 10 seconds.
- **Idempotent by design.** A unique constraint on (repo, PR, commit) absorbs duplicate deliveries; jobs are
  enqueued with a fixed id; finished jobs are no-ops when re-run; the GitHub review id is stored before results
  so a crash can't cause a double post.
- **Transient vs permanent failures.** 5xx, rate limits and network errors are retried with back-off;
  anything else fails fast with the error saved on the review.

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
  server/
    api.py               # FastAPI app: /webhooks/github, /health
    webhooks.py          # signature check, event handling, idempotent queueing
    jobs.py              # the review job (fetch -> agents -> post -> save), retries
    queue.py             # Redis (arq) queue and the no-Redis inline queue
    worker.py            # arq worker process
    github_app.py        # App JWT + cached installation tokens
    db.py                # SQLAlchemy models
    settings.py
migrations/              # Alembic database migrations
docker-compose.yml       # postgres + redis + migrate + api + worker
tests/                   # pytest suite, runs offline (SQLite, fake GitHub, mock LLM)
```

## Roadmap

- [x] **Week 1-2:** CLI, four agents, parallel review, structured output, post to GitHub, GitHub Action
- [x] **Week 3:** GitHub App: FastAPI webhook server (HMAC signature check), Redis/arq job queue,
      PostgreSQL + Alembic, idempotency, superseded commits, retries, Docker Compose.
- [ ] **Week 4:** React dashboard: review history per repo, findings by severity, 👍/👎 feedback on
      each comment, per-repo settings, token usage per review.
- [ ] **Week 5:** Evaluation + polish: a test repo with ~20 planted bugs, compare `--single` vs multi-agent
      (bugs caught, false positives, tokens), feed Semgrep / linter output to the reviewers, Docker, deploy.

## Evaluation (fill in with your results)

| Mode | Planted bugs caught | False positives | Avg tokens / PR |
|---|---|---|---|
| Single agent | ? / 20 | ? | ? |
| Multi-agent | ? / 20 | ? | ? |

First data point (one PR, `demo/bad_code.py`, Groq `openai/gpt-oss-120b`): **13 / 14 planted bugs, 0 false
positives**, including 4 logic/access-control bugs the offline pattern rules can't find.
