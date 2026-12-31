# My Factory — Technical Design

| | |
|---|---|
| **Status** | Draft v1 — Phase 2 (Architect) for review |
| **Date** | 2026-12-12 |
| **Input** | [`docs/requirements/REQUIREMENTS.md`](../requirements/REQUIREMENTS.md) (Draft v1, defaults accepted) |

---

## 0. Spike results (run 2026-12-12)

These were checked by experiment before designing, on Docker 29.10.1, aarch64, 12 CPUs.

| # | Question | Result | Design consequence |
|---|---|---|---|
| S1 | Do the CLIs install in a Linux arm64 container? | ✅ `node:20-bookworm-slim` + npm: codex 0.177.3, gemini 0.73.0, claude 2.1.346 | One shared **factory toolchain layer** |
| S2 | Codex auth in a container using a copy of `~/.codex/auth.json` | ✅ `codex exec` answered "OK" | Copy-in works, but the file holds refresh tokens → see S5 |
| S3 | Gemini auth in a container using a copy of `~/.gemini/oauth_creds.json` | ❌ "Manual authorization is required" (the host CLI is 0.3.3 with an old settings schema; its creds aren't usable by 0.73) | **Can't reuse host creds** → log in once *inside* a container |
| S4 | Claude auth in a container | ❌ "Not logged in" as expected (the macOS creds are in the Keychain) | Same: log in inside a container, or use `claude setup-token` |
| S5 | Do tokens get rewritten? | Codex `auth.json` carries `tokens` + `last_refresh`; Gemini carries `refresh_token`/`expiry_date` | Creds must live somewhere **writable and persistent** → Docker **credential volumes** (ADR-3) |
| S6 | Headless/structured output | claude `-p --output-format json`; codex `exec --json --output-schema F -o F`; gemini `-p -o json --approval-mode yolo` (in-container version) | Adapters standardise on "write the artifact file + JSON stdout" |
| S7 | code-assistant non-interactive? | `ca --pipeline --req-file` triggers the first turn and then **enters the REPL** | Needs a small `--non-interactive` (exit-after-run, auto-approve in sandbox) patch in code-assistant (M6) |
| S8 | Do git worktrees work inside a container? | Analysis: a worktree's `.git` is a file pointing to the *host* absolute path of the main repo, which doesn't exist in the container | Use an **isolated local clone** per task instead (ADR-1) |

The spike image `factory-spike` is still on the machine; `docker rmi factory-spike` removes it.

---

## 1. Architecture overview

```mermaid
flowchart LR
  subgraph Host[macOS host]
    CLI[factory CLI<br/>typer] -->|HTTP| API
    CC[Claude Code /factory skill] -->|HTTP| API
    subgraph Server[factory server - one process]
      API[FastAPI REST + SSE]
      RUN[Task Runner<br/>asyncio workers]
      WATCH[GitHub Watcher]
      DIAG[Diagram Builder<br/>python]
      API --- RUN
      WATCH --> RUN
      RUN --> DIAG
    end
    UI[Dashboard<br/>React + Vite + Excalidraw] -->|HTTP/SSE| API
    DB[(SQLite<br/>~/.factory/factory.db)]
    FS[(~/.factory/<br/>workspaces, tasks, logs)]
    GH[gh CLI<br/>host-only credentials]
    Server --- DB
    Server --- FS
    RUN --> GH
    WATCH --> GH
  end
  subgraph Docker[Docker Desktop]
    TC1[task container<br/>project image]
    TC2[task container<br/>project image]
    CV[(credential volumes<br/>claude / codex / gemini)]
    CV -.mounted.-> TC1
    CV -.mounted.-> TC2
  end
  RUN -->|docker SDK: create / exec / rm| Docker
  TC1 -->|HTTPS| LLM[(Anthropic / OpenAI / Google)]
  TC1 -->|host.docker.internal:11434| OLL[Ollama on host]
  GH --> GitHub[(GitHub)]
```

**Key principles**
1. **Orchestrator, not agent.** The server never runs an LLM tool loop itself. It prepares context, runs a CLI agent inside the task container, validates the artifact, and moves the state machine on.
2. **The host holds the power.** GitHub credentials, pushing, PRs and comments stay on the host. Containers get only the workspace, task files, and LLM credentials.
3. **Data, not code.** Agents, prompts, routes, and artifact schemas are files you can edit.
4. **Everything is resumable.** All state lives in SQLite plus files; each stage is a checkpoint.

---

## 2. Technology choices

| Concern | Choice | Why |
|---|---|---|
| Language (core) | Python 3.12 | Matches code-assistant (shared ideas/code); good subprocess/docker/yaml libraries |
| Packaging | Poetry, console script `factory` (installed with `pipx install -e .`) | User preference; global command |
| CLI | Typer + Rich | Same as code-assistant |
| API/server | FastAPI + Uvicorn, SSE via `sse-starlette` | Async, typed, simple streaming |
| Models/validation | Pydantic v2 (artifact models → JSON Schema export) | One source for validation *and* `codex --output-schema` |
| DB | SQLite (WAL) via SQLAlchemy 2.0 + Alembic migrations | Local, zero-ops, migratable |
| Containers | `docker` Python SDK | Typed control of build/create/exec/logs |
| YAML | `ruamel.yaml` (round-trip) | Keeps comments/order in user-edited YAML |
| Templating | Jinja2 | Prompts, use-case markdown, PR bodies |
| Dashboard | React 18 + TypeScript + Vite, TanStack Query, `@excalidraw/excalidraw` | Excalidraw is a React component |
| Diagram generation | **Pure Python layout engine** writing `.excalidraw` JSON (ADR-2) | Deterministic, stable IDs, no DOM/Node needed |
| GitHub | `gh` CLI subprocess (`gh api`, `gh pr create`) | Already authenticated; token never handled by us |
| Tests | pytest, pytest-asyncio, coverage; Vitest + Playwright for the UI | User's preferred stack |

---

## 3. Repository layout (`my_factory`)

```
my_factory/
├── pyproject.toml
├── start.sh
├── src/factory/
│   ├── cli/                 # typer app: run, list, status, answer, retry, cancel, logs,
│   │                        #   add/remove/projects, analyze, login, doctor, server, cleanup, stats
│   ├── server/              # FastAPI app, routes (projects, tasks, requirements, events), SSE hub
│   ├── core/
│   │   ├── config.py        # global + project config loading/merging (pydantic)
│   │   ├── models.py        # SQLAlchemy ORM
│   │   ├── store.py         # repositories / unit of work
│   │   ├── states.py        # task & stage state machines
│   │   └── events.py        # event bus → DB + SSE
│   ├── pipeline/
│   │   ├── engine.py        # route resolution, stage execution loop, resume
│   │   ├── context.py       # builds the per-stage context bundle
│   │   ├── artifacts.py     # pydantic artifact models + schema export + validation
│   │   └── routes.yaml      # bug/small/medium/large stage lists + gates
│   ├── agents/              # default agent definitions (markdown + frontmatter)
│   │   ├── triage.md  analyst.md  spec.md  implement.md  review.md  verify.md  foreman.md
│   ├── backends/
│   │   ├── base.py          # Backend protocol
│   │   ├── claude.py  codex.py  gemini.py  local.py  fake.py
│   ├── containers/
│   │   ├── images.py        # project image resolution, build, hash-based rebuild
│   │   ├── toolchain/       # Dockerfile fragments for the factory toolchain layer
│   │   ├── runtime.py       # task container lifecycle, exec, logs, limits
│   │   ├── credentials.py   # credential volumes, `factory login`
│   │   └── network.py       # egress proxy sidecar + allow-lists
│   ├── git/
│   │   ├── workspace.py     # isolated local clone per task, branch, commit
│   │   └── delivery.py      # push, draft PR, PR body (host-side gh)
│   ├── github/watcher.py    # poll labelled issues, comments, answers, attachments
│   ├── requirements/
│   │   ├── schema.py        # use-cases.yaml model
│   │   ├── render_md.py     # UC-###.md from YAML via Jinja
│   │   ├── mermaid.py       # .mmd export (for GitHub previews)
│   │   ├── layout_usecase.py
│   │   ├── layout_sequence.py
│   │   ├── excalidraw.py    # element builders, merge-with-existing (stable IDs)
│   │   └── diff.py          # semantic diff between two revisions
│   ├── learning/feedback.py # mistake→correction extraction + retrieval
│   └── metering.py          # invocation log, daily caps, fallbacks
├── dashboard/               # React app (built into src/factory/server/static)
├── tests/                   # unit / integration / e2e, fixtures/sample-repo
└── docs/{requirements,design}/
```

**State home** (`~/.factory/`):
```
config.yaml            # global config
secrets/claude.token   # optional, chmod 600 (if using setup-token)
factory.db
workspaces/<task-id>/  # isolated clone (mounted at /workspace)
tasks/<task-id>/       # in/ (prompts, context, attachments), out/ (artifacts), logs/
feedback/feedback.jsonl
memory/<project-id>.md
```

---

## 4. Configuration

### 4.1 Global `~/.factory/config.yaml`
```yaml
server: { port: 4600, host: 127.0.0.1 }
limits: { max_concurrent_tasks: 2, container: { cpus: 2, memory: 4g } }
github: { poll_seconds: 180, label: factory }
backends:
  claude: { model: null, daily_cap: 50 }     # null = CLI default
  codex:  { model: null, daily_cap: 50 }
  gemini: { model: null, daily_cap: 50 }
  local:  { model: qwen2.5-coder:14b, daily_cap: 1000, ollama_url: http://host.docker.internal:11434 }
roles:
  triage:    { backend: gemini, fallback: claude }
  analyst:   { backend: claude, fallback: gemini }
  spec:      { backend: claude, fallback: codex }
  implement: { backend: codex,  fallback: claude }
  review:    { backend: gemini, fallback: claude, second_opinion: claude }
  verify:    { backend: claude, fallback: codex }
  foreman:   { backend: claude, fallback: gemini }
pipeline: { fix_rounds: 3, approval_gate: [medium, large] }
network: { default: open }
```

### 4.2 Project `<repo>/.factory.yaml` (optional; deep-merged over global)
```yaml
roles: { implement: { backend: claude } }
commands: { setup: "npm ci", test: "npm test", lint: "npm run lint" }
image: { dockerfile: docker/dev.Dockerfile }   # or: { name: "python:3.12" }, or omit = auto
limits: { container: { memory: 8g } }
network: { mode: restricted, allow: [registry.npmjs.org, api.stripe.com] }
branch_prefix: factory/
requirements: { path: docs/requirements, approval_gate: [medium, large] }
```

Validated with pydantic. Errors report the field path (AC-5.4). `factory config show [--project]` prints the merged result.

---

## 5. Data model (SQLite)

```mermaid
erDiagram
  PROJECT ||--o{ TASK : has
  TASK ||--o{ STAGE_RUN : has
  STAGE_RUN ||--o{ INVOCATION : makes
  TASK ||--o{ QUESTION : raises
  TASK ||--o{ EVENT : emits
  TASK ||--o| GITHUB_LINK : "from issue"
  PROJECT { text id PK; text name; text path; text remote; text default_branch; bool watched; text image_tag; text image_hash; json stack }
  TASK { text id PK; text project_id FK; text title; text body; text source; text size; text status; text current_stage; text branch; text pr_url; text container_id; json route; datetime created_at; datetime updated_at }
  STAGE_RUN { int id PK; text task_id FK; text stage; int attempt; text status; text backend; text model; text artifact_path; datetime started_at; datetime ended_at; text error }
  INVOCATION { int id PK; int stage_run_id FK; text backend; text model; int exit_code; real seconds; bool fallback; date day }
  QUESTION { int id PK; text task_id FK; text stage; text text; text answer; text answered_via; datetime asked_at; datetime answered_at }
  EVENT { int id PK; text task_id FK; text type; json payload; datetime at }
  GITHUB_LINK { text task_id PK; text repo; int issue_number; int last_comment_id }
```

Task IDs are short sortable IDs such as `t-20261212-a3f9`. `GITHUB_LINK(repo, issue_number)` is unique, which makes intake idempotent (AC-3.2).

---

## 6. Task lifecycle

### 6.1 Task state machine
```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> preparing: worker free & project lock acquired
  preparing --> running: clone + image + container ready
  running --> needs_input: agent raised question
  needs_input --> running: answer received
  running --> awaiting_approval: analyst done (gate)
  awaiting_approval --> running: approved
  awaiting_approval --> running: changes requested (re-run analyst)
  running --> delivering: verify done
  delivering --> done: PR opened
  running --> failed: stage failed after retries & fallback
  preparing --> failed
  queued --> cancelled
  running --> cancelled
  needs_input --> cancelled
  failed --> queued: retry [--from stage]
```
- While `needs_input` / `awaiting_approval`, the task container is **stopped** (not removed), which frees the concurrency slot. It is restarted on resume.
- On server restart, `running`/`preparing` tasks are re-queued and resume at the first stage without a `succeeded` StageRun (AC-15.3).

### 6.2 Routes (`pipeline/routes.yaml`)
```yaml
bug:    [triage, implement, review_loop, verify, deliver]
small:  [triage, analyst?, implement, review_loop, verify, deliver]   # analyst? = only if triage says behaviour changes
medium: [triage, analyst, gate:approval, spec, implement, review_loop, verify, deliver]
large:  [triage, analyst, gate:approval, spec, implement, review_loop, verify, deliver]
```
`review_loop` = review → (HIGH/MEDIUM present? implement-fix → review)×≤3. `--size` skips triage's sizing, but triage still checks clarity.

### 6.3 Foreman (ADR-4)
Routing, retries, and fallbacks are **deterministic engine code**. The Foreman *LLM* is used only where judgment pays off:
1. after a stage fails twice: decide `retry_with_hint | fallback_backend | ask_user | fail` (artifact `foreman_decision`);
2. at delivery: write the PR title/body and the task summary.

### 6.4 Sequence: a medium task from a GitHub issue
```mermaid
sequenceDiagram
  participant GH as GitHub
  participant W as Watcher
  participant R as Runner
  participant D as Docker
  participant A as Agent CLI (in container)
  participant U as Developer
  W->>GH: gh api issues?labels=factory
  W->>R: create task (idempotent) + comment "picked up"
  R->>R: clone repo → ~/.factory/workspaces/t-…, branch factory/t-…
  R->>D: ensure project image, create container (+cred volumes, limits)
  loop each stage
    R->>R: build context bundle → tasks/t-…/in/<stage>/
    R->>D: exec backend CLI (prompt via stdin)
    D->>A: run in /workspace
    A-->>R: out/<stage>.json (+ code changes)
    R->>R: validate schema, commit changes, record StageRun
    alt questions.json present
      R->>GH: comment question
      U->>GH: reply
      W->>R: answer → resume
    end
  end
  R->>R: analyst done → awaiting_approval
  U->>R: approve (dashboard / CLI / "/approve" comment)
  R->>GH: git push (host), gh pr create --draft, comment PR link
  R->>D: remove container
```

---

## 7. Agents & backends

### 7.1 Agent definition file (`agents/<role>.md`)
```markdown
---
role: review
writes_code: false            # read-only: engine verifies the workspace is unchanged afterwards
output: review_report         # artifact model name → JSON schema
timeout_minutes: 20
context: [spec, diff, use_cases, memory, feedback]
---
You are the Review agent for {{ project.name }} …
Write your result as JSON to /factory/out/review.json matching /factory/in/schema.json.
If you need information from the developer, write /factory/out/questions.json and stop.
```
Lookup order: `<repo>/.factory/agents/<role>.md` → `~/.factory/agents/<role>.md` → built-in.

### 7.2 Container mount contract
| Path | Mode | Content |
|---|---|---|
| `/workspace` | rw (ro intent for read-only roles) | the task's isolated clone |
| `/factory/in` | ro | `prompt.md`, `schema.json`, `context/` (spec, diff, use cases, memory, feedback, attachments) |
| `/factory/out` | rw | artifact JSON, `questions.json`, optional notes |
| `/home/agent/.claude`, `.codex`, `.gemini` | rw | credential volumes (ADR-3) |

### 7.3 Backend protocol
```python
class Backend(Protocol):
    name: str
    def command(self, req: AgentRequest) -> list[str]: ...   # argv run via docker exec
    def parse(self, result: ExecResult) -> AgentResponse: ...  # usage, final message, errors
    def classify_error(self, result: ExecResult) -> ErrorKind  # AUTH | RATE_LIMIT | TIMEOUT | TOOL | OTHER
```
| Backend | Write roles | Read-only roles |
|---|---|---|
| claude | `claude -p --output-format json --dangerously-skip-permissions [--model M]` | `claude -p --output-format json --allowedTools Read,Grep,Glob,Write(/factory/out/**)` |
| codex | `codex exec --json -C /workspace --dangerously-bypass-approvals-and-sandbox --output-schema /factory/in/schema.json -o /factory/out/last.txt [-m M]` | `codex exec … -s read-only` (artifact taken from `-o`/schema output) |
| gemini | `gemini -p "" -o json --approval-mode yolo [-m M]` (prompt on stdin) | `gemini … --approval-mode default --allowed-tools read_file,glob,search_file_content,write_file` |
| local | `ca --pipeline --non-interactive --req-file /factory/in/prompt.md` (after the M6 patch) | `ca --quick …` |
| fake | scripted responses from fixtures (for tests) | |

Bypassing permissions is acceptable **only because** the container is the sandbox: non-root, no Docker socket, resource-limited, optional egress allow-list. Read-only roles are enforced twice: by the CLI flags, and by the engine checking `git status --porcelain` after the stage (a dirty tree is reverted and the stage flagged).

Exact flags are pinned per CLI version in `backends/*.py` and covered by contract tests (`factory doctor --deep` runs a one-token prompt per backend in a container).

### 7.4 Artifacts (pydantic → JSON Schema)
`TriageReport{clear, size, behaviour_change, questions[], summary}` ·
`AnalystReport{changed_use_cases[], added[], retired[], rationale}` ·
`Spec{approach, files[], steps[], test_plan[], acceptance_criteria[{id, uc_ref, text}]}` ·
`ReviewReport{findings[{severity, file, line, issue, suggestion, uc_ref}], verdict}` ·
`VerifyReport{results[{criterion_id, status: PASS|FAIL|MANUAL, evidence}], tests_run, verdict}` ·
`ForemanDecision`, `DeliverySummary{pr_title, pr_body}` ·
`Questions{questions[{id, text, options?}]}`.
An invalid artifact → one corrective retry with the validation errors appended → otherwise the stage fails (AC-7.3).

### 7.5 Metering & fallback
Before each invocation: if `count(backend, today) >= daily_cap` → use the role's fallback (logged, `fallback=true`). On `RATE_LIMIT`/`AUTH` errors → fallback immediately. On `TIMEOUT`/`OTHER` → retry once, then fallback, then ask the Foreman. Warnings at 80% are published as events and shown in the dashboard and CLI (AC-14.2).

---

## 8. Containers

### 8.1 Images
```
project image  = <base> + factory toolchain layer
base           = project Dockerfile | .devcontainer | .factory.yaml image | auto (detected stack)
toolchain      = node 20 (if missing), git, ca-certificates, claude/codex/gemini CLIs (pinned),
                 user `agent` (uid 1000), /factory dirs
tag            = factory/<project-id>:<sha256(inputs)[:12]>
```
- **Auto base by stack**: Node → `node:20-bookworm-slim`; Python → `python:3.12-slim`; Go → `golang:1.23`; Rust → `rust:1-slim`; Java → `eclipse-temurin:21`; mixed/unknown → `mcr.microsoft.com/devcontainers/base:bookworm`. All multi-arch.
- **Rebuild** when the hash of (base spec, Dockerfile/devcontainer content, lockfiles, toolchain version) changes (AC-10.2). Builds stream to the dashboard.
- `commands.setup` (e.g. `npm ci`) runs per task at container start, against **per-project cache volumes** (`factory-cache-<project>-npm`, `-pip`, …) (AC-10.4).

### 8.2 Task container
`docker create` with: the mounts in §7.2, `user=agent`, `cpus`, `mem_limit`, `pids_limit=512`, `cap_drop=ALL`, `security_opt=no-new-privileges`, `extra_hosts=host.docker.internal:host-gateway`, label `factory.task=<id>`. It runs `sleep infinity`; stages are `docker exec`s. It is removed on success; kept on failure until `factory cleanup` (AC-10.3).

### 8.3 Credential volumes (ADR-3)
- Volumes: `factory-cred-claude`, `factory-cred-codex`, `factory-cred-gemini`, mounted rw at the CLI's home config path.
- **`factory login <backend>`** starts an interactive container with that volume, runs the CLI's own login (`claude` → `/login`, or `claude setup-token`; `codex login --device-auth`; `gemini` OAuth), and exits. Token refreshes persist naturally.
- Bootstrap shortcut for codex: `factory login codex --import` copies `~/.codex/auth.json` in (proven to work in S2).
- Concurrent refresh race: two task containers sharing a volume could both refresh. Mitigation: `max_concurrent_tasks` default 2, plus a per-backend `flock` wrapper around each invocation. Accepted as a low risk for v1.
- The GitHub token is never mounted or passed in (AC-10.6).

### 8.4 Network (AC-10.8)
- `open` (default): bridge network.
- `restricted`: the container joins an `internal` network with no route out; its only egress is a per-factory **egress proxy** sidecar (tinyproxy) with a domain allow-list (LLM API hosts + package registries + project additions). `HTTPS_PROXY`/`HTTP_PROXY` are set in the container (gemini also gets `--proxy`). It needs verification per CLI → an M5 spike.
- **As built (M5)**, `containers/network.py`: one internal network `factory-net-<project>` and one proxy `factory-egress-<project>` per project (allow-lists differ per project), image `factory/egress:1` (alpine + tinyproxy, read-only, no capabilities). Allow-list = `DEFAULT_ALLOW` (anthropic.com, claude.ai, openai.com, chatgpt.com, the Gemini API hosts, npm/PyPI/Go/crates/RubyGems/Maven registries) + `network.allow`; each entry also covers its subdomains, and anything that isn't a plain host name is a config error. The proxy is recreated when the allow-list changes (hash label) and removed by `factory cleanup --all`. Task containers get `HTTPS_PROXY`/`HTTP_PROXY` (and lower-case and `npm_config_*` variants) through `docker exec -e`. **Spike result**: allowed hosts are reached, others (and look-alikes such as `evil-anthropic.com`) get a 403 from the proxy, and direct connections can't even resolve DNS. claude and codex answer prompts through the proxy using the HTTPS_PROXY variables alone, so no `--proxy` flag is needed. gemini reaches its API through the proxy, but could not be confirmed end to end because the test API key was refused by Google on every route, open network and host included. Its telemetry host (`play.googleapis.com`) is refused and the CLI carries on.

### 8.5 Docker availability (AC-10.9)
A `docker.ping()` check at server start and before each task. If it fails: run `open -a Docker` and wait up to 90 s, otherwise fail the task with an actionable message.

### 8.6 As built (M2)
- `runtime.mode: container` (default) or `host` (the M1 behaviour), in the global config or `.factory.yaml`. Code: `containers/{docker,images,runtime,credentials}.py`.
- **Toolchain layer**: a private Node (`COPY --from=node:20-bookworm-slim /usr/local /opt/factory-node`), so the project's own Node is never replaced. CLIs are pinned in `runtime.toolchain` (claude 2.1.346, codex 0.177.3, gemini 0.73.0). `/opt/factory/bin/<cli>` wrappers run native binaries directly (claude ships one) and JS entry points on the private Node. git/ca-certificates/coreutils come via apt/apk/microdnf. User uid 1000, `HOME=/home/agent`, with `CODEX_HOME`, `CLAUDE_CONFIG_DIR` and the cache variables pointing into volumes.
- **Base resolution**: `.factory.yaml image.dockerfile|name` → `.devcontainer/devcontainer.json` (`image` or `build.dockerfile`, JSONC) → root `Dockerfile` → stack image → `debian:bookworm-slim`. A project Dockerfile is built first as `factory/<project>-base:<hash>`. Tag = `factory/<project>:<sha256(toolchain rev, base spec/Dockerfile content, toolchain config)[:12]>`. Build output goes to `~/.factory/images/*.build.log`. (Lockfile hashing is deferred: setup runs per task anyway.)
- **Task container** `factory-<task>`: mounts the workspace at `/workspace` and `~/.factory/tasks/<task>` at `/factory`, the 3 credential volumes, and `factory-cache-<project>` at `~/.cache`. Limits: `--cap-drop ALL`, `no-new-privileges`, cpus/memory, pids 1024. Stages are `docker exec -i … timeout -k 10 <s> <cli>`. Paths in prompts and requests are translated by `Executor.agent_path`. `commands.setup` runs once, after creation. Paused (stopped) while waiting for input; removed when done or cancelled; kept when failed (`factory cleanup`).
- **Inside containers** every stage runs with full autonomy (claude `--dangerously-skip-permissions`, gemini `--approval-mode yolo`, codex `--dangerously-bypass-approvals-and-sandbox`, whose Landlock/seccomp sandbox can't nest in an unprivileged container). Review and verify must run tests. The engine reverts any change a read-only stage makes. On the host, read-only claude stages may also run `commands.test/lint/setup`.
- Stack detection falls back to the most common tracked source extension when a repo has no manifest (e.g. loose `*.py` → the Python image), and it is re-detected on every run.
- **Credentials** (ADR-3, refined by ADR-11): `factory login claude` stores a `claude setup-token` token (0600, `~/.factory/secrets/claude.token`) → `CLAUDE_CODE_OAUTH_TOKEN`. `factory login codex` imports `~/.codex/auth.json` into its volume (`--device` for an in-container login). Gemini uses `GEMINI_API_KEY`/`GOOGLE_API_KEY` from the environment (or `--interactive`). Values listed in `runtime.env_passthrough` are passed with `docker exec -e NAME` (the value comes from the environment, never argv). `factory doctor [--deep]` checks Docker, the toolchain image and each credential, and `--deep` sends a one-word prompt from a container.

---

## 9. Git workspace & delivery (ADR-1)

1. `git clone --local --no-checkout <project.path> ~/.factory/workspaces/<task>` (objects are hard-linked, so it's fast and self-contained), then `git remote set-url origin <github-url>` and `git fetch origin <default_branch>`.
2. `git checkout -b factory/<task>-<slug> origin/<default_branch>` (based on the **remote** default branch, not the user's local, possibly dirty state).
3. After each write stage, the engine (host) runs `git add -A && git commit -m "factory(<stage>): <summary>"` using a factory author identity (`Factory <user.email>` with a `Co-authored-by: <backend>` trailer).
4. Delivery (host, revised 2026-12-26): merge into the default branch, sync the user's checkout, install, push. See §22. Never force-push.
5. Cleanup: right after a successful delivery (or on `factory cleanup`), delete the workspace and task container.

While a task runs, the user's own checkout is never touched (AC-11.1); delivery may fast-forward it (§22).

---

## 10. Living requirements

### 10.1 Source of truth: `docs/requirements/use-cases.yaml`
```yaml
version: 3                       # bumped every Analyst iteration
system: { name: "Checkout Service" }
actors:
  - { id: A-customer, name: Customer, kind: primary }
  - { id: A-payment, name: Payment Gateway, kind: system }
use_cases:
  - id: UC-001
    title: Place order
    status: active               # active | retired
    primary_actor: A-customer
    secondary_actors: [A-payment]
    stakeholders: [{ who: Customer, interest: "Fast, correct charge" }]
    preconditions: ["Cart is not empty"]
    trigger: "Customer clicks Place order"
    main_flow: ["System validates cart", "System requests payment", "System confirms order"]
    extensions: [{ at: 2, condition: "Payment declined", steps: ["System shows error", "Return to step 1"] }]
    postconditions: { success: ["Order persisted"], failure: ["No charge made"] }
    acceptance_criteria: [{ id: UC-001-AC1, text: "Order is persisted only after payment succeeds" }]
    nfr: ["p95 < 500ms"]
    relations: [{ type: include, target: UC-004 }]
    sequence:
      participants: [{ id: customer, actor: A-customer }, { id: api, name: "Checkout API" }, { id: pay, actor: A-payment }]
      steps:
        - { from: customer, to: api, msg: "POST /orders" }
        - { from: api, to: pay, msg: "charge(amount)" }
        - alt:
            - { when: "approved", steps: [{ from: pay, to: api, msg: "ok", reply: true }] }
            - { when: "declined", steps: [{ from: pay, to: api, msg: "declined", reply: true }] }
        - { from: api, to: customer, msg: "201 Created", reply: true }
    history: [{ version: 3, task: t-20261212-a3f9, change: "Added declined-payment extension" }]
```
**The LLM edits only this YAML (ADR-5).** Everything else is generated, so formatting stays consistent and the template is guaranteed.

### 10.2 Generation pipeline (deterministic, Python)
```
use-cases.yaml ──validate──► render_md ──► use-cases/UC-###.md      (Cockburn template)
              ├────────────► mermaid   ──► diagrams/sequences/UC-###.mmd  (GitHub preview)
              ├──► layout_usecase ──┐
              └──► layout_sequence ─┴─► excalidraw.merge(existing) ──► diagrams/*.excalidraw
              └──► CHANGELOG.md (append entry from AnalystReport)
```
- **Use-case diagram layout**: the system boundary rectangle; use cases as ellipses in a grid inside it, ordered by a primary-actor clustering heuristic; primary actors as stick-figure groups on the left, secondary/system actors on the right; association lines; `«include»`/`«extend»` dashed arrows with labels.
- **Sequence layout**: participants evenly spaced along the top (actor glyph or box); dashed lifelines; messages stacked vertically (solid = call, dashed = reply); `alt`/`opt`/`loop` frames as labelled rectangles with separators; self-messages as loops.
- **Stable element IDs** (AC-ANL-5): `uc:UC-001`, `actor:A-customer`, `edge:A-customer>UC-001`, `seq:UC-001:p:api`, `seq:UC-001:m:3`, ….
- **Merge with existing file**: for each element ID that already exists, keep the user's `x, y, width, height, angle, strokeColor, backgroundColor, fillStyle, fontSize`; regenerate text and bindings; auto-place only new IDs (next free slot); drop removed IDs; style retired use cases grey/dashed. Message order changes in a sequence re-flow vertical positions, but keep horizontal participant positions the user set.

### 10.3 Analyst stage contract
Inputs: the current YAML (from the task branch), the task text, triage output, repo memory, and a code map. Output: the updated YAML (written in the workspace) + `AnalystReport`. The engine then runs §10.2, validates, and commits `docs/requirements/**`. Any YAML that fails validation triggers the corrective retry.

`factory analyze <project>` = a dedicated task of size `analysis`: `[analyst(mode=reverse), gate:approval, deliver]`, which produces a PR adding `docs/requirements/`.

### 10.4 Diff & approval
`diff.py` compares two revisions of `use-cases.yaml` **by ID** (added / changed fields / retired). The dashboard overlays colours on the canvas (green/amber/grey); nothing is written to the file. The version picker uses `git log -- docs/requirements/use-cases.yaml`.

### 10.4b As built (M3)
- Code: `requirements/{schema,diff,render,excalidraw,layout_usecase,layout_sequence,generate}.py`. The schema is pydantic with cross-reference validation (actors, relation targets, participants, `UC-###-AC#` ids). Errors name the path and are fed back to the Analyst as the corrective retry.
- **Evolution rules** (`diff.check_evolution`): a use case may not be deleted (retire it), a retired one may not be reactivated, and referenced actors may not disappear.
- **Versioning is owned by the engine**: version = base-branch version + 1 when anything changed. History entries come from the ID diff (`Added` / `Changed: <fields>` / `Retired`), never from the LLM. Re-runs within a task (after `revise`) replace that task's entries, so a task is always one iteration. CHANGELOG is newest first, one entry per version.
- **Layouts**: the use-case diagram uses one column for ≤ 6 use cases (no edge crosses an ellipse), 2–3 columns above that. Actors sit level with their use cases. Edges are arrows bound to their shapes, so they follow drags in the editor. Sequences: stick figures for human actors, boxes otherwise; frames for alt/opt/loop; self-messages as loops. Numbers are written as ints when whole, so regeneration is byte-stable (no git noise).
- **Engine**: the Analyst is a writing stage whose post-hook reverts edits outside `requirements.path`, validates, regenerates and commits. Engine-owned fields (`version`, `affected`, `diff_summary`) are filled into `AnalystReport`. Affected use cases and their criteria are injected into spec/implement/review/verify/foreman prompts; spec maps criteria with `uc_ref`; the PR's factory report lists the affected UC ids with links (AC-ANL-8).
- **Existing documentation & gaps** (ADR-13): for `analysis` tasks the engine lists the repo's tracked documentation (`requirements/docs.py`: root prose files, docs-like folders such as `docs/`, `adr/`, `design/`, OpenAPI/Swagger specs; the requirements folder, vendored code and licence/template files are skipped; at most 60, shallowest first) and the analyst compares it with the code. `AnalystReport.gaps` (`kind`, `where`, `detail`, `uc_ref`, `suggestion`) and `docs_read` are agent-filled; invalid kinds get the usual corrective retry. Gaps are shown at the approval gate (CLI, dashboard), in `factory status` and in the PR body, most urgent first. `factory analyze --focus <area>` (dashboard: the optional "Area to cover") writes `Focus: <area>` into the task body; the prompt then covers only that area and lifts the 5–25 use-case guideline.
- **Gate**: a `approval` stage run in `waiting`; `factory approve` / `factory revise "<comments>"` (comments are stored as an answered question with stage `approval` and passed to the Analyst as `feedback`). Skipped when the requirements didn't change. `analysis` tasks are always gated (ADR-12).
- **CLI**: `factory analyze [PROJECT]` (size `analysis`, no triage), `approve`, `revise`, `requirements check|render [DIR]` (render writes into the directory given, for hand edits of the YAML).

### 10.4c Requesting a correction (added 2026-12-31)
A wrong use case can't be fixed in the diagram: generated elements are redrawn from the YAML. *Request a correction…* (on a use case, or for the whole set, on the Requirements page of the default branch) files the developer's words as a task of size **`correction`** (`POST /api/projects/{ref}/requirements/corrections` → `correction_text`; for a GitHub project an issue labelled with the watch label and `size:correction`, §20).
- Route `correction: [analyst, gate:approval, conformance, deliver]`, no triage. The analyst is told the developer's statement is the truth and to change exactly that use case, criteria included. The gate always applies (like `analysis`) and is skipped only when nothing changed.
- **`conformance`** (`Engine._conformance`): the verify agent, with `conformance` set, checks the code as it is against the corrected use cases. No failures: `implement` is recorded as skipped and only the docs are merged. Failures become `verify_failures` for `implement` (prompt: "the code doesn't follow the corrected use cases"), then the usual review and verify loops. Nothing changed: `conformance` is skipped.
- A merge conflict during delivery re-runs verify only if verify ran before (§22).

### 10.5 Where edits are saved
- During a task (the approval view): dashboard saves commit to the **task branch** in the workspace.
- Outside a task (browsing the default branch): saves create/append a `factory/req-layout-<project>` branch with a draft PR. The user's checkout is never written.

---

## 11. Server API & dashboard

### 11.1 REST (prefix `/api`)
```
GET  /projects                         POST /projects {path}          DELETE /projects/{id}
GET  /projects/{id}                    POST /projects/{id}/analyze    POST /projects/{id}/image/build
GET  /tasks?project=&status=           POST /tasks {project_id|path, text, size?, follow?}
GET  /tasks/{id}                       POST /tasks/{id}/answer {question_id, text}
POST /tasks/{id}/approve {comment?}    POST /tasks/{id}/request-changes {comment}
POST /tasks/{id}/retry {from_stage?}   POST /tasks/{id}/cancel
GET  /tasks/{id}/stages/{stage}/artifact      GET /tasks/{id}/diff      GET /tasks/{id}/logs?stage=
GET  /projects/{id}/requirements?ref=         GET /projects/{id}/requirements/diff?from=&to=
GET|PUT /projects/{id}/requirements/diagrams/{name}?task=
GET  /stats                            GET /health        GET /events (SSE: task.*, stage.*, log.*, image.*, meter.*)
```
Bound to `127.0.0.1` only. A random API token in `~/.factory/server.token` is required by the CLI/UI, which guards against other local web pages calling the API (CSRF).

### 11.2 Dashboard pages
1. **Overview**: active tasks by stage (columns), backend usage meters, alerts (Docker down, cap warnings, auth expired).
2. **Projects**: list → project detail (image status/build log, settings, tasks, requirements link).
3. **Task**: header (status, branch, PR), stage timeline (backend/model/duration per stage), tabs: *Artifacts* · *Diff* · *Review* · *Verify* · *Logs (live)* · *Questions*. Action bar: Answer / Approve / Request changes / Retry from… / Cancel.
4. **Requirements**: left = use-case list (search, status filter); centre = Excalidraw canvas (use-case diagram or the selected UC's sequence); right = the UC's detail text; top = version picker + diff toggle; approval bar when opened from a gated task.

The visual design is original: a dense, calm, "control room" layout. See §11.3.

### 11.3 As built (M4)
- **Server** `factory serve [--port] [--open]` (`server/app.py`): FastAPI on 127.0.0.1. `X-Factory-Token` (or `?token=` for EventSource) from `~/.factory/secrets/server.token`; requests whose `Host` isn't localhost get 403 (DNS rebinding). The dashboard page is served with the token injected. Built assets live in `src/factory/server/static/` (gitignored, shipped as a hatch artifact).
- **Runner** (`server/runner.py`): tasks run in a thread pool (`limits.max_concurrent_tasks`), each with its own `Engine`. Engine progress lines become `log.line` events. A task that finds its project busy (`EngineBusy`, possibly a CLI run) is retried every 5 s while it stays queued; a crash marks it failed with the trace in the event.
- **Events**: `GET /api/events?after=&task=` streams the `events` table (poll 0.7 s; unnamed SSE messages, the type is in the data), so CLI-run tasks show up too. `GET /api/events/recent` backfills.
- **Endpoints as built** differ from §11.1: `GET /tasks/{id}/artifact/{stage}`, `POST /tasks/{id}/start`, `GET /projects/{id}/image` (status only, no build), `requirements?task=|at=` and `requirements/diff?task=|from_=&to=`; no `/image/build` yet.
- **Requirements editing**: reads never touch the user's checkout (`git show` for refs, the task workspace for tasks). `PUT diagrams/{name}?task=` commits to the task branch, only while the task waits for you; without `task` the layout goes to a `factory/req-layout-<project>` branch and draft PR (the requirements must exist on the branch the factory starts from). Change highlighting tints use-case ovals in the browser only and is stripped before saving.
- **Design**: light "line board". Colour encodes state only: teal = an agent is working, amber = waiting for you, green = delivered/passed, red = stopped. Each task is a track across fixed station columns (triage … deliver); node shape repeats the state for colour-blind readers. Atkinson Hyperlegible for the UI, JetBrains Mono only for code, ids, logs and diffs.

---

## 12. GitHub watcher

- Every `poll_seconds`, for each watched project: `gh api repos/{o}/{r}/issues?labels=factory&state=open&since=…`.
- **New issue** → task (`source=github`) + comment `🏭 Picked up as t-… <dashboard link>` with a hidden marker `<!-- factory:t-… -->`.
- **Questions** → a comment listing them, with the marker. **Answers** = any later comment *without* the marker while the task is `needs_input` (the factory posts as the user, so the marker is how its own comments are told apart). `/approve` and `/changes <text>` comments act on the approval gate.
- **Attachments**: image URLs in the issue body/comments are downloaded with `gh api` auth into `tasks/<id>/in/attachments/`, then passed to `codex -i`, or referenced by path for claude/gemini.
- **Label removed** before the task starts → cancel (AC-3.6).
- **PR merged/closed** → cleanup + final comment.
- Backoff on GitHub rate limits; `last_comment_id` per link keeps it incremental.

### 12.1 As built (M5)
- `github/client.py` (`GhIssues`, all through the host `gh`; the token never reaches a container) and `github/watcher.py` (`Watcher.poll`, `run_forever`). `factory serve` runs the watcher in a daemon thread (`--no-watch` to skip); `factory poll` does one pass from the CLI.
- **Watching is opt-in**: `factory watch <project> [--off]`, or the checkbox on the Projects page; it needs a GitHub remote. Migration 0003 resets `watched` (until M5, `factory add` set it without effect).
- **Progress** is driven by the events table: `GitHubLink.last_event_id` marks the last event commented on, so each needs_input/awaiting_approval/done/failed/cancelled event becomes exactly one comment (with the `<!-- factory:t-… -->` marker). Comments appear on the poll after the event.
- **Replies** are read only while the task waits, and only after the factory's own question/approval comment (`last_comment_id` is set to that comment), so earlier discussion is never taken as an answer. Only `OWNER`/`MEMBER`/`COLLABORATOR` comments count: anyone else could otherwise steer the agents. At the approval gate, comments other than `/approve` and `/changes <text>` are discussion and are ignored.
- **Attachments**: Markdown/HTML images on `github.com`/`*.githubusercontent.com` only (https), at most 10 per task, 10 MB each, kept only if the bytes are PNG/JPEG/GIF/WebP. They go to `tasks/<id>/in/attachments/`. Every agent prompt lists them; codex also gets them as `-i`.
- **Delivery**: a PR from an issue starts with `Closes #N`. Once it's merged or closed, `release_task` removes the container and workspace (logs and history stay), comments, and stops tracking the issue (`closed_at`).
- **Rate limits** (HTTP 429 or "rate limit") double the interval up to 30 min; other errors are recorded per repo (`/api/watcher`, shown on the Projects page) and the loop keeps going.
- **Claude Code**: `factory skill install [--project REPO]` writes the `/factory` skill (`src/factory/skill/SKILL.md`, a data file) into `~/.claude/skills/factory/`. It runs `factory submit` (queues the task with `source=claude_code` and starts it on the local server, starting `factory serve` in the background when needed, logs in `~/.factory/logs/server.log`), `status`, `answer`, `approve`, `revise`, `retry`, `cancel`. With a server running, the CLI's `answer`/`approve`/`revise`/`retry` continue the task on the server (`server/local.py`), so only one process ever runs a task.

---

## 13. Learning, memory, metering

- **Feedback extraction** at task end: (review finding → later fix commit touching the same file/line), (verify FAIL → PASS after a fix), (CLI tool error → recovery) → `feedback.jsonl` records `{project, stack, stage, backend, mistake, correction, files}`. Retrieval: filter by stack and stage, rank by project match + keyword overlap, top 5, injected as "Common mistakes to avoid" (ported from code-assistant's `feedback/`).
- **Project memory** `~/.factory/memory/<project>.md`: the Foreman updates it at delivery (architecture notes, conventions, pitfalls, recent changes), capped in size and summarised when it grows too large.
- **Stats**: aggregated from `INVOCATION`/`STAGE_RUN`.

---

### 13.1 As built (M6)
- **Lessons** (`learning/feedback.py`): extracted deterministically when a task is delivered: each HIGH/MEDIUM finding of `review-N` that `fix-N` resolved, and each `verify-N` criterion that failed and passed in `verify-(N+1)` after `verify-fix-N`. A lesson records the stage (`implement`), the backend that made the mistake, the mistake, the correction (the finding's suggestion, else the fix summary) and the files. Stored once per project and mistake in `~/.factory/feedback/feedback.jsonl`. "CLI tool error → recovery" lessons are not extracted yet. Retrieval: same stage, overlapping stack (or unknown), ranked by project match (+3), shared words with the task, then recency; top `learning.lessons` (5). Template key **`lessons`**: spec and implement show "Common mistakes to avoid", review shows "Mistakes this factory has made before". (`feedback` stays the approval comments for the Analyst.)
- **Project memory** (`learning/memory.py`): `DeliverySummary.memory_notes` (0-5 durable facts) is appended to `~/.factory/memory/<project>.md` as a dated section per task. Past `learning.memory_max_chars` (8000) the oldest sections are dropped (ADR-14). Spec, implement, review and the Foreman see it. A failed PR summary means no notes; lessons are still recorded.
- Learning is best effort (an error is logged and never fails a delivered task) and can be turned off with `learning.enabled: false` (also per project). Event `task.learned` carries the counts.
- **Metering** (§7.5) was built in M1; M6 adds **stats**: `metering.history()` (calls, failed calls, fallback calls and agent time per backend; calls per backend per day; runs, outcomes and average duration per stage family; tasks by status and size), served at `GET /api/stats/history?days=N`, printed by `factory stats [--days N]`, and shown on the dashboard's **Stats** page (totals, a stacked daily-calls chart with a table view, backend and stage tables). Fallback on cap is covered by `test_daily_cap_uses_fallback` and `test_history_counts_calls_fallbacks_and_stages`.
- **`local` backend** (`backends/cli.py: LocalBackend`): `ca --pipeline --non-interactive --req-file <out>/ca-prompt.md --last-message-file <out>/ca-last-message.txt [--model M]`, the interface specified in code-assistant issue #13 (ADR-15). Inside containers `OLLAMA_HOST` is set from `backends.local.ollama_url`; on the host code-assistant's own configuration applies. Exit code 2 (Ollama unreachable, model missing) is a `CONFIG` error: immediate fallback. Until #13 ships, and in containers until the toolchain installs `ca`, the backend fails with `not_installed` and the role's fallback runs. No role uses `local` by default.
- **Background service** (`service.py`, `factory service install|uninstall|status`): a launchd agent `dev.myfactory.server` in `~/Library/LaunchAgents` running `python -m factory serve` with the installer's interpreter, `PATH` and factory home; starts at login, restarts after a crash (not after a clean exit), logs to `~/.factory/logs/server.log`. `install` refuses while a foreground server holds the port.

## 14. Security summary

| Threat | Control |
|---|---|
| Agent damages the host | Container: non-root, `cap_drop=ALL`, no-new-privileges, no Docker socket, only `/workspace` + `/factory` + cred volumes mounted |
| Agent pushes or merges code | No GitHub token in containers; push/PR only from host code paths; no force-push; never the default branch |
| Credential leakage in logs | Redaction filter (token patterns, known secret values) on all captured output; logs are chmod 600 |
| Prompt injection via issues/repo content | Agents can't reach GitHub; delivery is fixed code; draft PRs always need human review; optional egress allow-list |
| Local web pages attacking the API | Bound to localhost + bearer token + strict CORS |
| Runaway cost | Daily caps, fallbacks, per-stage timeouts, max fix rounds |

---

## 15. Testing strategy

| Level | What | How |
|---|---|---|
| Unit | config merge, state machines, routes, artifact validation, metering, feedback ranking, YAML→MD/Mermaid, layout engines (golden files), excalidraw merge (manual edits preserved), semantic diff | pytest, ≥ 90% on `core/ pipeline/ requirements/` |
| Integration | engine with the **fake backend** in real containers on `tests/fixtures/sample-repo`; resume after a simulated crash; question/answer; approval gate; read-only stage violation | pytest + Docker (marked `docker`) |
| Contract | each real backend's flags/output parsing against recorded outputs; `factory doctor --deep` live | pytest (recorded) + manual |
| API | FastAPI routes, SSE events, auth token | httpx TestClient |
| UI | component tests; E2E: submit task → watch stages → approve requirements → see PR link (fake backend) | Vitest, Playwright |
| GitHub | watcher against a `gh` stub; one manual run on a throwaway repo | pytest |

---

## 16. Implementation plan (milestones)

| M | Scope | Exit criteria |
|---|---|---|
| **M0** | Scaffold: poetry project, `git init`, start.sh, README, CI-able test setup, config + DB + Alembic | `factory --help`; tests green |
| **M1** | Core pipeline **on the host without containers**: project registry, task store, isolated clone, engine, routes, artifacts, fake + claude/codex/gemini adapters, CLI `run/list/status/answer/retry/cancel/logs`, host-side delivery | A bug task on the sample repo with real backends ends in a draft PR |
| **M2** | Containers: images (auto + Dockerfile), toolchain layer, task containers, credential volumes, `factory login`, `factory doctor`, Docker checks, limits | The same M1 task runs fully inside a container; host untouched |
| **M3** | Living requirements: schema, MD/Mermaid render, both layout engines, excalidraw merge, Analyst stage, approval gate (CLI), `factory analyze` | A medium task produces/updates diagrams; manual layout edits survive regeneration |
| **M4** | Server + dashboard: FastAPI, SSE, overview/projects/task pages, requirements page with Excalidraw editor + diff + approve | The full flow can be driven from the UI |
| **M5** ✅ | GitHub watcher, comments, answers, attachments, cleanup; `/factory` Claude Code skill; restricted network mode | A labelled issue → draft PR, with Q&A via comments |
| **M6** ✅ | Learning (feedback, memory), metering caps/fallbacks/stats, `local` backend (+ code-assistant `--non-interactive` patch, tracked as code-assistant issue #13), launchd agent | Stats page; fallback on cap verified; local backend runs a triage (after #13) |
| **M7** ✅ | Project chat (US-16); extension hook + Archify extension (US-17); project detail page; my_factory registered as a project | A chat question about my_factory is answered with `path:line` citations from a read-only container; Archify code analysis and diagram for my_factory open in the dashboard; `factory ext remove archify` leaves no trace |
| **M9** | Merge-based delivery (ADR-21, §22): no pull requests | A labelled issue → merged into main, installed, pushed; the issue closes |

Each milestone goes Developer → QA, with its own commits on a feature branch.

---

## 17. ADRs (decisions that refine the requirements; approval requested)

| ADR | Decision | Reason | Requirement affected |
|---|---|---|---|
| **ADR-1** | **Isolated local clone** (`git clone --local`) per task instead of `git worktree` | A worktree's `.git` points to the host path, which breaks git inside containers; a clone is self-contained, hard-linked and cheap, and the user's repo is fully untouched | AC-11.1 wording ("worktree" → "isolated clone"); the intent is unchanged |
| **ADR-2** | **Own Python layout engine** for sequence diagrams too, instead of `@excalidraw/mermaid-to-excalidraw` | That library needs a browser DOM and produces random element IDs, which breaks stable IDs/manual-edit preservation; own layout = deterministic, testable, no Node in the pipeline. Mermaid is still exported for GitHub previews | AC-ANL-4 |
| **ADR-3** | **Credential volumes + one-time `factory login <backend>`** instead of mounting host credential files | Proven by spike: host Gemini creds fail in the container; the Claude Keychain is unreadable; tokens are rewritten on refresh | AC-10.6 |
| **ADR-4** | **Deterministic Foreman** (engine code); Foreman LLM only for failure decisions + PR summary | Cheaper, faster, predictable, testable | AC-7.1 / Foreman role |
| **ADR-5** | **Detailed use cases authored as YAML**, Markdown rendered from a template | Guarantees the Cockburn template and enables semantic diffs and stable IDs | AC-ANL-1/3 (files still produced) |
| **ADR-6** | Task containers are **stopped** while waiting for input/approval | Frees concurrency slots without losing installed state | AC-10.3 |
| **ADR-7** (M1) | `retry --from` **restores the tree with a new commit** (`git read-tree -u --reset`) instead of resetting the branch | Branch history only moves forward, so an already-pushed PR branch never needs a force-push (AC-11.3) | AC-4.1 |
| **ADR-8** (M1) | **Host mode keeps CLI guard rails**: codex `workspace-write` sandbox, claude `acceptEdits` + tool whitelist, gemini `auto_edit`. Bypass flags only inside containers (M2) | Agents run on the real machine until containers exist | §7.3 |
| **ADR-9** (M1) | Artifacts are taken from the agent's **final message** (JSON, fenced or bare), not from a file the agent writes | Works identically in read-only sandboxes and across all CLIs; codex reads it from `-o`, claude from `result` | §7.2/§7.4 |
| **ADR-10** (M2) | Drive Docker through the **`docker` CLI** (subprocess), not the docker SDK | Follows Docker Desktop's active context/socket automatically, streams `build` output, adds no dependency, and is trivially faked in tests | §2, §8 |
| **ADR-11** (M2) | Claude in containers uses a **`claude setup-token` token** (`CLAUDE_CODE_OAUTH_TOKEN`); Gemini uses an **API key**, stored by `factory login gemini` in `~/.factory/secrets/gemini.key` (found in the environment, `~/.gemini/.env` or `~/.env`, else pasted; a key set in the environment wins), so the factory works without your shell profile; only codex uses a credential volume by default | Keychain-stored claude credentials can't be copied; long-lived tokens/keys avoid refresh races between concurrent containers. Interactive volume logins remain available (`--interactive`) | ADR-3, AC-10.6 |
| **ADR-12** (M3) | `analysis` tasks are **always** approval-gated, whatever `pipeline.approval_gate` says; the gate is **skipped when the Analyst changed nothing** | Reviewing reverse-engineered requirements is the point of `analyze`, and older config files list gated sizes explicitly; an empty approval adds no value | AC-ANL-9 |
| **ADR-13** (after M4) | `analyze` **compares the code with the repo's existing documentation and reports gaps** (`undocumented` / `contradiction` / `outdated` / `incomplete`) instead of editing those documents; `--focus <area>` limits it to one area | The code is the truth for the use cases, but which side of a contradiction is wrong is the developer's call; existing docs belong to the team. Focus keeps large apps within one stage's time budget | AC-ANL-2 (reverse engineering) |
| **ADR-14** (M6) | Project memory is **trimmed** (oldest dated sections dropped) instead of summarised by an LLM | Deterministic, free and testable; the newest notes are the most likely to still be true, and the file stays editable by hand | §13 |
| **ADR-15** (M6) | The code-assistant `--non-interactive` patch is **an issue in that repo** (#13), implemented through the factory itself; the factory side codes against the interface the issue specifies | Keeps work in each repo separate, and exercises the GitHub watcher end to end | §7.3, M6 |
| **ADR-16** (M7) | Chat answers come from a **read-only snapshot** of the default branch (a local clone under `~/.factory/chat/<project>/repo`, mounted `:ro`), not from the user's checkout or a task workspace | Answers describe what is merged, uncommitted local edits never leak in, and the agent can't write even if a CLI's own guard fails | §19.2 |
| **ADR-17** (M7) | Chat replies arrive **whole**, with "writing…" progress events, not token streaming | All three CLIs run in one-shot mode with a final-message file; streaming would need a per-CLI stream parser for little gain on answers that take seconds to a minute | §19.2 |
| **ADR-18** (M7) | Optional features are **extensions**: a module under `src/factory/extensions/<name>/` listed in one registry dict, enabled in config, adding CLI commands, API routes and dashboard tabs through a small hook; the dashboard renders extension tabs generically | Archify can be tried and removed (files, outputs, image, config) without touching the core; later add-ons use the same hook | §19.3 |
| **ADR-21** (M9) | **Merge, install, push** instead of a draft pull request: the task branch is merged into the default branch in the workspace, the user's clean checkout is fast-forwarded, `commands.install` runs there, then the default branch is pushed | Personal projects: GitHub is storage, not CI/CD or a review gate. Issues stay the record of the work; a PR only added a manual step | D2, AC-11.2–11.5 (§22) |
| **ADR-20** (M8) | Chat memory is a **provider plug-in**: `chat/memory/providers/<name>/` plus one line in `chat/memory/registry.py`, chosen by `chat.memory.provider`. A provider can add prompt text, mount a folder into the chat container and record each exchange; the chat code only calls the interface | Memory approaches (agent-managed folder, Hindsight, later others) can be compared and swapped without touching the chat; removing one is a folder + one line | §21 |
| **ADR-19** (M7) | Archify runs **only in its own container image** (toolchain + Chromium + the pinned release), and its HTML is served from a sandboxed origin with a per-view signed URL and `connect-src 'none'` | Archify is third-party code that runs Node scripts and writes HTML; isolation keeps it away from the host, the API token and the GitHub token | §19.4 |

## 18. Remaining risks

| Risk | Plan |
|---|---|
| CLI flag drift (fast-moving CLIs) | Pin versions in the toolchain layer; contract tests; `doctor --deep` |
| Credential refresh race on shared volumes | flock per backend; low concurrency; re-login path in `doctor` |
| Proxy support per CLI in restricted mode | Resolved (M5): claude and codex work via HTTPS_PROXY; gemini reaches its API through the proxy, but a full prompt is still to confirm with a working key |
| Layout quality on large use-case sets | Clustering heuristic + manual edits preserved; split diagrams per actor if > 25 UCs |
| Gemini/Claude subscription limits in headless use | Caps + fallback; surface `RATE_LIMIT` clearly |
| code-assistant headless patch | Small, isolated change in that repo (M6), behind a flag |
| Archify is a fast-moving third-party skill; diagram runs can be slow or fail its browser gate | Pinned release + checksum; LLM-free code analysis works even when a diagram fails; the extension is removable |

---

## 19. Project chat and extensions (M7, design 2026-12-14, approval requested)

Requirements: US-16, US-17 (REQUIREMENTS §4.10). Decisions: ADR-16..19.

### 19.1 Project detail page
`/projects/<id>` (the §11.2 "project detail", not built in M4) gets tabs: **Overview** (path, stack, image, watched, recent tasks, links to Requirements) · **Chat** · one tab per enabled extension (§19.3). The Projects list links to it.

### 19.2 Project chat (core)
**Data** (migration `0004`):
- `chats(id, project_id → projects, title, backend, created_at, updated_at)`
- `chat_messages(id, chat_id → chats, role user|assistant|error, text, backend, model, commit, seconds, created_at)`
- `chat_messages.behind` (migration `0006`): commits GitHub's default branch had that the local one lacked when the answer was written. Answers read the local branch; on each question (no polling) GitHub's branch is fetched into the snapshot as `refs/remotes/github/<branch>`, never into the user's checkout, and the dashboard shows a note under the newest answer when it is > 0. `None` when it can't be told (no GitHub remote, offline, no access).
- The note's **Update local <branch>** (`POST /api/projects/{id}/update-local`, `git/repo.update_local_branch`) fast-forwards the user's local default branch to GitHub's, the one exception to never touching the checkout, made on the user's click. Only a fast-forward: not checked out → just the ref moves (`update-ref` with the old value); checked out → `merge --ff-only`, refused with uncommitted changes to tracked files; diverged → refused. Nothing changes when it refuses (409).
- `invocations.stage_run_id` becomes nullable, plus a new `invocations.purpose` (`chat`, `archify`, …). This lets calls outside the pipeline count towards daily caps; stats report each purpose as its own stage family.

**Config**: a new role `chat` in `roles` (backend `claude`, fallback `codex`), so `candidates()`, caps and fallback work unchanged. `chat: {history_turns: 6, history_max_chars: 12000, timeout_s: 300}`; this is a project key.

**Snapshot** (ADR-16): `chat/snapshot.py` keeps `~/.factory/chat/<project>/repo`, a local `git clone --no-checkout` of the project. Before each question it fetches the default branch from the project path (local, no network) and checks it out detached when the commit changed. The user's checkout is never touched. A cloud-only (iCloud) repo gives the same refusal as tasks.

**Run**: `chat/service.py: ask(chat_id, text)`
1. Store the user message.
2. Build the prompt from `chat/prompt.md` (not a pipeline agent, so not under `agents/`). The template sees:
   - the project name, stack and commit;
   - the project memory;
   - the list of requirements documents on the default branch;
   - the earlier conversation, selected as in §21.1 (every question, then recent answers, within `history_max_chars`);
   - the question.

   It asks for a direct answer with `path:line` citations and to say when the code doesn't answer it.
3. Pick the backend with `metering.candidates(cfg, "chat")`, skipping capped ones.
4. Run the agent. `AgentRequest(role="chat", writes_code=False, ...)`, with each CLI in its read-only mode:
   - claude: `--permission-mode plan` and no edit tools;
   - codex: `--sandbox read-only`;
   - gemini: default approvals with no write tools.
5. Store the assistant message and record the invocation.

Events: `chat.message` (user), `chat.writing {backend}`, `chat.message` (assistant or error).

**Where it runs**, following `runtime.mode`:
- **container**: a per-project chat container `factory-chat-<project>` on the project image. It mounts:
  - snapshot → `/workspace:ro`;
  - `~/.factory/chat/<project>/scratch` → `/factory` (prompt and last-message files only).

  It gets the same credentials env and network mode as tasks, but no setup command (nothing is built or run). It is created on first use and stopped after 15 idle minutes.
- **host**: `HostExecutor` with the snapshot as cwd.

**Concurrency**: one question at a time per chat (409 while one is pending). Chats run on their own small pool (`limits.max_concurrent_chats`, default 2), so they never queue behind tasks.

**API**:
- `GET|POST /projects/{id}/chats`
- `GET|PATCH|DELETE /chats/{id}` (rename via PATCH)
- `POST /chats/{id}/messages {text}` → 202

**CLI**: `factory chat <project> ["question"] [--chat <id>] [--new]`.
- With a question it prints the answer; without one it starts a REPL (`/new`, `/exit`).
- It runs in-process; its events still show up live in the dashboard.

**Dashboard**: the Chat tab lists conversations on the left, with the thread on the right.
- Answers are rendered as Markdown with no raw HTML, and `path:line` is rendered as code.
- While an answer is being written it shows "claude is reading the code…".
- Enter sends; Shift+Enter adds a new line.

### 19.3 Extension hook (core, ADR-18)
`src/factory/extensions/__init__.py`:
- `REGISTRY = {"archify": "factory.extensions.archify"}`. This is the only place the core names an extension.
- `Extension` protocol:
  - `name`, `title`;
  - `install(ctx)`, `remove(ctx)`, `status(ctx)`;
  - `register_cli(typer_app)`, `register_routes(fastapi_app, ctx)`;
  - `project_tabs() -> [{id, label}]`.
- `enabled(cfg)` imports only the modules enabled in config.
- Config: `extensions: {<name>: {enabled: bool, settings: {...}}}`. Settings are validated by the extension's own model, and errors name the path (`extensions.archify.settings.keep`).
- CLI: `factory ext list | install <name> | remove <name> [--keep-outputs]`.
- API: `GET /api/extensions` → enabled extensions and their project tabs. The dashboard renders each tab as a generic panel:
  - action buttons from `GET /api/ext/<name>/projects/{id}` (a small JSON "view model": runs, actions, status);
  - output shown in a sandboxed `<iframe>`.

  So the dashboard holds no extension-specific code.
- Extension background jobs use `extensions/jobs.py`: a thread pool with a per-project lock and `ext.<name>.*` events on the event stream.

### 19.4 Archify extension
Lives in `src/factory/extensions/archify/` (`__init__.py`, `install.py`, `runner.py`, `prompt.md`).

**Install** (`factory ext install archify`):
1. Download the pinned release tarball (`v3.3.5`, commit `a59f876c…`, sha256 pinned in code) from GitHub over HTTPS on the host. Nothing from it runs on the host.
2. Extract only `archify/` to `~/.factory/extensions/archify/3.3.5/`.
3. Build `factory/archify:<hash>` = `FROM` the toolchain image + `chromium` + `COPY archify /opt/archify`, with:
   - `ARCHIFY_CHROME=/usr/bin/chromium`;
   - `ARCHIFY_UPDATE_CHECK_DISABLED=1`;
   - `ARCHIFY_UPDATE_NOTICE_DISABLED=1`.
4. Set `extensions.archify.enabled: true` in `~/.factory/config.yaml`.

`--ref` with `--sha256` can pin another release.

**Remove** (`factory ext remove archify`): deletes the extracted release, `~/.factory/archify/` (unless `--keep-outputs`) and the `factory/archify:*` images, then sets `enabled: false`. Removing the code means deleting the folder, its tests and its `REGISTRY` line.

**Runs**: on demand only (`factory archify <project> [--diagram] [--language py|ts|…]`, or the tab's buttons). Each run uses a read-only snapshot of the default branch (the chat snapshot clone, §19.2) and writes to `~/.factory/archify/<project>/<commit>/`. Only the newest `settings.keep` (5) commits are kept.
- **Code analysis** (no LLM):
  - `node /opt/archify/bin/archify.mjs code-analysis prepare /workspace --out /out --language <lang> --json`.
  - It runs in a throwaway container with `--network none`, snapshot `:ro` at `/workspace` and `/out` read-write.
  - The language comes from `--language`, else the project's main stack. A mixed repo (my_factory: Python + TypeScript) gets one analysis per language, shown as a selector.
- **Architecture diagram** (LLM, role `chat` backends):
  - The agent runs in the Archify image, snapshot `:ro`, `/out` read-write, with the usual network mode and credentials.
  - `prompt.md` tells it to read `/opt/archify/SKILL.md` and the repository-authoring reference, write `/out/architecture/candidate.json`, and run `finalize architecture … --repo-root /workspace --quality showcase --json`.
  - The factory reads the finalize receipt; a non-zero exit after the skill's own repair limit is a failed run, with the receipt shown.
  - Timeout 30 min. Counted as an invocation (stage family `archify`).

**Viewing** (ADR-19):
- `GET /x/archify/<project>/<commit>/<path>?sig=` serves only files under that run folder.
- `sig` is an HMAC of the path with a server secret, valid for 1 hour. It is not the API token and the API ignores it.
- Responses carry:
  - `Content-Security-Policy: sandbox allow-scripts allow-downloads allow-popups; default-src 'self' 'unsafe-inline' data: blob:; connect-src 'none'`;
  - `X-Content-Type-Options: nosniff`.
- The iframe has `sandbox="allow-scripts allow-downloads allow-popups"` (no same-origin). "Open in new tab" uses the same signed URL, so the page stays sandboxed there too.

### 19.5 my_factory as a project
`factory project add ~/Projects/my_factory` (or the dashboard's "Add project"). After that, chat and Archify work on it like any other project. Registering a project does not enable watching or start any task.

### 19.6 Tests
- `tests/integration/test_chat.py`:
  - a FakeBackend answers;
  - history is in the prompt;
  - cap → fallback;
  - the snapshot follows new commits and leaves the checkout untouched;
  - an error message when every backend fails;
  - the API and SSE events;
  - the CLI one-shot and REPL.
- `tests/unit/test_extensions.py`: registry, config validation, disabled ⇒ no routes, tabs or CLI.
- `tests/unit/test_archify.py`:
  - install with a fake download (checksum mismatch refused, only `archify/` extracted);
  - remove deletes everything;
  - container args (fake docker: `--network none`, `:ro`);
  - receipt parsing;
  - keep-newest-5;
  - signed-URL check, CSP header, path traversal refused.
- The `chat` template renders with `StrictUndefined` and shows `answers` (existing tests).
- A live run against my_factory is done manually, with screenshots, after merge.

### 19.7 As built (M7)
- **Chat** follows §19.2. Exceptions:
  - The prompt is `chat/prompt.md`.
  - Usage is recorded as `Invocation(purpose="chat")`.
  - `factory chat` runs in-process.

  Other details:
  - The CLI stops the chat container when it exits. The server stops it after `chat.idle_minutes`.
  - A crash while answering becomes an `error` reply, so a question never waits forever.
  - The chat container is recreated when the project image changes (label `factory.image`).
- **Snapshot** (`git/snapshot.py`):
  - It runs `checkout --force` and `clean -fdx` before every use, so a fresh `--no-checkout` clone gets its files and nothing an earlier reader wrote survives.
  - An Archify run works on its own throwaway clone of the snapshot, so a chat question moving the snapshot can't change a run in progress.
- **Extension surface** (`extensions/__init__.py`):
  - An extension provides `installed / install / remove / view / run / output_dir / register_cli` and a pydantic `settings_model`. The core owns every route:
    - `GET /api/extensions`;
    - `GET /api/ext/<name>/projects/<id>`, the view model with signed `url` / `log_url` per run;
    - `POST …/actions/<action>`;
    - `GET /x/<name>/<sig>/<project>/<commit>/<run>/<file>`.
  - Config is read on every request, so `factory ext install` takes effect without a server restart.
  - Extension commands (`factory archify`) are always registered and refuse while the extension is off.
- **Signed links** (ADR-19):
  - The signature is a path segment that covers one run folder, so a page's relative links (its JSON, assets) keep working, and the link opens the same way in a new tab.
  - Responses carry `Content-Security-Policy: sandbox allow-scripts allow-downloads allow-popups allow-modals; connect-src 'none'; form-action 'none'; frame-ancestors 'self'`.
  - `/x/…` never falls back to the dashboard page.
  - The dashboard page itself is sent with `frame-ancestors 'none'` / `X-Frame-Options: DENY`, because it carries the API token.
- **Archify image**:
  - `factory/archify:<hash>` is built `FROM` the toolchain image, adding `chromium`, fonts, the skill at `/opt/archify`, and `/opt/archify-chrome` (Chromium with `--no-sandbox`: the container is the sandbox).
  - `ARCHIFY_UPDATE_CHECK_DISABLED=1` and `ARCHIFY_UPDATE_NOTICE_DISABLED=1` are set.
  - Code analysis runs as `docker run --rm --network none`, with no credentials and the copy mounted `:ro`, using `code-analysis prepare … --language <lang>`. Its JSON receipt gives the summary ("62 files analysed · 14 findings: 2 warnings, 12 info") or the first diagnostic.
  - The diagram agent works in `/out`, with the repo at `/workspace:ro`, and is recorded as `Invocation(purpose="archify")`.
  - Each run writes `run.json` and `run.log` next to its output.
- **Repository identity**:
  - The run's throwaway copy is mounted at `/src/<project name>`, because Archify names its pages after that folder.
  - The copy's `origin` is set to the project's remote with any credentials stripped, or to `https://local.invalid/<project-id>.git` when the project has none. Archify's repository-evidence gate rejects local paths and wants the cited URL to match `origin`.
  - Without this, the first live diagram run failed on claude and was only rescued by codex's workaround.
- **Run summaries**: the summary drops sandbox links and is clipped at a sentence (800 characters). The dashboard clamps it to two lines and shows the full text on hover.
- **Languages**: the analysis picker lists Archify adapters with at least 5 tracked files, most files first. For my_factory that is Python, then JS/TS (the dashboard).
- **Verified live** (2026-12-14, Docker 29, arm64):
  - a chat question about my_factory answered by claude in a read-only container in about 20 s, with `path:line` citations;
  - `factory ext install archify` (download, checksum, image) took 48 s;
  - code analysis of my_factory took about 3 s per language.
  - an architecture diagram of my_factory was drawn by claude in 79 s: all four finalize gates passed and 35 source references were verified.
  - the dashboard Chat, Architecture and Projects views were screenshot-checked.

## 20. Issue-first work (US-18, 2026-12-14)

**Rule.** For a project with a GitHub remote, work starts as a GitHub issue. The issue is the record: its description, the factory's comments, questions and answers, the approval, and the PR that closes it. The watcher (§12) is the only thing that turns an issue into a task.

**States.** An issue is either in the **backlog** (no watch label; nothing happens) or **started** (it has the label, `github.label`, default `factory`). Starting an issue also watches the project (`set_watched`), so the watcher polls it.

| Entry point | GitHub project | No GitHub remote |
|---|---|---|
| Chat answer: **Make issue** (item or whole answer) | backlog issue, with context | not offered |
| Chat: **Start work** / `factory issue start <n>` / label on GitHub | label added, project watched, picked up now | n/a |
| Projects page: **GitHub issues** (every open issue, read from GitHub when opened; `GET /api/projects/{id}/issues`) → **Start work** on an issue filed on GitHub | label added, project watched, picked up now | n/a |
| Dashboard New task (`POST /api/tasks`, `start: true`) | started issue, picked up now | direct task (as before) |
| `POST /api/tasks` with `start: false` | backlog issue | queued task (as before) |
| `factory submit`, `/factory` | started issue, through the server | direct task (as before) |
| `factory issue new [--start]` | backlog (or started) issue | refused: use `factory run` |
| `factory run` | direct local task, with a note (escape hatch) | direct task |
| `factory analyze`, the Analyze action | direct task (it isn't issue work) | direct task |

**Pieces.**
- `github/backlog.py` holds the shared rules:
  - `issue_first(project)` and `split_text` (first line → title of at most 100 characters, the rest → body);
  - `file_issue(..., start, size)` and `start_issue`;
  - `task_for_issue` (the issue's `GitHubLink`).
- `IssueClient` gains `create_issue` and `add_labels`. `GhIssues` creates missing labels first (`already_exists` is fine) and remembers them per repo.
- The watcher reads `size:<size>` labels into the task size. `Watcher.poll_project(id)` polls one project now, so a started issue becomes a task within the request, not after up to 3 minutes. With no watcher (`serve --no-watch`), the reply says the task will start once the server watches GitHub again.
- **Chat** (`chat/issues.py`):
  - The issue body is the edited description, then `---`, the branch and commit the answer was read at, and the question (quoted, at most 1,500 characters, in `<details>`). The agents see this context too.
  - A new table `chat_issues` (migration 0005) links an answer to its issues. Each message view lists them, with `task` once picked up. Deleting the chat drops the links; the issues stay on GitHub.
- **API**:
  - `POST /api/chats/{id}/issues` `{message_id, title, text}` → 201 issue view;
  - `POST /api/projects/{id}/issues/{n}/start` → `{repo, number, task, note}`;
  - `POST /api/tasks` on a GitHub project → 201 `{issue, task, note}`, with `source` (dashboard, cli or claude_code) named in the issue's footer.
  - Errors: no GitHub remote → 422; a `gh` failure → 502 with its message.
- **CLI**: `factory issue new TEXT|-f FILE [-p] [--size] [--start]` and `factory issue start N [-p]`, both through the local server (started if needed). `factory submit` goes the same way for GitHub projects.
- **Dashboard**:
  - A **Make issue** pill after each list item of an answer, shown on hover or focus (always shown on touch screens), and **Make an issue from this answer** in its footer.
  - An inline draft form, then the answer's issue list (backlog + **Start work**, or the task link).
  - The New task button reads **File issue & start** for GitHub projects.

**Safety.** Issues and labels are created only by host code through the user's `gh` login; nothing in a container can. Tests: every server in tests gets `FakeIssues`, and an autouse fixture makes `factory.server.app.GhIssues` raise, so a test can't reach GitHub by accident. (While this was built, the old server tests briefly called the real `gh` against the fixture repo `o/r`; GitHub answered 404 and nothing was created.)

**Tests**: `tests/integration/test_issue_first.py` (server + watcher + engine with fakes, chat, CLI, `GhIssues` through a replaced `subprocess.run`). The demo was screenshot-checked with a fake-GitHub server: an answer item → backlog #101 → Start work → task delivered.

## 21. Chat memory (US-19, M8, design 2026-12-17, approval requested)

The chat forgets for two separate reasons, so there are two separate fixes: a better **short-term window** inside a conversation (always on), and a **long-term memory** across conversations behind a provider plug-in (ADR-20). Memory is per project and used by the chat only; tasks and the pipeline don't see it in M8.

### 21.1 Short-term window (AC-19.1)

`chat.service.history()` used to take the last `history_turns` pairs and stops at the first message that doesn't fit `history_max_chars`. Long answers (task drafts of 5–8k characters) therefore push the developer's own details out: in the rpi-home-assistant conversation the LED hardware description fell out after three exchanges. New selection, still pure and deterministic:

1. **The developer's questions first.** Every user message of the conversation, newest first, until `history_user_chars` (default 8,000) is used; older ones beyond that are left out.
2. **Then answers, newest first,** into what's left of `history_max_chars` (default 12,000), only for the last `history_turns` exchanges. An answer longer than the remaining budget is **skipped, not a stop**; answers over `history_answer_max` (default 4,000) are cut to their head with a "(trimmed)" note.
3. Output stays in conversation order, so the prompt reads as a dialogue. Config: three new `chat.*` keys with defaults; existing keys keep their meaning.

### 21.2 The provider interface (AC-19.3, ADR-20)

```
src/factory/chat/memory/
  base.py        MemoryProvider (Protocol), MemoryContext, MemoryPlan, MemoryView, MemoryError
  registry.py    PROVIDERS = {"none": ..., "folder": ..., "hindsight": ...}   # the only place names appear
  providers/
    none/        no long-term memory (default)
    folder/      §21.3
    hindsight/   §21.4
```

```python
@dataclass
class MemoryContext:            # what a provider gets; nothing else
    project_id: str; project_name: str; chat_id: str
    paths: FactoryPaths; options: dict[str, Any]   # the provider's own settings
    docker: Docker | None

@dataclass
class MemoryPlan:               # what a provider gives the chat for one question
    prompt: str = ""                               # added to the chat prompt under "Memory"
    mounts: list[Mount] = ()                       # Mount(host, inside, writable)
    used: str = ""                                 # shown under the answer: "memory: 4 facts"
    note: str = ""                                 # shown when memory failed: "memory unavailable: …"

class MemoryProvider(Protocol):
    name: str
    def options_model(self) -> type[BaseModel]: ...            # validates chat.memory.options
    def prepare(self, ctx, question: str) -> MemoryPlan: ...    # before the answer
    def record(self, ctx, question: str, answer: str) -> None:  # after it (best effort)
    def view(self, ctx) -> MemoryView: ...                      # files or items, for the dashboard
    def clear(self, ctx) -> None: ...
```

- **Config:** `chat: {memory: {provider: none, options: {}}}`, global with a project override (`.factory.yaml`). The core model holds `provider: str` and `options: dict`; the provider's own Pydantic model validates `options`, and errors name the path (`chat.memory.options.llm.model`). An unknown provider name is a `ConfigError` listing the registered ones.
- **The chat's side** (`ChatService.ask`): resolve the provider → `plan = provider.prepare(ctx, question)` → render the prompt with `memory=plan.prompt` (a new key of `chat/prompt.md`, empty when there is none; StrictUndefined-safe) → prepare the chat container with `plan.mounts` → answer → store `plan.used`/`plan.note` on the message → `provider.record(...)` in a background thread, whose errors are logged, never shown as a failed answer.
- **Failure never blocks an answer:** `prepare` gets a time budget (default 10 s); an exception or timeout becomes `MemoryPlan(note="memory unavailable: …")` and the chat answers without memory (AC-19.5).
- **Data:** `chat_messages.memory` (text, nullable), migration `0007`: what the provider reported for that answer.
- **Containers:** `prepare_chat` takes the extra mounts. The chat container is long-lived, and mounts are fixed when it is created, so a `factory.mounts` label (a hash of the mount list) is compared like `factory.image` today and the container is recreated when it changes (e.g. switching provider).

### 21.3 Folder provider (AC-19.4): the agent manages its memory

Follows Anthropic's memory-tool pattern: the agent has a directory that persists across sessions and is told to check it first and keep it up to date; the factory doesn't decide what's remembered.

- **Where:** `~/.factory/chat/<project>/memory/`, mounted **read-write** at `/memory` (the code snapshot stays read-only at `/workspace`). Nothing in the project's repo.
- **Prompt** (`providers/folder/prompt.md`): read `/memory/README.md` first and follow its index; record facts the developer states (hardware, constraints), decisions, open questions and preferences, one topic per file, updated rather than appended twice; write what was decided, not the conversation; no secrets, tokens or keys; keep it under the size cap. On first use `README.md` is created with that structure.
- **Caps:** `options.max_kb` (default 256). Over the cap, the prompt asks the agent to consolidate; `prepare` reports the size in `used`.
- **Secrets (AC-19.7):** after each answer `record()` scans the folder for the credential values the factory holds (`~/.factory/secrets/*`, the `gh` token, `credentials_env`) and for token-shaped strings; matches are replaced with `[redacted]` and logged.
- **Host mode:** in containers every CLI may already write wherever a writable mount is. On the host the chat runs read-only, so `AgentRequest` gets `writable_dirs` (`/memory`'s host path): claude gets `--add-dir` plus the write tools, codex `--add-dir` under `workspace-write`, gemini `auto_edit`. Stray writes to the snapshot are harmless: it is reset (`checkout --force`, `clean -fdx`) before every question.
- **View/edit:** the files are listed and editable in the dashboard (§21.5); `clear` empties the folder.

### 21.4 Hindsight provider (AC-19.5): the factory manages memory

[Hindsight](https://github.com/vectorize-io/hindsight) (MIT; now Hindsight AI, hindsight.ai) is a memory service: **retain** extracts facts from content with an LLM, **recall** finds the relevant ones (semantic, keyword, graph and temporal search with a local reranker; no LLM call per the docs as far as checked), **reflect** reasons over them with an LLM.

- **Service:** one container, `factory-hindsight`, shared by all projects, started on demand and stopped when idle like the chat container; never on the host. The image is pinned by version and digest: `images.hindsight.ai/hindsight:1.3.2@sha256:ca6b46…` (`options.image`). Started in the background by the first `prepare` that finds it down (that answer carries the note "Hindsight is starting"); a failed start is reported once on the next answer, then retried. Stopped after `options.idle_minutes` (60) without use, counted by the process that serves the chat (the server; a CLI run leaves it running). `--memory 3g`, `--shm-size 1g`; a changed configuration recreates the container (label `factory.config`), the volume stays. API port 8888 published on **127.0.0.1 only** (`options.port`, default 4688); its UI (9999) on 127.0.0.1:4689, linked from the dashboard. Data in the volume `factory-hindsight-data` (embedded Postgres at `/home/hindsight/.pg0`).
- **Banks:** one per project, `factory-<project_id>`, created (`PUT …/banks/{bank}`) before each retain; a missing bank reads as empty.
- **Before an answer:** `POST …/banks/{bank}/memories/recall` with the question (trimmed to Hindsight's 500-token query limit), `budget: mid`, `max_tokens` from options (default 2,000) → a "What you remember about this project" list in the prompt; `used` = "memory: N facts". Timeout 10 s.
- **After an answer:** `POST …/banks/{bank}/memories` with one item: the question and the answer, `context` "chat about <project>", `document_id` = a hash of the conversation and the question (so the same question again in a conversation replaces, never duplicates), metadata `{source, chat_id}`, content scrubbed of secrets (`chat/memory/scrub.py`) and capped at 12,000 characters, `timestamp`; `async: true`, so the chat isn't slowed by fact extraction.
- **View/clear:** `GET …/memories/list` (items) and `DELETE …/banks/{bank}/memories`.
- **The exact paths and bodies** are taken from the pinned version's OpenAPI spec (`hindsight.ai/oss/openapi.json`) during the build and live in one module, `providers/hindsight/client.py`; nothing else knows Hindsight's API, so a version change touches one file.
- **LLM (needed by retain) — built for local Ollama (decided 2026-12-17):** `options.llm: {provider: ollama, model: qwen2.5:14b-instruct, base_url: http://host.docker.internal:11434/v1, num_ctx: 32768, max_completion_tokens: 8192}` (Ollama's default context is too small for extraction; Hindsight's completion cap must exceed its 3,000-token chunk). Measured: ~70 s to extract 3 facts from one exchange on the Mac; recall in well under a second. Cloud providers (below) are not built yet: `options.llm: {provider, model, base_url?}`, passed as `HINDSIGHT_API_LLM_*`. The key comes from `factory login hindsight` (stored under `~/.factory/secrets/`, like gemini) or the environment, never the GitHub token. Supported providers include openai, anthropic, gemini, groq and ollama; a local Ollama on the Mac is reachable as `http://host.docker.internal:11434/v1`. Hindsight needs a model with structured output; the docs warn small/free tiers may not do. **Privacy:** with a cloud LLM, every chat exchange (including code the answer quotes) goes to that provider for extraction; with Ollama nothing leaves the Mac.
- **Network:** the container needs the LLM endpoint and, on first start, the embedding and reranker models from Hugging Face; it runs on its own network, not the project containers' restricted one.
- **Health:** `prepare` checks the service first; down, starting (first start downloads models) or failing → `note`, answer without memory.

### 21.5 Seeing and correcting memory (AC-19.6)

- **API:** `GET /api/projects/{id}/memory` → `{provider, ready, note, view}`, where `view` is `{kind: "files", files: [{name, size, text}]}` or `{kind: "items", items: [{id, text, type, when}], total}`. `PUT /api/projects/{id}/memory/files/{name}` (folder only; names checked against `..` and absolute paths). `DELETE /api/projects/{id}/memory` clears it.
- **Dashboard:** the Chat tab gets a **Memory** panel: the provider and its state, the files (editable) or the remembered items, and **Clear memory** (with confirmation). Under each answer, the `memory` line ("memory: 4 facts", "memory unavailable: Hindsight is starting").
- **CLI:** `factory memory show|clear <project>`.

### 21.6 Comparing providers (AC-19.8)

`factory memory eval [--provider P …] [--backend B] [--script FILE]` (`chat/memory/eval/`) runs a fixed script (`script.yaml`: 10 facts in the style of real use — hardware, a decision, a constraint, a preference, an open question, a later correction — and 10 questions with expected terms) for each provider (default: all registered):

- **Isolation:** each provider gets its own scratch factory home, `~/.factory/eval/memory/<provider>` (database, a generated `led-sign` repo, `config.yaml` = your machine config minus `server`/`github`, with `runtime.mode: host` and the provider; your `chat.memory.options` carry over when they are for that provider). Your projects' database is never opened. Each run wipes the provider's scratch home first and leaves it for inspection; a Hindsight bank is cleared at the start of a run.
- **Steps:** `settle` (the provider is up: Hindsight is started) → conversation A tells the facts, one per message → `settle` (Hindsight: no `retain` operation pending or processing, `GET …/operations?status=…&type=retain`) → a new conversation B asks the questions.
- **Score:** an answer passes when it contains every expected term (alternatives `a|b`, case-insensitive, markdown stripped) and no forbidden one. The frame-rate question checks that the correction (fact 10) wins.
- **Output:** a table per provider — score, answers that used memory, time telling, settling and asking — then the failed questions with the missing terms; all answers in `~/.factory/eval/memory/report-<time>.json`. Token counts aren't recorded for chat calls, so time stands in for cost.
- **Interface:** `settle(ctx, timeout_s)` is part of `MemoryProvider` (a no-op for `none` and `folder`); the chat itself never waits on it.

Real model calls (about 20 per provider): it runs only when asked; tests use an echo backend and fake providers (`tests/integration/test_memory_eval.py`).

### 21.7 Tests and build order

- **Tests:** a `FakeMemory` provider records calls. The folder provider is tested with `HostRuntime` and a scripted fake backend that writes to `/memory`. Hindsight is tested with a local fake HTTP server and the fake `docker` binary. The window selection has table tests, including the LED case. Nothing reaches a real model or a real Hindsight.
- **Build order** (each reviewed before the next):
  1. short-term window;
  2. interface, registry, `none` and folder providers, migration, mounts, dashboard panel, CLI;
  3. Hindsight provider and `factory login hindsight`;
  4. evaluation.
- **Risks:**
  - Hindsight's churn (pinned version, one client module);
  - Hindsight needs an LLM key or a capable local model;
  - an agent filling the folder with noise (instructions, cap, visible and editable);
  - recreating a running chat container when mounts change.

---

## 22. Merge-based delivery (ADR-21, M9, design 2026-12-26)

**Why.** These are personal projects. GitHub is storage, not a CI/CD pipeline or a review gate, so a draft pull request only added a manual step. Issue-first work (§20) is unchanged: every bug and feature is still filed as an issue, and the factory still talks in the issue's comments. Only the end of a task changes.

**Steps** (`git/delivery.py`, host only, under the engine's per-project lock):

1. **Merge** in the task's workspace. Fetch the latest default branch (`origin/<main>`, or `local/<main>` without a GitHub remote), then `git merge --no-ff` the task branch into it. The message is the Foreman's `commit_title`/`commit_body`, `Factory task <id> (<branch>).`, and `Closes #<n>` for issue tasks.
   - A conflict aborts the merge (nothing changes) and starts a **merge round** (added 2026-12-31): the host merges the default branch into the task branch with `--no-commit` (`start_merge`), the implement agent gets a `resolve-N` stage with the conflicting paths and incoming commits (template key `conflict`), the engine rejects any attempt that leaves `<<<<<<<`/`>>>>>>>` markers, then commits the merge (an ordinary merge commit: history only moves forward, nothing is rebased). The verify loop runs again on the merged code (`verify-mN-*`), then delivery is retried. After `MERGE_ROUNDS` (2) rounds the task fails; a retry starts a new round. A conflict at push time is handled the same way, after the checkout is put back.
2. **Sync the user's checkout.** Fast-forward it to the merge (`fetch <workspace> <sha>` + `merge --ff-only`). This happens only when it is on the default branch, has no uncommitted changes to tracked files, and its branch is contained in the merge.
   - Otherwise it is left alone, and a note says why.
3. **Install.** Run `commands.install` (from the project's `.factory.yaml`, read from the checkout when the task started, so an agent can't change it) with `bash -c` in the checkout. It has a timeout (`pipeline.install_timeout_s`, default 900) and a log at `tasks/<id>/install.log`.
   - If it fails, the checkout is moved back (`reset --keep` to the previous commit, only if it is still at the merge). Nothing is pushed, the workspace goes back to the task branch, and the task fails with the end of the output. A retry continues from there.
   - With no synced checkout, the install is skipped, with a note ("pull and install yourself").
4. **Push** `<main>` to `origin`.
   - If it's rejected because GitHub moved meanwhile, fetch, merge GitHub's branch in, and retry once. The checkout is brought along if it was synced.
   - Never force-push. GitHub closes the issue from `Closes #n`.
5. **Clean up.** Remove the workspace right away. The task's diff is saved first to `tasks/<id>/changes.diff`, which the dashboard shows.

**Without a GitHub remote** the same steps apply, minus the push. If the checkout can't be synced, the merge would be lost, so the task branch is pushed to the local repository instead (`kind: branch`, "merge it yourself").

**Results.** `tasks.delivery_url` (migration 0008, renamed from `pr_url`) holds the commit URL, `local main <sha>`, `local branch <name>`, or nothing when no code changed. The `task.done` event carries `kind` (merged | local | branch | none), `commit`, `branch`, `install` and `notes`. The watcher posts "✅ merged into `main` as `abc1234` · installed with `…` · pushed" and stops following the issue.

**Also changed.**
- Layout edits saved from the requirements editor on the default branch are merged and pushed the same way, without an install. Their scratch workspace is removed afterwards.
- A merged task can't be retried; follow-up work is a new issue or task.
- Removed: `GhCli` (`gh pr create/edit/list`), `IssueClient.pr_state`, and the watcher's "PR merged" cleanup.

**Risks.**
- The merged result isn't re-verified when the default branch moved during the task without a conflict (a conflict is re-verified, see above). A conflict-free merge can still break, so the install step, which runs the project's own checks (for example `start.sh`), is the safety net.
- The install runs code the agents wrote, on the host. That's inherent to installing it. The command itself comes from the user's checkout.

**Tests**:
- `tests/integration/test_engine.py`: merged and pushed, dirty checkout, install before push, failed install rolls back, conflict resolved and re-verified, markers left fail the task, a branch that keeps moving gives up, main moved, no remote (merged / branch left), a merged task can't be retried.
- Also the watcher, requirements and server scenarios.
