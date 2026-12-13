"""factory.server.local: talking to (and starting) the server from the CLI."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from factory.core.paths import FactoryPaths
from factory.server import local
from factory.server.local import LocalServer, ServerError, find_server, start_server


class _Handler(BaseHTTPRequestHandler):
    def _reply(self) -> None:
        if self.headers.get("X-Factory-Token") != "tok":
            code, body = 401, {"detail": "bad token"}
        elif self.path.endswith("/start"):
            code, body = 409, {"detail": "task t-1 is running, not queued"}
        else:
            code, body = 200, {"ok": True, "method": self.command}
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _reply

    def log_message(self, *a: Any) -> None:
        pass


@pytest.fixture
def port() -> Iterator[int]:
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def test_call_and_errors(port: int) -> None:
    server = LocalServer(f"http://127.0.0.1:{port}/", "tok")
    assert server.call("POST", "/api/x", {"a": 1}) == {"ok": True, "method": "POST"}
    with pytest.raises(ServerError, match="is running, not queued"):
        server.call("POST", "/api/tasks/t-1/start")
    assert server.task_url("t-1") == f"http://127.0.0.1:{port}/tasks/t-1"
    with pytest.raises(ServerError, match="not reachable"):
        LocalServer("http://127.0.0.1:9/", "tok").call("GET", "/api/x")


def test_find_server_needs_this_homes_token(home: FactoryPaths, port: int) -> None:
    home.ensure()
    assert find_server(home, port) is None  # no token yet
    (home.secrets / "server.token").write_text("other\n")
    assert find_server(home, port) is None  # another factory's server
    (home.secrets / "server.token").write_text("tok\n")
    found = find_server(home, port)
    assert found is not None and found.token == "tok"


def test_start_server_detached(home: FactoryPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        local.subprocess, "Popen", lambda argv, **kw: calls.append({"argv": argv, **kw})
    )
    answers = iter([None, LocalServer("http://127.0.0.1:4600/", "t")])
    monkeypatch.setattr(local, "find_server", lambda p, port: next(answers))
    monkeypatch.setattr(local.time, "sleep", lambda s: None)
    server = start_server(home, 4600)
    assert server.url.endswith(":4600/")
    (call,) = calls
    assert call["argv"][1:5] == ["-m", "factory", "serve", "--port"]
    assert call["start_new_session"] and str(home.home) in call["argv"]
    assert (home.home / "logs" / "server.log").exists()
    monkeypatch.setattr(local, "find_server", lambda p, port: None)
    with pytest.raises(ServerError, match="didn't start"):
        start_server(home, 4600, wait_s=0)
