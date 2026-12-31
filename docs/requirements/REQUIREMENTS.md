# My Factory — Requirements

| | |
|---|---|
| **Status** | Draft v1 — Phase 1 (Story Author) for review |
| **Date** | 2026-12-12 |
| **Task class** | Large feature / new system (Story Author → Architect → Developer → QA + review gates) |
| **Owner** | Tushar Saurabh |

---

## 1. Epic

**A local, multi-LLM software factory.** The user hands a coding task for any project on their Mac to the factory. A pipeline of role-based AI agents (Foreman, Triage, Analyst, Spec, Implement, Review, Verify) runs it in an isolated Docker container per task, using the best-suited LLM for each role (Claude, Codex, Gemini, or the local code-assistant/Ollama). The output is a reviewed, tested change merged into the project's default branch, installed and pushed to GitHub, plus living requirements docs (use cases, use-case diagram and sequence diagrams in Excalidraw) that are kept up to date on every iteration. Everything is visible and controllable from a local dashboard.

### Business value
- Replaces Warp Factory with no new subscription: it runs on LLM access the user already has (Claude Code, Codex CLI, Gemini CLI, local Ollama).
- Cross-model review: the code is reviewed by a different model from the one that wrote it, which raises quality.
- Requirements stay visual and traceable across iterations, for every project.
- Containers make it safe to let agents run commands unattended.

### Relationship to code-assistant
`~/Projects/code-assistant` is a coding *agent* (its own LLM tool loop on Ollama). My Factory is an *orchestrator* one layer above it. code-assistant is plugged in as a backend (`llm: local`), and its ideas carry over: the persona pipeline, mistake→correction feedback learning, per-project memory, and the benchmark harness.

---

## 2. Actors

| Actor | Description |
|---|---|
| **Developer** (primary) | The user. Submits tasks, answers questions, approves requirements, reviews and merges PRs. |
| **GitHub** | A source of tasks (labelled issues) and the destination for branches, PRs and comments. |
| **LLM backends** | Claude Code CLI, Codex CLI, Gemini CLI, code-assistant (Ollama). They do the agent work. |
| **Docker** | Runs the per-project images and the per-task containers. |
| **Scheduler/Watcher** | A background process that polls GitHub and resumes interrupted runs. |

---

## 3. Decisions (defaults accepted 2026-12-12)

| # | Topic | Decision |
|---|---|---|
| D1 | Tech stack | **Python 3.12 + FastAPI** for the orchestrator/API, **SQLite** for state, **React + Vite** for the dashboard, and a **Node** helper for Mermaid→Excalidraw conversion |
| D2 | Delivery (revised 2026-12-26, ADR-21) | **Merged automatically** at the end of a successful run: the task branch is merged into the default branch, the project's install command runs in the user's checkout, and the default branch is pushed. These are personal projects: GitHub is storage, not a review gate, so there are no pull requests. GitHub issues stay the record of the work (§20). |
| D3 | GitHub scope | Only repos **explicitly registered** with the factory are watched |
| D4 | Answering agent questions | **All three**: CLI, dashboard, and GitHub issue comments |
| D5 | Cost control | **Daily invocation cap per backend**, configurable (default 50/backend/day), with a warning at 80% |
| D6 | Container lifecycle | **Fresh container per task** from a per-project image. Dependency caches persist in named volumes. |
| D7 | Network policy | **Open by default**, restrictable per project (allow-list) |
| D8 | Use-case template | Standard **Cockburn-style** fully dressed use case (see FR-ANL-3) |
| D9 | Requirements approval gate | **Medium and large** tasks pause for approval. Small and bug tasks don't. |
| D10 | Requirements storage | **Inside each project repo** at `docs/requirements/`, versioned with the code |
| D11 | Install model | **One global install** (code in `my_factory`, `factory` command on the PATH, state in `~/.factory/`). It works on any project folder; nothing is copied into each project except an optional `.factory.yaml` and the generated `docs/requirements/`. |
| D12 | Warp | Warp Factory MCP removed; not used |

---

## 4. User stories & acceptance criteria

Each requirement has an ID for traceability. **AC** = acceptance criterion (testable).

### 4.1 Task intake

**US-1 — Manual task from the terminal**
As a developer, I want to run `factory run "<task>"` in any project folder, so that I can delegate work without leaving my terminal.
- AC-1.1 `factory run "<text>"` in a git repo creates a task for that repo and prints its task ID and dashboard URL.
- AC-1.2 `factory run --project <path> "<text>"` targets another repo.
- AC-1.3 `--file <req.md>` reads the task description from a file.
- AC-1.4 Running outside a git repo without `--project` fails with a clear message.
- AC-1.5 `--size small|medium|large|bug` overrides triage's classification.
- AC-1.6 `--follow` streams stage progress to the terminal until the task finishes or needs input.

**US-2 — Task from Claude Code**
As a developer, I want to say "factory: <task>" inside a Claude Code session, so that I can hand work off mid-conversation.
- AC-2.1 A Claude Code skill/slash command (`/factory`) submits the task for the current project and returns the task ID and URL.
- AC-2.2 The same skill can report status (`/factory status`) and relay answers.

**US-3 — Task from a GitHub issue**
As a developer, I want issues labelled `factory` in registered repos to become tasks automatically, so that I can queue work from GitHub.
- AC-3.1 The watcher polls registered repos (default every 3 min) for open issues with the `factory` label.
- AC-3.2 Each issue becomes at most one task (idempotent across restarts).
- AC-3.3 The factory comments on the issue when the task is picked up, when it needs input, and when it finishes (with the merge commit link or the failure reason).
- AC-3.4 A reply on the issue that answers a pending question resumes the task.
- AC-3.5 Images attached to the issue are downloaded and passed to the vision-capable backends (Claude/Gemini).
- AC-3.6 Removing the label from an issue whose task hasn't started cancels the task.

**US-4 — Task management**
As a developer, I want to list, inspect, answer, retry and cancel tasks.
- AC-4.1 `factory list [--project] [--status]`, `factory status <id>`, `factory answer <id> "<text>"`, `factory retry <id> [--from <stage>]`, `factory cancel <id>`, `factory logs <id> [--stage]`.
- AC-4.2 The same actions are available in the dashboard.

### 4.2 Projects

**US-5 — Register and configure projects**
As a developer, I want to register projects once and optionally tune them, so that the factory works anywhere with sensible defaults.
- AC-5.1 `factory add <path>` registers a repo (it detects the GitHub remote and stack). `factory remove`, `factory projects` list and manage them.
- AC-5.2 Unregistered repos still work for manual runs (registered implicitly, not watched).
- AC-5.3 An optional `<repo>/.factory.yaml` overrides the global config: agent→LLM mapping, enabled stages, test/lint commands, base image, resource limits, network allow-list, branch prefix, and approval gate.
- AC-5.4 An invalid `.factory.yaml` fails fast with the field-level error.

**US-6 — Per-project memory**
As a developer, I want the factory to remember project context across runs.
- AC-6.1 After each run, a per-project memory file (architecture summary, conventions, known pitfalls, recent changes) is updated and fed to agents on the next run.

### 4.3 Agent pipeline

**US-7 — Role-based pipeline**
As a developer, I want each task to flow through specialized agents, so that the work is planned, built, reviewed and verified.

| Stage | Responsibility | Default LLM | Output artifact |
|---|---|---|---|
| Foreman | Route (pick stages by size), retry/escalate, summarise | claude | `route.json`, `summary.md` |
| Triage | Clarity check, sizing, questions | gemini | `triage.json` |
| Analyst | Create/update living requirements (§4.4) | claude | `docs/requirements/**` |
| Spec | Technical plan, files to touch, test plan | claude | `spec.md` |
| Implement | Code + tests in the task worktree | codex | commits on the task branch |
| Review | HIGH/MEDIUM/LOW findings against spec and use cases | gemini (+ claude second opinion) | `review.json` |
| Fix loop | Fix HIGH+MEDIUM; re-review (max 3 rounds) | codex | commits |
| Verify | Run tests and acceptance criteria → PASS/FAIL table | claude | `verify.json` |
| Deliver | Merge into the default branch, install, push, issue comment (host-side, no LLM) | — | Merge commit URL |

- AC-7.1 Routes by size: **bug** = Triage→Implement→Review→Verify; **small** = Triage→Analyst(update-only if behaviour changes)→Implement→Review→Verify; **medium/large** = all stages, with the approval gate after Analyst.
- AC-7.2 Each agent is defined by an editable file (`agents/<name>.md`: frontmatter for LLM, tools, timeouts, output schema; body for the prompt). Project-level overrides are allowed.
- AC-7.3 Each stage writes a structured artifact validated against a JSON schema. An invalid artifact triggers one corrective retry, then the stage fails.
- AC-7.4 Review must use a **different backend** from Implement unless explicitly overridden.
- AC-7.5 The fix loop stops when there are no HIGH/MEDIUM findings or after 3 rounds; leftover findings are listed in the delivery report.
- AC-7.6 Verify produces a per-acceptance-criterion PASS/FAIL/MANUAL table; MANUAL does not count as FAIL.
- AC-7.7 Any agent can raise a **question**. The task goes to `needs_input`, the user is notified (CLI/dashboard/GitHub), and the task resumes at the same stage with the answer.
- AC-7.8 Every stage records the backend, model, start and end time, duration, exit status and log path.

**US-8 — Multi-LLM backends**
As a developer, I want to mix Claude, Codex, Gemini and my local model per role.
- AC-8.1 Backend adapters exist for `claude` (`claude -p`), `codex` (`codex exec`), `gemini` (`gemini -p`) and `local` (code-assistant CLI on Ollama).
- AC-8.2 Each adapter runs non-interactively inside the task container with the worktree as cwd, captures output, and enforces a timeout.
- AC-8.3 Each role can have a **fallback** backend, used when the primary is unavailable, rate-limited or over its daily cap; the fallback is logged.
- AC-8.4 `factory doctor` verifies each backend (installed, authenticated, reachable from a container) and reports fixes.

### 4.4 Living requirements (Analyst)

**US-9 — Visual, maintained requirements for every project**
As a developer, I want a use-case diagram, sequence diagrams and detailed use cases generated and kept current, so that I can see and validate requirements visually.
- AC-ANL-1 Output lives in the project repo:
  ```
  docs/requirements/
    use-cases.yaml                 # source of truth: actors, use cases, relations
    use-cases/UC-###.md            # detailed use cases
    diagrams/sequences/UC-###.mmd  # Mermaid sequence source
    diagrams/use-case.excalidraw
    diagrams/seq-UC-###.excalidraw
    CHANGELOG.md                   # per-iteration change summary
  ```
- AC-ANL-2 The Analyst **reads the existing requirements first and updates them incrementally**. Use-case IDs are stable and never reused; retired use cases are marked `status: retired`, not deleted.
- AC-ANL-3 Each detailed use case follows the Cockburn template: ID, title, primary/secondary actors, stakeholders & interests, preconditions, trigger, main success scenario (numbered), extensions/alternate flows, error flows, postconditions (success/failure), acceptance criteria, NFRs, related use cases, and change history.
- AC-ANL-4 The LLM never writes Excalidraw coordinates. It writes YAML (use cases) and Mermaid (sequences); a **deterministic converter** produces the `.excalidraw` files:
  - sequence diagrams via `@excalidraw/mermaid-to-excalidraw`;
  - the use-case diagram via a built-in layout engine (actors outside, use cases inside the system boundary, include/extend/association edges).
- AC-ANL-5 **Stable element IDs** (derived from the use-case/actor IDs) keep manual layout and styling edits made in the editor across regenerations; only new elements are auto-placed.
- AC-ANL-6 Each iteration appends a CHANGELOG entry (task ID, added/changed/retired use cases, rationale).
- AC-ANL-7 `factory analyze <project>` reverse-engineers the initial requirements from an existing codebase.
- AC-ANL-8 Traceability: use case → acceptance criteria → task → tests → merge commit. The delivery report lists the affected UC IDs; Review and Verify check against them.
- AC-ANL-10 (added 2026-12-31) From the Requirements page the user can request a correction of a use case (or of the use cases in general). It becomes an issue (GitHub projects) and a `correction` task: the Analyst corrects the use cases, the user approves them, then the code is checked against the corrected use cases and changed (with review and verify) only where it doesn't follow them.
- AC-ANL-9 For medium/large tasks, the task pauses in `awaiting_approval` until the user approves or requests changes (with comments that are fed back to the Analyst).

### 4.5 Containers

**US-10 — Isolated execution per project and task**
As a developer, I want every task to run in its own container built for its project, so that agents can't harm my machine or each other.
- AC-10.1 **Per-project image**, resolved in order: the project's `Dockerfile` / `.devcontainer` → the image named in `.factory.yaml` → an auto-generated image from the detected stack. Every image includes `git` and the claude/codex/gemini CLIs (layered on top if needed).
- AC-10.2 The image is rebuilt automatically when its inputs change (Dockerfile, lockfiles, `.factory.yaml` image settings).
- AC-10.3 **Per-task container**: fresh from the project image, with the task's git worktree mounted at `/workspace`, a non-root user, and no Docker socket. It is removed at the end of the task (kept on failure for debugging until `factory cleanup`).
- AC-10.4 Dependency caches (npm, pip, go, cargo) persist in per-project named volumes.
- AC-10.5 CPU/memory limits per container (configurable; defaults 2 CPU / 4 GB) and a global maximum of concurrent task containers (default 2), with at most 1 running task per project.
- AC-10.6 Credentials mounted read-only: `~/.codex/auth.json`, `~/.gemini/oauth_creds.json`; Claude through a long-lived token (`claude setup-token`) stored in the factory secret store and injected as an env var. **The GitHub token is never passed to containers.**
- AC-10.7 Containers reach local Ollama at `host.docker.internal:11434`.
- AC-10.8 Network is open by default; a per-project allow-list restricts egress (LLM APIs, package registries, and the user's own additions).
- AC-10.9 The factory checks that Docker is running at startup and before each task; if not, it fails with an actionable message (optionally runs `open -a Docker` and waits).

### 4.6 Git & delivery

**US-11 — Safe git workflow**
- AC-11.1 Each task works on a dedicated workspace and branch `factory/<task-id>-<slug>`, started from GitHub's default branch. While the task runs, the user's checkout is never modified.
- AC-11.2 Merge, install, push and issue comments are performed **on the host**; containers never receive GitHub credentials.
- AC-11.3 Delivery (revised 2026-12-26): the task branch is merged (`--no-ff`) into the latest default branch; a conflict stops that attempt with nothing changed; the factory then merges the default branch into the task branch, an agent resolves the conflict, verification runs again, and delivery is retried (at most 2 rounds, revised 2026-12-31). The user's checkout is fast-forwarded only when it is on the default branch with no uncommitted changes to tracked files. The project's `commands.install` then runs in it; if that fails, the checkout is put back and nothing is pushed. Then the default branch is pushed (one retry after merging what arrived meanwhile). A checkout that can't be updated is left alone: the merge is still pushed, the install is skipped, and the issue says so. Never force-push.
- AC-11.4 The merge commit message has the summary, the factory task and `Closes #<issue>`; the full delivery report (affected use cases, review findings left over, PASS/FAIL table, backends used) is kept with the task.
- AC-11.5 The workspace is removed right after a successful delivery, or by `factory cleanup`. A merged task is final: follow-up work is a new issue or task.

### 4.7 Dashboard

**US-12 — Local dashboard**
As a developer, I want a local web UI to see and steer all factory work.
- AC-12.1 Served at `http://localhost:<port>` (default 4600) by the factory server.
- AC-12.2 **Projects view**: registered projects, image status, active/recent tasks.
- AC-12.3 **Task view**: stage timeline with live status, per-stage artifacts, backend/model/duration, live container logs, diff, review findings, PASS/FAIL table, merge commit link.
- AC-12.4 **Requirements view**: an embedded Excalidraw editor (`@excalidraw/excalidraw`) to view and edit diagrams; save writes back to the repo; side-by-side use-case text; iteration diff highlighting (added = green, changed = amber, retired = grey) and a version picker; Approve / Request changes for the approval gate.
- AC-12.5 Actions: answer questions, approve, retry (from a stage), cancel.
- AC-12.6 Live updates through SSE/WebSocket without a page reload.
- AC-12.7 An original design (not a copy of Warp or any other product); bound to localhost only.

### 4.8 Learning & observability

**US-13 — Learn from mistakes**
- AC-13.1 After each run, mistake→correction pairs (review findings fixed, test failures fixed, tool errors recovered) are saved to `~/.factory/feedback/feedback.jsonl`, tagged with project, stage and backend.
- AC-13.2 The most relevant pairs (by project, stack and stage) are injected into the matching agents' prompts on later runs (capped, e.g. top 5).

**US-14 — Observability and cost**
- AC-14.1 Every LLM invocation is logged (backend, model, stage, duration, exit status), but prompts are logged with secrets redacted.
- AC-14.2 Daily invocation counts per backend are tracked against caps (D5); a backend over its cap triggers its fallback or a pause.
- AC-14.3 `factory stats` and the dashboard show per-backend usage, success rate and average stage duration.

### 4.9 Service operation

**US-15 — Run in the background**
- AC-15.1 `factory server start|stop|status` runs the API, dashboard, task runner and GitHub watcher as one background service (optional macOS launchd agent for start at login).
- AC-15.2 CLI commands talk to the server; if it isn't running, `factory run` starts it.
- AC-15.3 On restart, interrupted tasks resume from their last completed stage.

### 4.10 Understanding a project (M7, added 2026-12-14)

**US-16 — Chat with a project.** As a developer, I want to ask questions about a project in a chat, so that I can understand it without opening a terminal in its folder.
- AC-16.1 Every project has a **Chat** tab in the dashboard; `factory chat <project> ["question"]` asks one question, or starts an interactive session when no question is given.
- AC-16.2 Answers are **read-only**: the agent reads the code of the project's default branch but can't change files, run the project or open PRs. Changing code still goes through a task.
- AC-16.3 Conversations are multi-turn and kept: earlier turns are part of the next prompt (capped). I can list, reopen, rename and delete conversations, and start a new one.
- AC-16.4 Answers cite their sources as `path:line`, and the agent also sees the project memory and the requirements documents on the default branch.
- AC-16.5 The dashboard shows that an answer is being written and which backend is writing it. Chat calls count towards daily caps, fall back like any role, and appear in stats as `chat`.
- AC-16.6 Chat runs where tasks run (container by default) and never receives the GitHub token.

**US-17 — Architecture views with Archify, as a removable extension.** As a developer, I want an interactive architecture map and code analysis for every project, including my_factory, so that I can understand a codebase quickly, and remove the feature cleanly if I don't like it.
- AC-17.1 Archify is an **extension**, off by default: `factory ext install archify` turns it on, `factory ext remove archify` deletes its files, outputs and image and turns it off. Nothing in the core or the dashboard names Archify. Deleting its folder plus one registry line removes the code.
- AC-17.2 With it on, every project (current and future) has an **Architecture** tab offering:
  - **Code analysis**: Archify's deterministic, LLM-free analysis (module map, coupling, cycles, hotspots);
  - **Architecture diagram**: an LLM agent following Archify's skill writes a source-backed interactive diagram.
- AC-17.3 Generation runs **on demand only** (a button, or `factory archify <project> [--diagram]`); results are kept per commit in `~/.factory/archify/<project>/` (the newest 5), never in the project's repo.
- AC-17.4 Archify is pinned to a release and checksum, and runs only inside a container, never on the host. Its pages are shown sandboxed (they can't call the factory API). Its update checks are off.
- AC-17.5 my_factory is registered as a project, so it gets the same Chat and Architecture tabs.

**US-18 — Work starts from a GitHub issue.** As a developer, I want every change to a GitHub project to start as a GitHub issue, including open items a chat answer lists, so that each feature has its documentation and history on GitHub, and I decide when the factory picks it up.

- AC-18.1 In a chat answer about a GitHub project, each list item, and the whole answer, has **Make issue**. It opens an editable draft (title, description). The issue records the question and the commit the answer was read at.
- AC-18.2 A chat-made issue goes to the **backlog**: it has no `factory` label, and nothing starts. **Start work** in the chat, `factory issue start <n>`, or adding the label on GitHub pulls it in. The project is then watched, and the watcher turns the issue into a task at once (or at its next poll).
- AC-18.3 The answer lists its issues: backlog, or the task the factory made from it.
- AC-18.4 For a GitHub project, the dashboard's New task, `factory submit` and `/factory` file a labelled issue instead of a task directly. `factory issue new [--start]` files one from the terminal. A `size:<bug|small|medium|large>` label carries the size to the task.
- AC-18.5 Projects without a GitHub remote keep direct tasks. `factory run` stays an explicit local escape hatch: it notes the issue-first way and runs without an issue.
- AC-18.6 Issues are created on the host through `gh`, as the user. Missing labels are created. Tests never reach the real GitHub.

### 4.11 Chat memory (M8, added 2026-12-17)

**US-19 — The chat remembers, through a swappable memory.** As a developer who uses the project chat to work out requirements over many back-and-forth sessions, I want the chat to remember what I told it and what we decided, across conversations, so that I don't have to repeat details (like hardware I described days ago). The memory must be a plug-in, so that I can compare approaches (a memory folder the agent manages, Hindsight, and whatever comes next) and swap them without changing the chat.

- AC-19.1 **Short-term window never drops my own words first.** Within one conversation, every question I asked is sent with the next prompt (up to a cap), and full answers fill the rest of the budget newest-first. A message too long for the remaining budget is skipped, not a reason to stop looking further back. This holds with memory turned off.
- AC-19.2 **Long-term memory is per project.** What the chat remembers about a project is available in every conversation about that project, including new ones, and in `factory chat`. Other projects never see it.
- AC-19.3 **Plug and play.** The memory provider is chosen by one config value (`chat.memory.provider`, project-overridable; default `none` until I pick one). The chat code never names a provider. A provider lives in its own folder plus one registry line, so adding or removing one touches nothing else. A provider can add text to the prompt, mount a folder into the chat container, and record an exchange after the answer.
- AC-19.4 **Folder provider** (the memory-folder approach): the agent gets a per-project folder, writable, beside the read-only code, with instructions to read it first and to record facts, decisions and my preferences as plain Markdown. Only that folder is writable; the code snapshot stays read-only.
- AC-19.5 **Hindsight provider**: runs in its own container, never on the host. Before answering, the factory recalls what's relevant to my question and adds it to the prompt; after answering, it retains the exchange. If Hindsight is down or slow, the chat still answers (without long-term memory) and says so.
- AC-19.6 **I can see and correct the memory.** The dashboard shows, per project, what the active provider remembers, and lets me clear it. For the folder provider I can read and edit the files. Answers say when memory was used.
- AC-19.7 **Safety.** Memory never stores the GitHub token or other secrets the factory knows; nothing from memory reaches task containers or the pipeline yet (chat only in M8). Memory data lives under `~/.factory`, never in the project's repo.
- AC-19.8 **Comparable.** A built-in evaluation tells a fixed set of facts in one conversation and asks about them in another, then scores each provider the same way, so I can compare providers on my own machine. Tests use fakes; nothing calls a real model or a real Hindsight.

---

## 5. Non-functional requirements

| Area | Requirement |
|---|---|
| **Security** | Agents act only inside the task container/worktree. The GitHub token stays on the host. Credentials are mounted read-only and redacted from logs. The dashboard is bound to localhost. No secrets are written into project repos or prompts. |
| **Reliability** | Resumable from the last completed stage. Every external call has a timeout. Retries use backoff. Idempotent GitHub intake. |
| **Isolation** | One container per task, non-root, resource-limited, no Docker socket. |
| **Performance** | Task start (container up, image cached) < 15 s. Dashboard pages < 1 s locally. Watcher poll cost is negligible. |
| **Portability** | macOS (primary, Apple Silicon), Docker Desktop. Linux compatible where possible. |
| **Maintainability** | Agents, prompts, schemas and routes are data files, not code. Backends are plugins behind one adapter interface. |
| **Testability** | ≥ 80% coverage overall, ≥ 90% for new orchestration code. A fake LLM backend for deterministic pipeline tests. E2E test on a sample repo. |
| **Privacy** | All state is local (`~/.factory/`). Nothing is sent anywhere except to the chosen LLM providers and GitHub. |
| **Usability** | Clear, actionable errors. `factory doctor` for setup diagnostics. |

---

## 6. Dependencies & prerequisites

- Docker Desktop **running** (installed; it was not running on 2026-12-12).
- `claude` 2.1.x, `codex` 0.147, `gemini` 0.3.3 — installed. Container auth must be validated (Claude needs `claude setup-token`).
- `gh` authenticated (✓ as of 2026-12-12), `git` 2.50, Node 20, Python 3.12 — installed.
- Ollama + code-assistant for the `local` backend (optional).
- `@excalidraw/excalidraw`, `@excalidraw/mermaid-to-excalidraw` (npm).

## 7. Risks & open technical questions (for the Architect phase)

| Risk | Mitigation to evaluate |
|---|---|
| The Claude Code login is in the macOS Keychain, so it isn't usable in Linux containers | `claude setup-token` long-lived token; spike first |
| CLI OAuth token refresh writes back to the auth files (read-only mount may break refresh) | Copy the creds into the container per task and sync refreshed tokens back on the host; spike |
| CLI flags and non-interactive behaviour change across versions | Pin versions in the image; adapter contract tests; `factory doctor` |
| Subscription rate limits/quotas | Daily caps, fallbacks, backoff |
| LLM output not matching schemas | JSON-schema validation + one corrective retry |
| Use-case diagram layout quality | Deterministic layout engine + preservation of manual edits |
| code-assistant's CLI may not expose a clean non-interactive mode | Verify its `--req-file`/`--pipeline` flags; add a thin wrapper if needed |
| Apple Silicon image compatibility (arm64) | Multi-arch base images |

## 8. Out of scope (v1)

- Cloud execution / running while the Mac is off.
- Slack, Linear, Jira integrations.
- Auto-merge of PRs.
- Multi-user, auth, remote dashboard access.
- Recreating Warp Factory's (or any product's) UI.
- GitLab / Azure DevOps (GitHub only).

## 9. Suggested delivery phases (input to the Architect)

1. **Core**: config, project registry, task store, CLI, fake + claude/codex/gemini adapters, worktrees, pipeline with schemas, host-side delivery.
2. **Containers**: per-project images, per-task containers, credential injection, `factory doctor`.
3. **Living requirements**: Analyst stage, YAML/Mermaid → Excalidraw converter, `factory analyze`.
4. **Dashboard**: projects/tasks/logs, then requirements view with the Excalidraw editor and the approval gate.
5. **GitHub intake**: watcher, comments, answers via comments.
6. **Learning & stats**: feedback loop, caps, stats; `local` backend via code-assistant.
