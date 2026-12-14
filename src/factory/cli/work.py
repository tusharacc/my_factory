"""Project and task commands: add, remove, projects, run, list, status, answer, retry, cancel,
logs (M1); approve, revise, analyze (M3); watch, poll, submit (M5)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from factory.containers.docker import Docker
from factory.core.config import ConfigError, TaskSize, load_config
from factory.core.db import Database
from factory.core.models import Task, TaskSource, TaskStatus
from factory.core.paths import FactoryPaths
from factory.core.projects import (
    ProjectError,
    find_by_path,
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
from factory.github.backlog import issue_first
from factory.pipeline.actions import forget_files, retry_task
from factory.pipeline.artifacts import AnalystReport
from factory.pipeline.engine import DELIVERY_FILE, Engine, EngineBusy, gap_lines
from factory.requirements.docs import analysis_text
from factory.server.local import LocalServer, ServerError, find_server, start_server

console = Console()
err = Console(stderr=True)

HomeOpt = Annotated[
    Path | None,
    typer.Option(
        "--home", help="Factory state directory.", envvar="FACTORY_HOME", show_envvar=False
    ),
]

_STATUS_STYLE = {
    TaskStatus.DONE: "green",
    TaskStatus.FAILED: "red",
    TaskStatus.CANCELLED: "dim",
    TaskStatus.NEEDS_INPUT: "yellow",
    TaskStatus.AWAITING_APPROVAL: "yellow",
    TaskStatus.RUNNING: "cyan",
    TaskStatus.QUEUED: "white",
}


def _db(home: Path | None) -> tuple[FactoryPaths, Database]:
    paths = FactoryPaths.resolve(home)
    paths.ensure()
    db = Database(paths.db_file)
    db.migrate()
    return paths, db


def _fail(msg: str, code: int = 1) -> typer.Exit:
    err.print(f"[red]✗ {msg}[/red]")
    return typer.Exit(code)


def _style(status: str) -> str:
    return f"[{_STATUS_STYLE.get(TaskStatus(status), 'white')}]{status}[/]"


def _execute(paths: FactoryPaths, db: Database, task_id: str) -> None:
    engine = Engine(db=db, paths=paths, on_event=lambda m: console.print(m, highlight=False))
    try:
        status = engine.run(task_id)
    except EngineBusy as exc:
        raise _fail(str(exc)) from exc
    except KeyboardInterrupt:
        raise _fail(f"interrupted — resume with: factory retry {task_id}", 130) from None
    _after_run(paths, db, task_id, status)


def _server(paths: FactoryPaths) -> LocalServer | None:
    try:
        port = load_config(paths).server.port
    except ConfigError:
        return None
    return find_server(paths, port)


def _resume(paths: FactoryPaths, db: Database, task_id: str) -> None:
    """Continue a task: on the running factory server if there is one (it keeps running in the
    background and shows on the dashboard), else here in the terminal."""
    server = _server(paths)
    if server is None:
        _execute(paths, db, task_id)
        return
    try:
        server.call("POST", f"/api/tasks/{task_id}/start")
    except ServerError as exc:
        raise _fail(str(exc)) from exc
    console.print(f"  continuing on the factory server: {server.task_url(task_id)}")


def _gaps(task: Task) -> list[str]:
    """The documentation gaps of the task's latest analysis, as printable lines."""
    runs = [
        r
        for r in task.stage_runs
        if r.stage == "analyst" and r.status == "succeeded" and r.artifact_path
    ]
    if not runs or not Path(runs[-1].artifact_path or "").exists():
        return []
    try:
        report = AnalystReport.model_validate_json(Path(runs[-1].artifact_path or "").read_text())
    except ValueError:
        return []
    return gap_lines(report.gaps)


def _print_gaps(task: Task) -> None:
    lines = _gaps(task)
    if lines:
        n = sum(1 for ln in lines if ln.startswith("  - "))
        console.print(f"  documentation gaps ({n}):")
        for ln in lines:
            console.print(f"  {ln}", markup=False, highlight=False)


def _after_run(paths: FactoryPaths, db: Database, task_id: str, status: TaskStatus) -> None:
    with db.session() as s:
        task = get_task(s, task_id)
        if status == TaskStatus.DONE:
            if task.pr_url:
                console.print(f"[green]✔ {task.id} done[/green] → {task.pr_url}")
            else:
                console.print(f"[green]✔ {task.id} done[/green]: no code changes were needed")
            note = paths.tasks / task.id / DELIVERY_FILE
            if task.pr_url and not task.pr_url.startswith("http") and note.exists():
                console.print(f"  description (incl. factory report): {note}")
        elif status == TaskStatus.NEEDS_INPUT:
            console.print(f"[yellow]{task.id} is waiting for your answer:[/yellow]")
            for q in pending_questions(task):
                console.print(f"  #{q.id} {q.text}")
            console.print(f'Answer with: [bold]factory answer {task.id} "…"[/bold]')
        elif status == TaskStatus.AWAITING_APPROVAL:
            waiting = [e for e in task.events if e.type == "task.awaiting_approval"]
            payload = waiting[-1].payload if waiting else {}
            console.print(
                f"[yellow]{task.id} is waiting for your approval of the requirements[/yellow]"
            )
            if payload.get("affected"):
                console.print(f"  affected: {', '.join(payload['affected'])}")
            if payload.get("path"):
                console.print(
                    f"  review:   {payload['path']}  (README.md, use-cases/, "
                    "diagrams/*.excalidraw — open at excalidraw.com)"
                )
            _print_gaps(task)
            console.print(
                f"Approve: [bold]factory approve {task.id}[/bold]   "
                f'Request changes: [bold]factory revise {task.id} "…"[/bold]'
            )
        elif status == TaskStatus.FAILED:
            console.print(
                f"[red]{task.id} failed.[/red] Inspect: factory status {task.id} · "
                f"factory logs {task.id} · retry: factory retry {task.id}"
            )
        else:
            console.print(f"{task.id}: {_style(status)}")


def _resolve_project(s: Any, project: str | None) -> Any:
    """A project by id/name, or by path (registered on the fly); default: the current repo."""
    if project and Path(project).expanduser().is_dir():
        target = Path(project).expanduser()
        return find_by_path(s, target) or register(s, target, watched=False)[0]
    if project:
        return get_project(s, project)
    return find_by_path(s, Path.cwd()) or register(s, Path.cwd(), watched=False)[0]


def register_commands(app: typer.Typer) -> None:
    @app.command("add")
    def add_cmd(
        path: Annotated[Path, typer.Argument(help="Path inside the git repository.")] = Path("."),
        home: HomeOpt = None,
    ) -> None:
        """Register a repository (watched for GitHub issues from M5)."""
        _, db = _db(home)
        try:
            with db.session() as s:
                project, created = register(s, path)
                console.print(
                    f"[green]✓[/green] {'Registered' if created else 'Updated'} "
                    f"[bold]{project.name}[/bold] ({project.id})"
                )
                console.print(
                    f"  path: {project.path}\n  remote: {project.remote or '—'}\n"
                    f"  default branch: {project.default_branch}\n"
                    f"  stack: {', '.join(project.stack.get('languages', [])) or '—'}"
                )
        except ProjectError as exc:
            raise _fail(str(exc)) from exc

    @app.command("remove")
    def remove_cmd(
        project: str,
        purge: Annotated[
            bool, typer.Option("--purge", help="Also delete its task history and files.")
        ] = False,
        home: HomeOpt = None,
    ) -> None:
        """Unregister a project. With task history it's only unwatched, unless --purge.
        The repository, its branches and pull requests are never touched."""
        paths, db = _db(home)
        try:
            with db.session() as s:
                p = get_project(s, project)
                task_ids = [t.id for t in p.tasks]
                p = unregister(s, project, purge=purge)
                pid, name = p.id, p.name
        except ProjectError as exc:
            raise _fail(str(exc)) from exc
        if task_ids and not purge:
            console.print(
                f"[green]✓[/green] Unwatched {name}: it has {len(task_ids)} task(s) of history. "
                f"Delete it with its history: factory remove {pid} --purge"
            )
            return
        forget_files(paths, pid, task_ids, Docker())
        extra = f" and {len(task_ids)} task(s) of history" if task_ids else ""
        console.print(f"[green]✓[/green] Removed {name}{extra}")

    @app.command("projects")
    def projects_cmd(home: HomeOpt = None) -> None:
        """List registered projects."""
        _, db = _db(home)
        with db.session() as s:
            rows = list_projects(s)
            if not rows:
                console.print("No projects yet — run [bold]factory add <path>[/bold].")
                return
            t = Table("id", "name", "watched", "remote", "path", box=None)
            for p in rows:
                t.add_row(p.id, p.name, "yes" if p.watched else "no", p.remote or "—", p.path)
            console.print(t)

    @app.command("watch")
    def watch_cmd(
        project: Annotated[
            str | None, typer.Argument(help="Project id/name/path (default: this repo).")
        ] = None,
        off: Annotated[bool, typer.Option("--off", help="Stop watching.")] = False,
        home: HomeOpt = None,
    ) -> None:
        """Watch a project's GitHub issues: each open issue labelled `factory` becomes a task,
        and the factory talks to you in the issue's comments (runs inside `factory serve`)."""
        paths, db = _db(home)
        try:
            with db.session() as s:
                p = _resolve_project(s, project)
                set_watched(s, p.id, not off)
                name, remote = p.name, p.remote
        except ProjectError as exc:
            raise _fail(str(exc)) from exc
        if off:
            console.print(f"[green]✓[/green] stopped watching {name}")
            return
        label = load_config(paths).github.label
        console.print(
            f"[green]✓[/green] watching {name} ({remote}): open issues labelled "
            f"[bold]{label}[/bold] become tasks."
        )
        if _server(paths) is None:
            console.print("  The watcher runs in the factory server: start it with factory serve")

    @app.command("poll")
    def poll_cmd(
        no_start: Annotated[
            bool, typer.Option("--no-start", help="Only queue new tasks and post comments.")
        ] = False,
        home: HomeOpt = None,
    ) -> None:
        """Check watched projects' GitHub issues once (the server does this every few minutes)."""
        from factory.github.client import GhIssues, GitHubError
        from factory.github.watcher import Watcher

        paths, db = _db(home)
        server = _server(paths)
        watcher = Watcher(
            db,
            paths,
            GhIssues(),
            label=load_config(paths).github.label,
            dashboard_url=server.url if server else None,
            log=lambda m: console.print(f"  {m}", highlight=False),
        )
        try:
            result = watcher.poll()
        except GitHubError as exc:
            raise _fail(str(exc)) from exc
        console.print(
            f"[green]✓[/green] {len(result.created)} new task(s), {result.commented} comment(s)"
            + (f", {len(result.errors)} error(s)" if result.errors else "")
        )
        for task_id in [] if no_start else list(dict.fromkeys(result.queued)):
            _resume(paths, db, task_id)

    @app.command("submit")
    def submit_cmd(
        text: Annotated[str, typer.Argument(help="What the factory should do.")],
        project: Annotated[
            str | None, typer.Option("--project", "-p", help="Project id/name/path.")
        ] = None,
        size: Annotated[TaskSize | None, typer.Option("--size", help="Skip size triage.")] = None,
        home: HomeOpt = None,
    ) -> None:
        """Queue a task and run it in the background on the factory server (started if needed);
        prints the task id and its dashboard link. Used by the Claude Code /factory skill."""
        paths, db = _db(home)
        try:
            with db.session() as s:
                proj = _resolve_project(s, project)
                if issue_first(proj):  # §20: a GitHub project's work starts as an issue
                    pid = proj.id
                    task_id = None
                else:
                    task = create_task(s, proj, text, size=size, source=TaskSource.CLAUDE_CODE)
                    task_id, title, name = task.id, task.title, proj.name
        except (ProjectError, TaskError) as exc:
            raise _fail(str(exc)) from exc
        if task_id is None:
            from factory.cli.issues import file_via_server, report

            try:
                issue_server, out = file_via_server(
                    paths, pid, text, size, start=True, source=TaskSource.CLAUDE_CODE.value
                )
            except ServerError as exc:
                raise _fail(str(exc)) from exc
            report(issue_server, out)
            return
        server = _server(paths)
        try:
            if server is None:
                console.print("  starting the factory server in the background…")
                server = start_server(paths, load_config(paths).server.port)
            server.call("POST", f"/api/tasks/{task_id}/start")
        except ServerError as exc:
            raise _fail(f"{task_id} is queued but not started: {exc}") from exc
        console.print(f"[bold]{task_id}[/bold] submitted for {name}: {title}")
        console.print(f"  follow it: {server.task_url(task_id)}")
        console.print(f"  status: factory status {task_id}")

    @app.command("run")
    def run_cmd(
        text: Annotated[str | None, typer.Argument(help="What the factory should do.")] = None,
        project: Annotated[
            str | None, typer.Option("--project", "-p", help="Project id/name/path.")
        ] = None,
        file: Annotated[
            Path | None,
            typer.Option(
                "--file", "-f", exists=True, dir_okay=False, help="Read the task from a file."
            ),
        ] = None,
        size: Annotated[TaskSize | None, typer.Option("--size", help="Skip size triage.")] = None,
        no_start: Annotated[bool, typer.Option("--no-start", help="Only queue it.")] = False,
        home: HomeOpt = None,
    ) -> None:
        """Create a task for a repository and run it."""
        if file:
            text = file.read_text(encoding="utf-8")
        if not text:
            raise _fail("give the task as an argument or with --file")
        paths, db = _db(home)
        try:
            with db.session() as s:
                proj = _resolve_project(s, project)
                if issue_first(proj):
                    console.print(
                        f"  note: {proj.name}'s work normally starts from a GitHub issue "
                        "(`factory issue new`); running this one locally, without an issue"
                    )
                task = create_task(s, proj, text, size=size)
                task_id = task.id
                console.print(f"[bold]{task_id}[/bold] queued for {proj.name}: {task.title}")
        except (ProjectError, TaskError) as exc:
            raise _fail(str(exc)) from exc
        if not no_start:
            _execute(paths, db, task_id)

    @app.command("approve")
    def approve_cmd(
        task_id: str,
        no_resume: Annotated[bool, typer.Option("--no-resume")] = False,
        home: HomeOpt = None,
    ) -> None:
        """Approve a task's requirements and continue it."""
        paths, db = _db(home)
        try:
            with db.session() as s:
                task = get_task(s, task_id)
                approve(s, task)
                task_id = task.id
            console.print(f"[green]✓[/green] requirements approved for {task_id}")
        except TaskError as exc:
            raise _fail(str(exc)) from exc
        if not no_resume:
            _resume(paths, db, task_id)

    @app.command("revise")
    def revise_cmd(
        task_id: str,
        comments: Annotated[str, typer.Argument(help="What should change in the requirements.")],
        no_resume: Annotated[bool, typer.Option("--no-resume")] = False,
        home: HomeOpt = None,
    ) -> None:
        """Request changes to a task's requirements; the Analyst revises them."""
        paths, db = _db(home)
        try:
            with db.session() as s:
                task = get_task(s, task_id)
                request_changes(s, task, comments)
                task_id = task.id
            console.print(f"[green]✓[/green] sent back to the Analyst: {task_id}")
        except TaskError as exc:
            raise _fail(str(exc)) from exc
        if not no_resume:
            _resume(paths, db, task_id)

    @app.command("analyze")
    def analyze_cmd(
        project: Annotated[
            str | None, typer.Argument(help="Project id/name/path (default: this repo).")
        ] = None,
        focus: Annotated[
            str | None,
            typer.Option("--focus", "-f", help="Only this area, e.g. 'billing' (large apps)."),
        ] = None,
        no_start: Annotated[bool, typer.Option("--no-start", help="Only queue it.")] = False,
        home: HomeOpt = None,
    ) -> None:
        """Reverse-engineer a project's requirements (use cases + diagrams), compare them with its
        existing documentation and report the gaps; delivered as a draft PR after your approval."""
        paths, db = _db(home)
        try:
            with db.session() as s:
                proj = _resolve_project(s, project)
                task = create_task(s, proj, analysis_text(proj.name, focus), size=TaskSize.ANALYSIS)
                task_id = task.id
                area = f" ({focus})" if focus else ""
                console.print(f"[bold]{task_id}[/bold] queued: analyze {proj.name}{area}")
        except (ProjectError, TaskError) as exc:
            raise _fail(str(exc)) from exc
        if not no_start:
            _execute(paths, db, task_id)

    @app.command("list")
    def list_cmd(
        project: Annotated[str | None, typer.Option("--project", "-p")] = None,
        status: Annotated[TaskStatus | None, typer.Option("--status", "-s")] = None,
        limit: Annotated[int, typer.Option("--limit", "-n")] = 20,
        home: HomeOpt = None,
    ) -> None:
        """List tasks, newest first."""
        _, db = _db(home)
        try:
            with db.session() as s:
                proj = get_project(s, project) if project else None
                rows = list_tasks(s, proj, status, limit)
                if not rows:
                    console.print("No tasks.")
                    return
                t = Table("task", "project", "status", "size", "stage", "title", box=None)
                for task in rows:
                    t.add_row(
                        task.id,
                        task.project.name,
                        _style(task.status),
                        task.size or "—",
                        task.current_stage or "—",
                        task.title,
                    )
                console.print(t)
        except ProjectError as exc:
            raise _fail(str(exc)) from exc

    @app.command("status")
    def status_cmd(task_id: str, home: HomeOpt = None) -> None:
        """Show a task's stages, questions and result."""
        _, db = _db(home)
        try:
            with db.session() as s:
                task = get_task(s, task_id)
                console.print(f"[bold]{task.id}[/bold] — {task.title}")
                console.print(
                    f"  project: {task.project.name}   status: {_style(task.status)}"
                    f"   size: {task.size or '—'}"
                )
                result = task.pr_url or (
                    "no changes needed" if task.status == TaskStatus.DONE else "—"
                )
                console.print(f"  branch: {task.branch or '—'}   result: {result}")
                if task.route:
                    steps = task.route if task.size == "analysis" else ["triage", *task.route]
                    console.print(f"  route: {' → '.join(steps)}")
                t = Table("stage", "try", "backend", "status", "secs", "note", box=None)
                for r in task.stage_runs:
                    secs = (
                        f"{(r.ended_at - r.started_at).total_seconds():.0f}" if r.ended_at else "…"
                    )
                    style = {
                        "succeeded": "green",
                        "failed": "red",
                        "waiting": "yellow",
                        "skipped": "dim",
                        "superseded": "dim",
                    }.get(r.status, "white")
                    t.add_row(
                        r.stage,
                        str(r.attempt),
                        r.backend or "—",
                        f"[{style}]{r.status}[/]",
                        secs,
                        (r.error or "")[:80],
                    )
                if task.stage_runs:
                    console.print(t)
                for q in pending_questions(task):
                    console.print(f"[yellow]  ? #{q.id} ({q.stage}) {q.text}[/yellow]")
                _print_gaps(task)
                if task.status == TaskStatus.AWAITING_APPROVAL:
                    console.print(
                        f"[yellow]  requirements await approval: factory approve {task.id}"
                        f' · factory revise {task.id} "…"[/yellow]'
                    )
                failed = [e for e in task.events if e.type == "task.failed"]
                if task.status == TaskStatus.FAILED and failed:
                    console.print(f"[red]  error: {failed[-1].payload.get('error')}[/red]")
        except TaskError as exc:
            raise _fail(str(exc)) from exc

    @app.command("answer")
    def answer_cmd(
        task_id: str,
        text: str,
        question: Annotated[
            int | None, typer.Option("--question", "-q", help="Answer one question by #id.")
        ] = None,
        no_resume: Annotated[bool, typer.Option("--no-resume")] = False,
        home: HomeOpt = None,
    ) -> None:
        """Answer the task's pending question(s) and resume it."""
        paths, db = _db(home)
        try:
            with db.session() as s:
                task = get_task(s, task_id)
                answered = answer(s, task, text, question_id=question)
                task_id, status = task.id, task.status
                console.print(f"[green]✓[/green] answered {len(answered)} question(s)")
        except TaskError as exc:
            raise _fail(str(exc)) from exc
        if status == TaskStatus.QUEUED and not no_resume:
            _resume(paths, db, task_id)

    @app.command("retry")
    def retry_cmd(
        task_id: str,
        from_stage: Annotated[
            str | None, typer.Option("--from", help="Re-run from this stage.")
        ] = None,
        home: HomeOpt = None,
    ) -> None:
        """Re-queue a failed/cancelled task (optionally from a stage) and run it."""
        paths, db = _db(home)
        try:
            task_id, restored = retry_task(paths, db, task_id, from_stage)
        except TaskError as exc:
            raise _fail(str(exc)) from exc
        if restored:
            console.print(
                f"  workspace restored (new commit {restored[:8]}; history is never rewritten)"
            )
        _resume(paths, db, task_id)

    @app.command("cancel")
    def cancel_cmd(task_id: str, home: HomeOpt = None) -> None:
        """Cancel a task (a running stage stops at its next checkpoint)."""
        _, db = _db(home)
        try:
            with db.session() as s:
                task = get_task(s, task_id)
                cancel(s, task)
                console.print(f"[green]✓[/green] cancelled {task.id}")
        except TaskError as exc:
            raise _fail(str(exc)) from exc

    @app.command("logs")
    def logs_cmd(
        task_id: str,
        stage: Annotated[str | None, typer.Option("--stage", help="Only this stage.")] = None,
        home: HomeOpt = None,
    ) -> None:
        """Print agent logs for a task."""
        paths, db = _db(home)
        try:
            with db.session() as s:
                task_id = get_task(s, task_id).id
        except TaskError as exc:
            raise _fail(str(exc)) from exc
        log_dir = paths.tasks / task_id / "logs"
        logs = (
            sorted(log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime)
            if log_dir.exists()
            else []
        )
        if stage:
            logs = [
                p
                for p in logs
                if p.stem.rsplit("-", 1)[0] == stage or p.stem.startswith(f"{stage}-")
            ]
        if not logs:
            console.print("No logs yet.")
            return
        for p in logs:
            console.rule(p.name)
            console.print(p.read_text(encoding="utf-8"), markup=False, highlight=False)


__all__ = ["register_commands"]
