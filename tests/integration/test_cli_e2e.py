"""Drive the real CLI end to end with the scripted fake backend (FACTORY_FAKE_SCRIPT)."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from factory.backends.registry import ENV_FAKE
from factory.cli import work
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


def test_add_remove_and_errors(
    scripted: None, local_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    kept = runner.invoke(app, ["remove", "app"]).output
    assert "Unwatched" in kept and "--purge" in kept
    monkeypatch.setattr(work, "Docker", lambda: None)  # no containers to remove here
    purged = runner.invoke(app, ["remove", "app", "--purge"])
    assert purged.exit_code == 0 and "Removed app and 1 task(s) of history" in purged.output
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


ANALYZE_SCRIPT = """
analyst:
  - files:
      docs/requirements/use-cases.yaml: |
        system: { name: App }
        actors: [{ id: A-user, name: User }]
        use_cases:
          - { id: UC-001, title: Add numbers, primary_actor: A-user, main_flow: [add] }
    artifact:
      summary: "documented add"
      rationale: "Initial analysis."
      gaps:
        - {kind: incomplete, where: "app.py", detail: "What is the maximum operand?"}
  - files:
      docs/requirements/use-cases.yaml: |
        system: { name: App }
        actors: [{ id: A-user, name: User }]
        use_cases:
          - { id: UC-001, title: Add numbers, primary_actor: A-user, main_flow: [add] }
          - { id: UC-002, title: Show history, primary_actor: A-user, main_flow: [list] }
    artifact:
      summary: "added history"
      gaps:
        - {kind: outdated, where: "docs/old.md", detail: "describes a removed export"}
foreman:
  - artifact: {pr_title: "docs: requirements", pr_body: "body"}
"""


def test_analyze_approve_and_revise_via_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: FactoryPaths, local_repo: Path
) -> None:
    script = tmp_path / "analyze.yaml"
    script.write_text(ANALYZE_SCRIPT)
    monkeypatch.setenv(ENV_FAKE, str(script))
    home.home.mkdir(parents=True, exist_ok=True)
    home.config_file.write_text("runtime: {mode: host}\n")

    r = runner.invoke(app, ["analyze", str(local_repo), "--focus", "arithmetic"])
    assert r.exit_code == 0, r.output
    assert "analyze" in r.output and "(arithmetic)" in r.output
    assert "waiting for your approval" in r.output and "affected: UC-001" in r.output
    assert "documentation gaps (1)" in r.output and "Needs your input:" in r.output
    assert "`app.py`: What is the maximum operand?" in r.output
    assert "factory approve" in r.output
    task_id = r.output.split()[0]
    st = runner.invoke(app, ["status", task_id])
    assert "awaiting_approval" in st.output and "requirements await approval" in st.output
    assert "route: analyst → gate:approval → deliver" in st.output
    assert "documentation gaps (1)" in st.output

    assert runner.invoke(app, ["answer", task_id, "x"]).exit_code == 1
    r = runner.invoke(app, ["revise", task_id, "Also document the history screen"])
    assert r.exit_code == 0, r.output
    assert "affected: UC-001, UC-002" in r.output

    req_dir = home.workspaces / task_id / "docs" / "requirements"
    check = runner.invoke(app, ["requirements", "check", str(req_dir)])
    assert check.exit_code == 0 and "2 active / 0 retired" in check.output
    up_to_date = runner.invoke(app, ["requirements", "render", str(req_dir.parent.parent)])
    assert "up to date" in up_to_date.output

    r = runner.invoke(app, ["approve", task_id])
    assert r.exit_code == 0, r.output
    assert "done" in r.output
    assert "description (incl. factory report):" in r.output
    note = (home.tasks / task_id / "delivery.md").read_text()
    # the latest analysis wins (the revised one)
    assert "**Documentation gaps** (1)" in note and "removed export" in note
    assert "maximum operand" not in note
    assert runner.invoke(app, ["approve", task_id]).exit_code == 1
    branch = sh("git", "branch", "--list", "factory/*", cwd=local_repo).strip(" *")
    files = sh("git", "ls-tree", "-r", "--name-only", branch, cwd=local_repo)
    assert "docs/requirements/diagrams/use-case.excalidraw" in files


def test_requirements_commands_report_problems(tmp_path: Path, home: FactoryPaths) -> None:
    assert runner.invoke(app, ["requirements", "check", str(tmp_path)]).exit_code == 1
    (tmp_path / "use-cases.yaml").write_text("system: {name: X}\nactors: [{id: bad, name: B}]\n")
    r = runner.invoke(app, ["requirements", "check", str(tmp_path)])
    assert r.exit_code == 1 and "actors.0.id" in r.output
    assert runner.invoke(app, ["requirements", "render", str(tmp_path)]).exit_code == 1
    (tmp_path / "use-cases.yaml").write_text("system: {name: X}\n")
    r = runner.invoke(app, ["requirements", "render", str(tmp_path)])
    assert r.exit_code == 0 and "regenerated" in r.output
