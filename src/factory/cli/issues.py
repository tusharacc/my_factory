"""`factory issue`: issue-first work from the terminal (DESIGN §20).

A GitHub project's work starts as an issue: ``new`` files one (in the backlog, or started
with ``--start``), ``start`` pulls a backlog issue in. Both go through the factory server
(started if needed), whose watcher turns a labelled issue into a task.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from factory.core.config import TaskSize, load_config
from factory.core.models import TaskSource
from factory.core.projects import ProjectError
from factory.github.backlog import issue_first
from factory.server.local import LocalServer, ServerError

from . import work
from .work import HomeOpt, _db, _fail, _resolve_project, console

issue_app = typer.Typer(help="Issue-first work: GitHub issues that become tasks.")


def server_for(paths: Any) -> LocalServer:
    server = work._server(paths)  # via the module: tests replace the server lookups
    if server is None:
        console.print("  starting the factory server in the background…")
        server = work.start_server(paths, load_config(paths).server.port)  # type: ignore[attr-defined]
    return server


def report(server: LocalServer, out: dict[str, Any]) -> None:
    """Print a filed/started issue and its task (or why there's none yet)."""
    issue = out.get("issue")
    if issue:
        console.print(f"[bold]{issue['repo']}#{issue['number']}[/bold] {issue['title']}")
        console.print(f"  issue: {issue['url']}")
    task = out.get("task")
    if task:
        console.print(f"  task [bold]{task['id']}[/bold]: {server.task_url(task['id'])}")
        console.print(f"  status: factory status {task['id']}")
    if out.get("note"):
        console.print(f"  {out['note']}")


def file_via_server(
    paths: Any, project_id: str, text: str, size: TaskSize | None, *, start: bool, source: str
) -> tuple[LocalServer, dict[str, Any]]:
    server = server_for(paths)
    out = server.call(
        "POST",
        "/api/tasks",
        {
            "project": project_id,
            "text": text,
            "size": size.value if size else None,
            "start": start,
            "source": source,
        },
    )
    return server, out


def register_issue(app: typer.Typer) -> None:
    @issue_app.command("new")
    def new_cmd(
        text: Annotated[
            str | None, typer.Argument(help="The work; the first line is the title.")
        ] = None,
        project: Annotated[
            str | None, typer.Option("--project", "-p", help="Project id/name/path.")
        ] = None,
        file: Annotated[
            Path | None,
            typer.Option("--file", "-f", exists=True, dir_okay=False, help="Read it from a file."),
        ] = None,
        size: Annotated[
            TaskSize | None, typer.Option("--size", help="Adds a size:<size> label.")
        ] = None,
        start: Annotated[
            bool, typer.Option("--start", help="Label it so the factory starts now.")
        ] = False,
        home: HomeOpt = None,
    ) -> None:
        """File a GitHub issue for a project: in the backlog, or started with --start."""
        if file:
            text = file.read_text(encoding="utf-8")
        if not text or not text.strip():
            raise _fail("give the issue as an argument or with --file")
        paths, db = _db(home)
        try:
            with db.session() as s:
                proj = _resolve_project(s, project)
                if not issue_first(proj):
                    raise _fail(
                        f"{proj.name} has no GitHub remote; use `factory run` for local work"
                    )
                pid = proj.id
        except ProjectError as exc:
            raise _fail(str(exc)) from exc
        try:
            server, out = file_via_server(
                paths, pid, text, size, start=start, source=TaskSource.CLI.value
            )
        except ServerError as exc:
            raise _fail(str(exc)) from exc
        report(server, out)

    @issue_app.command("start")
    def start_cmd(
        number: Annotated[int, typer.Argument(help="The issue number.")],
        project: Annotated[
            str | None, typer.Option("--project", "-p", help="Project id/name/path.")
        ] = None,
        home: HomeOpt = None,
    ) -> None:
        """Pull a backlog issue in: label it, watch the project, start the task."""
        paths, db = _db(home)
        try:
            with db.session() as s:
                pid = _resolve_project(s, project).id
        except ProjectError as exc:
            raise _fail(str(exc)) from exc
        try:
            server = server_for(paths)
            out = server.call("POST", f"/api/projects/{pid}/issues/{number}/start")
        except ServerError as exc:
            raise _fail(str(exc)) from exc
        console.print(f"[green]✓[/green] {out['repo']}#{number} labelled")
        report(server, out)

    app.add_typer(issue_app, name="issue")
