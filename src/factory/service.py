"""Keep ``factory serve`` running in the background with a launchd agent (macOS, M6).

``factory service install`` writes ``~/Library/LaunchAgents/<LABEL>.plist`` and loads it into
the user's GUI session: the server then starts at login and restarts if it crashes (not when
it exits cleanly). It runs the same interpreter and ``factory`` package as the installing
command, with the installer's ``PATH`` (docker, gh and the LLM CLIs must be found, and
launchd's default PATH is minimal). Logs go to ``~/.factory/logs/server.log``.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import factory
from factory.core.paths import FactoryPaths

LABEL = "dev.myfactory.server"


class ServiceError(Exception):
    pass


@dataclass
class ServiceStatus:
    installed: bool
    loaded: bool
    pid: int | None
    plist: Path


def launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def plist_path(agents_dir: Path | None = None) -> Path:
    return (agents_dir or launch_agents_dir()) / f"{LABEL}.plist"


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=30)
    except FileNotFoundError as exc:
        raise ServiceError("launchctl not found: the background service needs macOS") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise ServiceError(f"launchctl {args[0]} failed: {detail}")
    return proc


def definition(paths: FactoryPaths, port: int) -> dict[str, object]:
    """The launchd job: ``python -m factory serve`` for this factory home."""
    log = paths.home / "logs" / "server.log"
    package_root = Path(factory.__file__).resolve().parent.parent
    return {
        "Label": LABEL,
        "ProgramArguments": [
            sys.executable,
            "-m",
            "factory",
            "serve",
            "--port",
            str(port),
            "--home",
            str(paths.home),
        ],
        "EnvironmentVariables": {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            # works even when macOS hides the editable install's .pth file (see README)
            "PYTHONPATH": str(package_root),
            "FACTORY_HOME": str(paths.home),
        },
        "WorkingDirectory": str(paths.home),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},  # restart after a crash, not after a clean stop
        "ThrottleInterval": 10,
        "ProcessType": "Background",
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }


def install(paths: FactoryPaths, port: int, agents_dir: Path | None = None) -> Path:
    """Write (or replace) the agent and (re)load it. Returns the plist path."""
    target = plist_path(agents_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    (paths.home / "logs").mkdir(parents=True, exist_ok=True)
    data = plistlib.dumps(definition(paths, port))
    _launchctl("bootout", f"{_domain()}/{LABEL}", check=False)  # an older version, if loaded
    target.write_bytes(data)
    target.chmod(0o644)
    _launchctl("bootstrap", _domain(), str(target))
    return target


def uninstall(agents_dir: Path | None = None) -> bool:
    """Stop and remove the agent. Returns False when it wasn't installed."""
    target = plist_path(agents_dir)
    _launchctl("bootout", f"{_domain()}/{LABEL}", check=False)
    if not target.exists():
        return False
    target.unlink()
    return True


def kickstart() -> None:
    """Start the loaded job now (it may have exited cleanly, which launchd doesn't restart)."""
    _launchctl("kickstart", f"{_domain()}/{LABEL}")


def status(agents_dir: Path | None = None) -> ServiceStatus:
    target = plist_path(agents_dir)
    proc = _launchctl("print", f"{_domain()}/{LABEL}", check=False)
    pid = None
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            key, _, value = line.strip().partition(" = ")
            if key == "pid" and value.isdigit():
                pid = int(value)
    return ServiceStatus(
        installed=target.exists(), loaded=proc.returncode == 0, pid=pid, plist=target
    )
