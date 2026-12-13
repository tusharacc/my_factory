"""The CLI's view of a factory server running on this machine (M5).

When ``factory serve`` is up, the CLI hands tasks to it instead of running them in the terminal,
so one process owns each running task and the dashboard shows it. ``factory submit`` (used by the
Claude Code ``/factory`` skill) starts the server in the background if needed.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import factory
from factory.core.paths import FactoryPaths

TOKEN_FILE = "server.token"  # same file as server.app.TOKEN_FILE
SERVER_LOG = "server.log"


class ServerError(Exception):
    pass


@dataclass(frozen=True)
class LocalServer:
    url: str  # http://127.0.0.1:<port>/
    token: str

    def call(self, method: str, path: str, body: Any = None) -> Any:
        req = urllib.request.Request(
            self.url.rstrip("/") + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"X-Factory-Token": self.token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            with contextlib.suppress(ValueError):
                detail = json.loads(detail).get("detail", detail)
            raise ServerError(f"{detail}") from exc
        except OSError as exc:
            raise ServerError(f"factory server at {self.url} is not reachable: {exc}") from exc

    def task_url(self, task_id: str) -> str:
        return f"{self.url.rstrip('/')}/tasks/{task_id}"


def find_server(paths: FactoryPaths, port: int) -> LocalServer | None:
    """The server on ``port`` if it answers and uses this factory home's token."""
    token_file = paths.secrets / TOKEN_FILE
    if not token_file.exists():
        return None
    server = LocalServer(f"http://127.0.0.1:{port}/", token_file.read_text().strip())
    try:
        # an authenticated call: a server of another factory home would refuse the token
        server.call("GET", "/api/watcher")
    except ServerError:
        return None
    return server


def start_server(paths: FactoryPaths, port: int, wait_s: float = 20) -> LocalServer:
    """Start ``factory serve`` detached (it outlives this command); logs go to
    ``~/.factory/logs/server.log``."""
    logs = paths.home / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    src = str(Path(factory.__file__).resolve().parents[1])
    env["PYTHONPATH"] = os.pathsep.join(p for p in (src, env.get("PYTHONPATH")) if p)
    with (logs / SERVER_LOG).open("ab") as log:
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "factory",
                "serve",
                "--port",
                str(port),
                "--home",
                str(paths.home),
            ],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            env=env,
            start_new_session=True,  # Ctrl-C in the caller's terminal doesn't stop it
        )
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        server = find_server(paths, port)
        if server:
            return server
        time.sleep(0.3)
    raise ServerError(f"the factory server didn't start; see {logs / SERVER_LOG}")
