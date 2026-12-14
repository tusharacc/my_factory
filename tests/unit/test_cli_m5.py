"""CLI (M5): skill install, submit through the local server, watch, poll, resume on server."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from factory import skill
from factory.cli import work
from factory.cli.app import app
from factory.core.db import Database
from factory.core.models import Project, Task, TaskSource, TaskStatus
from factory.core.paths import FactoryPaths
from factory.github.client import GitHubError
from factory.server.local import LocalServer, ServerError

runner = CliRunner()


class FakeServer(LocalServer):
    def __init__(self, fail: str | None = None) -> None:
        super().__init__("http://127.0.0.1:4600/", "tok")
        object.__setattr__(self, "posted", [])
        object.__setattr__(self, "fail", fail)

    def call(self, method: str, path: str, body: Any = None) -> Any:
        if self.fail:
            raise ServerError(self.fail)
        self.posted.append((method, path))  # type: ignore[attr-defined]
        return {}


def test_skill_install_and_show(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    result = runner.invoke(app, ["skill", "install"])
    assert result.exit_code == 0, result.output
    text = (tmp_path / ".claude" / "skills" / "factory" / "SKILL.md").read_text()
    assert text.startswith("---\nname: factory\n") and "{{factory}}" not in text
    assert f"{skill.factory_command()} submit" in text
    repo = tmp_path / "repo"
    repo.mkdir()
    assert runner.invoke(app, ["skill", "install", "--project", str(repo)]).exit_code == 0
    assert (repo / ".claude" / "skills" / "factory" / "SKILL.md").exists()
    shown = runner.invoke(app, ["skill", "show"]).output
    assert "never answer a question or approve on their behalf" in shown
    assert skill.render("/x/factory").count("/x/factory") >= 8


def test_submit_starts_the_server_when_needed(
    home: FactoryPaths, local_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a project without GitHub: a direct task (GitHub projects file an issue, §20)
    server = FakeServer()
    started: list[int] = []
    monkeypatch.setattr(work, "find_server", lambda paths, port: None)

    def start(paths: FactoryPaths, port: int) -> LocalServer:
        started.append(port)
        return server

    monkeypatch.setattr(work, "start_server", start)
    result = runner.invoke(app, ["submit", "Fix add()", "-p", str(local_repo)])
    assert result.exit_code == 0, result.output
    assert started == [4600] and "starting the factory server" in result.output
    db = Database(home.db_file)
    with db.session() as s:
        task = s.query(Task).one()
        assert task.source == TaskSource.CLAUDE_CODE and task.status == TaskStatus.QUEUED
        assert server.posted == [("POST", f"/api/tasks/{task.id}/start")]  # type: ignore[attr-defined]
        assert f"http://127.0.0.1:4600/tasks/{task.id}" in result.output

    monkeypatch.setattr(work, "find_server", lambda paths, port: FakeServer("boom"))
    failed = runner.invoke(app, ["submit", "Another", "-p", str(local_repo)])
    assert failed.exit_code == 1 and "queued but not started: boom" in failed.output


def test_answer_continues_on_a_running_server(
    home: FactoryPaths, gh_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.core.models import Question

    server = FakeServer()
    monkeypatch.setattr(work, "find_server", lambda paths, port: server)
    assert runner.invoke(app, ["run", "Fix", "-p", str(gh_repo), "--no-start"]).exit_code == 0
    db = Database(home.db_file)
    with db.session() as s:
        task = s.query(Task).one()
        task.status = TaskStatus.NEEDS_INPUT
        task.questions.append(Question(stage="triage", text="Which?"))
        tid = task.id
    result = runner.invoke(app, ["answer", tid, "add()"])
    assert result.exit_code == 0, result.output
    assert "continuing on the factory server" in result.output
    assert server.posted == [("POST", f"/api/tasks/{tid}/start")]  # type: ignore[attr-defined]


def test_watch_on_off_and_poll(
    home: FactoryPaths, gh_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(work, "find_server", lambda paths, port: None)
    on = runner.invoke(app, ["watch", str(gh_repo)])
    assert on.exit_code == 0, on.output
    assert "labelled factory become" in on.output and "factory serve" in on.output
    db = Database(home.db_file)
    with db.session() as s:
        assert s.query(Project).one().watched

    class Issues:
        fail: Exception | None = None

        def open_issues(self, repo: str, label: str) -> list[Any]:
            if self.fail:
                raise self.fail
            return []

    issues = Issues()
    monkeypatch.setattr("factory.github.client.GhIssues", lambda: issues)
    polled = runner.invoke(app, ["poll"])
    assert polled.exit_code == 0 and "0 new task(s), 0 comment(s)" in polled.output
    issues.fail = GitHubError("API rate limit exceeded", rate_limited=True)
    assert runner.invoke(app, ["poll"]).exit_code == 1

    off = runner.invoke(app, ["watch", str(gh_repo), "--off"])
    assert off.exit_code == 0 and "stopped watching" in off.output
    with db.session() as s:
        assert not s.query(Project).one().watched


def test_watch_refuses_a_repo_without_github(home: FactoryPaths, local_repo: Path) -> None:
    result = runner.invoke(app, ["watch", str(local_repo)])
    assert result.exit_code == 1 and "no GitHub remote" in result.output
