# Project: My Factory

A local, multi-LLM software factory: tasks for any repo run through role-based agents (triage → analyst → spec → implement → review → verify) inside per-task Docker containers, using the claude/codex/gemini CLIs (and code-assistant/Ollama as `local`). Output: a draft PR plus living requirements (use cases + Excalidraw diagrams). Replaces Warp Factory (declined: paid).

- Requirements: `docs/requirements/REQUIREMENTS.md`
- Design (source of truth for architecture, ADR-1..6): `docs/design/DESIGN.md`
- Milestones M0–M6 are in DESIGN §16; the README roadmap marks progress.

## Tech stack
- Python 3.12, **uv** (not poetry: not installed), hatchling build, console script `factory`
- Typer + Rich CLI · Pydantic v2 · SQLAlchemy 2 + Alembic on SQLite (WAL, FK on) · ruamel.yaml
- Later: FastAPI + SSE (port **4600**), docker SDK, React + Vite + `@excalidraw/excalidraw`
- Tests: pytest (+cov), ruff, mypy `--strict`

## Commands
```bash
./start.sh                 # install, init ~/.factory, ruff + mypy + pytest, help
uv run pytest --cov        # tests
uv run ruff check src tests && uv run ruff format src tests
uv run mypy
```

## Conventions
- State lives in `~/.factory` (override with `FACTORY_HOME` / `--home`); tests use the `home` fixture, never the real home.
- Config models forbid extra keys; errors must name the field path (`ConfigError`).
- Schema changes: edit `core/models.py`, then add an Alembic revision in `src/factory/migrations/versions/` (`render_as_batch` for SQLite).
- Never pass the GitHub token into containers; push/PR only from host code (design §9, §14).
- Agents/prompts/routes/schemas are data files, not code.
- Coverage: ≥ 80% overall, ≥ 90% for new orchestration code.
- Branches: `feature/m<N>-<name>`; Conventional Commits (`feat(scope): …`).

## Quirks
- macOS sets the hidden flag on `.venv/**/*.pth`; Python 3.12.7 then skips them. pytest uses `pythonpath = ["src"]`; `start.sh` runs `chflags nohidden`.
- The `.gitignore` came from a template: it ignores `public`, `lib/`, `build/`, `secrets/`, `*.db`. Watch for this when adding `dashboard/public` (M4).
- Host `gemini` CLI is 0.3.3 (old); containers install current CLIs. Host credentials don't work in containers → credential volumes + `factory login` (ADR-3).
