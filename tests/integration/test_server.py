"""The factory server (M4): API, auth, background runs, requirements editing, SSE."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from factory.containers.docker import Docker, DockerError
from factory.containers.runtime import HostRuntime
from factory.core.db import Database
from factory.core.paths import FactoryPaths
from factory.github.watcher import Watcher
from factory.pipeline.engine import Engine
from factory.server import app as server_app
from factory.server.app import create_app
from factory.server.runner import TaskRunner
from tests.conftest import FakeIssues, sh
from tests.integration.test_engine import REQ_FILE, REQ_V1, TRIAGE_BUG, Fakes, step


class Harness:
    def __init__(self, home: FactoryPaths, db: Database) -> None:
        self.fakes = Fakes().happy()

        def factory(d: Database, p: FactoryPaths, on: Any) -> Engine:
            return Engine(
                db=d,
                paths=p,
                backends=self.fakes.registry(),
                runtime=HostRuntime(),
                on_event=on,
            )

        self.runner = TaskRunner(db, home, engine_factory=factory)
        self.issues = FakeIssues()
        # no lifespan here (TestClient without `with`), so it only polls when a request asks
        self.watcher = Watcher(db, home, self.issues)
        self.app = self.make_app()
        self.token = (home.secrets / "server.token").read_text().strip()
        self.client = TestClient(self.app, headers={"X-Factory-Token": self.token})

    def make_app(self, **kw: Any) -> Any:
        return create_app(
            self.runner.paths,
            db=self.runner.db,
            runner=self.runner,
            poll_s=0.01,
            watcher=self.watcher,
            issues=self.issues,
            **kw,
        )

    def new_task(self, project: str, text: str, **kw: Any) -> Any:
        """POST /api/tasks; for a GitHub project that files an issue the watcher picks up
        (issue-first, §20): return the task either way."""
        out = self.post("/api/tasks", {"project": project, "text": text, **kw}, code=201)
        if "issue" in out:
            assert out["task"], out
            return out["task"]
        return out

    def wait(self) -> None:
        self.runner.wait_idle(30)

    def get(self, url: str, **kw: Any) -> Any:
        r = self.client.get(url, **kw)
        assert r.status_code == 200, r.text
        return r.json()

    def post(self, url: str, body: Any = None, code: int = 200) -> Any:
        r = self.client.post(url, json=body or {})
        assert r.status_code == code, r.text
        return r.json()


@pytest.fixture
def local_repo_elsewhere(tmp_path: Path, gitenv: Path) -> Path:
    from tests.conftest import make_repo

    (tmp_path / "elsewhere").mkdir()
    return make_repo(tmp_path / "elsewhere", github=False)


@pytest.fixture
def h(home: FactoryPaths, db: Database) -> Iterator[Harness]:
    harness = Harness(home, db)
    yield harness
    harness.runner.shutdown()


# --------------------------------------------------------------------- guard


def test_token_and_host_are_enforced(h: Harness) -> None:
    anon = TestClient(h.app)
    assert anon.get("/api/health").json() == {"ok": True}
    assert anon.get("/api/projects").status_code == 401
    assert anon.get("/api/projects", headers={"X-Factory-Token": "nope"}).status_code == 401
    assert anon.get(f"/api/projects?token={h.token}").status_code == 200
    evil = TestClient(h.app, base_url="http://evil.example")
    assert evil.get("/api/health").status_code == 403
    assert h.client.get("/api/nothing").status_code == 404


def test_dashboard_page_carries_token(
    h: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = TestClient(h.app).get("/")
    if not (server_app.static_dir() / "index.html").exists():
        assert page.status_code == 503 and "not built" in page.text
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html><head></head><body></body></html>")
    monkeypatch.setattr(server_app, "static_dir", lambda: static)
    app = create_app(h.runner.paths, db=h.runner.db, runner=h.runner)
    html = TestClient(app).get("/tasks/t-1").text
    assert f'"token": "{h.token}"' in html
    fonts = static / "excalidraw-assets" / "fonts"
    fonts.mkdir(parents=True)
    (fonts / "Virgil.woff2").write_bytes(b"font")
    assert TestClient(app).get("/excalidraw-assets/fonts/Virgil.woff2").content == b"font"
    # paths outside the static folder fall back to the page
    assert "<html>" in TestClient(app).get("/..%2f..%2fetc/passwd").text


class _Docker(Docker):
    def __init__(self, built: bool | None) -> None:
        super().__init__("docker")
        self.built = built

    def image_exists(self, tag: str) -> bool:
        if self.built is None:
            raise DockerError("Docker is not running")
        return self.built


@pytest.mark.parametrize(("built", "expect"), [(True, True), (False, False), (None, None)])
def test_project_image_status(
    h: Harness, gh_repo: Path, built: bool | None, expect: bool | None
) -> None:
    app = create_app(h.runner.paths, db=h.runner.db, runner=h.runner, docker=_Docker(built))
    client = TestClient(app, headers={"X-Factory-Token": h.token})
    pid = client.post("/api/projects", json={"path": str(gh_repo)}).json()["id"]
    img = client.get(f"/api/projects/{pid}/image").json()
    assert img["mode"] == "container" and img["tag"].startswith(f"factory/{pid}:")
    assert img["built"] is expect
    assert (img["error"] is not None) is (built is None)


# ------------------------------------------------------------- projects/tasks


def test_projects_crud(h: Harness, gh_repo: Path, tmp_path: Path) -> None:
    p = h.post("/api/projects", {"path": str(gh_repo)}, code=201)
    assert p["name"] and p["remote"]
    assert [x["id"] for x in h.get("/api/projects")] == [p["id"]]
    assert h.get(f"/api/projects/{p['id']}")["tasks"] == []
    assert h.client.post("/api/projects", json={"path": str(tmp_path)}).status_code == 422
    assert h.client.get("/api/projects/nope").status_code == 404
    assert h.client.delete(f"/api/projects/{p['id']}").json()["kept"] is False


class _RecordingDocker(Docker):
    def __init__(self) -> None:
        super().__init__("docker")
        self.removed: list[str] = []

    def running(self) -> bool:
        return True

    def remove(self, name: str) -> None:
        self.removed.append(name)


def test_remove_project_with_history(h: Harness, local_repo: Path, home: FactoryPaths) -> None:
    docker = _RecordingDocker()
    h.app = h.make_app(docker=docker)
    h.client = TestClient(h.app, headers={"X-Factory-Token": h.token})
    p = h.post("/api/projects", {"path": str(local_repo)}, code=201)
    t = h.post("/api/tasks", {"project": p["id"], "text": "Fix it", "start": False}, code=201)
    c = h.post(f"/api/projects/{p['id']}/chats", {}, code=201)
    for d in (home.tasks / t["id"], home.workspaces / t["id"], home.home / "chat" / p["id"]):
        d.mkdir(parents=True, exist_ok=True)

    # without purge, history keeps the project (only unwatched)
    kept = h.client.delete(f"/api/projects/{p['id']}").json()
    assert kept == {"id": p["id"], "kept": True, "removed_tasks": 0}
    # a task in progress blocks removal: cancel it first
    r = h.client.delete(f"/api/projects/{p['id']}", params={"purge": True})
    assert r.status_code == 409 and t["id"] in r.text and "cancel" in r.text
    h.post(f"/api/tasks/{t['id']}/cancel")

    gone = h.client.delete(f"/api/projects/{p['id']}", params={"purge": True}).json()

    assert gone == {"id": p["id"], "kept": False, "removed_tasks": 1}
    assert h.client.get(f"/api/projects/{p['id']}").status_code == 404
    assert h.client.get(f"/api/tasks/{t['id']}").status_code == 404
    assert h.client.get(f"/api/chats/{c['id']}").status_code == 404
    assert not (home.tasks / t["id"]).exists() and not (home.workspaces / t["id"]).exists()
    assert not (home.home / "chat" / p["id"]).exists()
    assert f"factory-{t['id']}" in docker.removed and f"factory-chat-{p['id']}" in docker.removed
    assert local_repo.is_dir() and (local_repo / ".git").is_dir()  # the repo is never touched
    assert h.client.delete(f"/api/projects/{p['id']}").status_code == 404


def test_task_runs_in_background_to_done(h: Harness, gh_repo: Path) -> None:
    p = h.post("/api/projects", {"path": str(gh_repo)}, code=201)
    assert h.client.post("/api/tasks", json={"project": p["id"], "text": " "}).status_code == 422
    t = h.new_task(p["id"], "Fix add()")
    h.wait()
    d = h.get(f"/api/tasks/{t['id']}")
    assert d["status"] == "done" and d["delivery_url"].startswith("https://github.com/o/r/commit/")
    assert [s["stage"] for s in d["stages"]][:2] == ["triage", "implement"]
    assert d["base"] and d["running_here"] is False
    assert h.get(f"/api/tasks/{t['id']}/artifact/triage")["size"] == "bug"
    assert h.client.get(f"/api/tasks/{t['id']}/artifact/nope").status_code == 404
    assert "a + b" in h.client.get(f"/api/tasks/{t['id']}/diff").text
    delivery = h.client.get(f"/api/tasks/{t['id']}/delivery").text
    assert delivery.startswith("# ") and "Factory report" in delivery
    logs = h.get(f"/api/tasks/{t['id']}/logs", params={"stage": "implement"})
    assert logs and logs[0]["name"] == "implement-1.log"
    events = h.get("/api/events/recent", params={"task": t["id"]})
    assert any(e["type"] == "log.line" and "implement" in e["payload"]["text"] for e in events)
    assert any(e["type"] == "task.done" for e in events)
    listed = h.get("/api/tasks", params={"project": p["id"], "status": "done"})
    assert [x["id"] for x in listed] == [t["id"]]
    stats = h.get("/api/stats")
    assert {b["name"] for b in stats["backends"]} >= {"claude", "codex", "gemini"}
    assert stats["tasks"]["done"] == 1


def test_queued_task_can_be_started_and_cancelled(h: Harness, local_repo: Path) -> None:
    # a project without GitHub keeps direct tasks (issue-first is for GitHub projects, §20)
    p = h.post("/api/projects", {"path": str(local_repo)}, code=201)
    t = h.post("/api/tasks", {"project": p["id"], "text": "Fix add()", "start": False}, code=201)
    assert h.get(f"/api/tasks/{t['id']}")["status"] == "queued"
    assert h.client.get(f"/api/tasks/{t['id']}/delivery").status_code == 404
    assert h.post(f"/api/tasks/{t['id']}/cancel")["status"] == "cancelled"
    assert h.client.post(f"/api/tasks/{t['id']}/start").status_code == 409
    assert h.client.post(f"/api/tasks/{t['id']}/cancel").status_code == 409
    assert (
        h.client.post(
            "/api/tasks", json={"project": p["id"], "text": "x", "size": "analysis"}
        ).status_code
        == 422
    )
    t2 = h.post("/api/tasks", {"project": p["id"], "text": "Fix add()", "start": False}, code=201)
    h.post(f"/api/tasks/{t2['id']}/start")
    h.wait()
    assert h.get(f"/api/tasks/{t2['id']}")["status"] == "done"


def test_answer_retry_and_failure(h: Harness, gh_repo: Path) -> None:
    h.fakes.gemini.script["triage"] = [
        step(artifact={**TRIAGE_BUG, "questions": ["Which function?"]}),
        step(artifact=TRIAGE_BUG),
    ]
    p = h.post("/api/projects", {"path": str(gh_repo)}, code=201)
    t = h.new_task(p["id"], "Fix it")
    h.wait()
    d = h.get(f"/api/tasks/{t['id']}")
    assert d["status"] == "needs_input" and len(d["pending_questions"]) == 1
    assert h.client.post(f"/api/tasks/{t['id']}/answer", json={"text": ""}).status_code == 422
    h.post(f"/api/tasks/{t['id']}/answer", {"text": "add() in app.py"})
    h.wait()
    assert h.get(f"/api/tasks/{t['id']}")["status"] == "done"
    assert h.client.post(f"/api/tasks/{t['id']}/approve").status_code == 409

    # merged: final, follow-up work is a new task
    r = h.client.post(f"/api/tasks/{t['id']}/retry", json={"from_stage": "verify"})
    assert r.status_code == 409 and "already merged" in r.text


# --------------------------------------------------------------- requirements


def _medium(h: Harness, gh_repo: Path) -> tuple[str, str]:
    h.fakes.gemini.script["triage"] = [step(artifact={**TRIAGE_BUG, "size": "medium"})]
    p = h.post("/api/projects", {"path": str(gh_repo)}, code=201)
    t = h.new_task(p["id"], "Add things")
    h.wait()
    return p["id"], t["id"]


def test_requirements_merged_on_github_appear_locally_too(
    h: Harness, gh_repo: Path, home: FactoryPaths, tmp_path: Path
) -> None:
    pid, tid = _medium(h, gh_repo)
    url = f"/api/projects/{pid}/requirements"
    assert h.get(url)["exists"] is False
    # they reach GitHub's main some other way (e.g. a merge while the checkout was dirty)
    other = tmp_path / "other"
    sh("git", "clone", "--quiet", "https://github.com/o/r.git", str(other), cwd=tmp_path)
    shutil.copytree(
        home.workspaces / tid / "docs" / "requirements", other / "docs" / "requirements"
    )
    sh("git", "add", "-A", cwd=other)
    sh("git", "commit", "--quiet", "-m", "merge requirements", cwd=other)
    sh("git", "push", "--quiet", "origin", "main", cwd=other)
    snap = h.get(url)
    assert snap["exists"] and snap["requirements"]["use_cases"][0]["id"] == "UC-001"


def test_requirements_review_edit_and_approve(
    h: Harness, gh_repo: Path, home: FactoryPaths
) -> None:
    pid, tid = _medium(h, gh_repo)
    d = h.get(f"/api/tasks/{tid}")
    assert d["status"] == "awaiting_approval" and d["approval"]["affected"] == ["UC-001"]
    # main has none yet: the page points at the task that wrote them (until it is merged)
    main = h.get(f"/api/projects/{pid}/requirements")
    assert main["exists"] is False
    assert [(x["id"], x["status"]) for x in main["pending"]] == [(tid, "awaiting_approval")]

    snap = h.get(f"/api/projects/{pid}/requirements", params={"task": tid})
    assert snap["exists"] and snap["source"] == "task" and snap["version"] == 1
    assert snap["requirements"]["use_cases"][0]["id"] == "UC-001"
    assert set(snap["diagrams"]) == {"use-case.excalidraw", "seq-UC-001.excalidraw"}
    assert "add() must add." in snap["changelog"]
    diff = h.get(f"/api/projects/{pid}/requirements/diff", params={"task": tid})
    assert diff["added"] == ["UC-001"]

    scene = h.get(
        f"/api/projects/{pid}/requirements/diagrams/use-case.excalidraw", params={"task": tid}
    )
    for el in scene["elements"]:
        if el["id"] == "uc:UC-001":
            el["x"] += 333
    put = h.client.put(
        f"/api/projects/{pid}/requirements/diagrams/use-case.excalidraw",
        params={"task": tid},
        json=scene,
    )
    assert put.status_code == 200 and put.json()["saved"] and put.json()["commit"]
    again = h.client.put(
        f"/api/projects/{pid}/requirements/diagrams/use-case.excalidraw",
        params={"task": tid},
        json=scene,
    )
    assert again.json()["saved"] is False
    log = sh("git", "log", "-1", "--format=%s", cwd=home.workspaces / tid)
    assert "adjust use-case.excalidraw layout" in log
    bad = h.client.put(
        f"/api/projects/{pid}/requirements/diagrams/evil.json", params={"task": tid}, json=scene
    )
    assert bad.status_code == 422
    assert (
        h.client.put(
            f"/api/projects/{pid}/requirements/diagrams/use-case.excalidraw",
            params={"task": tid},
            json={"elements": []},
        ).status_code
        == 422
    )
    assert (
        h.client.get(
            f"/api/projects/{pid}/requirements/diagrams/seq-UC-404.excalidraw", params={"task": tid}
        ).status_code
        == 404
    )

    h.post(f"/api/tasks/{tid}/approve")
    h.wait()
    assert h.get(f"/api/tasks/{tid}")["status"] == "done"
    # the moved use case survived the merge (the clean checkout was fast-forwarded)
    out = json.loads((gh_repo / "docs/requirements/diagrams/use-case.excalidraw").read_text())
    moved = next(e for e in out["elements"] if e["id"] == "uc:UC-001")
    orig = next(e for e in scene["elements"] if e["id"] == "uc:UC-001")
    assert moved["x"] == orig["x"]
    # layout edits are refused once the task is no longer waiting
    assert (
        h.client.put(
            f"/api/projects/{pid}/requirements/diagrams/use-case.excalidraw",
            params={"task": tid},
            json=scene,
        ).status_code
        == 409
    )


def test_request_changes_from_dashboard(h: Harness, gh_repo: Path) -> None:
    h.fakes.claude.script["analyst"] = [
        step(files={REQ_FILE: REQ_V1}, artifact={"summary": "v1"}),
        step(
            files={REQ_FILE: REQ_V1.replace("Add two numbers", "Add numbers")},
            artifact={"summary": "renamed"},
        ),
    ]
    _, tid = _medium(h, gh_repo)
    assert (
        h.client.post(f"/api/tasks/{tid}/request-changes", json={"comment": ""}).status_code == 409
    )
    h.post(f"/api/tasks/{tid}/request-changes", {"comment": "Shorter title"})
    h.wait()
    d = h.get(f"/api/tasks/{tid}")
    assert d["status"] == "awaiting_approval"
    assert any(q["stage"] == "approval" and q["answer"] == "Shorter title" for q in d["questions"])


def test_requirements_on_default_branch_and_layout_branch(
    h: Harness, gh_repo: Path, gitenv: Path, home: FactoryPaths
) -> None:
    from factory.requirements.generate import iterate

    req = gh_repo / "docs" / "requirements"
    req.mkdir(parents=True)
    (req / "use-cases.yaml").write_text(REQ_V1)
    iterate(req, base=None, task_id=None)
    sh("git", "add", "-A", cwd=gh_repo)
    sh("git", "commit", "-qm", "docs: requirements", cwd=gh_repo)
    p0 = h.post("/api/projects", {"path": str(gh_repo)}, code=201)
    unpushed = h.get(f"/api/projects/{p0['id']}/requirements/diagrams/use-case.excalidraw")
    r0 = h.client.put(
        f"/api/projects/{p0['id']}/requirements/diagrams/use-case.excalidraw", json=unpushed
    )
    assert r0.status_code == 422 and "push your requirements first" in r0.text
    sh("rm", "-rf", str(home.workspaces / f"req-layout-{p0['id']}"), cwd=gh_repo)
    sh("git", "push", "-q", "origin", "HEAD", cwd=gh_repo)
    p = h.post("/api/projects", {"path": str(gh_repo)}, code=201)
    snap = h.get(f"/api/projects/{p['id']}/requirements")
    assert snap["source"] == "ref" and snap["version"] == 1
    assert snap["versions"][0]["version"] == 1 and snap["versions"][0]["subject"]
    assert (
        h.get(f"/api/projects/{p['id']}/requirements", params={"at": "HEAD~1"})["exists"] is False
    )
    cmp = h.get(
        f"/api/projects/{p['id']}/requirements/diff", params={"from_": "HEAD~1", "to": "HEAD"}
    )
    assert cmp["added"] == ["UC-001"]
    assert h.client.get(f"/api/projects/{p['id']}/requirements/diff").status_code == 422

    scene = h.get(f"/api/projects/{p['id']}/requirements/diagrams/use-case.excalidraw")
    scene["elements"][0]["x"] += 50
    r = h.client.put(
        f"/api/projects/{p['id']}/requirements/diagrams/use-case.excalidraw", json=scene
    )
    assert r.status_code == 200, r.text
    assert r.json()["saved"] and r.json()["kind"] == "merged"
    bare = gh_repo.parent / "github" / "o" / "r.git"
    head = sh("git", "rev-parse", "main", cwd=bare)
    assert r.json()["where"] == f"https://github.com/o/r/commit/{head}"
    assert sh("git", "log", "-1", "--format=%s", "main", cwd=bare) == (
        "docs(requirements): adjust diagram layout"
    )
    # the clean checkout came along; the layout workspace is gone
    assert sh("git", "rev-parse", "HEAD", cwd=gh_repo) == head
    assert sh("git", "status", "--porcelain", cwd=gh_repo) == ""
    assert not (home.workspaces / f"req-layout-{p['id']}").exists()


def test_analyze_endpoint(h: Harness, gh_repo: Path) -> None:
    p = h.post("/api/projects", {"path": str(gh_repo)}, code=201)
    t = h.post(f"/api/projects/{p['id']}/analyze", code=201)
    h.wait()
    d = h.get(f"/api/tasks/{t['id']}")
    assert d["size"] == "analysis" and d["status"] == "awaiting_approval"
    assert d["approval"]["version"] == 1 and d["approval"]["gaps"] == 0
    focused = h.post(f"/api/projects/{p['id']}/analyze", {"focus": "billing"}, code=201)
    assert focused["title"].endswith(": billing")
    assert "Focus: billing" in h.get(f"/api/tasks/{focused['id']}")["body"]


# ---------------------------------------------------------------------- SSE


def test_event_stream(h: Harness, gh_repo: Path) -> None:
    p = h.post("/api/projects", {"path": str(gh_repo)}, code=201)
    t = h.new_task(p["id"], "Fix add()")
    h.wait()
    with h.client.stream(
        "GET", "/api/events", params={"after": 0, "task": t["id"], "once": True}
    ) as r:
        body = "".join(r.iter_text())
    assert r.headers["content-type"].startswith("text/event-stream")
    data = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    assert {"task.done", "log.line"} <= {d["type"] for d in data}
    assert all(d["task_id"] == t["id"] for d in data)
    ids = [d["id"] for d in data]
    assert ids == sorted(ids)


def test_event_stream_ends_when_the_server_stops(h: Harness) -> None:
    """Ctrl-C must not wait for the dashboard's open live stream."""
    h.app.state.stopping = lambda: True
    with h.client.stream("GET", "/api/events", params={"after": 0}) as r:
        body = "".join(r.iter_text())
    assert body.startswith(": connected")


def test_watch_toggle_watcher_status_and_issue_links(
    h: Harness, gh_repo: Path, local_repo_elsewhere: Path
) -> None:
    import threading

    from factory.core.models import GitHubLink
    from factory.github.watcher import Watcher

    p = h.post("/api/projects", {"path": str(gh_repo)}, code=201)
    assert p["watched"] is False and p["github"] == "o/r"
    assert h.post(f"/api/projects/{p['id']}/watch", {"on": True})["watched"] is True
    local = h.post("/api/projects", {"path": str(local_repo_elsewhere)}, code=201)
    r = h.client.post(f"/api/projects/{local['id']}/watch", json={"on": True})
    assert r.status_code == 422 and "no GitHub remote" in r.text
    assert h.client.post("/api/projects/nope/watch", json={"on": True}).status_code == 404
    assert h.get("/api/watcher")["running"] is True  # the harness has one (no thread)

    t = h.post("/api/tasks", {"project": local["id"], "text": "Fix it", "start": False}, code=201)
    assert t["source"] == "dashboard" and t["issue"] is None
    with h.runner.db.session() as s:
        s.add(GitHubLink(task_id=t["id"], repo="o/r", issue_number=12))
    assert h.get(f"/api/tasks/{t['id']}")["issue"] == {
        "repo": "o/r",
        "number": 12,
        "url": "https://github.com/o/r/issues/12",
    }

    polled = threading.Event()

    class Issues:
        def open_issues(self, repo: str, label: str) -> list[Any]:
            polled.set()
            return []

    watcher = Watcher(h.runner.db, h.runner.paths, Issues())  # type: ignore[arg-type]
    app = create_app(h.runner.paths, db=h.runner.db, runner=h.runner, watcher=watcher)
    with TestClient(app, headers={"X-Factory-Token": h.token}) as client:
        assert polled.wait(5)
        status = client.get("/api/watcher").json()
        assert status["running"] and status["label"] == "factory"
    assert watcher.on_queued == h.runner.submit
