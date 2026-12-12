"""Drive the real CLI end to end with the scripted fake backend (FACTORY_FAKE_SCRIPT)."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from factory.backends.registry import ENV_FAKE
from factory.cli.app import app
from factory.core.paths import FactoryPaths
from tests.conftest import sh

runner = CliRunner()

SCRIPT = """
triage:
  - artifact: {clear: true, size: bug, summary: "fix add", questions: ["Which file?"]}
  - artifact: {clear: true, size: bug, summary: "fix add"}
implement:
  - files: {"app.py": "def add(a, b):\\n    return a + b\\n"}
    artifact: {summary: "fix add", files_changed: [app.py]}
review:
  - artifact: {verdict: approve}
verify:
  - artifact: {verdict: pass, results: [{criterion_id: AC1, status: PASS}]}
foreman:
  - artifact: {pr_title: "fix: add", pr_body: "body"}
"""


@pytest.fixture
def scripted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: FactoryPaths) -> None:
    script = tmp_path / "script.yaml"
    script.write_text(SCRIPT)
    monkeypatch.setenv(ENV_FAKE, str(script))
    home.home.mkdir(parents=True, exist_ok=True)
    home.config_file.write_text("runtime: {mode: host}\n")


def test_full_cli_flow(scripted: None, local_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(local_repo)
    r = runner.invoke(app, ["run", "Fix add() so it adds"])
    assert r.exit_code == 0, r.output
    assert "waiting for your answer" in r.output and "Which file?" in r.output
    task_id = r.output.split()[0]

    listed = runner.invoke(app, ["list"])
    assert task_id in listed.output and "needs_input" in listed.output

    r = runner.invoke(app, ["answer", task_id, "app.py"])
    assert r.exit_code == 0, r.output
    assert "done" in r.output and "local branch factory/" in r.output

    st = runner.invoke(app, ["status", task_id])
    assert "verify-1" in st.output and "done" in st.output
    assert "triage → implement → review_loop → verify_loop → deliver" in st.output

    logs = runner.invoke(app, ["logs", task_id, "--stage", "implement"])
    assert "implement-1.log" in logs.output

    branch = sh("git", "branch", "--list", "factory/*", cwd=local_repo).strip(" *")
    assert "a + b" in sh("git", "show", f"{branch}:app.py", cwd=local_repo)

    projects = runner.invoke(app, ["projects"])
    assert "app" in projects.output and "no" in projects.output  # implicit = not watched


def test_add_remove_and_errors(scripted: None, local_repo: Path, tmp_path: Path) -> None:
    r = runner.invoke(app, ["add", str(local_repo)])
    assert r.exit_code == 0 and "Registered" in r.output
    assert "Updated" in runner.invoke(app, ["add", str(local_repo)]).output
    assert runner.invoke(app, ["add", str(tmp_path / "nowhere")]).exit_code == 1
    assert runner.invoke(app, ["run"]).exit_code == 1
    assert runner.invoke(app, ["status", "nope"]).exit_code == 1
    assert runner.invoke(app, ["list", "--project", "nope"]).exit_code == 1
    assert "No tasks" in runner.invoke(app, ["list"]).output
    q = runner.invoke(app, ["run", "--project", "app", "--no-start", "--size", "bug", "Fix"])
    assert q.exit_code == 0 and "queued" in q.output
    task_id = q.output.split()[0]
    assert runner.invoke(app, ["answer", task_id, "x"]).exit_code == 1  # not waiting
    assert "No logs" in runner.invoke(app, ["logs", task_id]).output
    assert runner.invoke(app, ["cancel", task_id]).exit_code == 0
    assert runner.invoke(app, ["cancel", task_id]).exit_code == 1
    assert "Unwatched" in runner.invoke(app, ["remove", "app"]).output
    assert runner.invoke(app, ["remove", "zzz"]).exit_code == 1


def test_retry_from_stage_via_cli(scripted: None, local_repo: Path, tmp_path: Path) -> None:
    f = tmp_path / "task.md"
    f.write_text("# Fix add\nIt subtracts.")
    r = runner.invoke(app, ["run", "--project", str(local_repo), "--file", str(f), "--size", "bug"])
    task_id = r.output.split()[0]
    runner.invoke(app, ["answer", task_id, "app.py"])
    r = runner.invoke(app, ["retry", task_id, "--from", "verify"])
    assert r.exit_code == 0, r.output
    assert "done" in r.output
    assert runner.invoke(app, ["retry", task_id, "--from", "bogus"]).exit_code == 1
    assert "No projects" not in runner.invoke(app, ["projects"]).output
