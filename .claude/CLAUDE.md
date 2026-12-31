# Project: My Factory

A local, multi-LLM software factory: tasks for any repo run through role-based agents (triage → analyst → spec → implement → review → verify) inside per-task Docker containers, using the claude/codex/gemini CLIs (and code-assistant/Ollama as `local`). Output: the change merged into the default branch, installed and pushed (no PRs, design §22), plus living requirements (use cases + Excalidraw diagrams). Replaces Warp Factory (declined: paid).

- Requirements: `docs/requirements/REQUIREMENTS.md`
- Design (source of truth for architecture, ADR-1..6): `docs/design/DESIGN.md`
- Milestones M0–M6 are in DESIGN §16; the README roadmap marks progress.

## Tech stack
- **uv** (not poetry: not installed); SQLite runs with WAL and foreign keys on
- Docker via the `docker` CLI (ADR-10), not the SDK
- Server: FastAPI + SSE on 127.0.0.1:**4600** (`factory serve`); dashboard in `dashboard/` (React 19 + Vite + TypeScript + `@excalidraw/excalidraw`, plain CSS) builds into `src/factory/server/static/` (gitignored, hatch artifact)

## Commands
```bash
./start.sh                 # install, init ~/.factory, ruff + mypy + pytest, help
```

## Conventions
- State lives in `~/.factory` (override with `FACTORY_HOME` / `--home`); tests use the `home` fixture, never the real home.
- Config models forbid extra keys; errors must name the field path (`ConfigError`).
- Schema changes: edit `core/models.py`, then add an Alembic revision in `src/factory/migrations/versions/` (`render_as_batch` for SQLite; to rename a column of `tasks` use plain `ALTER TABLE … RENAME COLUMN`: a batch rebuild can't drop a table other tables point at).
- Never pass the GitHub token into containers; merge/install/push only from host code (`git/delivery.py`). The install command comes from the user's checkout (read at task start), never from the workspace.
- Never force-push or rewrite task branches: `retry --from` uses `Workspace.restore_to` (ADR-7).
- Engine uses short DB sessions around each state change; never hold a session during an agent call.
- Engine tests: `tests/integration/test_engine.py` (real git repos, `FakeBackend` per backend name, a bare repo standing in for GitHub via git `insteadOf` in `GIT_CONFIG_GLOBAL`: assert on `github(gh_repo)`). Prefer adding a scenario there over mocking.
- Every built-in agent template must render with `StrictUndefined` (see `test_builtin_agents_render_with_full_context`); add new context keys to `Engine._context` defaults.
- Agents/prompts/routes/schemas are data files, not code.
- Runtime: `runtime.mode` container (default) | host. Engine tests pass `runtime=HostRuntime()` (or a recording runtime); CLI e2e tests write `runtime: {mode: host}`. Container code is tested with a fake `docker` binary (`tests/unit/test_containers.py`); real-Docker tests are marked `docker` and need `FACTORY_DOCKER_TESTS=1`.
- Paths an agent sees come from `Executor.agent_path` (`/workspace`, `/factory/...`); host-side reads use `AgentRequest.host_*`.
- Bump `TOOLCHAIN_REV` in `containers/images.py` when the toolchain Dockerfile changes.
- Living requirements (M3): the LLM edits only `use-cases.yaml`; everything else comes from `requirements/generate.py`. Generated Excalidraw IDs contain `:`; user-drawn elements don't and are always kept. Output must stay byte-stable (`test_regenerate_is_stable`). Engine scenarios: `tests/integration/test_requirements_flow.py`.
- Requirements corrections (DESIGN §10.4c): size `correction`, route `[analyst, gate:approval, conformance, deliver]`; template key `conformance` (verify/implement). Scenarios at the end of `tests/integration/test_requirements_flow.py`.
- Every agent template must show `answers` (a stage that asks must see the answer on re-run; see `test_every_agent_sees_the_developers_answers`).
- Coverage: ≥ 80% overall, ≥ 90% for new orchestration code.
- Branches: `feature/m<N>-<name>`; Conventional Commits (`feat(scope): …`).

- GitHub (M5): watcher scenarios in `tests/integration/test_watcher.py` (`FakeIssues`, server `Harness`; poll twice so progress comments appear). `GhIssues` is tested by replacing `subprocess.run`. Watching is opt-in (`set_watched`). Never run the watcher against a real repo without the user's go-ahead: it comments as the user.
- Restricted network: `containers/network.py`; tested with the fake docker binary; live checks use the toolchain image (no curl: use node).
- Server tests: `tests/integration/test_server.py` (TestClient + `TaskRunner` with a fake-backend engine factory; `runner.wait_idle()`). Dashboard: `cd dashboard && npm run build` (type-checks). Screenshots without the Chrome extension: headless Chrome via DevTools (`--virtual-time-budget` hangs on the open SSE stream).
- Task actions shared by CLI and server live in `pipeline/actions.py` / `core/tasks.py`, not in the CLI.
- Learning (M6): template key `lessons` = learned mistakes; `feedback` is reserved for the developer's approval comments to the Analyst. Learning never fails a task. Scenarios: `tests/integration/test_learning.py`.
- `factory service` (launchd) tests replace `subprocess.run` and `launch_agents_dir`; never load a real launchd job from tests.
- Chat (M7): answers come from `git/snapshot.py` (a clone of the default branch under `~/.factory/chat/<project>/repo`, never the user's checkout), mounted `:ro`. Calls outside the pipeline are `Invocation(purpose=...)` with no stage run. Scenarios: `tests/integration/test_chat*.py`.
- Extensions (M7, ADR-18): `extensions/REGISTRY` is the only place the core names one; the dashboard tab is generic (view model + sandboxed iframe). Keep extension code inside its folder so removing it stays a folder + one line. Archify (third-party) runs only in its own container; its pages are served under `/x/` with signed links and a sandbox CSP, and `/x/` never falls back to the dashboard page (which holds the token). Tests: `tests/integration/test_archify.py` (fake Docker, fake download).
- Issue-first (DESIGN §20): for a GitHub project, work starts as an issue; only the watcher turns issues into tasks (`github/backlog.py`, `Watcher.poll_project`). Server tests get `FakeIssues` (in `tests/conftest.py`); an autouse fixture makes `factory.server.app.GhIssues` raise, so a test that forgets `issues=` fails instead of calling GitHub. Use `Harness.new_task` for GitHub-project tasks in server tests. Scenarios: `tests/integration/test_issue_first.py`. Creating real issues comments as the user: never against a real repo without the user's go-ahead.
- Chat memory (M8, DESIGN §21, ADR-20): providers live in `chat/memory/providers/<name>/`; `chat/memory/registry.PROVIDERS` is the only place one is named. The chat prompt key is `chat_memory` (`memory` is the M6 lessons). Memory never fails an answer (`prepare` errors/timeouts become a note on the message). Scenarios: `tests/integration/test_chat_memory.py` (register a test provider with `monkeypatch.setitem(registry.PROVIDERS, ...)`). Hindsight: only `providers/hindsight/client.py` knows its API (pinned 1.3.2); container in `service.py` (`factory-hindsight`, shared, 127.0.0.1:4688/4689); tests use `httpx.MockTransport` + a fake `Docker` (`tests/integration/test_chat_hindsight.py`). A live check creates real banks in the shared volume: delete the scratch bank afterwards (`DELETE /v1/default/banks/<bank>`).
- Don't run `bin/factory` against the real `~/.factory` from a feature branch with a new migration: it upgrades the user's DB past what `main` knows. Use `FACTORY_HOME=<scratch>`.

## Quirks
- macOS sets the hidden flag on `.venv/**/*.pth` (re-applied by `uv run <entrypoint>` and other uv runs); Python 3.12.7 then skips them. pytest uses `pythonpath = ["src"]`; `start.sh` runs `chflags nohidden`; the flag gets re-applied unpredictably, so always run the CLI as `bin/factory` (sets PYTHONPATH=src).
- The `.gitignore` came from a template: it ignores `public`, `lib/`, `build/`, `secrets/`, `*.db`. Watch for this when adding `dashboard/public` (M4).
- Containers pin claude 2.1.346 / codex 0.177.3 / gemini 0.73.0. claude's npm package ships a native binary (the wrapper handles native and JS). Host credentials don't work in containers → `factory login` (ADR-3/11). Gemini's key: `factory login gemini` stores it in `~/.factory/secrets/gemini.key` (env > stored, see `runtime.credentials_env`); until the user runs it, containers only get it from the environment, so run live tests via `zsh -ic`. Never read the user's `.env`/zshrc yourself.
