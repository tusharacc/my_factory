"""Operator commands (M2): login, doctor, image build, cleanup."""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from factory.containers import credentials as creds
from factory.containers.docker import Docker, DockerError
from factory.containers.images import ImageBuilder, ImageError
from factory.containers.runtime import cred_volume, credentials_env
from factory.core.config import ConfigError, FactoryConfig, load_config
from factory.core.db import Database
from factory.core.models import Task, TaskStatus
from factory.core.paths import FactoryPaths
from factory.core.projects import ProjectError, get_project
from factory.git.repo import GitError
from factory.server.local import LocalServer

console = Console()
err = Console(stderr=True)

HomeOpt = Annotated[
    Path | None,
    typer.Option(
        "--home", help="Factory state directory.", envvar="FACTORY_HOME", show_envvar=False
    ),
]
OK, BAD, WARN = "[green]✓[/green]", "[red]✗[/red]", "[yellow]•[/yellow]"


def _setup(home: Path | None) -> tuple[FactoryPaths, FactoryConfig]:
    paths = FactoryPaths.resolve(home)
    paths.ensure()
    try:
        return paths, load_config(paths)
    except ConfigError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(2) from exc


def _toolchain(paths: FactoryPaths, cfg: FactoryConfig, docker: Docker) -> str:
    docker.ensure_running(on_wait=console.print)
    builder = ImageBuilder(docker, paths.home / "images")
    with console.status("Preparing the factory toolchain image (first time: a few minutes)…"):
        return builder.toolchain_image(cfg)


def register_commands(app: typer.Typer) -> None:
    @app.command("login")
    def login_cmd(
        backend: Annotated[str, typer.Argument(help="claude | codex | gemini")],
        device: Annotated[
            bool,
            typer.Option(
                "--device", help="codex: device-code login in a container instead of importing"
            ),
        ] = False,
        interactive: Annotated[
            bool, typer.Option("--interactive", help="claude/gemini: log in inside a container")
        ] = False,
        paste: Annotated[
            bool, typer.Option("--paste", help="gemini: type a key instead of using the one found")
        ] = False,
        home: HomeOpt = None,
    ) -> None:
        """Give task containers access to an LLM backend (one-time)."""
        if backend not in creds.BACKENDS:
            raise typer.BadParameter(f"choose one of: {', '.join(creds.BACKENDS)}")
        paths, cfg = _setup(home)
        docker = Docker()
        try:
            if backend == "claude" and not interactive:
                console.print(
                    "Run [bold]claude setup-token[/bold] in another terminal (it opens "
                    "your browser), then paste the token here. Input is hidden."
                )
                token = getpass.getpass("Claude token: ")
                path = creds.save_claude_token(paths, token)
                console.print(
                    f"{OK} saved to {path} (owner-only). Containers receive it as "
                    "CLAUDE_CODE_OAUTH_TOKEN."
                )
                return
            if backend == "gemini" and not interactive:
                found = None if paste else creds.host_gemini_key(Path.home())
                if found:
                    key, origin = found
                else:
                    console.print(
                        "Paste a Gemini API key (create one at "
                        "https://aistudio.google.com/apikey). Input is hidden."
                    )
                    key, origin = getpass.getpass("Gemini API key: "), "what you pasted"
                path = creds.save_gemini_key(paths, key)
                console.print(
                    f"{OK} saved the key from {origin} to {path} (owner-only). Containers "
                    "receive it as GEMINI_API_KEY, also when the factory starts without "
                    "your shell profile. A key set in the environment still wins."
                )
                return
            image = _toolchain(paths, cfg, docker)
            if backend == "codex" and not device:
                source = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "auth.json"
                creds.import_codex_auth(docker, image, source)
                console.print(
                    f"{OK} imported {source} into volume {cred_volume('codex')}. "
                    "Token refreshes stay in the volume."
                )
                return
            console.print(
                f"Starting {backend} in a container. Complete the login, then exit "
                f"the CLI{' (/exit)' if backend != 'codex' else ''}."
            )
            code = creds.interactive_login(docker, image, backend)
            if code != 0:
                raise typer.Exit(code)
            console.print(f"{OK} login stored in volume {cred_volume(backend)}")
        except (DockerError, ImageError, ValueError) as exc:
            err.print(f"{BAD} {exc}")
            raise typer.Exit(1) from exc

    @app.command("doctor")
    def doctor_cmd(
        deep: Annotated[
            bool,
            typer.Option(
                "--deep", help="Also send a one-word prompt to each backend from a container."
            ),
        ] = False,
        home: HomeOpt = None,
    ) -> None:
        """Check Docker, images and LLM credentials."""
        paths, cfg = _setup(home)
        problems = 0
        docker = Docker()
        console.print(f"runtime mode: [bold]{cfg.runtime.mode}[/bold]")
        for tool in ("git", "gh"):
            found = shutil.which(tool)
            console.print(f"{OK if found else BAD} {tool}: {found or 'not found'}")
            problems += not found
        if cfg.runtime.mode == "host":
            for cli in creds.BACKENDS:
                found = shutil.which(cli)
                console.print(f"{OK if found else WARN} host {cli}: {found or 'not found'}")
            raise typer.Exit(1 if problems else 0)
        if not docker.running():
            console.print(f"{BAD} Docker is not running — start Docker Desktop (open -a Docker)")
            raise typer.Exit(1)
        console.print(f"{OK} Docker is running")
        try:
            image = _toolchain(paths, cfg, docker)
            console.print(f"{OK} toolchain image {image}")
        except (DockerError, ImageError) as exc:
            console.print(f"{BAD} toolchain image: {exc}")
            raise typer.Exit(1) from exc
        env = credentials_env(paths, cfg)
        for backend in creds.BACKENDS:
            st = creds.status(backend, docker=docker, image=image, paths=paths, cfg=cfg)
            line = f"{OK if st.ok else BAD} {backend}: {st.source}"
            if st.ok and deep:
                model = next(
                    (bc.model for k, bc in cfg.backends.items() if k.value == backend), None
                )
                with console.status(f"asking {backend}…"):
                    ok, detail = creds.deep_check(
                        backend, docker=docker, image=image, env=env, model=model
                    )
                line += f" — live check: {'[green]' if ok else '[red]'}{detail}[/]"
                problems += not ok
            problems += not st.ok
            console.print(line)
        if problems:
            console.print(f"\n{problems} problem(s) found.")
            raise typer.Exit(1)
        console.print("\nAll good.")

    image_app = typer.Typer(help="Project images.", no_args_is_help=True)
    app.add_typer(image_app, name="image")

    @image_app.command("build")
    def image_build_cmd(
        project: Annotated[str, typer.Argument(help="Project id, name or path.")] = ".",
        home: HomeOpt = None,
    ) -> None:
        """Build (or confirm up to date) a project's container image."""
        paths, _ = _setup(home)
        db = Database(paths.db_file)
        db.migrate()
        docker = Docker()
        try:
            with db.session() as s:
                p = get_project(s, project)
                pid, repo, stack = p.id, Path(p.path), list(p.stack.get("languages", []))
            cfg = load_config(paths, repo)
            docker.ensure_running(on_wait=console.print)
            tag = ImageBuilder(docker, paths.home / "images").project_image(
                pid,
                repo,
                cfg,
                stack,
                on_line=console.print,
            )
        except (ProjectError, ConfigError, DockerError, ImageError, GitError) as exc:
            err.print(f"{BAD} {exc}")
            raise typer.Exit(1) from exc
        console.print(f"{OK} {tag}")

    @app.command("cleanup")
    def cleanup_cmd(
        all_: Annotated[
            bool,
            typer.Option(
                "--all",
                help="Remove every factory container, including running ones and egress proxies.",
            ),
        ] = False,
        workspaces: Annotated[
            bool, typer.Option("--workspaces", help="Also delete clones of done/cancelled tasks.")
        ] = False,
        home: HomeOpt = None,
    ) -> None:
        """Remove leftover task containers (kept after failures) and old workspaces."""
        paths, _ = _setup(home)
        db = Database(paths.db_file)
        db.migrate()
        docker = Docker()
        finished = {TaskStatus.DONE, TaskStatus.CANCELLED, TaskStatus.FAILED}
        removed = 0
        with db.session() as s:
            if docker.running():
                for name in docker.list_containers("factory.task"):
                    task = s.get(Task, name.removeprefix("factory-"))
                    if all_ or task is None or task.status in finished:
                        docker.remove(name)
                        removed += 1
                if all_:  # restricted-network proxies; recreated by the next task that needs one
                    for name in docker.list_containers("factory.egress"):
                        docker.remove(name)
                        removed += 1
            console.print(f"{OK} removed {removed} container(s)")
            if workspaces:
                n = 0
                for ws in paths.workspaces.iterdir() if paths.workspaces.exists() else []:
                    task = s.get(Task, ws.name)
                    if task is None or task.status in {TaskStatus.DONE, TaskStatus.CANCELLED}:
                        shutil.rmtree(ws)
                        n += 1
                console.print(f"{OK} removed {n} workspace(s)")


__all__ = ["register_commands"]


def register_skill(app: typer.Typer) -> None:
    skill_app = typer.Typer(help="The Claude Code /factory skill.", no_args_is_help=True)

    @skill_app.command("install")
    def install_cmd(
        project: Annotated[
            Path | None,
            typer.Option(
                "--project", help="Install into this repo's .claude/ instead of ~/.claude/."
            ),
        ] = None,
    ) -> None:
        """Install /factory for Claude Code: submit tasks, check status, relay answers."""
        from factory import skill

        root = (project.expanduser().resolve() / ".claude") if project else Path.home() / ".claude"
        target = skill.install(root)
        console.print(f"{OK} installed {target}")
        console.print(
            "  In Claude Code (restart it if it's open): /factory <what to build or fix>, "
            "/factory status"
        )

    @skill_app.command("show")
    def show_cmd() -> None:
        """Print the skill as it would be installed."""
        from factory import skill

        print(skill.render())

    app.add_typer(skill_app, name="skill")


def register_serve(app: typer.Typer) -> None:
    @app.command("serve")
    def serve_cmd(
        port: Annotated[
            int | None, typer.Option("--port", help="Default: server.port (4600).")
        ] = None,
        open_browser: Annotated[bool, typer.Option("--open", help="Open the dashboard.")] = False,
        no_watch: Annotated[
            bool, typer.Option("--no-watch", help="Don't poll GitHub issues of watched projects.")
        ] = False,
        home: HomeOpt = None,
    ) -> None:
        """Run the factory server: API + live dashboard on http://127.0.0.1:<port>, and the
        GitHub issue watcher for watched projects (`factory watch`)."""
        import threading
        import webbrowser

        import uvicorn

        from factory.server.app import create_app, static_dir

        paths, cfg = _setup(home)
        port = port or cfg.server.port
        url = f"http://127.0.0.1:{port}/"
        watcher = None
        if not no_watch:
            from factory.core.db import Database
            from factory.github.client import GhIssues
            from factory.github.watcher import Watcher

            watcher = Watcher(
                Database(paths.db_file),
                paths,
                GhIssues(),
                label=cfg.github.label,
                dashboard_url=url,
                docker=Docker() if cfg.runtime.mode == "container" else None,
                log=lambda m: console.print(m, highlight=False),
            )
        app_ = create_app(paths, watcher=watcher)
        console.print(f"Factory dashboard: [bold]{url}[/bold]  (Ctrl-C to stop)")
        if not (static_dir() / "index.html").exists():
            console.print(f"{WARN} dashboard not built: run ./start.sh (needs Node 20)")
        if open_browser:
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()
        server = uvicorn.Server(
            uvicorn.Config(
                app_, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=3
            )
        )
        # Ctrl-C sets should_exit: the dashboard's live event streams end themselves, so the
        # graceful shutdown doesn't wait on them (the timeout above is only a backstop)
        app_.state.stopping = lambda: server.should_exit
        server.run()
        console.print("Factory server stopped.")


def register_service(app: typer.Typer) -> None:
    service_app = typer.Typer(
        help="Run the factory server in the background (launchd, macOS).", no_args_is_help=True
    )

    @service_app.command("install")
    def install_cmd(
        port: Annotated[
            int | None, typer.Option("--port", help="Default: server.port (4600).")
        ] = None,
        home: HomeOpt = None,
    ) -> None:
        """Start the server now and at every login; restart it if it crashes."""
        from factory import service
        from factory.server.local import find_server

        paths, cfg = _setup(home)
        port = port or cfg.server.port
        before = service.status()
        if not before.loaded and find_server(paths, port) is not None:
            err.print(
                f"{BAD} a factory server is already running on port {port}: stop it (Ctrl-C) "
                "first, or pass --port"
            )
            raise typer.Exit(1)
        try:
            target = service.install(paths, port)
        except service.ServiceError as exc:
            err.print(f"{BAD} {exc}")
            raise typer.Exit(1) from exc
        console.print(f"{OK} background service installed: {target}")
        console.print(f"  dashboard: http://127.0.0.1:{port}/   logs: {paths.home / 'logs'}")
        console.print("  stop and remove it with: factory service uninstall")

    @service_app.command("uninstall")
    def uninstall_cmd() -> None:
        """Stop the background server and remove it from login."""
        from factory import service

        try:
            removed = service.uninstall()
        except service.ServiceError as exc:
            err.print(f"{BAD} {exc}")
            raise typer.Exit(1) from exc
        console.print(f"{OK} removed" if removed else f"{WARN} the service wasn't installed")

    @service_app.command("status")
    def status_cmd() -> None:
        """Is the background server installed and running?"""
        from factory import service

        try:
            st = service.status()
        except service.ServiceError as exc:
            err.print(f"{BAD} {exc}")
            raise typer.Exit(1) from exc
        if not st.installed and not st.loaded:
            console.print(f"{WARN} not installed (factory service install)")
            raise typer.Exit(1)
        state = (
            f"running (pid {st.pid})"
            if st.pid
            else ("loaded, not running" if st.loaded else "installed, not loaded")
        )
        console.print(f"{OK if st.pid else WARN} {state} — {st.plist}")

    app.add_typer(service_app, name="service")


def register_open(app: typer.Typer) -> None:
    @app.command("open")
    def open_cmd(
        port: Annotated[
            int | None, typer.Option("--port", help="Default: server.port (4600).")
        ] = None,
        no_browser: Annotated[
            bool, typer.Option("--no-browser", help="Only make sure the server runs.")
        ] = False,
        home: HomeOpt = None,
    ) -> None:
        """Open the dashboard, starting the server in the background if it isn't running
        (what the My Factory app runs)."""
        import webbrowser

        from factory import service
        from factory.server.local import ServerError, find_server, start_server

        paths, cfg = _setup(home)
        port = port or cfg.server.port
        server = find_server(paths, port)
        if server is None:
            if cfg.runtime.mode == "container":
                docker = Docker()
                if docker.installed() and not docker.running():
                    # don't wait for it: the dashboard works without Docker, tasks need it later
                    console.print(f"{WARN} Docker is not running — starting Docker Desktop")
                    subprocess.run(["open", "-ga", "Docker"], capture_output=True, check=False)
            try:
                st = service.status()
            except service.ServiceError:
                st = None
            try:
                if st is not None and st.loaded:
                    # the launchd job owns the server: restart it rather than run a second one
                    service.kickstart()
                    server = wait_for_server(paths, port)
                else:
                    server = start_server(paths, port)
            except (ServerError, service.ServiceError) as exc:
                err.print(f"{BAD} {exc}")
                raise typer.Exit(1) from exc
            console.print(f"{OK} factory server started on {server.url}")
        else:
            console.print(f"{OK} factory server is running on {server.url}")
        if not no_browser:
            webbrowser.open(server.url)


def wait_for_server(paths: FactoryPaths, port: int, wait_s: float = 20) -> LocalServer:
    import time

    from factory.server.local import ServerError, find_server

    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        server = find_server(paths, port)
        if server:
            return server
        time.sleep(0.3)
    raise ServerError(f"the factory server didn't start; see {paths.home / 'logs' / 'server.log'}")


def register_app(app: typer.Typer) -> None:
    app_app = typer.Typer(
        help="The My Factory app (macOS): find it with Spotlight to open the dashboard.",
        no_args_is_help=True,
    )

    @app_app.command("install")
    def install_cmd(
        port: Annotated[
            int | None, typer.Option("--port", help="Default: server.port (4600).")
        ] = None,
        home: HomeOpt = None,
    ) -> None:
        """Create ~/Applications/My Factory.app (Cmd-Space, type "My Factory")."""
        from factory import macapp

        paths, cfg = _setup(home)
        try:
            target = macapp.install(paths, port or cfg.server.port)
        except macapp.AppError as exc:
            err.print(f"{BAD} {exc}")
            raise typer.Exit(1) from exc
        console.print(f"{OK} installed {target}")
        console.print(
            f'  open it with Cmd-Space, "{macapp.APP_NAME}"; it starts the server if needed and '
            "opens the dashboard"
        )
        console.print("  remove it with: factory app uninstall")

    @app_app.command("uninstall")
    def uninstall_cmd() -> None:
        """Remove the My Factory app (the server, if running, keeps running)."""
        from factory import macapp

        removed = macapp.uninstall()
        console.print(f"{OK} removed" if removed else f"{WARN} the app wasn't installed")

    app.add_typer(app_app, name="app")


def register_stats(app: typer.Typer) -> None:
    @app.command("stats")
    def stats_cmd(
        days: Annotated[int, typer.Option("--days", min=1, max=365, help="Window size.")] = 30,
        home: HomeOpt = None,
    ) -> None:
        """Agent calls, failures, fallbacks and stage durations over the last days."""
        from rich.table import Table

        from factory.metering import history, used_today

        paths, cfg = _setup(home)
        db = Database(paths.db_file)
        db.migrate()
        with db.session() as s:
            data = history(s, days)
            today = {
                b.value: (used_today(s, b.value), bc.daily_cap) for b, bc in cfg.backends.items()
            }
        console.print(f"[bold]Factory usage[/bold] {data['since']} → {data['until']}")
        t = Table("Backend", "Today / cap", "Calls", "Failed", "Fallback", "Avg s")
        rows = {b["name"]: b for b in data["backends"]}
        for name, (used, cap) in today.items():
            b = rows.get(name, {})
            t.add_row(
                name,
                f"{used}/{cap}",
                str(b.get("calls", 0)),
                str(b.get("failed", 0)),
                str(b.get("fallback", 0)),
                str(b.get("avg_seconds", "-")),
            )
        console.print(t)
        if data["stages"]:
            st = Table("Stage", "Runs", "Succeeded", "Failed", "Avg s")
            for row in data["stages"]:
                st.add_row(
                    row["stage"],
                    str(row["runs"]),
                    str(row["succeeded"]),
                    str(row["failed"]),
                    str(row["avg_seconds"] if row["avg_seconds"] is not None else "-"),
                )
            console.print(st)
        tasks = data["tasks"]
        parts = ", ".join(f"{k} {v}" for k, v in sorted(tasks["by_status"].items()))
        console.print(f"Tasks: {tasks['total']}" + (f" ({parts})" if parts else ""))
