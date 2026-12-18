"""`factory memory`: what the chat remembers about a project (design §21.5)."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from factory.chat.memory.base import MemoryContext, MemoryError, MemoryProvider
from factory.chat.memory.eval import ProviderResult, load_script, run_eval
from factory.chat.memory.registry import PROVIDERS, open_memory
from factory.containers.docker import Docker
from factory.core.config import ConfigError, load_config
from factory.core.paths import FactoryPaths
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

    @memory_app.command("eval")
    def eval_cmd(
        provider: Annotated[
            list[str] | None,
            typer.Option("--provider", "-p", help="Provider to compare (repeat); default: all."),
        ] = None,
        backend: Annotated[
            str | None, typer.Option("--backend", "-b", help="Chat backend (default: config).")
        ] = None,
        script: Annotated[
            Path | None, typer.Option("--script", help="Your own facts and questions (YAML).")
        ] = None,
        yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask.")] = False,
        home: HomeOpt = None,
    ) -> None:
        """Compare memory providers: tell facts in one conversation, ask in another, score."""
        paths = FactoryPaths.resolve(home)  # your projects' database isn't opened
        paths.ensure()
        names = provider or sorted(PROVIDERS)
        try:
            plan = load_script(script)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise _fail(f"can't read the script: {exc}") from exc
        calls = len(plan.facts) + len(plan.questions)
        console.print(
            f"Compares {', '.join(names)} on {len(plan.facts)} facts and "
            f"{len(plan.questions)} questions, in scratch projects under "
            f"{paths.home / 'eval' / 'memory'} (your projects are untouched). That is "
            f"{calls} chat calls per provider on real models; Hindsight also needs a few "
            "minutes per run to extract facts."
        )
        if not yes and not typer.confirm("Run it?", default=False):
            raise typer.Exit(1)
        try:
            results = run_eval(
                paths,
                names,
                backend=backend,
                script=plan,
                on_line=lambda line: console.print(f"[dim]{escape(line)}[/dim]"),
            )
        except ConfigError as exc:
            raise _fail(str(exc)) from exc
        _report(results, paths.home / "eval" / "memory")

    app.add_typer(memory_app, name="memory")


def _report(results: list[ProviderResult], folder: Path) -> None:
    table = Table(title="Memory providers")
    for col in ("provider", "score", "used memory", "telling", "settling", "asking"):
        table.add_column(col, justify="left" if col == "provider" else "right")
    for r in results:
        if r.error:
            table.add_row(r.provider, "—", "—", "—", "—", f"[red]{escape(r.error)[:60]}[/red]")
            continue
        n = len(r.answers)
        table.add_row(
            r.provider,
            f"{r.score}/{n}",
            f"{r.used_memory}/{n}",
            f"{r.tell_s:.0f}s",
            f"{r.settle_s:.0f}s",
            f"{r.ask_s:.0f}s",
        )
    console.print(table)
    for r in results:
        if r.note:
            console.print(f"  [yellow]{r.provider}[/yellow] {escape(r.note)}")
        for a in r.answers:
            if a.passed:
                continue
            why = [f"missing {m!r}" for m in a.missing] + [f"has {f!r}" for f in a.forbidden]
            console.print(
                f"  [yellow]{r.provider}[/yellow] {escape(a.question)} → {escape(', '.join(why))}"
            )
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"report-{datetime.now(UTC):%Y%m%dT%H%M%S}.json"
    out.write_text(
        json.dumps(
            [{**asdict(r), "score": r.score, "used_memory": r.used_memory} for r in results],
            indent=2,
        ),
        encoding="utf-8",
    )
    console.print(f"Full answers: {out}")
    console.print(
        "[dim]Each provider's scratch home (its chats and memory) stays for a look until the "
        "next run.[/dim]"
    )
