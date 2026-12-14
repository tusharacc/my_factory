"""``factory ext``: list, install and remove extensions (design §19.3, ADR-18)."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from factory import extensions as exts
from factory.cli.work import HomeOpt, _db, _fail
from factory.core.config import ConfigError, load_config

console = Console()
ext_app = typer.Typer(help="Optional extensions: list, install, remove.", no_args_is_help=True)


@ext_app.command("list")
def list_cmd(home: HomeOpt = None) -> None:
    """Show the available extensions and whether they're on."""
    paths, db = _db(home)
    try:
        cfg = load_config(paths)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    table = Table("name", "what it adds", "state")
    for name in exts.REGISTRY:
        ext = exts.load(name)
        on = exts.is_enabled(cfg, name)
        try:
            installed = ext.installed(exts.context_for(ext, paths, db, cfg))
        except exts.ExtensionError:
            installed = False
        state = (
            "[green]on[/green]"
            if on and installed
            else "[yellow]on, not installed[/yellow]"
            if on
            else "off"
        )
        table.add_row(name, ext.description, state)
    console.print(table)


@ext_app.command("install")
def install_cmd(
    name: Annotated[str, typer.Argument(help="Extension name, e.g. archify.")],
    ref: Annotated[str | None, typer.Option("--ref", help="Release to install.")] = None,
    home: HomeOpt = None,
) -> None:
    """Install an extension and turn it on (every project gets its tab)."""
    paths, db = _db(home)
    try:
        ext = exts.load(name)
        cfg = load_config(paths)
        ctx = exts.context_for(ext, paths, db, cfg, lambda m: console.print(m, highlight=False))
        ext.install(ctx, ref)
    except (exts.ExtensionError, ConfigError) as exc:
        raise _fail(str(exc)) from exc
    exts.set_enabled(paths, name, True)
    console.print(f"[green]✓[/green] {name} is installed and on (extensions.{name}.enabled)")
    console.print("  Each project's page in the dashboard now has its tab.")


@ext_app.command("remove")
def remove_cmd(
    name: Annotated[str, typer.Argument(help="Extension name.")],
    keep_outputs: Annotated[
        bool, typer.Option("--keep-outputs", help="Keep what it generated for your projects.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")] = False,
    home: HomeOpt = None,
) -> None:
    """Turn an extension off and delete its files, images and (by default) its outputs."""
    paths, db = _db(home)
    try:
        ext = exts.load(name)
        cfg = load_config(paths)
        ctx = exts.context_for(ext, paths, db, cfg, lambda m: console.print(m, highlight=False))
    except (exts.ExtensionError, ConfigError) as exc:
        raise _fail(str(exc)) from exc
    what = "its files and images" + ("" if keep_outputs else " and everything it generated")
    if not yes and not typer.confirm(f"Remove {name}: {what}?"):
        raise typer.Exit(1)
    ext.remove(ctx, keep_outputs)
    exts.set_enabled(paths, name, False)
    console.print(f"[green]✓[/green] {name} removed and turned off")


def register_ext(app: typer.Typer) -> None:
    app.add_typer(ext_app, name="ext")
    for name in exts.REGISTRY:  # extension commands exist always; they refuse while off
        exts.load(name).register_cli(app)
