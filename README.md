# My Factory

A local, multi-LLM software factory. You hand it a coding task for any project on your Mac. A pipeline of role-based agents (triage → analyst → spec → implement → review → verify) runs it inside an isolated Docker container, using Claude, Codex, Gemini or a local Ollama model for each role. The result is a reviewed, tested change **merged into your default branch, installed and pushed**, plus living requirements (use cases, use-case and sequence diagrams in Excalidraw) that are kept up to date on every iteration.

> **Status: milestone M5 (GitHub issues, Claude Code skill, restricted network).** Every task runs in its own Docker container with the real claude/codex/gemini CLIs and ends merged into the default branch (then installed and pushed). Medium and large tasks first update the project's use cases and Excalidraw diagrams and wait for your approval. `factory serve` opens a live dashboard on http://127.0.0.1:4600 where you can drive all of it, and turns GitHub issues labelled `factory` into tasks for the projects you watch. See the [roadmap](#roadmap).

- Requirements: [`docs/requirements/REQUIREMENTS.md`](docs/requirements/REQUIREMENTS.md)
- Design: [`docs/design/DESIGN.md`](docs/design/DESIGN.md)

## Tech stack

Python 3.12 · Typer + Rich (CLI) · Pydantic v2 (config/artifacts) · SQLAlchemy 2 + Alembic on SQLite (WAL) · Docker (via the `docker` CLI) · uv (env/packaging) · pytest, ruff, mypy (strict). Coming next: FastAPI server, React + Vite + Excalidraw dashboard.

## Quick start

```bash
./start.sh            # install, initialise ~/.factory, lint + type-check + test, show help
./start.sh --global   # also install the `factory` command system-wide (re-run after pulling changes)
./start.sh --no-test  # skip checks
```

Prerequisites: [uv](https://docs.astral.sh/uv/), git, `gh` and Docker Desktop. The LLM CLIs are installed *inside* the containers, so you only need accounts. Connect them once:

```bash
factory login claude    # paste a token from `claude setup-token` (stored 0600 in ~/.factory/secrets)
factory login codex     # imports ~/.codex/auth.json into a Docker volume (--device: log in in a container)
factory login gemini    # stores your API key (from the environment, ~/.gemini/.env or ~/.env, else asks; --paste to type one)
factory doctor --deep   # Docker, toolchain image, and a one-word prompt to each backend
```

## Commands

| Command | What it does |
|---|---|
| `factory run "<task>"` | Create a task for the repo you're in and run it (`--project <id/name/path>`, `--file task.md`, `--size bug\|small\|medium\|large`, `--no-start`) |
| `factory serve [--port N] [--open] [--no-watch]` | API + live dashboard on http://127.0.0.1:4600 (start tasks, answer, approve, retry, edit requirement diagrams). `./start.sh --serve` builds it first |
| `factory service install\|uninstall\|status [--port N]` | Keep the server running in the background (launchd: starts at login, restarts after a crash; logs in `~/.factory/logs/server.log`) |
| `factory open [--no-browser]` | Open the dashboard, starting the server in the background if it isn't running |
| `factory app install\|uninstall [--port N]` | `~/Applications/My Factory.app`: Cmd-Space → "My Factory" runs `factory open` (in your login shell, so the server gets your PATH and API keys; log in `~/.factory/logs/app.log`). It runs this checkout: reinstall after moving the repo |
| `factory stats [--days N]` | Agent calls, failures, fallbacks and stage durations (also the dashboard's Stats page) |
| `factory chat ["question"] [-p PROJECT] [--chat ID \| --new \| --list]` | Ask read-only questions about a project's code (its default branch); without a question, an interactive session. Also the Chat tab on each project's page |
| `factory memory show\|clear [PROJECT] [--file NAME]` | What the chat remembers about a project (when `chat.memory` is on); also the Memory entry in the Chat tab |
| `factory memory eval [-p PROVIDER]… [-b BACKEND] [--script FILE]` | Compare memory providers: tells 10 facts in one conversation, asks 10 questions in a new one, scores the answers; scratch projects under `~/.factory/eval/memory`, real model calls |
| `factory ext list \| install NAME \| remove NAME [--keep-outputs]` | Optional extensions. `archify` adds an Architecture tab to every project |
| `factory issue new "<work>" [-p PROJECT] [--size S] [--start]` / `factory issue start N` | Issue-first work: file a GitHub issue (backlog, or started) / pull a backlog issue in. For GitHub projects, `submit`, `/factory` and the dashboard's New task file a started issue too |
| `factory archify [PROJECT] [--diagram] [-l LANG]` | (Archify extension) code analysis, or an LLM-drawn architecture diagram, of the default branch |
| `factory submit "<task>"` | Queue a task and run it in the background on the server (started if needed); prints its dashboard link. Used by the `/factory` skill |
| `factory watch [PROJECT] [--off]` / `factory poll` | Turn GitHub issues labelled `factory` into tasks (the server checks every 3 min) / check once now |
| `factory skill install [--project REPO]` | Install the `/factory` Claude Code skill (`~/.claude/skills/factory/`) |
| `factory list [-p PROJECT] [-s STATUS]` | Tasks, newest first |
| `factory status <task>` | Route, every stage (backend, status, duration), pending questions, result |
| `factory answer <task> "<text>" [-q ID]` | Answer the pending question(s) and resume |
| `factory retry <task> [--from STAGE]` | Resume a failed/cancelled task, or re-run from a stage (history is never rewritten) |
| `factory cancel <task>` | Stop at the next checkpoint |
| `factory logs <task> [--stage S]` | Agent logs (secrets redacted) |
| `factory add [PATH]` / `remove PROJECT [--purge]` / `projects` | Register, unregister, list projects. A project with task history is only unwatched by `remove`; `--purge` (the dashboard's Remove) also deletes its history and the factory's files for it, never the repository |
| `factory approve <task>` / `revise <task> "<comments>"` | Approve the requirements, or send them back to the Analyst |
| `factory analyze [PROJECT] [--focus AREA]` | Reverse-engineer a project's requirements, compare them with its existing documentation and list the gaps; merged after your approval. `--focus` covers one area of a large app |
| `factory requirements check\|render [DIR]` | Validate `use-cases.yaml`, or regenerate the Markdown/diagrams after editing it by hand |
| `factory login <backend>` / `doctor [--deep]` | Connect an LLM backend for containers / check everything |
| `factory image build [PROJECT]` | Build (or confirm up to date) a project's image |
| `factory cleanup [--all] [--workspaces]` | Remove containers kept after failures (and finished clones; `--all` also the egress proxies) |
| `factory init`, `config show/validate`, `db upgrade/status` | Setup and inspection |

Task IDs can be shortened to any unique part (e.g. `a3f9`). All commands accept `--home DIR` (or `FACTORY_HOME`).

During development, run the CLI as `bin/factory …` (a wrapper that works even when macOS hides the editable-install file; see Troubleshooting).

## How a task runs

```
triage ─► [analyst]¹ ─► [spec]² ─► implement ─► review ⇄ fix (≤3) ─► verify ⇄ fix (≤3) ─► deliver
```
- **Triage** checks clarity (may ask you questions) and picks the route by size: `bug` → implement…; ¹`small` runs the Analyst when behaviour changes; ²`medium/large` run the Analyst, the **approval gate** and **spec**.
- **Analyst** (living requirements): updates `docs/requirements/use-cases.yaml` (it edits nothing else). The factory then validates it, bumps the version and records history, and generates everything else (see below). For medium/large tasks the task stops in `awaiting_approval`: read `README.md` and `use-cases/*.md`, open `diagrams/*.excalidraw` (in the dashboard's Requirements page, or at excalidraw.com), then run `factory approve <task>` or `factory revise <task> "what to change"`. Affected use cases and their acceptance criteria flow into spec, implement, review and verify, and the delivery report lists them.
- Each task works in an **isolated clone** at `~/.factory/workspaces/<task>` on branch `factory/<task>-<slug>`, based on the GitHub default branch. Your checkout is never touched.
- Every stage's output is a JSON artifact validated against a schema; one corrective retry, then the role's **fallback backend** (auth/rate-limit errors fall back immediately; daily caps are enforced).
- Review must use a different model than implement. Read-only stages that modify files are reverted.
- **Deliver** (no pull requests: these are personal projects, GitHub is storage): the Foreman writes the merge commit message, and a factory report (stages, backends, open findings, PASS/FAIL table) is kept with the task. The task branch is **merged** (`--no-ff`) into the latest default branch; your checkout is fast-forwarded if it's on that branch with no uncommitted changes; the project's `commands.install` runs there; then the branch is **pushed** and `Closes #n` closes the issue. If `main` moved and conflicts, the factory merges it into the task branch, the implement agent resolves the conflict, verify runs again and delivery is retried (2 rounds at most). A failed install stops before the push (the checkout is put back). A dirty checkout is left alone: the merge is pushed anyway and the install is skipped. Never force-push. A merged task is final: follow-ups are new issues. See design §22.
- **Containers** (default, `runtime.mode: container`): image = project base (`.factory.yaml` image → `.devcontainer` → `Dockerfile` → detected stack) + factory toolchain layer (git, private Node, pinned CLIs, non-root user). The container `factory-<task>` mounts only the task clone, the task directory, credential volumes and a per-project cache. No GitHub token and no Docker socket go in; capabilities are dropped and CPU/memory are limited. `commands.setup` runs once per container. The container is stopped while waiting for your answer, removed when done, and kept after a failure for inspection. Inside it, agents run with full autonomy.
- **Host mode** (`runtime: {mode: host}`): no Docker; CLI guard rails instead. Codex uses its `workspace-write` sandbox; claude auto-accepts edits but may only use whitelisted tools (plus `commands.test/lint/setup`); gemini auto-accepts edits only.
- Artifacts, prompts and logs live in `~/.factory/tasks/<task>/`.

### Living requirements (per project, in the repo)

```
docs/requirements/
  use-cases.yaml                 # source of truth (the only file the LLM edits)
  README.md                      # index of actors and use cases
  use-cases/UC-###.md            # Cockburn-style detailed use cases
  diagrams/use-case.excalidraw   # use-case diagram
  diagrams/seq-UC-###.excalidraw # one sequence diagram per use case
  diagrams/sequences/UC-###.mmd  # Mermaid version (renders on GitHub)
  CHANGELOG.md                   # one entry per iteration (task, added/changed/retired, why)
```
Use-case IDs are never reused: removed behaviour is `status: retired` (shown grey and dashed). You can rearrange or restyle the diagrams in Excalidraw and add your own notes. The next regeneration keeps those edits; new elements are placed in free space. Start a project's requirements with `factory analyze`.

**Something in the use cases is wrong?** Moving or restyling things in a diagram is a layout edit (*Save layout*). Anything about what a use case *says* (actors, steps, criteria) is a correction: click *Request a correction…* on the use case in the Requirements page and say what's wrong. It files an issue (`size:correction`) and starts a task: the Analyst corrects the use cases and diagrams, you approve them, then a conformance check runs the verify agent against the corrected use cases. If the code already follows them, only the docs are merged; otherwise the implement agent changes the code, and review and verify run as usual.

**Existing apps.** `factory analyze` (or *Document requirements…* on the Projects page) reads the code **and** the repo's documentation (README, `docs/`, ADRs, OpenAPI specs) and reports the gaps at the approval step and in the delivery report: behaviour no document describes (it is now written up as use cases), documents that contradict the code or describe removed features, and open questions only you can answer. It never edits your documents. For a large app, run it per area: `factory analyze --focus "billing"`.

**GitHub issues.** `factory watch` a project (or tick the box on the Projects page) and keep `factory serve` running. Every open issue labelled `factory` becomes a task, and the factory talks to you in the issue: it comments when it picks the issue up, asks its questions there (your next comment is the answer), posts the requirements for approval (reply `/approve` or `/changes <what to change>`), and reports the merge; the merge commit closes the issue. Only comments from people with write access count. Images in the issue are handed to the agents. Removing the label before work starts cancels the task; once the task is merged, its workspace is removed. Comments are posted with your `gh` login.

**Claude Code.** After `factory skill install`, type `/factory <what to build or fix>` in Claude Code in any repo. The task goes to the factory and you get its id and dashboard link; `/factory status` reports on it, and Claude passes on your answers and approvals.

**Restricted network.** With `network: {mode: restricted, allow: [api.stripe.com]}` in `.factory.yaml`, task containers can reach only the LLM APIs, the package registries and the hosts you list (and their subdomains), through a per-project proxy. Everything else is refused.

Customize an agent by copying `src/factory/agents/<role>.md` to `<repo>/.factory/agents/` or `~/.factory/agents/`.

## Configuration

- **Global**: `~/.factory/config.yaml`: server port (4600), concurrency, container limits, GitHub polling, per-backend daily caps, role → backend mapping with fallbacks, `runtime` (mode, `env_passthrough`, pinned toolchain versions).
- **Per project** (optional): `<repo>/.factory.yaml`: roles, commands (setup/test/lint, and `install`, run in your checkout after a merge, before the push), image, runtime, container limits, network policy, branch prefix, requirements path. Machine-wide keys (`server`, `github`, `limits.max_concurrent_tasks`) are rejected there.

Default roles: triage=gemini, analyst=claude, spec=claude, implement=codex, review=gemini (+claude second opinion), verify=claude, foreman=claude. Review must use a different backend from implement unless `pipeline.allow_same_review_backend: true`.

Example `.factory.yaml`:
```yaml
roles: { implement: { backend: claude } }
commands: { setup: "npm ci", test: "npm test", install: "./start.sh --global" }
limits: { container: { memory: 8g } }
network: { mode: restricted, allow: [registry.npmjs.org] }
chat: { memory: { provider: folder } }   # chat remembers across conversations (default: none)
```

**Chat memory** (`chat.memory`, design §21): `none` (default), `folder` or `hindsight`. With `folder`, the chat agent keeps its own notes for the project in `~/.factory/chat/<project>/memory` (mounted at `/memory`; the code stays read-only), reads them before answering, and updates them afterwards; secrets are scrubbed after each answer. See, edit or clear them in the Chat tab's Memory entry or with `factory memory`. Providers are plug-ins: `src/factory/chat/memory/providers/<name>/` plus one line in `registry.py`.

With `hindsight`, the factory decides what is remembered: after each answer the exchange goes to [Hindsight](https://hindsight.ai) (1.3.2, pinned), which extracts facts with your **local Ollama** model (default `qwen2.5:14b-instruct`; nothing leaves the Mac; about a minute per exchange, in the background), and before each answer the relevant facts are recalled into the prompt. It runs only in its own container, `factory-hindsight`, started on the first question (the answer then says "Hindsight is starting") and stopped after an hour unused; data in the `factory-hindsight-data` volume, one bank per project. API on 127.0.0.1:4688, Hindsight's UI (browse and correct facts) on http://127.0.0.1:4689. Options (best in `~/.factory/config.yaml`: there is one container for the machine): `llm: {model, base_url, num_ctx}`, `budget`, `max_tokens`, `port`, `ui_port`, `idle_minutes`, `url` (use a Hindsight you run yourself). Stop it any time with `docker stop factory-hindsight`.

## Development

```bash
uv sync                                  # install deps
uv run pytest --cov                      # tests + coverage
uv run ruff check src tests && uv run ruff format src tests
uv run mypy                              # strict type checking
```

New migration after changing `src/factory/core/models.py`:
```bash
uv run python -c "from pathlib import Path; from alembic import command; \
from factory.core.db import make_engine, _alembic_config; \
command.revision(_alembic_config(make_engine(Path('/tmp/mig.db'))), message='describe change', autogenerate=True)"
```
(Run `factory db upgrade --home /tmp/x` against the scratch DB first so autogenerate diffs from head.)

### Layout
```
src/factory/
  cli/app.py          # typer CLI
  core/config.py      # global + project config (pydantic), deep merge, validation
  core/models.py      # ORM: projects, tasks, stage_runs, invocations, questions, events, github_links
  core/db.py          # engine (WAL, FK), sessions, migrations
  core/paths.py       # ~/.factory layout (FACTORY_HOME override)
  core/ids.py         # task IDs (t-YYYYMMDD-xxxx), slugs
  core/projects.py    # project registry
  core/tasks.py       # task service: create, answer, cancel, retry
  pipeline/engine.py  # stage engine (routes, loops, fallbacks, resume)
  pipeline/artifacts.py, agents.py, routes.yaml
  agents/*.md         # built-in agent prompts (frontmatter + Jinja)
  backends/           # claude, codex, gemini (host mode), fake; executor
  git/repo.py         # isolated clone workspaces
  git/delivery.py     # merge, sync checkout, install, push (host only)
  metering.py, redact.py
  migrations/         # alembic env + versions
tests/unit/ tests/integration/   # integration: real git repos + fake LLMs + fake GitHub
```

Dry-run the CLI without LLMs: `FACTORY_FAKE_SCRIPT=script.yaml factory run …` (see `backends/fake.py`).

## Troubleshooting

- **`ModuleNotFoundError: No module named 'factory'`**: macOS marked the editable-install `.pth` file hidden, and Python 3.12.7+ ignores hidden `.pth` files. `uv run factory` re-applies the flag (a uv quirk), so use `bin/factory` or the global install. Fix with `./start.sh` or `chflags nohidden .venv/lib/python3.12/site-packages/*.pth`. Tests are unaffected (`pythonpath = ["src"]`).
- **A backend keeps falling back** (e.g. `claude` → `codex, fallback`): run `factory doctor --deep`. Usually the backend isn't connected (`factory login …`), or `GEMINI_API_KEY` isn't exported in the shell that runs `factory`.
- **Image build failed**: the full log is in `~/.factory/images/<tag>.build.log`.
- **Docker isn't running**: the factory runs `open -a Docker` and waits 90 s; otherwise start Docker Desktop.
- **Config error with exit code 2**: the message names the file and the field path (e.g. `roles.spec.backend`).

## Roadmap

| Milestone | Scope |
|---|---|
| **M0** ✅ | Scaffold: config, state dir, DB + migrations, CLI, tests |
| **M1** ✅ | Core pipeline on host: projects, tasks, isolated clones, engine, claude/codex/gemini adapters, draft PR delivery |
| **M2** ✅ | Containers: per-project images, per-task containers, credential volumes, `factory login`, `factory doctor` |
| **M3** ✅ | Living requirements: use-case YAML, Excalidraw layout engines, Analyst stage, approval gate, `factory analyze` |
| **M4** ✅ | Server + dashboard (FastAPI, SSE, React, Excalidraw editor): `factory serve` |
| **M5** ✅ | GitHub issue intake, comments/answers, `/factory` Claude Code skill, restricted network |
| **M6** ✅ | Learning (lessons + project memory), stats (`factory stats`, Stats page), `local` code-assistant backend (live once code-assistant #13 lands), launchd service |
| **M7** ✅ | Project chat (`factory chat`, Chat tab), project page, extensions (`factory ext`) with Archify architecture views; issue-first work (chat answers → GitHub issues, `factory issue`) |
| **M8** ✅ | Chat memory: provider plug-ins (`none`, `folder`, `hindsight` with local Ollama), `factory memory eval`, Memory panel, `factory memory` |
| **M9** | Merge-based delivery: merge into the default branch, install, push; no pull requests (design §22) |
