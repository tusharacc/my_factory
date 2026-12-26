"""``factory`` command-line interface."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from factory import __version__
from factory.cli import system, work
from factory.cli.chat import register_chat
from factory.cli.ext import register_ext
from factory.cli.issues import register_issue
from factory.cli.memory import register_memory
from factory.cli.requirements import req_app
from factory.core.config import ConfigError, dump_yaml, load_config, write_default_config
from factory.core.db import Database, current_revision, head_revision
from factory.core.paths import FactoryPaths

app = typer.Typer(
    name="factory",
    help="Local multi-LLM software factory.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Inspect configuration.", no_args_is_help=True)
db_app = typer.Typer(help="Manage the factory database.", no_args_is_help=True)
app.add_typer(config_app, name="config")
app.add_typer(db_app, name="db")

console = Console()
err = Console(stderr=True)

HomeOpt = Annotated[
    Path | None,
    typer.Option(
        "--home",
        help="Factory state directory (default: $FACTORY_HOME or ~/.factory).",
        envvar="FACTORY_HOME",
        show_envvar=False,
    ),
]


def _paths(home: Path | None) -> FactoryPaths:
    return FactoryPaths.resolve(home)


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"factory {__version__}")
        raise typer.Exit()


@app.callback()
def root(
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = None,
) -> None:
    """Local multi-LLM software factory."""


@app.command()
def init(
    home: HomeOpt = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing config.")] = False,
) -> None:
    """Create the state directory, default config and database."""
    paths = _paths(home)
    paths.ensure()
    wrote = write_default_config(paths, overwrite=force)
    Database(paths.db_file).migrate()
    console.print(f"[green]✓[/green] State directory: {paths.home}")
    if wrote:
        console.print(f"[green]✓[/green] Wrote config: {paths.config_file}")
    else:
        console.print(
            f"[yellow]•[/yellow] Kept existing config: {paths.config_file} "
            "(use --force to overwrite)"
        )
    console.print(f"[green]✓[/green] Database ready: {paths.db_file}")


@config_app.command("show")
def config_show(
    home: HomeOpt = None,
    project: Annotated[
        Path | None,
        typer.Option("--project", "-p", help="Include this repo's .factory.yaml overrides."),
    ] = None,
) -> None:
    """Print the effective (merged) configuration."""
    try:
        cfg = load_config(_paths(home), project.resolve() if project else None)
    except ConfigError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    console.print(dump_yaml(cfg.model_dump(mode="json")), end="", markup=False, highlight=False)


@config_app.command("validate")
def config_validate(
    home: HomeOpt = None,
    project: Annotated[Path | None, typer.Option("--project", "-p")] = None,
) -> None:
    """Validate configuration files; exit code 2 on errors."""
    try:
        load_config(_paths(home), project.resolve() if project else None)
    except ConfigError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    console.print("[green]✓[/green] Configuration is valid")


@db_app.command("upgrade")
def db_upgrade(home: HomeOpt = None) -> None:
    """Apply pending database migrations."""
    paths = _paths(home)
    paths.ensure()
    db = Database(paths.db_file)
    db.migrate()
    console.print(f"[green]✓[/green] Database at revision {current_revision(db.engine)}")


@db_app.command("status")
def db_status(home: HomeOpt = None) -> None:
    """Show the current and latest migration revision."""
    paths = _paths(home)
    if not paths.db_file.exists():
        console.print("Database not created yet — run [bold]factory init[/bold].")
        raise typer.Exit(code=1)
    db = Database(paths.db_file)
    cur, head = current_revision(db.engine), head_revision(db.engine)
    state = "[green]up to date[/green]" if cur == head else "[yellow]upgrade needed[/yellow]"
    console.print(f"current={cur} head={head} — {state}")


work.register_commands(app)
system.register_commands(app)
system.register_serve(app)
system.register_skill(app)
system.register_service(app)
system.register_open(app)
system.register_app(app)
system.register_stats(app)
register_chat(app)
register_ext(app)
register_issue(app)
register_memory(app)
app.add_typer(req_app, name="requirements")


def main() -> None:
    app()
