# My Factory

A local, multi-LLM software factory. You hand it a coding task for any project on your Mac. A pipeline of role-based agents (triage → analyst → spec → implement → review → verify) runs it inside an isolated Docker container, using Claude, Codex, Gemini or a local Ollama model for each role. The result is a reviewed, tested **draft pull request**, plus living requirements (use cases, use-case and sequence diagrams in Excalidraw) that are kept up to date on every iteration.

> **Status: milestone M0 (scaffold).** Configuration, state directory and database work. Task execution arrives in M1. See the [roadmap](#roadmap).

- Requirements: [`docs/requirements/REQUIREMENTS.md`](docs/requirements/REQUIREMENTS.md)
- Design: [`docs/design/DESIGN.md`](docs/design/DESIGN.md)

## Tech stack

Python 3.12 · Typer + Rich (CLI) · Pydantic v2 (config/artifacts) · SQLAlchemy 2 + Alembic on SQLite (WAL) · uv (env/packaging) · pytest, ruff, mypy (strict). Coming next: FastAPI server, Docker SDK, React + Vite + Excalidraw dashboard.

## Quick start

```bash
./start.sh            # install, initialise ~/.factory, lint + type-check + test, show help
./start.sh --global   # also install the `factory` command system-wide (re-run after pulling changes)
./start.sh --no-test  # skip checks
```

Prerequisites: [uv](https://docs.astral.sh/uv/), git, and Docker Desktop (needed from M2). For the LLM backends: the `claude`, `codex` and `gemini` CLIs (logged in inside containers via `factory login`, M2).

## Commands (M0)

| Command | What it does |
|---|---|
| `factory init [--force]` | Create `~/.factory/` with the default `config.yaml` and the database |
| `factory config show [--project PATH]` | Print the effective config (global merged with the repo's `.factory.yaml`) |
| `factory config validate [--project PATH]` | Validate config files; exit code 2 with field-level errors |
| `factory db upgrade` / `factory db status` | Apply / inspect database migrations |
| `factory --version` | Show the version |

During development, run the CLI as `.venv/bin/factory …` (see Troubleshooting).

All commands accept `--home DIR` (or `FACTORY_HOME`) to use another state directory.

## Configuration

- **Global**: `~/.factory/config.yaml`: server port (4600), concurrency, container limits, GitHub polling, per-backend daily caps, role → backend mapping with fallbacks.
- **Per project** (optional): `<repo>/.factory.yaml`: roles, commands (setup/test/lint), image, container limits, network policy, branch prefix, requirements path. Machine-wide keys (`server`, `github`, `limits.max_concurrent_tasks`) are rejected there.

Default roles: triage=gemini, analyst=claude, spec=claude, implement=codex, review=gemini (+claude second opinion), verify=claude, foreman=claude. Review must use a different backend from implement unless `pipeline.allow_same_review_backend: true`.

Example `.factory.yaml`:
```yaml
roles: { implement: { backend: claude } }
commands: { setup: "npm ci", test: "npm test" }
limits: { container: { memory: 8g } }
network: { mode: restricted, allow: [registry.npmjs.org] }
```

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
  migrations/         # alembic env + versions
tests/unit/
```

## Troubleshooting

- **`ModuleNotFoundError: No module named 'factory'`**: macOS marked the editable-install `.pth` file hidden, and Python 3.12.7+ ignores hidden `.pth` files. `uv run factory` re-applies the flag (a uv quirk), so use `.venv/bin/factory` or the global install. Fix with `./start.sh` or `chflags nohidden .venv/lib/python3.12/site-packages/*.pth`. Tests are unaffected (`pythonpath = ["src"]`).
- **Config error with exit code 2**: the message names the file and the field path (e.g. `roles.spec.backend`).

## Roadmap

| Milestone | Scope |
|---|---|
| **M0** ✅ | Scaffold: config, state dir, DB + migrations, CLI, tests |
| M1 | Core pipeline on host: projects, tasks, isolated clones, engine, claude/codex/gemini adapters, draft PR delivery |
| M2 | Containers: per-project images, per-task containers, credential volumes, `factory login`, `factory doctor` |
| M3 | Living requirements: use-case YAML, Excalidraw layout engines, Analyst stage, approval gate, `factory analyze` |
| M4 | Server + dashboard (FastAPI, SSE, React, Excalidraw editor) |
| M5 | GitHub issue intake, comments/answers, `/factory` Claude Code skill, restricted network |
| M6 | Learning, metering caps/fallbacks/stats, local (code-assistant/Ollama) backend, launchd |
