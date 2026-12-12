"""`factory requirements …`: work with a repo's living requirements directly (M3)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from factory.requirements.generate import YAML_NAME, regenerate
from factory.requirements.schema import RequirementsError, load

console = Console()
err = Console(stderr=True)

req_app = typer.Typer(help="Living requirements (use cases + diagrams).", no_args_is_help=True)

DirArg = Annotated[
    Path,
    typer.Argument(help="The requirements directory (default: docs/requirements here)."),
]


def _dir(path: Path) -> Path:
    path = path.expanduser()
    if (path / YAML_NAME).exists():
        return path
    if (path / "docs" / "requirements" / YAML_NAME).exists():
        return path / "docs" / "requirements"
    err.print(f"[red]✗ no {YAML_NAME} in {path} or {path / 'docs/requirements'}[/red]")
    raise typer.Exit(1)


@req_app.command("check")
def check_cmd(path: DirArg = Path(".")) -> None:
    """Validate use-cases.yaml (schema, references, IDs)."""
    d = _dir(path)
    try:
        req = load(d / YAML_NAME)
    except RequirementsError as exc:
        err.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(1) from exc
    active = sum(u.status == "active" for u in req.use_cases)
    console.print(
        f"[green]✓[/green] {d / YAML_NAME}: v{req.version}, {len(req.actors)} actors, "
        f"{active} active / {len(req.use_cases) - active} retired use cases"
    )


@req_app.command("render")
def render_cmd(path: DirArg = Path(".")) -> None:
    """Regenerate Markdown, Mermaid and Excalidraw files from use-cases.yaml (keeps layout edits).

    This writes into the directory you point it at (it's your checkout): use it after editing
    the YAML by hand.
    """
    d = _dir(path)
    try:
        result = regenerate(d)
    except RequirementsError as exc:
        err.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(1) from exc
    if not result.files:
        console.print("[green]✓[/green] everything is up to date")
        return
    for f in result.files:
        console.print(f"  updated {f.relative_to(d)}")
    console.print(f"[green]✓[/green] {len(result.files)} file(s) regenerated")
