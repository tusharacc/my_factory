"""CLI: login, doctor, image, cleanup (M2). Docker is replaced by a fake."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from factory.cli import system
from factory.cli.app import app
from factory.containers.docker import DockerError
from factory.core.paths import FactoryPaths

runner = CliRunner()


class StubDocker:
    def __init__(self, *, running: bool = True, containers: list[str] | None = None) -> None:
        self._running = running
        self.containers = containers or []
        self.removed: list[str] = []
        self.egress: list[str] = []
        self.binary = "docker"

    def running(self) -> bool:
        return self._running

    def ensure_running(self, **_: Any) -> None:
        if not self._running:
            raise DockerError("Docker is not running")

    def list_containers(self, label: str) -> list[str]:
        return self.egress if label == "factory.egress" else self.containers

    def remove(self, name: str) -> None:
        self.removed.append(name)


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> StubDocker:
    d = StubDocker()
    monkeypatch.setattr(system, "Docker", lambda: d)
    monkeypatch.setattr(system.ImageBuilder, "toolchain_image", lambda self, cfg: "factory/tc:1")
    return d


def test_login_claude_saves_pasted_token(
    home: FactoryPaths, stub: StubDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(system.getpass, "getpass", lambda prompt: "tok-xyz")
    result = runner.invoke(app, ["login", "claude"])
    assert result.exit_code == 0, result.output
    assert (home.secrets / "claude.token").read_text() == "tok-xyz\n"
    assert "tok-xyz" not in result.output


@pytest.fixture
def no_gemini_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A user home of our own: never the real ~/.gemini/.env."""
    user = tmp_path / "user"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    return user


def test_login_gemini_stores_the_env_key(
    home: FactoryPaths, stub: StubDocker, no_gemini_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-from-env")
    result = runner.invoke(app, ["login", "gemini"])
    assert result.exit_code == 0, result.output
    stored = home.secrets / "gemini.key"
    assert stored.read_text() == "AIza-from-env\n" and stored.stat().st_mode & 0o777 == 0o600
    assert "GEMINI_API_KEY in your environment" in result.output
    assert "AIza-from-env" not in result.output


@pytest.mark.parametrize(
    ("file", "content"),
    [
        (".gemini/.env", '# gemini\nexport GEMINI_API_KEY="AIza-dotenv"  # mine\n'),
        (".env", "OTHER=1\nGOOGLE_API_KEY='AIza-dotenv'\n"),
    ],
)
def test_login_gemini_reads_the_env_files_the_cli_uses(
    home: FactoryPaths, stub: StubDocker, no_gemini_env: Path, file: str, content: str
) -> None:
    (no_gemini_env / file).parent.mkdir(parents=True, exist_ok=True)
    (no_gemini_env / file).write_text(content)
    result = runner.invoke(app, ["login", "gemini"])
    assert result.exit_code == 0, result.output
    assert (home.secrets / "gemini.key").read_text() == "AIza-dotenv\n"
    assert f"~/{file}" in result.output


def test_login_gemini_asks_when_no_key_is_found(
    home: FactoryPaths, stub: StubDocker, no_gemini_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(system.getpass, "getpass", lambda prompt: "  AIza-pasted ")
    result = runner.invoke(app, ["login", "gemini"])
    assert result.exit_code == 0, result.output
    assert (home.secrets / "gemini.key").read_text() == "AIza-pasted\n"
    assert "aistudio.google.com" in result.output and "what you pasted" in result.output
    # --paste replaces a found key; a bad value is refused and nothing changes
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-env")
    monkeypatch.setattr(system.getpass, "getpass", lambda prompt: "two words")
    bad = runner.invoke(app, ["login", "gemini", "--paste"])
    assert bad.exit_code == 1 and "doesn't look like an API key" in bad.output
    assert (home.secrets / "gemini.key").read_text() == "AIza-pasted\n"


def test_login_codex_imports_host_auth(
    home: FactoryPaths, stub: StubDocker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(
        system.creds, "import_codex_auth", lambda d, img, src: calls.append((img, src))
    )
    result = runner.invoke(app, ["login", "codex"])
    assert result.exit_code == 0, result.output
    assert calls == [("factory/tc:1", tmp_path / "auth.json")]


def test_login_interactive_and_failures(
    home: FactoryPaths, stub: StubDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(system.creds, "interactive_login", lambda d, img, b: 0)
    assert runner.invoke(app, ["login", "codex", "--device"]).exit_code == 0
    monkeypatch.setattr(system.creds, "interactive_login", lambda d, img, b: 3)
    assert runner.invoke(app, ["login", "claude", "--interactive"]).exit_code == 3
    assert runner.invoke(app, ["login", "ollama"]).exit_code != 0
    stub._running = False
    monkeypatch.setattr(
        system.ImageBuilder,
        "toolchain_image",
        lambda self, cfg: (_ for _ in ()).throw(DockerError("Docker down")),
    )
    result = runner.invoke(app, ["login", "codex", "--device"])
    assert result.exit_code == 1


def test_doctor_host_mode(home: FactoryPaths, stub: StubDocker) -> None:
    home.ensure()
    home.config_file.write_text("runtime: {mode: host}\n")
    result = runner.invoke(app, ["doctor"])
    assert "runtime mode: host" in result.output and "git" in result.output


def test_doctor_container_mode(
    home: FactoryPaths, stub: StubDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.containers.credentials import CredStatus

    monkeypatch.setattr(
        system.creds,
        "status",
        lambda b, **kw: CredStatus(
            b, b != "claude", "volume" if b != "claude" else "not configured"
        ),
    )
    monkeypatch.setattr(system.creds, "deep_check", lambda b, **kw: (True, "answered in 1s"))
    result = runner.invoke(app, ["doctor", "--deep"])
    assert result.exit_code == 1
    assert "claude: not configured" in result.output
    assert "codex: volume — live check: answered" in result.output.replace("\n", " ")
    stub._running = False
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1 and "Docker is not running" in result.output


def test_cleanup_removes_only_finished_or_unknown(
    home: FactoryPaths, stub: StubDocker, local_repo: Path
) -> None:
    from factory.core.db import Database
    from factory.core.models import TaskStatus
    from factory.core.projects import register
    from factory.core.tasks import create_task

    home.ensure()
    db = Database(home.db_file)
    db.migrate()
    with db.session() as s:
        project, _ = register(s, local_repo)
        running = create_task(s, project, "a")
        done = create_task(s, project, "b")
        done.status = TaskStatus.DONE
        ids = running.id, done.id
    stub.containers = [f"factory-{ids[0]}", f"factory-{ids[1]}", "factory-t-orphan"]
    result = runner.invoke(app, ["cleanup"])
    assert result.exit_code == 0, result.output
    assert stub.removed == [f"factory-{ids[1]}", "factory-t-orphan"]
    stub.removed.clear()
    stub.egress = ["factory-egress-p1"]
    assert runner.invoke(app, ["cleanup", "--all", "--workspaces"]).exit_code == 0
    assert len(stub.removed) == 4 and stub.removed[-1] == "factory-egress-p1"
