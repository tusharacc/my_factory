"""The factory server: REST API + SSE + the dashboard (design §11).

Bound to 127.0.0.1. Every /api call needs the token from ``~/.factory/server.token`` (header
``X-Factory-Token``, or ``?token=`` for EventSource); the dashboard page carries it. Requests
whose Host isn't localhost are refused (DNS rebinding).
"""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from importlib.resources import files
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from factory import extensions as exts
from factory.chat.issues import file_from_chat
from factory.chat.memory.base import MemoryContext, MemoryError, MemoryProvider
from factory.chat.memory.registry import open_memory
from factory.chat.memory.views import memory_view
from factory.chat.service import (
    ChatError,
    ChatService,
    chat_view,
    create_chat,
    delete_chat,
    get_chat,
    issue_view,
    list_chats,
    rename_chat,
)
from factory.containers.docker import Docker, DockerError
from factory.containers.images import ImageBuilder, ImageError
from factory.core.config import ConfigError, FactoryConfig, TaskSize, load_config
from factory.core.db import Database
from factory.core.models import Event, Project, StageRun, Task, TaskSource, TaskStatus
from factory.core.paths import FactoryPaths
from factory.core.projects import (
    ProjectError,
    get_project,
    list_projects,
    register,
    set_watched,
    unregister,
)
from factory.core.tasks import (
    TaskError,
    answer,
    approve,
    cancel,
    create_task,
    get_task,
    list_tasks,
    pending_questions,
    request_changes,
)
from factory.extensions import signing
from factory.extensions.jobs import ExtJobs
from factory.git.delivery import DeliveryError
from factory.git.repo import (
    GitError,
    Workspace,
    default_branch,
    github_slug,
    update_local_branch,
)
from factory.github.backlog import (
    BacklogError,
    file_issue,
    issue_first,
    split_text,
    start_issue,
    task_for_issue,
)
from factory.github.client import GhIssues, GitHubError, IssueClient
from factory.github.watcher import Watcher
from factory.metering import history, used_today
from factory.pipeline.actions import forget_files, retry_task
from factory.pipeline.engine import CHANGES_FILE, DELIVERY_FILE
from factory.requirements.docs import analysis_text, correction_text
from factory.requirements.generate import YAML_NAME
from factory.server import reqservice as rs
from factory.server.runner import TaskRunner

TOKEN_FILE = "server.token"
# Extension output is third-party HTML (ADR-19): an opaque origin that can't call the API.
SANDBOX_HEADERS = {
    "Content-Security-Policy": (
        "sandbox allow-scripts allow-downloads allow-popups allow-modals; "
        "default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:; "
        "connect-src 'none'; form-action 'none'; frame-ancestors 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Access-Control-Allow-Origin": "*",  # module scripts from the opaque origin
    "Cache-Control": "private, max-age=300",
}
LOCAL_HOSTS = {"127.0.0.1", "localhost", "testserver"}
PAUSED = {TaskStatus.AWAITING_APPROVAL, TaskStatus.NEEDS_INPUT}


def ensure_token(paths: FactoryPaths) -> str:
    paths.ensure()
    f = paths.secrets / TOKEN_FILE
    if f.exists() and f.read_text().strip():
        return f.read_text().strip()
    token = secrets.token_urlsafe(24)
    f.write_text(token + "\n")
    f.chmod(0o600)
    return token


def static_dir() -> Path:
    return Path(str(files("factory.server").joinpath("static")))


# ----------------------------------------------------------------- payloads


class NewProject(BaseModel):
    path: str


class NewTask(BaseModel):
    project: str
    text: str
    size: TaskSize | None = None
    start: bool = True
    # where the request came from; a GitHub project's issue says so (issue-first, §20)
    source: TaskSource = TaskSource.DASHBOARD


class MemoryFileBody(BaseModel):
    text: str = Field(max_length=1_000_000)


class NewChatIssue(BaseModel):
    message_id: int
    title: str
    text: str


class AnalyzeBody(BaseModel):
    focus: str | None = None


class CorrectionBody(BaseModel):
    text: str = Field(max_length=20_000)
    use_case: str | None = Field(default=None, max_length=100)


class AnswerBody(BaseModel):
    text: str
    question_id: int | None = None


class CommentBody(BaseModel):
    comment: str = ""


class RetryBody(BaseModel):
    from_stage: str | None = None


class WatchBody(BaseModel):
    on: bool


class NewChat(BaseModel):
    title: str | None = None


class ChatTitle(BaseModel):
    title: str


class ChatQuestion(BaseModel):
    text: str


class ExtActionBody(BaseModel):
    options: dict[str, str] = {}


# ------------------------------------------------------------------ views


def _iso(dt: Any) -> str | None:
    return dt.isoformat() + "Z" if dt is not None else None


def project_view(p: Project, *, with_tasks: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": p.id,
        "name": p.name,
        "path": p.path,
        "remote": p.remote,
        "default_branch": p.default_branch,
        "watched": p.watched,
        "github": github_slug(p.remote),
        "stack": p.stack.get("languages", []),
    }
    if with_tasks:
        out["tasks"] = [
            task_summary(t) for t in sorted(p.tasks, key=lambda t: t.created_at, reverse=True)[:50]
        ]
    return out


def task_summary(t: Task) -> dict[str, Any]:
    return {
        "id": t.id,
        "title": t.title,
        "status": t.status,
        "size": t.size,
        "project_id": t.project_id,
        "project": t.project.name,
        "current_stage": t.current_stage,
        "branch": t.branch,
        "delivery_url": t.delivery_url,
        "source": t.source,
        "issue": (
            {
                "repo": t.github_link.repo,
                "number": t.github_link.issue_number,
                "url": f"https://github.com/{t.github_link.repo}/issues/{t.github_link.issue_number}",
            }
            if t.github_link
            else None
        ),
        "route": t.route,
        "created_at": _iso(t.created_at),
        "updated_at": _iso(t.updated_at),
        "stages": [_stage_view(r) for r in t.stage_runs if r.status != "superseded"],
    }


def _stage_view(r: StageRun) -> dict[str, Any]:
    return {
        "id": r.id,
        "stage": r.stage,
        "attempt": r.attempt,
        "backend": r.backend,
        "model": r.model,
        "status": r.status,
        "error": r.error,
        "started_at": _iso(r.started_at),
        "ended_at": _iso(r.ended_at),
        "has_artifact": bool(r.artifact_path),
    }


def task_detail(t: Task) -> dict[str, Any]:
    out = task_summary(t)
    out["body"] = t.body
    out["all_stages"] = [_stage_view(r) for r in t.stage_runs]
    out["questions"] = [
        {
            "id": q.id,
            "stage": q.stage,
            "text": q.text,
            "answer": q.answer,
            "asked_at": _iso(q.asked_at),
        }
        for q in t.questions
    ]
    out["pending_questions"] = [q.id for q in pending_questions(t)]
    failed = [e for e in t.events if e.type == "task.failed"]
    out["error"] = failed[-1].payload.get("error") if failed and t.status == "failed" else None
    waiting = [e for e in t.events if e.type == "task.awaiting_approval"]
    out["approval"] = waiting[-1].payload if waiting and t.status == "awaiting_approval" else None
    running = [e for e in t.events if e.type == "task.running"]
    out["base"] = running[-1].payload.get("base") if running else None
    return out


def event_view(e: Event) -> dict[str, Any]:
    return {
        "id": e.id,
        "task_id": e.task_id,
        "type": e.type,
        "payload": e.payload,
        "at": _iso(e.at),
    }


# --------------------------------------------------------------------- app


class _Guard(BaseHTTPMiddleware):
    def __init__(self, app: Any, token: str) -> None:
        super().__init__(app)
        self.token = token

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in LOCAL_HOSTS and host != "::1":
            return PlainTextResponse("forbidden host", status_code=403)
        if request.url.path.startswith("/api/") and request.url.path != "/api/health":
            given = request.headers.get("x-factory-token") or request.query_params.get("token")
            if not given or not secrets.compare_digest(given, self.token):
                return JSONResponse({"detail": "missing or wrong API token"}, status_code=401)
        return await call_next(request)


def create_app(
    paths: FactoryPaths,
    *,
    db: Database | None = None,
    runner: TaskRunner | None = None,
    poll_s: float = 0.7,
    docker: Docker | None = None,
    watcher: Watcher | None = None,
    chats: ChatService | None = None,
    issues: IssueClient | None = None,
) -> FastAPI:
    """``watcher``: poll GitHub issues in a background thread while the server runs (M5)."""
    paths.ensure()
    db = db or Database(paths.db_file)
    db.migrate()
    cfg = load_config(paths)
    runner = runner or TaskRunner(db, paths, max_workers=cfg.limits.max_concurrent_tasks)
    docker = docker or Docker()
    token = ensure_token(paths)
    chats = chats or ChatService(db, paths)
    chat_pool = ThreadPoolExecutor(
        max_workers=cfg.limits.max_concurrent_chats, thread_name_prefix="chat"
    )
    answering: set[str] = set()  # conversations waiting for an answer
    answering_lock = threading.Lock()
    ext_jobs = ExtJobs(db, paths)

    stop_watching = threading.Event()
    issue_client: IssueClient = issues or (watcher.client if watcher else GhIssues())
    if watcher is not None:
        watcher.on_queued = runner.submit  # also for polls a request triggers (issue-first)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if watcher is not None:
            threading.Thread(
                target=watcher.run_forever,
                args=(stop_watching, cfg.github.poll_seconds),
                name="github-watcher",
                daemon=True,
            ).start()
        yield
        stop_watching.set()
        runner.shutdown()
        chat_pool.shutdown(wait=False, cancel_futures=True)
        chats.shutdown()
        ext_jobs.shutdown()

    app = FastAPI(
        title="My Factory",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.add_middleware(_Guard, token=token)
    app.state.runner = runner
    app.state.chat_pool = chat_pool
    app.state.ext_jobs = ext_jobs

    def session() -> Any:
        with db.session() as s:
            yield s

    S = Depends(session)

    def _task(s: Any, ref: str) -> Task:
        try:
            return get_task(s, ref)
        except TaskError as exc:
            raise HTTPException(404, str(exc)) from exc

    def _project(s: Any, ref: str) -> Project:
        try:
            return get_project(s, ref)
        except ProjectError as exc:
            raise HTTPException(404, str(exc)) from exc

    def _cfg(project_path: str) -> FactoryConfig:
        try:
            return load_config(paths, Path(project_path))
        except ConfigError as exc:
            raise HTTPException(422, str(exc)) from exc

    # -------------------------------------------------------------- basics

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/stats")
    def stats(s: Any = S) -> dict[str, Any]:
        backends = []
        for name, bc in cfg.backends.items():
            backends.append(
                {
                    "name": name.value,
                    "used": used_today(s, name.value),
                    "cap": bc.daily_cap,
                    "model": bc.model,
                }
            )
        counts: dict[str, int] = {}
        for t in s.scalars(select(Task)):
            counts[t.status] = counts.get(t.status, 0) + 1
        return {
            "backends": backends,
            "tasks": counts,
            "running_here": runner.active(),
            "runtime": cfg.runtime.mode,
        }

    @app.get("/api/stats/history")
    def stats_history(days: int = 30, s: Any = S) -> dict[str, Any]:
        if not 1 <= days <= 365:
            raise HTTPException(422, "days must be between 1 and 365")
        return history(s, days)

    # ------------------------------------------------------------ projects

    @app.get("/api/projects")
    def projects(s: Any = S) -> list[dict[str, Any]]:
        return [project_view(p) for p in list_projects(s)]

    @app.post("/api/projects", status_code=201)
    def add_project(body: NewProject, s: Any = S) -> dict[str, Any]:
        try:
            p, _ = register(s, Path(body.path).expanduser())
        except ProjectError as exc:
            raise HTTPException(422, str(exc)) from exc
        return project_view(p)

    @app.get("/api/projects/{ref}")
    def project(ref: str, s: Any = S) -> dict[str, Any]:
        return project_view(_project(s, ref), with_tasks=True)

    @app.delete("/api/projects/{ref}")
    def remove_project(ref: str, purge: bool = False, s: Any = S) -> dict[str, Any]:
        """Stop tracking a project. ``purge`` also deletes its task history (409 while a
        task is in progress); without it, a project with history is only unwatched."""
        p = _project(s, ref)
        task_ids = [t.id for t in p.tasks]
        try:
            p = unregister(s, ref, purge=purge)
        except ProjectError as exc:
            raise HTTPException(409, str(exc)) from exc
        kept = bool(task_ids) and not purge
        s.commit()
        if not kept:
            forget_files(paths, p.id, task_ids, docker)
        return {"id": p.id, "kept": kept, "removed_tasks": 0 if kept else len(task_ids)}

    @app.post("/api/projects/{ref}/watch")
    def watch_project(ref: str, body: WatchBody, s: Any = S) -> dict[str, Any]:
        """Turn the GitHub issue watcher on/off for a project (AC-3.1)."""
        _project(s, ref)
        try:
            p = set_watched(s, ref, body.on)
        except ProjectError as exc:
            raise HTTPException(422, str(exc)) from exc
        return project_view(p)

    @app.get("/api/watcher")
    def watcher_status() -> dict[str, Any]:
        return {
            "running": watcher is not None,
            "label": cfg.github.label,
            "poll_seconds": cfg.github.poll_seconds,
            "last_poll": watcher.last_poll if watcher else None,  # ISO 8601 with +00:00
            "last_error": watcher.last_error if watcher else None,
        }

    @app.get("/api/projects/{ref}/image")
    def project_image(ref: str, s: Any = S) -> dict[str, Any]:
        """Whether the project's container image is built for its current inputs (AC-12.2)."""
        p = _project(s, ref)
        pcfg = _cfg(p.path)
        out: dict[str, Any] = {"mode": pcfg.runtime.mode, "tag": None, "built": None, "error": None}
        if pcfg.runtime.mode != "container":
            return out
        try:
            out["tag"] = ImageBuilder.project_tag(
                p.id, Path(p.path), pcfg, p.stack.get("languages", [])
            )
            out["built"] = docker.image_exists(out["tag"])
        except (ImageError, DockerError, OSError) as exc:
            out["error"] = str(exc)
        return out

    @app.post("/api/projects/{ref}/analyze", status_code=201)
    def analyze(ref: str, body: AnalyzeBody | None = None, s: Any = S) -> dict[str, Any]:
        p = _project(s, ref)
        focus = body.focus if body else None
        t = create_task(
            s, p, analysis_text(p.name, focus), size=TaskSize.ANALYSIS, source=TaskSource.DASHBOARD
        )
        s.commit()
        runner.submit(t.id)
        return task_summary(t)

    # --------------------------------------------------------------- tasks

    @app.get("/api/tasks")
    def tasks(
        project: str | None = None, status: TaskStatus | None = None, limit: int = 100, s: Any = S
    ) -> list[dict[str, Any]]:
        proj = _project(s, project) if project else None
        return [task_summary(t) for t in list_tasks(s, proj, status, limit=limit)]

    @app.post("/api/tasks", status_code=201)
    def new_task(body: NewTask, s: Any = S) -> dict[str, Any]:
        if not body.text.strip():
            raise HTTPException(422, "describe the task")
        if body.size == TaskSize.ANALYSIS:
            raise HTTPException(422, "use the project's Analyze action for analysis")
        proj = _project(s, body.project)
        if issue_first(proj):
            return _issue_task(s, proj, body)
        t = create_task(s, proj, body.text, size=body.size, source=TaskSource.DASHBOARD)
        s.commit()
        if body.start:
            runner.submit(t.id)
        return task_summary(t)

    # ------------------------------------------------- issue-first work (§20)

    VIA = {
        TaskSource.DASHBOARD: "the my_factory dashboard",
        TaskSource.CLAUDE_CODE: "Claude Code (`/factory`)",
        TaskSource.CLI: "the `factory` CLI",
    }

    def _pull(project_id: str, repo: str, number: int) -> tuple[dict[str, Any] | None, str]:
        """Let the watcher pick the issue up now; ``(task, note)``."""
        if watcher is None:
            return None, (
                "The issue watcher is off (`factory serve --no-watch`); the task starts when "
                "the server watches GitHub again."
            )
        result = watcher.poll_project(project_id)
        with db.session() as fresh:
            task_id = task_for_issue(fresh, repo, number)
            task = fresh.get(Task, task_id) if task_id else None
            summary = task_summary(task) if task else None
        if summary:
            return summary, ""
        why = "; ".join(result.errors)
        return None, f"The watcher will pick it up at its next poll{f' ({why})' if why else ''}."

    def _issue_view(repo: str, number: int, url: str, title: str) -> dict[str, Any]:
        return {"repo": repo, "number": number, "url": url, "title": title}

    def _issue_task(s: Any, proj: Project, body: NewTask) -> dict[str, Any]:
        """A GitHub project's new work is an issue: labelled (and picked up now) to start
        it, or left in the backlog with ``start: false``."""
        try:
            title, text = split_text(body.text)
            via = VIA.get(body.source, "my_factory")
            text = "\n\n".join(t for t in (text, f"---\n<sub>Filed from {via}.</sub>") if t)
            filed = file_issue(
                issue_client,
                s,
                proj,
                title,
                text,
                label=cfg.github.label,
                start=body.start,
                size=body.size,
            )
        except BacklogError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (GitHubError, ProjectError) as exc:
            raise HTTPException(502, f"GitHub: {exc}") from exc
        s.commit()
        task, note = (
            _pull(proj.id, filed.repo, filed.number)
            if body.start
            else (None, f"It waits in the backlog: add the `{cfg.github.label}` label to start.")
        )
        return {
            "issue": _issue_view(filed.repo, filed.number, filed.url, filed.title),
            "task": task,
            "note": note,
        }

    # ---------------------------------------------------------- chat memory (§21.5)

    def _memory(s: Any, ref: str) -> tuple[MemoryProvider, MemoryContext]:
        proj = _project(s, ref)
        cfg = _cfg(proj.path)
        try:
            return open_memory(
                paths,
                cfg,
                proj.id,
                proj.name,
                container=cfg.runtime.mode == "container",
                docker=docker,
            )
        except ConfigError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/projects/{ref}/memory")
    def get_memory(ref: str, s: Any = S) -> dict[str, Any]:
        provider, ctx = _memory(s, ref)
        try:
            return memory_view(provider, ctx)
        except MemoryError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.put("/api/projects/{ref}/memory/files/{name:path}")
    def put_memory_file(ref: str, name: str, body: MemoryFileBody, s: Any = S) -> dict[str, Any]:
        provider, ctx = _memory(s, ref)
        try:
            provider.write(ctx, name, body.text)
        except MemoryError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"name": name, "size": len(body.text.encode())}

    @app.delete("/api/projects/{ref}/memory")
    def clear_memory(ref: str, s: Any = S) -> dict[str, Any]:
        provider, ctx = _memory(s, ref)
        try:
            provider.clear(ctx)
        except MemoryError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {"cleared": True, "provider": provider.name}

    @app.post("/api/projects/{ref}/update-local")
    def update_local(ref: str, s: Any = S) -> dict[str, Any]:
        """Fast-forward the user's local default branch to GitHub's (the chat reads the local
        one). Never merges or forces; refuses, changing nothing, when it can't fast-forward."""
        proj = _project(s, ref)
        if not github_slug(proj.remote):
            raise HTTPException(422, f"{proj.name} has no GitHub remote to update from")
        branch = proj.default_branch or default_branch(Path(proj.path))
        try:
            moved = update_local_branch(Path(proj.path), branch)
        except GitError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"branch": branch, "moved": moved}

    @app.get("/api/projects/{ref}/issues")
    def project_issues(ref: str, s: Any = S) -> list[dict[str, Any]]:
        """The project's open GitHub issues: started (labelled, or already a task) or
        backlog (filed on GitHub without the label), so any of them can be started."""
        proj = _project(s, ref)
        repo = github_slug(proj.remote)
        if not repo:
            raise HTTPException(422, f"{proj.name} has no GitHub remote")
        try:
            issues = issue_client.open_issues(repo, None)
        except GitHubError as exc:
            raise HTTPException(502, f"GitHub: {exc}") from exc
        out = []
        for i in issues:
            task_id = task_for_issue(s, repo, i.number)
            task = s.get(Task, task_id) if task_id else None
            out.append(
                {
                    "number": i.number,
                    "title": i.title,
                    "url": i.url,
                    "labels": list(i.labels),
                    "started": cfg.github.label in i.labels,
                    "task": task.id if task else None,
                    "task_status": str(task.status) if task else None,
                }
            )
        return out

    @app.post("/api/projects/{ref}/issues/{number}/start")
    def start_backlog_issue(ref: str, number: int, s: Any = S) -> dict[str, Any]:
        """Pull a backlog issue in: label it, watch the project, pick it up now."""
        proj = _project(s, ref)
        try:
            start_issue(issue_client, s, proj, number, label=cfg.github.label)
        except BacklogError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (GitHubError, ProjectError) as exc:
            raise HTTPException(502, f"GitHub: {exc}") from exc
        repo = github_slug(proj.remote) or ""
        s.commit()
        task, note = _pull(proj.id, repo, number)
        return {"repo": repo, "number": number, "task": task, "note": note}

    @app.get("/api/tasks/{ref}")
    def task(ref: str, s: Any = S) -> dict[str, Any]:
        out = task_detail(_task(s, ref))
        out["running_here"] = out["id"] in runner.active()
        return out

    def _act(ref: str, fn: Any, *, resume: bool = True) -> dict[str, Any]:
        with db.session() as s:
            t = _task(s, ref)
            try:
                fn(s, t)
            except TaskError as exc:
                raise HTTPException(409, str(exc)) from exc
            task_id, status = t.id, t.status
        if resume and status == TaskStatus.QUEUED:
            runner.submit(task_id)
        with db.session() as s:
            return task_detail(_task(s, task_id))

    @app.post("/api/tasks/{ref}/start")
    def start(ref: str) -> dict[str, Any]:
        def check(s: Any, t: Task) -> None:
            if t.status != TaskStatus.QUEUED:
                raise TaskError(f"task {t.id} is {t.status}, not queued")

        return _act(ref, check)

    @app.post("/api/tasks/{ref}/answer")
    def answer_task(ref: str, body: AnswerBody) -> dict[str, Any]:
        if not body.text.strip():
            raise HTTPException(422, "write an answer")
        return _act(
            ref, lambda s, t: answer(s, t, body.text, via="ui", question_id=body.question_id)
        )

    @app.post("/api/tasks/{ref}/approve")
    def approve_task(ref: str) -> dict[str, Any]:
        return _act(ref, lambda s, t: approve(s, t, via="ui"))

    @app.post("/api/tasks/{ref}/request-changes")
    def revise_task(ref: str, body: CommentBody) -> dict[str, Any]:
        return _act(ref, lambda s, t: request_changes(s, t, body.comment, via="ui"))

    @app.post("/api/tasks/{ref}/cancel")
    def cancel_task(ref: str) -> dict[str, Any]:
        return _act(ref, lambda s, t: cancel(s, t), resume=False)

    @app.post("/api/tasks/{ref}/retry")
    def retry(ref: str, body: RetryBody) -> dict[str, Any]:
        try:
            task_id, _ = retry_task(paths, db, ref, body.from_stage)
        except TaskError as exc:
            raise HTTPException(409, str(exc)) from exc
        except GitError as exc:
            raise HTTPException(500, str(exc)) from exc
        runner.submit(task_id)
        with db.session() as s:
            return task_detail(_task(s, task_id))

    @app.get("/api/tasks/{ref}/artifact/{stage}")
    def artifact(ref: str, stage: str, s: Any = S) -> Any:
        t = _task(s, ref)
        runs = [r for r in t.stage_runs if r.stage == stage and r.artifact_path]
        if not runs or not Path(runs[-1].artifact_path or "").exists():
            raise HTTPException(404, f"no output for stage {stage}")
        return json.loads(Path(runs[-1].artifact_path or "").read_text(encoding="utf-8"))

    @app.get("/api/tasks/{ref}/delivery", response_class=PlainTextResponse)
    def delivery(ref: str, s: Any = S) -> str:
        """The merge commit message and the factory report (Markdown)."""
        f = paths.tasks / _task(s, ref).id / DELIVERY_FILE
        if not f.exists():
            raise HTTPException(404, "not delivered yet")
        return f.read_text(encoding="utf-8")

    @app.get("/api/tasks/{ref}/diff", response_class=PlainTextResponse)
    def task_diff(ref: str, s: Any = S) -> str:
        t = _task(s, ref)
        base = task_detail(t)["base"]
        ws = paths.workspaces / t.id
        if base and (ws / ".git").exists() and t.status != TaskStatus.DONE:
            return Workspace(ws).diff(base)
        saved = paths.tasks / t.id / CHANGES_FILE  # a merged task's workspace is gone
        return saved.read_text(encoding="utf-8") if saved.exists() else ""

    @app.get("/api/tasks/{ref}/logs")
    def logs(ref: str, stage: str | None = None, s: Any = S) -> list[dict[str, str]]:
        t = _task(s, ref)
        log_dir = paths.tasks / t.id / "logs"
        found = (
            sorted(log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime)
            if log_dir.exists()
            else []
        )
        if stage:
            found = [p for p in found if p.stem.rsplit("-", 1)[0] == stage]
        return [
            {"name": p.name, "text": p.read_text(encoding="utf-8", errors="replace")} for p in found
        ]

    # -------------------------------------------------------------- events

    @app.get("/api/events/recent")
    def recent_events(task: str | None = None, limit: int = 200, s: Any = S) -> list[Any]:
        q = select(Event).order_by(Event.id.desc()).limit(limit)
        if task:
            q = q.where(Event.task_id == _task(s, task).id)
        return [event_view(e) for e in reversed(list(s.scalars(q)))]

    @app.get("/api/events")
    async def events(
        request: Request, after: int | None = None, task: str | None = None, once: bool = False
    ) -> StreamingResponse:
        """Server-sent events from the event table. ``once`` sends what's new and closes."""

        async def stream() -> AsyncIterator[str]:
            last = after
            if last is None:
                with db.session() as s:
                    last = s.scalar(select(Event.id).order_by(Event.id.desc()).limit(1)) or 0
            yield ": connected\n\n"
            idle = 0.0
            stopping = getattr(request.app.state, "stopping", lambda: False)
            while not stopping() and not await request.is_disconnected():
                with db.session() as s:
                    q = select(Event).where(Event.id > last).order_by(Event.id).limit(500)
                    if task:
                        q = q.where(Event.task_id == task)
                    batch = [event_view(e) for e in s.scalars(q)]
                for ev in batch:
                    last = ev["id"]
                    yield f"id: {ev['id']}\ndata: {json.dumps(ev)}\n\n"  # type is in data
                if once:
                    return
                idle = 0.0 if batch else idle + poll_s
                if idle >= 15:
                    yield ": keep-alive\n\n"
                    idle = 0.0
                await asyncio.sleep(poll_s)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # -------------------------------------------------------- requirements

    def _source(s: Any, ref: str, task: str | None, at: str | None) -> tuple[rs.Source, Project]:
        p = _project(s, ref)
        rel = _cfg(p.path).requirements.path.strip("/")
        if task:
            t = _task(s, task)
            if t.project_id != p.id:
                raise HTTPException(422, "that task belongs to another project")
            ws = paths.workspaces / t.id
            if not ws.exists():
                raise HTTPException(404, "the task has no workspace yet")
            return rs.Source(Path(p.path), rel, workspace=ws), p
        return rs.Source(Path(p.path), rel, ref=at or p.default_branch or "main"), p

    @app.get("/api/projects/{ref}/requirements")
    def requirements(
        ref: str, task: str | None = None, at: str | None = None, s: Any = S
    ) -> dict[str, Any]:
        src, p = _source(s, ref, task, at)
        try:
            snap = rs.snapshot(src)
            # A task merged while your checkout couldn't be updated lands on GitHub's branch,
            # not the local one: if a task has requirements waiting, fast-forward the local
            # branch (never merges or forces; refuses when it can't) and look again.
            if (
                not snap["exists"]
                and not task
                and not at
                and github_slug(p.remote)
                and _pending_requirements(p, src.rel)
            ):
                try:
                    moved = update_local_branch(Path(p.path), p.default_branch or "main")
                except GitError:
                    moved = 0
                if moved:
                    snap = rs.snapshot(src)
        except rs.ReqError as exc:
            raise HTTPException(422, str(exc)) from exc
        snap["versions"] = rs.versions(Path(p.path), p.default_branch or "main", src.rel)
        snap["task"] = task
        snap["pending"] = [] if task else _pending_requirements(p, src.rel)
        return snap

    @app.post("/api/projects/{ref}/requirements/corrections", status_code=201)
    def request_correction(ref: str, body: CorrectionBody, s: Any = S) -> dict[str, Any]:
        """Something in the use cases is wrong: a ``correction`` task fixes them, then checks
        the code against them and changes it where it doesn't follow (a GitHub issue first
        for a GitHub project, like all work, §20)."""
        if not body.text.strip():
            raise HTTPException(422, "say what is wrong and what it should say")
        src, p = _source(s, ref, None, None)
        title = None
        if body.use_case:
            try:
                req = src.requirements()
            except rs.ReqError as exc:
                raise HTTPException(422, str(exc)) from exc
            uc = next((u for u in req.use_cases if u.id == body.use_case), None) if req else None
            if uc is None:
                raise HTTPException(404, f"no use case {body.use_case} on the default branch")
            title = uc.title
        task = NewTask(
            project=p.id,
            text=correction_text(body.text, body.use_case, title),
            size=TaskSize.CORRECTION,
        )
        if issue_first(p):
            return _issue_task(s, p, task)
        t = create_task(s, p, task.text, size=TaskSize.CORRECTION, source=TaskSource.DASHBOARD)
        s.commit()
        runner.submit(t.id)
        return {"issue": None, "task": task_summary(t), "note": ""}

    def _pending_requirements(p: Project, rel: str) -> list[dict[str, Any]]:
        """Tasks whose requirements aren't on the default branch yet: still running (or
        waiting), with the file in their workspace. A delivered task's workspace is gone."""
        out = []
        for t in sorted(p.tasks, key=lambda t: t.created_at, reverse=True):
            if t.status in (TaskStatus.CANCELLED, TaskStatus.FAILED):
                continue
            if not (paths.workspaces / t.id / rel / YAML_NAME).is_file():
                continue
            out.append(
                {
                    "id": t.id,
                    "title": t.title,
                    "status": str(t.status),
                    "delivery_url": t.delivery_url,
                }
            )
        return out[:5]

    @app.get("/api/projects/{ref}/requirements/diff")
    def requirements_diff(
        ref: str,
        from_: str | None = None,
        to: str | None = None,
        task: str | None = None,
        s: Any = S,
    ) -> dict[str, Any]:
        """Compare by ID. With ``task``: the task's base vs its workspace (what it changes)."""
        p = _project(s, ref)
        rel = _cfg(p.path).requirements.path.strip("/")
        repo = Path(p.path)
        if task:
            t = _task(s, task)
            base = task_detail(t)["base"] or p.default_branch or "main"
            ws = paths.workspaces / t.id
            old = rs.Source(ws, rel, ref=base)
            new = rs.Source(repo, rel, workspace=ws)
        else:
            if not from_ or not to:
                raise HTTPException(422, "give from_ and to (git refs), or task")
            old, new = rs.Source(repo, rel, ref=from_), rs.Source(repo, rel, ref=to)
        try:
            return rs.compare(old, new)
        except rs.ReqError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/projects/{ref}/requirements/diagrams/{name}")
    def get_diagram(
        ref: str, name: str, task: str | None = None, at: str | None = None, s: Any = S
    ) -> dict[str, Any]:
        src, _ = _source(s, ref, task, at)
        try:
            return rs.diagram(src, name)
        except rs.ReqError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.put("/api/projects/{ref}/requirements/diagrams/{name}")
    async def put_diagram(
        ref: str, name: str, request: Request, task: str | None = None
    ) -> dict[str, Any]:
        try:
            scene = rs.validate_scene(await request.json())
        except (rs.ReqError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        with db.session() as s:
            p = _project(s, ref)
            rel = _cfg(p.path).requirements.path.strip("/")
            pinfo = (p.id, Path(p.path), p.default_branch or "main", p.remote)
            t_id = t_status = None
            if task:
                t = _task(s, task)
                t_id, t_status = t.id, t.status
        try:
            if t_id:
                if t_status not in PAUSED:
                    raise HTTPException(
                        409,
                        "layout edits are saved while the task is waiting "
                        f"for you (it is {t_status})",
                    )
                sha = rs.save_in_workspace(
                    Workspace(paths.workspaces / t_id), rel, name, scene, t_id
                )
                return {"saved": sha is not None, "commit": sha, "where": "task branch"}
            pid, repo, default, remote = pinfo
            result = rs.save_outside_task(
                repo=repo,
                workspace_dir=paths.workspaces,
                project_id=pid,
                default_branch=default,
                remote=remote,
                branch_prefix=_cfg(str(repo)).branch_prefix,
                rel=rel,
                name=name,
                scene=scene,
            )
            if result is None:
                return {"saved": False, "where": "no changes"}
            return {
                "saved": True,
                "where": result.url,
                "kind": result.kind,
                "notes": result.notes,
            }
        except DeliveryError as exc:
            raise HTTPException(409, str(exc)) from exc
        except rs.ReqError as exc:
            raise HTTPException(422, str(exc)) from exc
        except GitError as exc:
            raise HTTPException(500, f"git: {exc}") from exc

    # ----------------------------------------------------------------- chat

    def _chat(s: Any, ref: str) -> Any:
        try:
            return get_chat(s, ref)
        except ChatError as exc:
            raise HTTPException(404, str(exc)) from exc

    def _chat_view(c: Any, *, with_messages: bool = False) -> dict[str, Any]:
        out = chat_view(c, with_messages=with_messages)
        out["pending"] = c.id in answering
        return out

    @app.get("/api/projects/{ref}/chats")
    def project_chats(ref: str, s: Any = S) -> list[dict[str, Any]]:
        return [_chat_view(c) for c in list_chats(s, _project(s, ref).id)]

    @app.post("/api/projects/{ref}/chats", status_code=201)
    def new_chat(ref: str, body: NewChat | None = None, s: Any = S) -> dict[str, Any]:
        chat = create_chat(s, _project(s, ref), (body.title if body else None) or None)
        return _chat_view(chat, with_messages=True)

    @app.get("/api/chats/{ref}")
    def one_chat(ref: str, s: Any = S) -> dict[str, Any]:
        return _chat_view(_chat(s, ref), with_messages=True)

    @app.patch("/api/chats/{ref}")
    def rename(ref: str, body: ChatTitle, s: Any = S) -> dict[str, Any]:
        _chat(s, ref)
        try:
            return _chat_view(rename_chat(s, ref, body.title))
        except ChatError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete("/api/chats/{ref}")
    def remove_chat(ref: str, s: Any = S) -> dict[str, Any]:
        _chat(s, ref)
        if ref in answering:
            raise HTTPException(409, "an answer is still being written; delete it afterwards")
        delete_chat(s, ref)
        return {"deleted": ref}

    @app.post("/api/chats/{ref}/issues", status_code=201)
    def chat_issue(ref: str, body: NewChatIssue, s: Any = S) -> dict[str, Any]:
        """A backlog GitHub issue from an answer (§20): nothing starts until it's pulled in."""
        _chat(s, ref)
        if not body.title.strip():
            raise HTTPException(422, "an issue needs a title")
        try:
            issue = file_from_chat(
                issue_client,
                s,
                ref,
                body.message_id,
                body.title,
                body.text,
                label=cfg.github.label,
            )
        except ChatError as exc:
            raise HTTPException(422, str(exc)) from exc
        except GitHubError as exc:
            raise HTTPException(502, f"GitHub: {exc}") from exc
        s.commit()
        return issue_view(issue)

    @app.post("/api/chats/{ref}/messages", status_code=202)
    def ask(ref: str, body: ChatQuestion, s: Any = S) -> dict[str, Any]:
        _chat(s, ref)
        if not body.text.strip():
            raise HTTPException(422, "the question is empty")
        with answering_lock:
            if ref in answering:
                raise HTTPException(409, "this conversation is still waiting for an answer")
            answering.add(ref)

        def work() -> None:
            try:
                chats.ask(ref, body.text)
            except ChatError:
                pass  # e.g. busy from a CLI session: nothing was stored
            except Exception as exc:  # never leave a question without a reply
                chats.fail(ref, f"The chat crashed: {exc}")
            finally:
                with answering_lock:
                    answering.discard(ref)

        chat_pool.submit(work)
        return {"accepted": True, "chat_id": ref}

    # ----------------------------------------------------------- extensions

    def _ext(name: str) -> tuple[exts.Extension, exts.ExtContext]:
        """An enabled extension (config is read per request: `factory ext install` works
        while the server runs)."""
        try:
            current = load_config(paths)
            if not exts.is_enabled(current, name):
                raise HTTPException(404, f"the {name} extension is off")
            ext = exts.load(name)
            return ext, exts.context_for(ext, paths, db, current)
        except (ConfigError, exts.ExtensionError) as exc:
            raise HTTPException(422, str(exc)) from exc

    def _x_url(name: str, project_id: str, rel: str | None) -> str | None:
        """A signed, sandboxed link to ``rel`` (``<commit>/<run>/<file…>``), ADR-19."""
        if not rel:
            return None
        parts = rel.split("/")
        if len(parts) < 3:
            return None
        sig = signing.sign(paths, f"{name}/{project_id}/{parts[0]}/{parts[1]}")
        return f"/x/{name}/{sig}/{project_id}/{rel}"

    @app.get("/api/extensions")
    def extensions_list() -> list[dict[str, Any]]:
        current = load_config(paths)
        out = []
        for name in exts.REGISTRY:
            ext = exts.load(name)
            out.append(
                {
                    "name": name,
                    "title": ext.title,
                    "description": ext.description,
                    "enabled": exts.is_enabled(current, name),
                }
            )
        return out

    @app.get("/api/ext/{name}/projects/{ref}")
    def extension_view(name: str, ref: str, s: Any = S) -> dict[str, Any]:
        ext, ctx = _ext(name)
        info = exts.ProjectInfo.of(_project(s, ref))
        view = ext.view(ctx, info).model_dump()
        for run in view["runs"]:
            run["url"] = _x_url(name, info.id, run.get("path"))
            run["log_url"] = _x_url(name, info.id, run.get("log"))
        view["running"] = ext_jobs.running(name, info.id)
        return view

    @app.post("/api/ext/{name}/projects/{ref}/actions/{action}", status_code=202)
    def extension_action(
        name: str, ref: str, action: str, body: ExtActionBody | None = None, s: Any = S
    ) -> dict[str, Any]:
        ext, ctx = _ext(name)
        info = exts.ProjectInfo.of(_project(s, ref))
        view = ext.view(ctx, info)
        if not view.ready:
            raise HTTPException(409, view.message)
        if action not in {a.id for a in view.actions}:
            raise HTTPException(404, f"unknown action {action!r}")
        try:
            ext_jobs.submit(name, info.id, action, body.options if body else {})
        except exts.ExtensionError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"accepted": True, "action": action}

    @app.get("/x/{name}/{sig}/{project_id}/{rel:path}", include_in_schema=False)
    def extension_file(name: str, sig: str, project_id: str, rel: str) -> Response:
        parts = rel.split("/")
        if len(parts) < 3 or not signing.verify(
            paths, f"{name}/{project_id}/{parts[0]}/{parts[1]}", sig
        ):
            return PlainTextResponse("link expired or invalid: reopen it from the dashboard", 403)
        ext, ctx = _ext(name)
        root = ext.output_dir(ctx, project_id).resolve()
        file = (root / rel).resolve()
        if not file.is_relative_to(root) or not file.is_file() or file.name == "run.json":
            return PlainTextResponse("not found", 404)
        media = "text/plain; charset=utf-8" if file.suffix in (".log", ".txt") else None
        return FileResponse(file, media_type=media, headers=SANDBOX_HEADERS)

    # ------------------------------------------------------------ dashboard

    static = static_dir()
    if (static / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str) -> Response:
        if path.startswith(("api/", "x/")):
            raise HTTPException(404, "not found")
        if path:
            file = (static / path).resolve()
            if file.is_file() and file.is_relative_to(static.resolve()):
                return FileResponse(file)
        index = static / "index.html"
        if not index.exists():
            return HTMLResponse(
                "<h1>Dashboard not built</h1><p>Run <code>./start.sh</code> (needs Node 20) or "
                "<code>cd dashboard && npm ci && npm run build</code>. The API is at "
                "<a href='/api/docs'>/api/docs</a>.</p>",
                status_code=503,
            )
        html = index.read_text(encoding="utf-8")
        inject = f"<script>window.__FACTORY__={json.dumps({'token': token})}</script>"
        # the page holds the API token: never inside a frame (extension pages are framed)
        return HTMLResponse(
            html.replace("</head>", inject + "</head>", 1),
            headers={
                "Content-Security-Policy": "frame-ancestors 'none'",
                "X-Frame-Options": "DENY",
            },
        )

    return app
