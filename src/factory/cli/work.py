"""Project and task commands (M1): add, remove, projects, run, list, status, answer,
retry, cancel, logs."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from factory.core.config import TaskSize
from factory.core.db import Database
from factory.core.models import TaskStatus
from factory.core.paths import FactoryPaths
from factory.core.projects import (
    ProjectError,
    find_by_path,
    get_project,
    list_projects,
    register,
    unregister,
)
from factory.core.tasks import (
    TaskError,
    answer,
    cancel,
    create_task,
    get_task,
    list_tasks,
    pending_questions,
    prepare_retry,
)
from factory.git.repo import Workspace
from factory.pipeline.engine import Engine, EngineBusy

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
    _after_run(db, task_id, status)


def _after_run(db: Database, task_id: str, status: TaskStatus) -> None:
    with db.session() as s:
        task = get_task(s, task_id)
        if status == TaskStatus.DONE:
            console.print(f"[green]✔ {task.id} done[/green] → {task.pr_url}")
        elif status == TaskStatus.NEEDS_INPUT:
            console.print(f"[yellow]{task.id} is waiting for your answer:[/yellow]")
            for q in pending_questions(task):
                console.print(f"  #{q.id} {q.text}")
            console.print(f'Answer with: [bold]factory answer {task.id} "…"[/bold]')
        elif status == TaskStatus.FAILED:
            console.print(
                f"[red]{task.id} failed.[/red] Inspect: factory status {task.id} · "
                f"factory logs {task.id} · retry: factory retry {task.id}"
            )
        else:
            console.print(f"{task.id}: {_style(status)}")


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
    def remove_cmd(project: str, home: HomeOpt = None) -> None:
        """Unregister a project (kept, but unwatched, if it has task history)."""
        _, db = _db(home)
        try:
            with db.session() as s:
                p = unregister(s, project)
                kept = bool(p.tasks)
                console.print(f"[green]✓[/green] {'Unwatched' if kept else 'Removed'} {p.name}")
        except ProjectError as exc:
            raise _fail(str(exc)) from exc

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
                if project and Path(project).expanduser().is_dir():
                    target = Path(project).expanduser()
                    proj = find_by_path(s, target) or register(s, target, watched=False)[0]
                elif project:
                    proj = get_project(s, project)
                else:
                    proj = find_by_path(s, Path.cwd()) or register(s, Path.cwd(), watched=False)[0]
                task = create_task(s, proj, text, size=size)
                task_id = task.id
                console.print(f"[bold]{task_id}[/bold] queued for {proj.name}: {task.title}")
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
                console.print(f"  branch: {task.branch or '—'}   result: {task.pr_url or '—'}")
                if task.route:
                    console.print(f"  route: triage → {' → '.join(task.route)}")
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
            _execute(paths, db, task_id)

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
            with db.session() as s:
                task = get_task(s, task_id)
                reset_sha = prepare_retry(s, task, from_stage)
                task_id = task.id
            ws_path = paths.workspaces / task_id
            if reset_sha and (ws_path / ".git").exists():
                restored = Workspace(ws_path).restore_to(
                    reset_sha, f"factory: restore tree before {from_stage} (retry)"
                )
                if restored:
                    console.print(
                        f"  workspace restored to {reset_sha[:8]} (new commit "
                        f"{restored[:8]}; history is never rewritten)"
                    )
        except TaskError as exc:
            raise _fail(str(exc)) from exc
        _execute(paths, db, task_id)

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
