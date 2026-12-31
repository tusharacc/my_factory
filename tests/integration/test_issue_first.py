"""Issue-first work (DESIGN §20): a GitHub project's work starts as a GitHub issue.

Scenarios run the real server, watcher and engine with fake LLMs (`FakeIssues` stands in for
GitHub): the dashboard's New task files a labelled issue the watcher picks up at once; a
backlog issue waits until it is started; a chat answer becomes a backlog issue with the
conversation's context.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from factory.chat.issues import issue_body
from factory.cli import work
from factory.cli.app import app
from factory.core.config import TaskSize
from factory.core.db import Database
from factory.core.models import ChatMessage, Project, Task, TaskSource
from factory.core.paths import FactoryPaths
from factory.github.backlog import BacklogError, split_text
from factory.github.client import GhIssues, GitHubError
from factory.github.watcher import size_from_labels, size_label
from factory.server.local import LocalServer
from tests.conftest import make_repo
from tests.integration.test_chat_server import ChatHarness
from tests.integration.test_engine import step
from tests.unit.test_cli_m5 import FakeServer

REPO = "o/r"


@pytest.fixture
def ch(home: FactoryPaths, db: Database) -> Iterator[ChatHarness]:
    harness = ChatHarness(home, db)
    yield harness
    harness.runner.shutdown()
    harness.chats.shutdown()


@pytest.fixture
def plain_repo(tmp_path: Path, gitenv: Path) -> Path:
    """A repo without a GitHub remote, next to ``gh_repo``."""
    (tmp_path / "plain").mkdir()
    return make_repo(tmp_path / "plain", github=False)


def watched(ch: ChatHarness, project_id: str) -> bool:
    with ch.runner.db.session() as s:
        p = s.get(Project, project_id)
        assert p is not None
        return p.watched


# ------------------------------------------------------------------ pieces


def test_titles_come_from_the_first_line() -> None:
    assert split_text("Fix add()\n\nIt subtracts.") == ("Fix add()", "It subtracts.")
    assert split_text("- **Export** to `CSV`") == ("Export to CSV", "")
    assert split_text("2. Add a login page") == ("Add a login page", "")
    long = "word " * 40
    title, body = split_text(long)
    assert len(title) <= 100 and title.endswith("…") and body == long.strip()
    with pytest.raises(BacklogError):
        split_text("   \n")


def test_issue_body_records_where_it_came_from() -> None:
    project = Project(id="p", name="p", path="/x", default_branch=None)
    bare = issue_body(project, None, ChatMessage(role="assistant", text="a"), " Do it ")
    assert bare.startswith("Do it\n\n---") and "the default branch." in bare
    assert "<details>" not in bare
    question = "First line\n\nThird " + "word " * 400
    body = issue_body(project, question, ChatMessage(role="assistant", text="a"), "Do it")
    quoted = body.split("</summary>\n\n", 1)[1].split("\n\n</details>")[0]
    assert quoted.startswith("> First line\n>\n> Third") and quoted.endswith("…")
    assert len(quoted) < 1600


def test_size_labels() -> None:
    assert size_label(TaskSize.SMALL) == "size:small"
    assert size_from_labels(("factory", "Size:Medium")) == TaskSize.MEDIUM
    assert size_from_labels(("size:analysis", "bug")) is None
    assert size_from_labels(("size:correction",)) == TaskSize.CORRECTION
    assert size_from_labels(()) is None


# --------------------------------------------------------------- dashboard


def test_new_task_on_a_github_project_is_an_issue_picked_up_at_once(
    ch: ChatHarness, gh_repo: Path
) -> None:
    p = ch.post("/api/projects", {"path": str(gh_repo)}, code=201)
    assert not watched(ch, p["id"])

    out = ch.post(
        "/api/tasks",
        {"project": p["id"], "text": "Fix add()\n\nIt subtracts.", "size": "bug"},
        code=201,
    )

    issue = out["issue"]
    assert issue["repo"] == REPO and issue["title"] == "Fix add()"
    created = ch.issues.issues[REPO][-1]
    assert created.labels == ("factory", "size:bug")
    assert created.body.startswith("It subtracts.") and "the my_factory dashboard" in created.body
    assert watched(ch, p["id"])  # starting work watches the project
    task = out["task"]
    assert task and task["source"] == "github" and task["size"] == "bug"
    assert task["issue"]["number"] == issue["number"]
    assert any("Picked up as" in c.body for c in ch.issues.thread[(REPO, issue["number"])])
    ch.wait()
    assert ch.get(f"/api/tasks/{task['id']}")["status"] == "done"


def test_a_correction_is_an_issue_with_its_use_case(
    ch: ChatHarness, gh_repo: Path, gitenv: Path
) -> None:
    from tests.integration.test_requirements_flow import REQ_V1, _seed_requirements

    _seed_requirements(gh_repo, gitenv, REQ_V1)
    p = ch.post("/api/projects", {"path": str(gh_repo)}, code=201)
    url = f"/api/projects/{p['id']}/requirements/corrections"

    out = ch.post(url, {"text": "Readers can't add.", "use_case": "UC-001"}, code=201)

    created = ch.issues.issues[REPO][-1]
    assert created.title == "Requirements correction: UC-001 Add two numbers"
    assert created.labels == ("factory", "size:correction")
    assert (
        "Readers can't add." in created.body
        and "Use case: UC-001 (Add two numbers)" in created.body
    )
    assert "check that the code follows" in created.body
    assert out["issue"]["number"] == created.number
    assert out["task"]["size"] == "correction"
    ch.wait()
    # errors: an unknown use case, nothing said
    ch.post(url, {"text": "x", "use_case": "UC-404"}, code=404)
    ch.post(url, {"text": "  "}, code=422)


def test_a_correction_on_a_project_without_github_is_a_task(
    ch: ChatHarness, plain_repo: Path
) -> None:
    from factory.requirements.generate import iterate
    from tests.integration.test_requirements_flow import REQ_V1

    req_dir = plain_repo / "docs" / "requirements"
    req_dir.mkdir(parents=True)
    (req_dir / "use-cases.yaml").write_text(REQ_V1)
    iterate(req_dir, base=None, task_id=None)
    subprocess.run(["git", "add", "-A"], cwd=plain_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "docs"], cwd=plain_repo, check=True)
    p = ch.post("/api/projects", {"path": str(plain_repo)}, code=201)

    out = ch.post(
        f"/api/projects/{p['id']}/requirements/corrections",
        {"text": "The user is called Author.\nNot User."},
        code=201,
    )

    assert out["issue"] is None and out["note"] == ""
    assert out["task"]["size"] == "correction"
    assert out["task"]["title"] == "Requirements correction: The user is called Author."
    ch.wait()


def test_backlog_issue_waits_until_it_is_started(ch: ChatHarness, gh_repo: Path) -> None:
    p = ch.post("/api/projects", {"path": str(gh_repo)}, code=201)

    out = ch.post("/api/tasks", {"project": p["id"], "text": "Fix add()", "start": False}, 201)

    number = out["issue"]["number"]
    assert out["task"] is None and "backlog" in out["note"]
    assert "factory" not in ch.issues.labelled(REPO, number)
    assert ch.get("/api/tasks") == [] and not watched(ch, p["id"])

    started = ch.post(f"/api/projects/{p['id']}/issues/{number}/start")

    assert "factory" in ch.issues.labelled(REPO, number) and watched(ch, p["id"])
    assert started["task"] and started["task"]["issue"]["number"] == number
    ch.wait()


def test_issues_filed_on_github_are_listed_and_can_be_started(
    ch: ChatHarness, gh_repo: Path, plain_repo: Path
) -> None:
    p = ch.post("/api/projects", {"path": str(gh_repo)}, code=201)
    typed = ch.issues.create_issue(REPO, "Typed on GitHub", "no label")  # backlog
    queued = ch.issues.create_issue(REPO, "Labelled on GitHub", "x", ("factory", "bug"))

    listed = {i["number"]: i for i in ch.get(f"/api/projects/{p['id']}/issues")}

    assert listed[typed.number]["started"] is False and listed[typed.number]["task"] is None
    assert listed[typed.number]["url"].endswith(f"/issues/{typed.number}")
    assert listed[queued.number]["started"] is True
    assert f"issues {REPO} None" in ch.issues.calls  # all open issues, not just labelled

    started = ch.post(f"/api/projects/{p['id']}/issues/{typed.number}/start")
    ch.wait()

    task = started["task"]["id"]
    after = {i["number"]: i for i in ch.get(f"/api/projects/{p['id']}/issues")}
    assert after[typed.number]["task"] == task and after[typed.number]["started"] is True
    assert after[typed.number]["task_status"]

    local = ch.post("/api/projects", {"path": str(plain_repo)}, code=201)
    r = ch.client.get(f"/api/projects/{local['id']}/issues")
    assert r.status_code == 422 and "no GitHub remote" in r.text
    ch.issues.fail = GitHubError("HTTP 403: no access")
    r = ch.client.get(f"/api/projects/{p['id']}/issues")
    assert r.status_code == 502 and "no access" in r.text


def test_issue_errors(ch: ChatHarness, gh_repo: Path, plain_repo: Path) -> None:
    p = ch.post("/api/projects", {"path": str(gh_repo)}, code=201)
    local = ch.post("/api/projects", {"path": str(plain_repo)}, code=201)
    r = ch.client.post("/api/tasks", json={"project": p["id"], "text": "x", "size": "analysis"})
    assert r.status_code == 422
    r = ch.client.post(f"/api/projects/{local['id']}/issues/3/start")
    assert r.status_code == 422 and "no GitHub remote" in r.text
    ch.issues.fail = GitHubError("HTTP 403: no access")
    r = ch.client.post("/api/tasks", json={"project": p["id"], "text": "Fix add()"})
    assert r.status_code == 502 and "no access" in r.text
    r = ch.client.post(f"/api/projects/{p['id']}/issues/3/start")
    assert r.status_code == 502
    assert ch.get("/api/tasks") == []


def test_without_a_watcher_the_issue_waits_for_the_next_poll(
    ch: ChatHarness, gh_repo: Path
) -> None:
    ch.watcher = None  # type: ignore[assignment]
    ch.app = ch.make_app()
    ch.client = TestClient(ch.app, headers={"X-Factory-Token": ch.token})
    p = ch.post("/api/projects", {"path": str(gh_repo)}, code=201)
    out = ch.post("/api/tasks", {"project": p["id"], "text": "Fix add()"}, code=201)
    assert out["task"] is None and "watcher is off" in out["note"]
    assert "factory" in ch.issues.labelled(REPO, out["issue"]["number"])


# ------------------------------------------------------------------- chat


def answered(ch: ChatHarness, project_id: str) -> tuple[str, dict[str, Any]]:
    ch.chat_fakes.claude.script["chat"] = [
        step(message="Open items:\n- Add CSV export\n- Fix `add()` (it subtracts)")
    ]
    c = ch.post(f"/api/projects/{project_id}/chats", {}, code=201)
    ch.post(f"/api/chats/{c['id']}/messages", {"text": "What is still open?"}, code=202)
    chat = ch.settle(c["id"])
    return c["id"], chat["messages"][-1]


def test_an_answer_item_becomes_a_backlog_issue(ch: ChatHarness, gh_repo: Path) -> None:
    p = ch.post("/api/projects", {"path": str(gh_repo)}, code=201)
    chat_id, answer = answered(ch, p["id"])

    issue = ch.post(
        f"/api/chats/{chat_id}/issues",
        {"message_id": answer["id"], "title": "Fix add()", "text": "Fix `add()` (it subtracts)"},
        code=201,
    )

    assert (
        issue["number"]
        and issue["task"] is None
        and issue["url"].endswith(f"/issues/{issue['number']}")
    )
    created = ch.issues.issues[REPO][-1]
    assert "factory" not in created.labels  # backlog: nothing starts yet
    assert created.body.startswith("Fix `add()` (it subtracts)")
    assert "> What is still open?" in created.body  # the question, for history
    assert f"`{answer['commit'][:12]}`" in created.body and "`main`" in created.body
    assert ch.get("/api/tasks") == []

    chat = ch.get(f"/api/chats/{chat_id}")
    assert [i["number"] for i in chat["messages"][-1]["issues"]] == [issue["number"]]

    ch.post(f"/api/projects/{p['id']}/issues/{issue['number']}/start")
    chat = ch.get(f"/api/chats/{chat_id}")
    assert chat["messages"][-1]["issues"][0]["task"]  # picked up: the answer links the task
    ch.wait()


def test_chat_issue_errors(ch: ChatHarness, gh_repo: Path, plain_repo: Path) -> None:
    p = ch.post("/api/projects", {"path": str(gh_repo)}, code=201)
    chat_id, answer = answered(ch, p["id"])
    question_id = answer["id"] - 1
    r = ch.client.post(
        f"/api/chats/{chat_id}/issues", json={"message_id": question_id, "title": "t", "text": ""}
    )
    assert r.status_code == 422 and "isn't an answer" in r.text
    r = ch.client.post(
        f"/api/chats/{chat_id}/issues", json={"message_id": answer["id"], "title": " ", "text": ""}
    )
    assert r.status_code == 422
    assert (
        ch.client.post(
            "/api/chats/nope/issues", json={"message_id": 1, "title": "t", "text": ""}
        ).status_code
        == 404
    )
    ch.issues.fail = GitHubError("HTTP 410: issues are disabled")
    r = ch.client.post(
        f"/api/chats/{chat_id}/issues", json={"message_id": answer["id"], "title": "t", "text": ""}
    )
    assert r.status_code == 502 and "disabled" in r.text
    ch.issues.fail = None

    local = ch.post("/api/projects", {"path": str(plain_repo)}, code=201)
    chat_id, answer = answered(ch, local["id"])
    r = ch.client.post(
        f"/api/chats/{chat_id}/issues", json={"message_id": answer["id"], "title": "t", "text": ""}
    )
    assert r.status_code == 422 and "no GitHub remote" in r.text


def test_deleting_a_chat_keeps_the_issue_but_drops_the_link(ch: ChatHarness, gh_repo: Path) -> None:
    p = ch.post("/api/projects", {"path": str(gh_repo)}, code=201)
    chat_id, answer = answered(ch, p["id"])
    ch.post(
        f"/api/chats/{chat_id}/issues",
        {"message_id": answer["id"], "title": "Add CSV export", "text": "Add CSV export"},
        code=201,
    )
    ch.client.delete(f"/api/chats/{chat_id}")
    assert ch.client.get(f"/api/chats/{chat_id}").status_code == 404
    assert ch.issues.issues[REPO][-1].title == "Add CSV export"  # GitHub keeps it


# --------------------------------------------------------------------- gh


def test_gh_issues_creates_missing_labels_then_the_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        payload = json.loads(kw["input"]) if kw.get("input") else {}
        calls.append((cmd, payload))
        endpoint = cmd[4]
        if endpoint.endswith("/labels") and "issues" not in endpoint:
            if payload["name"] == "factory":
                err = b'gh: Validation Failed (HTTP 422) {"code":"already_exists"}'
                return subprocess.CompletedProcess(cmd, 1, b"", err)
            return subprocess.CompletedProcess(cmd, 0, b"{}", b"")
        if endpoint.endswith("/issues"):
            out = {
                "number": 7,
                "title": payload["title"],
                "body": payload["body"],
                "labels": [{"name": n} for n in payload["labels"]],
                "html_url": "https://github.com/o/r/issues/7",
                "user": {"login": "me"},
            }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(out).encode(), b"")
        return subprocess.CompletedProcess(cmd, 0, b"[]", b"")

    monkeypatch.setattr("factory.github.client.subprocess.run", run)
    gh = GhIssues()
    issue = gh.create_issue("o/r", "Fix add()", "body", ("factory", "size:bug"))
    assert (issue.number, issue.labels, issue.url) == (
        7,
        ("factory", "size:bug"),
        "https://github.com/o/r/issues/7",
    )
    created = [p["name"] for c, p in calls if c[4] == "repos/o/r/labels"]
    assert created == ["factory", "size:bug"]
    calls.clear()
    gh.add_labels("o/r", 7, ("factory",))  # known now: no label call
    assert [c[4] for c, _ in calls] == ["repos/o/r/issues/7/labels"]

    def denied(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, 1, b"", b"HTTP 403: Resource not accessible")

    monkeypatch.setattr("factory.github.client.subprocess.run", denied)
    with pytest.raises(GitHubError, match="403"):
        GhIssues().create_issue("o/r", "t", "b", ("factory",))


# -------------------------------------------------------------------- CLI

runner = CliRunner()


class IssueServer(LocalServer):
    def __init__(self) -> None:
        super().__init__("http://127.0.0.1:4600/", "tok")
        object.__setattr__(self, "posted", [])

    def call(self, method: str, path: str, body: Any = None) -> Any:
        self.posted.append((method, path, body))  # type: ignore[attr-defined]
        issue = {"repo": REPO, "number": 9, "url": "https://github.com/o/r/issues/9", "title": "t"}
        if path.endswith("/start"):
            return {"repo": REPO, "number": 9, "task": {"id": "t-1"}, "note": ""}
        started = bool(body and body.get("start"))
        task = {"id": "t-1"} if started else None
        return {"issue": issue, "task": task, "note": "" if started else "It waits."}


def test_cli_files_issues_through_the_server(
    home: FactoryPaths, gh_repo: Path, plain_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = IssueServer()
    monkeypatch.setattr(work, "find_server", lambda paths, port: server)
    posted: list[Any] = server.posted  # type: ignore[attr-defined]

    r = runner.invoke(
        app, ["issue", "new", "Add CSV export", "-p", str(gh_repo), "--size", "small"]
    )
    assert r.exit_code == 0, r.output
    assert "o/r#9" in r.output and "It waits." in r.output
    method, path, body = posted[-1]
    assert (method, path) == ("POST", "/api/tasks")
    assert body["start"] is False and body["size"] == "small" and body["source"] == "cli"

    r = runner.invoke(app, ["issue", "start", "9", "-p", str(gh_repo)])
    assert r.exit_code == 0 and "labelled" in r.output and "t-1" in r.output
    assert posted[-1][1].endswith("/issues/9/start")

    # /factory (submit) on a GitHub project: an issue, started
    r = runner.invoke(app, ["submit", "Fix add()", "-p", str(gh_repo)])
    assert r.exit_code == 0, r.output
    assert posted[-1][2]["start"] is True and posted[-1][2]["source"] == "claude_code"
    assert "http://127.0.0.1:4600/tasks/t-1" in r.output
    with Database(home.db_file).session() as s:
        assert s.query(Task).count() == 0  # the watcher (on the server) makes the task

    r = runner.invoke(app, ["issue", "new", "x", "-p", str(plain_repo)])
    assert r.exit_code == 1 and "factory run" in r.output

    spec = gh_repo.parent / "item.md"
    spec.write_text("Add CSV export\n\nFrom the portfolio page.")
    r = runner.invoke(app, ["issue", "new", "-f", str(spec), "-p", str(gh_repo), "--start"])
    assert r.exit_code == 0 and posted[-1][2]["text"].startswith("Add CSV export")
    assert posted[-1][2]["start"] is True and "t-1" in r.output
    assert runner.invoke(app, ["issue", "new", "  ", "-p", str(gh_repo)]).exit_code == 1
    assert runner.invoke(app, ["issue", "new", "x", "-p", "nope"]).exit_code == 1
    assert runner.invoke(app, ["issue", "start", "9", "-p", "nope"]).exit_code == 1

    monkeypatch.setattr(work, "find_server", lambda paths, port: FakeServer("down"))
    for args in (
        ["issue", "new", "x", "-p", str(gh_repo)],
        ["issue", "start", "9", "-p", str(gh_repo)],
        ["submit", "x", "-p", str(gh_repo)],
    ):
        r = runner.invoke(app, args)
        assert r.exit_code == 1 and "down" in r.output, args


def test_run_on_a_github_project_notes_the_issue_first_way(
    home: FactoryPaths, gh_repo: Path
) -> None:
    home.ensure()
    (home.home / "config.yaml").write_text("runtime: {mode: host}\n")
    r = runner.invoke(app, ["run", "Fix add()", "-p", str(gh_repo), "--no-start"])
    assert r.exit_code == 0, r.output
    assert "starts from a GitHub issue" in r.output
    with Database(home.db_file).session() as s:
        assert s.query(Task).one().source == TaskSource.CLI
