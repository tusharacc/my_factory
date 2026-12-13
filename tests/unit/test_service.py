"""The launchd background service (M6), with ``launchctl`` replaced by a recorder."""

from __future__ import annotations

import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from factory import service
from factory.cli.app import app
from factory.core.paths import FactoryPaths


class Launchctl:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.loaded = False
        self.fail: str | None = None

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        assert argv[0] == "launchctl"
        self.calls.append(argv[1:])
        verb = argv[1]
        if verb == self.fail:
            return subprocess.CompletedProcess(
                argv, 5, "", "Bootstrap failed: 5: Input/output error"
            )
        if verb == "bootstrap":
            self.loaded = True
        elif verb == "bootout":
            was, self.loaded = self.loaded, False
            return subprocess.CompletedProcess(argv, 0 if was else 3, "", "")
        elif verb == "print":
            if not self.loaded:
                return subprocess.CompletedProcess(argv, 113, "", "Could not find service")
            return subprocess.CompletedProcess(argv, 0, "\tstate = running\n\tpid = 4242\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def launchctl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Launchctl:
    fake = Launchctl()
    monkeypatch.setattr(service.subprocess, "run", fake)
    monkeypatch.setattr(service, "launch_agents_dir", lambda: tmp_path / "LaunchAgents")
    return fake


def test_definition_runs_this_factory(home: FactoryPaths) -> None:
    job = service.definition(home, 4700)
    args = job["ProgramArguments"]
    assert args == [
        sys.executable,
        "-m",
        "factory",
        "serve",
        "--port",
        "4700",
        "--home",
        str(home.home),
    ]
    env = job["EnvironmentVariables"]
    assert isinstance(env, dict) and env["FACTORY_HOME"] == str(home.home)
    assert Path(env["PYTHONPATH"], "factory", "__init__.py").exists()
    assert job["KeepAlive"] == {"SuccessfulExit": False} and job["RunAtLoad"] is True
    assert job["StandardOutPath"] == str(home.home / "logs" / "server.log")


def test_install_status_uninstall(home: FactoryPaths, launchctl: Launchctl) -> None:
    assert service.status().installed is False
    target = service.install(home, 4600)
    assert target.name == f"{service.LABEL}.plist"
    assert plistlib.loads(target.read_bytes())["Label"] == service.LABEL
    assert [c[0] for c in launchctl.calls] == ["print", "bootout", "bootstrap"]
    st = service.status()
    assert st.installed and st.loaded and st.pid == 4242
    # reinstalling replaces the loaded job
    service.install(home, 4601)
    assert launchctl.calls[-2][0] == "bootout" and launchctl.calls[-1][0] == "bootstrap"
    assert service.uninstall() is True
    assert not target.exists() and service.status().loaded is False
    assert service.uninstall() is False


def test_install_reports_launchctl_errors(home: FactoryPaths, launchctl: Launchctl) -> None:
    launchctl.fail = "bootstrap"
    with pytest.raises(service.ServiceError, match="Input/output error"):
        service.install(home, 4600)


def test_missing_launchctl(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_: Any, **__: Any) -> None:
        raise FileNotFoundError("launchctl")

    monkeypatch.setattr(service.subprocess, "run", missing)
    with pytest.raises(service.ServiceError, match="needs macOS"):
        service.status()


def test_cli(home: FactoryPaths, launchctl: Launchctl, monkeypatch: pytest.MonkeyPatch) -> None:
    import factory.server.local as local

    monkeypatch.setattr(local, "find_server", lambda *_: None)
    run = CliRunner().invoke
    out = run(app, ["service", "status"])
    assert out.exit_code == 1 and "not installed" in out.output
    out = run(app, ["service", "install", "--port", "4700"])
    assert out.exit_code == 0, out.output
    assert "background service installed" in out.output and "127.0.0.1:4700" in out.output
    out = run(app, ["service", "status"])
    assert out.exit_code == 0 and "running (pid 4242)" in out.output
    assert "removed" in run(app, ["service", "uninstall"]).output
    assert "wasn't installed" in run(app, ["service", "uninstall"]).output


def test_cli_refuses_when_a_foreground_server_runs(
    home: FactoryPaths, launchctl: Launchctl, monkeypatch: pytest.MonkeyPatch
) -> None:
    import factory.server.local as local

    monkeypatch.setattr(local, "find_server", lambda *_: object())
    out = CliRunner().invoke(app, ["service", "install"])
    assert out.exit_code == 1 and "already running on port 4600" in out.output
    launchctl.fail = "bootstrap"
    monkeypatch.setattr(local, "find_server", lambda *_: None)
    out = CliRunner().invoke(app, ["service", "install"])
    assert out.exit_code == 1 and "bootstrap failed" in out.output
