"""Archify as a factory extension (design §19.4, ADR-18/19).

Archify (https://github.com/tt-a1i/archify, Apache-2.0) turns a codebase into interactive
architecture views. Two actions per project, on demand:

- ``analysis``: Archify's deterministic code analysis (module map, coupling, cycles,
  hotspots). No LLM, no network.
- ``diagram``: an agent (``roles.chat`` backends) follows Archify's skill to draw a
  source-backed architecture diagram.

Remove with ``factory ext remove archify``; delete this folder and its ``REGISTRY`` line to drop
the code as well.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from pydantic import BaseModel, ConfigDict, Field
from rich.console import Console

from factory.backends.registry import BackendRegistry
from factory.containers.docker import Docker
from factory.extensions import (
    Action,
    ExtContext,
    ExtensionError,
    ProjectInfo,
    Run,
    View,
)
from factory.extensions.archify import install as inst
from factory.extensions.archify import runner

VERSION = "3.3.5"  # tag v3.3.5 = commit a59f876cfb11e362ae24273c78263e8de34f178a
SHA256 = "8fb56528185f6542d4e7b8ccd328a44591683da490b0733652b025ac33a7e095"


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keep: int = Field(default=5, ge=1, le=50)  # commits whose outputs are kept per project
    analysis_timeout_minutes: int = Field(default=20, ge=1, le=240)
    diagram_timeout_minutes: int = Field(default=30, ge=5, le=240)
    # pin another release: both must change together
    version: str = Field(default=VERSION, pattern=r"^\d+\.\d+\.\d+$")
    sha256: str = Field(default=SHA256, pattern=r"^[0-9a-fA-F]{64}$")


class Archify:
    name = "archify"
    title = "Architecture"
    description = "Interactive architecture diagram and code analysis (Archify)"
    settings_model = Settings

    def __init__(
        self, docker: Docker | None = None, backends: BackendRegistry | None = None
    ) -> None:
        self.docker = docker or Docker()
        self._backends = backends
        self.fetch: inst.Fetch = inst._fetch

    @property
    def backends(self) -> BackendRegistry:
        return self._backends or BackendRegistry.from_env()

    # ------------------------------------------------------------ lifecycle

    def installed(self, ctx: ExtContext) -> bool:
        info = inst.manifest(ctx)
        return bool(info and info.get("version") == ctx.settings.version)

    def install(self, ctx: ExtContext, ref: str | None) -> None:
        if ref and ref != ctx.settings.version:
            raise ExtensionError(
                f"to install Archify {ref}, set extensions.archify.settings.version: {ref} and "
                "its sha256 in ~/.factory/config.yaml first (the checksum is what makes it safe)"
            )
        inst.install(ctx, self.docker, self.fetch)

    def remove(self, ctx: ExtContext, keep_outputs: bool) -> None:
        outputs = None if keep_outputs else ctx.paths.home / "archify"
        for item in inst.remove(ctx, self.docker, outputs):
            ctx.say(f"removed {item}")

    def output_dir(self, ctx: ExtContext, project_id: str) -> Path:
        return ctx.paths.home / "archify" / project_id

    # ---------------------------------------------------------------- views

    def view(self, ctx: ExtContext, project: ProjectInfo) -> View:
        runs = runner.list_runs(self.output_dir(ctx, project.id))
        if not self.installed(ctx):
            return View(
                ready=False,
                message="Archify isn't installed. Run `factory ext install archify`.",
                runs=runs,
            )
        langs = runner.languages(project.path)
        actions = [
            Action(
                id="analysis",
                label="Run code analysis",
                hint="Module map, coupling, cycles and hotspots. No LLM, takes about a minute.",
                options={"language": langs} if len(langs) > 1 else {},
            ),
            Action(
                id="diagram",
                label="Draw architecture diagram",
                hint="An LLM agent maps the code into an interactive diagram. Takes several "
                "minutes and one agent call.",
            ),
        ]
        return View(ready=True, actions=actions, runs=runs)

    def run(
        self, ctx: ExtContext, project: ProjectInfo, action: str, options: dict[str, str]
    ) -> Run:
        root = self.output_dir(ctx, project.id)
        root.mkdir(parents=True, exist_ok=True)
        if action == "analysis":
            return runner.analysis(ctx, project, root, options.get("language"), self.docker)
        if action == "diagram":
            return runner.diagram(ctx, project, root, self.docker, self.backends)
        raise ExtensionError(f"unknown Archify action {action!r} (analysis or diagram)")

    # ------------------------------------------------------------------ CLI

    def register_cli(self, app: typer.Typer) -> None:
        console = Console()

        @app.command("archify")
        def archify_cmd(
            project: Annotated[
                str | None, typer.Argument(help="Project id, name or path (default: here).")
            ] = None,
            diagram: Annotated[
                bool, typer.Option("--diagram", help="Draw the architecture diagram (LLM).")
            ] = False,
            language: Annotated[
                str | None,
                typer.Option("--language", "-l", help="py, ts, java, go, rust, c or cpp."),
            ] = None,
            home: Annotated[
                Path | None,
                typer.Option("--home", help="Factory state directory.", envvar="FACTORY_HOME"),
            ] = None,
        ) -> None:
            """Archify extension: code analysis (default) or --diagram, for a project."""
            from factory.cli.work import _db, _fail, _resolve_project
            from factory.extensions.jobs import run_action

            paths, db = _db(home)
            with db.session() as s:
                pid = _resolve_project(s, project).id
            try:
                run = run_action(
                    db,
                    paths,
                    self.name,
                    pid,
                    "diagram" if diagram else "analysis",
                    {"language": language} if language else {},
                    say=lambda m: console.print(m, highlight=False),
                )
            except ExtensionError as exc:
                raise _fail(str(exc)) from exc
            out = self.output_dir_for(paths.home, pid)
            if run.status != "ok":
                console.print(f"[red]✗ {run.title} failed: {run.message}[/red]")
                console.print(f"  log: {out / run.log}" if run.log else "")
                raise typer.Exit(1)
            console.print(f"[green]✓[/green] {run.title}: {run.message}")
            console.print(f"  open it in the dashboard: project {pid} → Architecture tab")
            console.print(f"  file: {out / (run.path or '')}")

    @staticmethod
    def output_dir_for(home: Path, project_id: str) -> Path:
        return home / "archify" / project_id


extension = Archify()
