"""`factory memory`: what the chat remembers about a project (design §21.5)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from factory.chat.memory.base import MemoryContext, MemoryError, MemoryProvider
from factory.chat.memory.registry import open_memory
from factory.containers.docker import Docker
from factory.core.config import ConfigError, load_config
from factory.core.projects import ProjectError

from .work import HomeOpt, _db, _fail, _resolve_project, console

memory_app = typer.Typer(help="Chat memory: what the chat remembers about a project.")
ProjectArg = Annotated[
    str | None, typer.Argument(help="Project id, name or path (default: the current repo).")
]


def _open(project: str | None, home: HomeOpt) -> tuple[MemoryProvider, MemoryContext]:
    paths, db = _db(home)
    try:
        with db.session() as s:
            p = _resolve_project(s, project)
            pid, name, path = p.id, p.name, p.path
        cfg = load_config(paths, Path(path))
        return open_memory(
            paths, cfg, pid, name, container=cfg.runtime.mode == "container", docker=Docker()
        )
    except (ProjectError, ConfigError) as exc:
        raise _fail(str(exc)) from exc


def register_memory(app: typer.Typer) -> None:
    @memory_app.command("show")
    def show_cmd(
        project: ProjectArg = None,
        file: Annotated[
            str | None, typer.Option("--file", "-f", help="Print one remembered file.")
        ] = None,
        home: HomeOpt = None,
    ) -> None:
        """Show the memory provider and what it remembers."""
        provider, ctx = _open(project, home)
        try:
            view = provider.view(ctx)
        except MemoryError as exc:
            raise _fail(str(exc)) from exc
        if file is not None:
            match = next((f for f in view.files if f.name == file), None)
            if match is None:
                raise _fail(f"no remembered file {file!r}")
            console.print(match.text, markup=False, highlight=False)
            return
        console.print(f"[bold]{ctx.project_name}[/bold]: {provider.title} ({provider.name})")
        if view.kind == "none":
            console.print(
                "  nothing is remembered between conversations; set chat.memory.provider "
                "(e.g. folder) to turn memory on"
            )
        elif view.kind == "files":
            if not view.files:
                console.print("  nothing remembered yet")
            for f in view.files:
                console.print(f"  {f.name}  [dim]{f.size} bytes[/dim]")
        else:
            console.print(f"  {view.total} item(s)")
            for item in view.items[:50]:
                console.print(f"  - {item.text}", markup=False, highlight=False)
        if view.note:
            console.print(f"  [yellow]{view.note}[/yellow]")

    @memory_app.command("clear")
    def clear_cmd(
        project: ProjectArg = None,
        yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask.")] = False,
        home: HomeOpt = None,
    ) -> None:
        """Forget everything the chat remembers about the project."""
        provider, ctx = _open(project, home)
        if not yes and not typer.confirm(
            f"Forget everything the chat remembers about {ctx.project_name}?", default=False
        ):
            raise typer.Exit(1)
        try:
            provider.clear(ctx)
        except MemoryError as exc:
            raise _fail(str(exc)) from exc
        console.print(f"[green]✓[/green] Cleared the chat memory of {ctx.project_name}")

    app.add_typer(memory_app, name="memory")
