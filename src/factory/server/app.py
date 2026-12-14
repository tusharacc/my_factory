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
from pydantic import BaseModel
from sqlalchemy import select
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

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
from factory.git.delivery import GhCli, GitHubClient
from factory.git.repo import GitError, Workspace, github_slug
from factory.github.watcher import Watcher
from factory.metering import history, used_today
from factory.pipeline.actions import retry_task
from factory.pipeline.engine import DELIVERY_FILE
from factory.requirements.docs import analysis_text
from factory.server import reqservice as rs
from factory.server.runner import TaskRunner

TOKEN_FILE = "server.token"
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


class AnalyzeBody(BaseModel):
    focus: str | None = None


class AnswerBody(BaseModel):
    text: str
    question_id: int | None = None


class CommentBody(BaseModel):
    comment: str = ""


class RetryBody(BaseModel):
    from_stage: str | None = None


class WatchBody(BaseModel):
    on: bool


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
        "pr_url": t.pr_url,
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
    github: GitHubClient | None = None,
    poll_s: float = 0.7,
    docker: Docker | None = None,
    watcher: Watcher | None = None,
) -> FastAPI:
    """``watcher``: poll GitHub issues in a background thread while the server runs (M5)."""
    paths.ensure()
    db = db or Database(paths.db_file)
    db.migrate()
    cfg = load_config(paths)
    runner = runner or TaskRunner(db, paths, max_workers=cfg.limits.max_concurrent_tasks)
    gh = github or GhCli()
    docker = docker or Docker()
    token = ensure_token(paths)

    stop_watching = threading.Event()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if watcher is not None:
            watcher.on_queued = runner.submit
            threading.Thread(
                target=watcher.run_forever,
                args=(stop_watching, cfg.github.poll_seconds),
                name="github-watcher",
                daemon=True,
            ).start()
        yield
        stop_watching.set()
        runner.shutdown()

    app = FastAPI(
        title="My Factory",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.add_middleware(_Guard, token=token)
    app.state.runner = runner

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
    def remove_project(ref: str, s: Any = S) -> dict[str, Any]:
        try:
            p = unregister(s, ref)
        except ProjectError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"id": p.id, "kept": bool(p.tasks)}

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
        t = create_task(s, proj, body.text, size=body.size, source=TaskSource.DASHBOARD)
        s.commit()
        if body.start:
            runner.submit(t.id)
        return task_summary(t)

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
        """The pull request title and description (Markdown), also for local deliveries."""
        f = paths.tasks / _task(s, ref).id / DELIVERY_FILE
        if not f.exists():
            raise HTTPException(404, "not delivered yet")
        return f.read_text(encoding="utf-8")

    @app.get("/api/tasks/{ref}/diff", response_class=PlainTextResponse)
    def task_diff(ref: str, s: Any = S) -> str:
        t = _task(s, ref)
        base = task_detail(t)["base"]
        ws = paths.workspaces / t.id
        if not base or not (ws / ".git").exists():
            return ""
        return Workspace(ws).diff(base)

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
        except rs.ReqError as exc:
            raise HTTPException(422, str(exc)) from exc
        snap["versions"] = rs.versions(Path(p.path), p.default_branch or "main", src.rel)
        snap["task"] = task
        return snap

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
                github=gh,
            )
            if result is None:
                return {"saved": False, "where": "no changes"}
            return {"saved": True, "where": result.url, "kind": result.kind}
        except rs.ReqError as exc:
            raise HTTPException(422, str(exc)) from exc
        except GitError as exc:
            raise HTTPException(500, f"git: {exc}") from exc

    # ------------------------------------------------------------ dashboard

    static = static_dir()
    if (static / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str) -> Response:
        if path.startswith("api/"):
            raise HTTPException(404, "unknown API route")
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
        return HTMLResponse(html.replace("</head>", inject + "</head>", 1))

    return app
