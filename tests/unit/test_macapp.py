"""The My Factory app (``factory app``) and ``factory open``; no real app or server is touched."""

from __future__ import annotations

import plistlib
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from factory import macapp, service
from factory.cli.app import app
from factory.core.paths import FactoryPaths
from factory.server.local import LocalServer, ServerError


@pytest.fixture
def apps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    d = tmp_path / "Applications"
    monkeypatch.setattr(macapp, "applications_dir", lambda: d)
    monkeypatch.setattr(macapp.sys, "platform", "darwin")
    registered: list[list[str]] = []
    monkeypatch.setattr(
        macapp.subprocess,
        "run",
        lambda argv, **_: registered.append(argv) or subprocess.CompletedProcess(argv, 0),
    )
    return d


def test_install_writes_a_bundle(home: FactoryPaths, apps: Path) -> None:
    target = macapp.install(home, 4700)
    assert target == apps / "My Factory.app"
    info = plistlib.loads((target / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleExecutable"] == macapp.EXECUTABLE
    assert info["CFBundleIdentifier"] == macapp.BUNDLE_ID and info["LSUIElement"] is True
    exe = target / "Contents" / "MacOS" / macapp.EXECUTABLE
    assert exe.stat().st_mode & 0o111
    script = exe.read_text()
    assert script.startswith("#!/bin/bash")
    assert "open --port 4700 --home" in script and sys.executable in script
    assert str(home.home / "logs" / "app.log") in script
    icon = (target / "Contents" / "Resources" / "AppIcon.icns").read_bytes()
    assert icon[:4] == b"icns" and struct.unpack(">I", icon[4:8])[0] == len(icon)
    # reinstalling replaces it in place
    macapp.install(home, 4600)
    assert "open --port 4600" in exe.read_text()


def test_install_needs_macos(home: FactoryPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(macapp.sys, "platform", "linux")
    with pytest.raises(macapp.AppError, match="needs macOS"):
        macapp.install(home, 4600)


def test_install_reports_unwritable_dir(home: FactoryPaths, apps: Path) -> None:
    apps.parent.mkdir(parents=True, exist_ok=True)
    apps.write_text("not a directory")
    with pytest.raises(macapp.AppError, match="can't write"):
        macapp.install(home, 4600)


def test_uninstall(home: FactoryPaths, apps: Path) -> None:
    assert macapp.uninstall() is False
    macapp.install(home, 4600)
    assert macapp.uninstall() is True and not macapp.app_path().exists()


def test_icon_pngs_decode() -> None:
    png = macapp._png(16)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    # IHDR then IDAT: the pixel data inflates to height rows of (1 + 4 * width) bytes
    idat_len = struct.unpack(">I", png[33:37])[0]
    raw = zlib.decompress(png[41 : 41 + idat_len])
    assert len(raw) == 16 * (1 + 16 * 4)
    centre = 8 * (1 + 64) + 1 + 8 * 4
    corner = 1
    assert raw[centre + 3] == 255 and raw[corner + 3] == 0


def test_launcher_runs_the_command_in_the_login_shell(home: FactoryPaths, tmp_path: Path) -> None:
    """Run the generated script with a fake shell and python: it passes the open command
    through the login shell and shows an alert (osascript) only on failure."""
    script = macapp.launcher_script(home, 4600, shell=str(tmp_path / "fakeshell"))
    fake_shell = tmp_path / "fakeshell"
    fake_shell.write_text('#!/bin/bash\necho "shell args: $*"\nexit "${FAKE_EXIT:-0}"\n')
    fake_shell.chmod(0o755)
    alert = tmp_path / "osascript"
    alert.write_text(f"#!/bin/bash\necho alerted >{tmp_path / 'alerted'}\n")
    alert.chmod(0o755)
    assert "/usr/bin/osascript" in script
    exe = tmp_path / "launcher"
    exe.write_text(script.replace("/usr/bin/osascript", str(alert)))
    exe.chmod(0o755)
    ok = subprocess.run([str(exe)], capture_output=True, text=True, timeout=20)
    assert ok.returncode == 0 and not (tmp_path / "alerted").exists()
    log = (home.home / "logs" / "app.log").read_text()
    assert "My Factory opened" in log
    assert "shell args: -l -i -c exec" in log and "factory open --port 4600" in log
    failed = subprocess.run(
        [str(exe)],
        capture_output=True,
        text=True,
        timeout=20,
        env={"FAKE_EXIT": "3", "PATH": "/usr/bin:/bin"},
    )
    assert failed.returncode == 3 and (tmp_path / "alerted").exists()


def test_app_cli(home: FactoryPaths, apps: Path) -> None:
    run = CliRunner().invoke
    out = run(app, ["app", "install", "--port", "4700"])
    assert out.exit_code == 0, out.output
    assert "My Factory.app" in out.output and (apps / "My Factory.app").exists()
    assert "removed" in run(app, ["app", "uninstall"]).output
    assert "wasn't installed" in run(app, ["app", "uninstall"]).output


def test_app_cli_reports_errors(home: FactoryPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(macapp.sys, "platform", "linux")
    out = CliRunner().invoke(app, ["app", "install"])
    assert out.exit_code == 1 and "needs macOS" in out.output


# ---------------------------------------------------------------------------- factory open


class Opened:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import webbrowser

        import factory.server.local as local

        self.urls: list[str] = []
        self.started: list[int] = []
        self.kicked = 0
        self.running: LocalServer | None = None
        self.loaded = False
        self.commands: list[list[str]] = []
        monkeypatch.setattr(webbrowser, "open", lambda url: self.urls.append(url))
        monkeypatch.setattr(local, "find_server", lambda *_: self.running)
        monkeypatch.setattr(local, "start_server", self.start)
        monkeypatch.setattr(service, "status", self.status)
        monkeypatch.setattr(service, "kickstart", self.kickstart)
        import factory.cli.system as system

        monkeypatch.setattr(system, "wait_for_server", lambda *_: self.running)
        monkeypatch.setattr(
            system.subprocess,
            "run",
            lambda argv, **_: self.commands.append(argv) or subprocess.CompletedProcess(argv, 0),
        )

    def start(self, _paths: Any, port: int) -> LocalServer:
        self.started.append(port)
        return LocalServer(f"http://127.0.0.1:{port}/", "t")

    def status(self) -> service.ServiceStatus:
        return service.ServiceStatus(self.loaded, self.loaded, None, Path("x.plist"))

    def kickstart(self) -> None:
        self.kicked += 1
        self.running = LocalServer("http://127.0.0.1:4600/", "t")


@pytest.fixture
def opened(home: FactoryPaths, monkeypatch: pytest.MonkeyPatch) -> Opened:
    (home.home).mkdir(parents=True, exist_ok=True)
    (home.home / "config.yaml").write_text("runtime: {mode: host}\n")
    return Opened(monkeypatch)


def test_open_starts_the_server(opened: Opened) -> None:
    out = CliRunner().invoke(app, ["open", "--port", "4700"])
    assert out.exit_code == 0, out.output
    assert opened.started == [4700] and opened.urls == ["http://127.0.0.1:4700/"]
    assert "server started" in out.output


def test_open_uses_a_running_server(opened: Opened) -> None:
    opened.running = LocalServer("http://127.0.0.1:4600/", "t")
    out = CliRunner().invoke(app, ["open", "--no-browser"])
    assert out.exit_code == 0, out.output
    assert opened.started == [] and opened.urls == [] and "is running" in out.output


def test_open_restarts_the_background_service(opened: Opened) -> None:
    opened.loaded = True
    out = CliRunner().invoke(app, ["open"])
    assert out.exit_code == 0, out.output
    assert opened.kicked == 1 and opened.started == []
    assert opened.urls == ["http://127.0.0.1:4600/"]


def test_open_reports_a_server_that_wont_start(
    opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    import factory.server.local as local

    def fail(*_: Any) -> LocalServer:
        raise ServerError("the factory server didn't start; see server.log")

    monkeypatch.setattr(local, "start_server", fail)
    out = CliRunner().invoke(app, ["open"])
    assert out.exit_code == 1 and "didn't start" in out.output and opened.urls == []


def test_open_starts_docker_desktop_in_container_mode(
    opened: Opened, home: FactoryPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.containers.docker import Docker

    (home.home / "config.yaml").write_text("runtime: {mode: container}\n")
    monkeypatch.setattr(Docker, "installed", lambda self: True)
    monkeypatch.setattr(Docker, "running", lambda self: False)
    monkeypatch.setattr(service, "status", lambda: (_ for _ in ()).throw(service.ServiceError("x")))
    out = CliRunner().invoke(app, ["open", "--no-browser"])
    assert out.exit_code == 0, out.output
    assert ["open", "-ga", "Docker"] in opened.commands and opened.started == [4600]


def test_kickstart_calls_launchctl(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        service.subprocess,
        "run",
        lambda argv, **_: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""),
    )
    service.kickstart()
    assert calls[0][:2] == ["launchctl", "kickstart"] and calls[0][2].endswith(service.LABEL)
