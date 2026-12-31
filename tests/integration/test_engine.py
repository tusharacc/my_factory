"""End-to-end engine tests: real git repos, fake LLM backends, fake GitHub API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from factory.backends.base import ErrorKind
from factory.backends.fake import FakeBackend, FakeStep
from factory.backends.registry import BackendRegistry
from factory.containers.docker import DockerError
from factory.containers.runtime import HostRuntime, TaskEnv
from factory.core.config import TaskSize
from factory.core.db import Database
from factory.core.models import Event, Invocation, StageStatus, Task, TaskStatus
from factory.core.paths import FactoryPaths
from factory.core.projects import register
from factory.core.tasks import TaskError, answer, cancel, create_task, get_task, prepare_retry
from factory.git.repo import Workspace, git
from factory.pipeline.engine import Engine, EngineBusy
from tests.conftest import sh

TRIAGE_BUG = {"clear": True, "size": "bug", "summary": "add() subtracts"}
FIXED = {"app.py": "def add(a, b):\n    return a + b\n"}
IMPL = {"summary": "fix add", "files_changed": ["app.py"]}
APPROVE = {"verdict": "approve", "findings": []}
HIGH = {
    "verdict": "changes_requested",
    "findings": [{"severity": "HIGH", "file": "app.py", "line": 2, "issue": "no test"}],
}
PASS = {"verdict": "pass", "results": [{"criterion_id": "AC1", "status": "PASS"}]}
FAIL = {
    "verdict": "fail",
    "results": [{"criterion_id": "AC1", "status": "FAIL", "evidence": "test_add fails"}],
}
SUMMARY = {"commit_title": "fix(app): make add() add", "commit_body": "## Summary\nFixed add."}
REQ_FILE = "docs/requirements/use-cases.yaml"
REQ_V1 = """system: { name: Calculator }
actors:
  - { id: A-user, name: User }
use_cases:
  - id: UC-001
    title: Add two numbers
    primary_actor: A-user
    main_flow: ["User enters two numbers", "System shows the sum"]
    acceptance_criteria: [{ id: UC-001-AC1, text: "add(2, 2) returns 4" }]
    sequence:
      participants: [{ id: user, actor: A-user }, { id: app, name: App }]
      steps:
        - { from: user, to: app, msg: "add(2, 2)" }
        - { from: app, to: user, msg: "4", reply: true }
"""
ANALYST = {"summary": "UC-001 describes adding", "rationale": "add() must add."}


def step(**kw: Any) -> FakeStep:
    return FakeStep(**kw)


class Fakes:
    """One fake per backend name so tests can assert which backend ran which role."""

    def __init__(self) -> None:
        self.claude = FakeBackend(name="claude")
        self.codex = FakeBackend(name="codex")
        self.gemini = FakeBackend(name="gemini")

    def registry(self) -> BackendRegistry:
        return BackendRegistry({"claude": self.claude, "codex": self.codex, "gemini": self.gemini})

    def happy(self, *, triage: dict[str, Any] = TRIAGE_BUG) -> Fakes:
        # defaults: triage=gemini, implement=codex, review=gemini, verify/foreman/spec=claude
        self.gemini.script = {"triage": [step(artifact=triage)], "review": [step(artifact=APPROVE)]}
        self.codex.script = {"implement": [step(files=FIXED, artifact=IMPL)]}
        self.claude.script = {
            "analyst": [step(files={REQ_FILE: REQ_V1}, artifact=ANALYST)],
            "verify": [step(artifact=PASS)],
            "foreman": [step(artifact=SUMMARY)],
            "spec": [
                step(
                    artifact={
                        "approach": "edit add",
                        "acceptance_criteria": [{"id": "AC1", "text": "add adds"}],
                    }
                )
            ],
        }
        return self


def new_task(
    db: Database,
    repo: Path,
    text: str = "Fix add()",
    size: TaskSize | None = None,
    watched: bool = True,
) -> str:
    with db.session() as s:
        project, _ = register(s, repo, watched=watched)
        return create_task(s, project, text, size=size).id


def github(repo: Path) -> Path:
    """The bare repository standing in for GitHub (see the ``gitenv`` fixture)."""
    return repo.parent / "github" / "o" / "r.git"


def engine(db: Database, home: FactoryPaths, fakes: Fakes) -> Engine:
    return Engine(db=db, paths=home, backends=fakes.registry(), runtime=HostRuntime())


def stages(db: Database, task_id: str) -> list[tuple[str, str, str]]:
    with db.session() as s:
        t = get_task(s, task_id)
        return [(r.stage, r.backend or "-", r.status) for r in t.stage_runs]


def task_of(db: Database, task_id: str) -> Task:
    with db.session() as s:
        return get_task(s, task_id)


# ------------------------------------------------------------------ happy paths


def test_bug_task_is_merged_and_pushed(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    fakes = Fakes().happy()
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE

    assert stages(db, tid) == [
        ("triage", "gemini", "succeeded"),
        ("implement", "codex", "succeeded"),
        ("review-1", "gemini", "succeeded"),
        ("verify-1", "claude", "succeeded"),
        ("deliver-summary", "claude", "succeeded"),
    ]
    task = task_of(db, tid)
    assert task.size == "bug"
    assert task.branch and task.branch.startswith(f"factory/{tid}-fix-add")
    # GitHub's main has a merge commit with the fix; the task branch itself isn't pushed
    head = sh("git", "rev-parse", "main", cwd=gitenv)
    assert task.delivery_url == f"https://github.com/o/r/commit/{head}"
    assert "a + b" in sh("git", "show", "main:app.py", cwd=gitenv)
    assert sh("git", "branch", "--list", "factory/*", cwd=gitenv) == ""
    message = sh("git", "log", "-1", "--format=%B", "main", cwd=gitenv)
    assert message.startswith(SUMMARY["commit_title"])
    assert f"Factory task {tid} ({task.branch})." in message
    parents = sh("git", "log", "-1", "--format=%P", "main", cwd=gitenv).split()
    assert len(parents) == 2  # --no-ff: the task's own commits stay visible
    log = sh("git", "log", "-1", "--format=%B", parents[1], cwd=gitenv)
    assert f"Factory-Task: {tid}" in log and "Factory-Backend: codex" in log
    # the factory's report stays in the task's delivery file, not in the commit
    report = (home.tasks / tid / "delivery.md").read_text()
    assert "Factory report" in report and "| AC1 | PASS |" in report
    # the clean checkout on main was fast-forwarded; the workspace is gone
    assert sh("git", "rev-parse", "HEAD", cwd=gh_repo) == head
    assert "a + b" in (gh_repo / "app.py").read_text()
    assert not (home.workspaces / tid).exists()
    with db.session() as sess:
        done = [e for e in get_task(sess, tid).events if e.type == "task.done"][-1]
        assert done.payload["kind"] == "merged" and done.payload["commit"] == head
        assert done.payload["notes"] == [] and done.payload["install"] is None


def test_dirty_checkout_is_left_alone_but_the_merge_is_pushed(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    (home.home).mkdir(parents=True, exist_ok=True)
    (gh_repo / ".factory.yaml").write_text("commands: {install: 'touch installed'}\n")
    sh("git", "add", "-A", cwd=gh_repo)
    sh("git", "commit", "--quiet", "-m", "install command", cwd=gh_repo)
    sh("git", "push", "--quiet", "origin", "main", cwd=gh_repo)
    (gh_repo / "app.py").write_text("# my uncommitted work\n")
    (gh_repo / "wip.txt").write_text("untracked")
    before = sh("git", "status", "--porcelain", cwd=gh_repo)
    tid = new_task(db, gh_repo)
    assert engine(db, home, Fakes().happy()).run(tid) == TaskStatus.DONE

    assert sh("git", "status", "--porcelain", cwd=gh_repo) == before
    assert (gh_repo / "app.py").read_text() == "# my uncommitted work\n"
    assert not (gh_repo / "installed").exists()  # the install needs a synced checkout
    assert not (home.workspaces / tid / "wip.txt").exists()  # dirty state didn't leak in
    assert "a + b" in sh("git", "show", "main:app.py", cwd=gitenv)  # pushed anyway
    with db.session() as sess:
        done = [e for e in get_task(sess, tid).events if e.type == "task.done"][-1]
        notes = done.payload["notes"]
        assert "uncommitted changes" in notes[0] and "touch installed" in notes[1]


def test_install_runs_in_the_synced_checkout_before_the_push(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    # the install sees the merged code: it records app.py as it is after the merge
    (gh_repo / ".factory.yaml").write_text(
        "commands: {install: 'cp app.py installed.txt && echo ok'}\n"
    )
    (gh_repo / ".gitignore").write_text("installed.txt\n")
    sh("git", "add", "-A", cwd=gh_repo)
    sh("git", "commit", "--quiet", "-m", "install command", cwd=gh_repo)
    sh("git", "push", "--quiet", "origin", "main", cwd=gh_repo)
    tid = new_task(db, gh_repo)
    assert engine(db, home, Fakes().happy()).run(tid) == TaskStatus.DONE

    assert "a + b" in (gh_repo / "installed.txt").read_text()
    assert "[exit 0]" in (home.tasks / tid / "install.log").read_text()
    assert "a + b" in sh("git", "show", "main:app.py", cwd=gitenv)
    with db.session() as sess:
        done = [e for e in get_task(sess, tid).events if e.type == "task.done"][-1]
        assert done.payload["install"] == "cp app.py installed.txt && echo ok"


def test_failed_install_rolls_the_checkout_back_and_pushes_nothing(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    (gh_repo / ".factory.yaml").write_text(
        "commands: {install: 'echo building; echo broken >&2; exit 3'}\n"
    )
    sh("git", "add", "-A", cwd=gh_repo)
    sh("git", "commit", "--quiet", "-m", "install command", cwd=gh_repo)
    sh("git", "push", "--quiet", "origin", "main", cwd=gh_repo)
    before = sh("git", "rev-parse", "HEAD", cwd=gh_repo)
    tid = new_task(db, gh_repo)
    assert engine(db, home, Fakes().happy()).run(tid) == TaskStatus.FAILED

    with db.session() as sess:
        err = [e for e in get_task(sess, tid).events if e.type == "task.failed"][-1]
        error = err.payload["error"]
    assert "install failed" in error and "[exit 3]" in error and "broken" in error
    assert "put back where it was" in error and "nothing was pushed" in error
    assert sh("git", "rev-parse", "HEAD", cwd=gh_repo) == before
    assert sh("git", "rev-parse", "main", cwd=gitenv) == before
    assert (home.workspaces / tid).exists()  # kept for a retry, on the task branch
    branch = sh("git", "branch", "--show-current", cwd=home.workspaces / tid)
    assert branch == task_of(db, tid).branch


THEIRS = "def add(a, b):\n    return b + a  # theirs\n"
RESOLVED = {"app.py": "def add(a, b):\n    return a + b  # theirs, fixed\n"}
RESOLVE = {"summary": "merge main", "files_changed": ["app.py"]}


def push_before_delivery(eng: Engine, other: Path, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Before every delivery attempt, push the next conflicting change from ``other``."""
    import factory.pipeline.engine as engine_mod

    original = engine_mod.deliver
    pushes: list[int] = []

    def moving(*args: Any, **kw: Any) -> Any:
        n = len(pushes) + 1
        (other / "app.py").write_text(f"def add(a, b):\n    return b + a  # theirs {n}\n")
        sh("git", "commit", "--quiet", "-am", f"theirs {n}", cwd=other)
        sh("git", "push", "--quiet", "origin", "main", cwd=other)
        pushes.append(n)
        return original(*args, **kw)

    monkeypatch.setattr(engine_mod, "deliver", moving)
    return pushes


def conflicting_push(eng: Engine, tmp_path: Path) -> Path:
    """Someone pushes a different change to the same line while the task runs."""
    other = tmp_path / "other"
    sh("git", "clone", "--quiet", "https://github.com/o/r.git", str(other), cwd=tmp_path)
    (other / "app.py").write_text(THEIRS)
    sh("git", "commit", "--quiet", "-am", "theirs", cwd=other)
    original = eng._deliver

    def push_first(ctx: Any) -> None:
        sh("git", "push", "--quiet", "origin", "main", cwd=other)
        original(ctx)

    eng._deliver = push_first  # type: ignore[method-assign]
    return other


def test_conflict_with_main_is_resolved_verified_and_merged(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path, tmp_path: Path
) -> None:
    tid = new_task(db, gh_repo)
    fakes = Fakes().happy()
    fakes.codex.script["implement"] = [
        step(files=FIXED, artifact=IMPL),
        step(files=RESOLVED, artifact=RESOLVE),
    ]
    eng = engine(db, home, fakes)
    conflicting_push(eng, tmp_path)

    assert eng.run(tid) == TaskStatus.DONE

    ran = [st for st, _, status in stages(db, tid) if status == StageStatus.SUCCEEDED]
    # the summary is written before the first attempt; the merged code is verified again
    assert ran[-3:] == ["deliver-summary", "resolve-1", "verify-m1-1"]
    resolve_prompt = fakes.codex.calls[-1].prompt
    assert "Merge conflict: resolve it" in resolve_prompt and "`UU app.py`" in resolve_prompt
    assert "theirs" in resolve_prompt  # the incoming commit is listed
    assert sh("git", "show", "main:app.py", cwd=gitenv) == RESOLVED["app.py"].strip()
    assert (gh_repo / "app.py").read_text() == RESOLVED["app.py"]  # the checkout came along
    with db.session() as s:
        t = get_task(s, tid)
        conflict = [e for e in t.events if e.type == "delivery.conflict"]
        assert conflict[0].payload == {"files": ["app.py"], "round": 1, "branch": "main"}
    # the task branch only moved forward: its merge of main is an ordinary merge commit
    merges = sh("git", "log", "--merges", "--format=%s", "main", cwd=gitenv).splitlines()
    assert len(merges) == 2  # the task branch's merge of main + the delivery merge


def test_unresolved_conflict_markers_fail_the_task(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path, tmp_path: Path
) -> None:
    tid = new_task(db, gh_repo)
    fakes = Fakes().happy()
    # the second implement call (the resolve) writes nothing: the markers stay
    fakes.codex.script["implement"] = [step(files=FIXED, artifact=IMPL), step(artifact=RESOLVE)]
    fakes.claude.script["implement"] = [step(artifact=RESOLVE)]
    eng = engine(db, home, fakes)
    conflicting_push(eng, tmp_path)

    assert eng.run(tid) == TaskStatus.FAILED

    with db.session() as sess:
        err = [e for e in get_task(sess, tid).events if e.type == "task.failed"][-1]
        assert "stage resolve-1 failed" in err.payload["error"]
        assert "conflict markers are still in app.py" in err.payload["error"]
    assert "theirs" in sh("git", "show", "main:app.py", cwd=gitenv)
    assert "a - b" in (gh_repo / "app.py").read_text()
    ws = Workspace(home.workspaces / tid)
    assert not ws.is_dirty()  # no half-done merge left behind for the retry
    assert git("rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=ws.path, check=False) == ""


def test_a_branch_that_keeps_moving_gives_up_after_the_merge_rounds(
    db: Database,
    home: FactoryPaths,
    gh_repo: Path,
    gitenv: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = new_task(db, gh_repo)
    fakes = Fakes().happy()
    fakes.codex.script["implement"] = [
        step(files=FIXED, artifact=IMPL),
        step(files=RESOLVED, artifact=RESOLVE),
        step(files={"app.py": "def add(a, b):\n    return a + b  # again\n"}, artifact=RESOLVE),
    ]
    eng = engine(db, home, fakes)
    other = tmp_path / "other"
    sh("git", "clone", "--quiet", "https://github.com/o/r.git", str(other), cwd=tmp_path)
    pushes = push_before_delivery(eng, other, monkeypatch)

    assert eng.run(tid) == TaskStatus.FAILED

    assert pushes == [1, 2, 3]
    names = [st for st, _, status in stages(db, tid) if status == StageStatus.SUCCEEDED]
    assert "resolve-1" in names and "resolve-2" in names and "resolve-3" not in names
    with db.session() as sess:
        err = [e for e in get_task(sess, tid).events if e.type == "task.failed"][-1]
        assert "still conflicts after 2 merge rounds" in err.payload["error"]
    assert "theirs 3" in sh("git", "show", "main:app.py", cwd=gitenv)


def test_main_moved_without_conflict_is_merged_too(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    sh("git", "clone", "--quiet", "https://github.com/o/r.git", str(other), cwd=tmp_path)
    (other / "NOTES.md").write_text("theirs\n")
    sh("git", "add", "-A", cwd=other)
    sh("git", "commit", "--quiet", "-m", "theirs", cwd=other)
    tid = new_task(db, gh_repo)
    eng = engine(db, home, Fakes().happy())
    original = eng._deliver

    def push_first(ctx: Any) -> None:
        sh("git", "push", "--quiet", "origin", "main", cwd=other)
        original(ctx)

    eng._deliver = push_first  # type: ignore[method-assign]
    assert eng.run(tid) == TaskStatus.DONE
    assert sh("git", "show", "main:NOTES.md", cwd=gitenv) == "theirs"
    assert "a + b" in sh("git", "show", "main:app.py", cwd=gitenv)
    assert (gh_repo / "NOTES.md").read_text() == "theirs\n"  # the checkout came along


def test_build_output_is_never_committed(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    fakes = Fakes().happy()
    fakes.codex.script["implement"] = [
        step(
            files={**FIXED, "__pycache__/app.cpython-312.pyc": "x", "node_modules/m/i.js": "x"},
            artifact=IMPL,
        )
    ]
    tid = new_task(db, gh_repo)
    engine(db, home, fakes).run(tid)
    files = sh("git", "ls-tree", "-r", "--name-only", "main", cwd=gitenv).split()
    assert files == ["README.md", "app.py"]


def test_base_branch_missing_on_github_pushes_nothing(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    # a project recorded with a local-only feature branch as its base (older detection)
    sh("git", "checkout", "--quiet", "-b", "feature/local", cwd=gh_repo)
    (gh_repo / "secret-wip.txt").write_text("unpushed\n")
    sh("git", "add", "-A", cwd=gh_repo)
    sh("git", "commit", "--quiet", "-m", "unpushed work", cwd=gh_repo)
    tid = new_task(db, gh_repo)
    with db.session() as s:
        get_task(s, tid).project.default_branch = "feature/local"

    assert engine(db, home, Fakes().happy()).run(tid) == TaskStatus.FAILED

    with db.session() as s:
        err = [e for e in get_task(s, tid).events if e.type == "task.failed"][-1]
        assert "couldn't fetch feature/local from GitHub" in err.payload["error"]
    assert sh("git", "branch", "--list", "--format=%(refname:short)", cwd=gitenv) == "main"
    assert "secret-wip.txt" not in sh("git", "ls-tree", "--name-only", "main", cwd=gitenv)


def test_nothing_to_change_finishes_without_a_merge(
    db: Database, home: FactoryPaths, gh_repo: Path, gitenv: Path
) -> None:
    # e.g. "check that these commits are on the remote": the agents verify, change nothing
    fakes = Fakes().happy()
    fakes.codex.script["implement"] = [step(artifact=IMPL)]  # no files written
    before = sh("git", "rev-parse", "main", cwd=gitenv)
    tid = new_task(db, gh_repo, "Check the commits are pushed")
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE

    task = task_of(db, tid)
    assert task.delivery_url is None
    assert sh("git", "rev-parse", "main", cwd=gitenv) == before
    with db.session() as sess:
        done = [e for e in get_task(sess, tid).events if e.type == "task.done"][-1]
        assert done.payload["kind"] == "none" and done.payload["summary"]
    assert (home.tasks / tid / "delivery.md").exists()


def test_local_repo_is_merged_into_its_main(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    tid = new_task(db, local_repo)
    assert engine(db, home, Fakes().happy()).run(tid) == TaskStatus.DONE
    task = task_of(db, tid)
    head = sh("git", "rev-parse", "HEAD", cwd=local_repo)
    assert task.delivery_url == f"local main {head[:7]}"
    assert "a + b" in (local_repo / "app.py").read_text()
    assert sh("git", "branch", "--show-current", cwd=local_repo) == "main"
    assert sh("git", "branch", "--list", "factory/*", cwd=local_repo) == ""


def test_local_repo_on_another_branch_gets_the_task_branch(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    sh("git", "checkout", "--quiet", "-b", "experiment", cwd=local_repo)
    tid = new_task(db, local_repo)
    with db.session() as s:
        get_task(s, tid).project.default_branch = "main"
    assert engine(db, home, Fakes().happy()).run(tid) == TaskStatus.DONE
    task = task_of(db, tid)
    assert task.delivery_url == f"local branch {task.branch}"
    assert "a + b" in sh("git", "show", f"{task.branch}:app.py", cwd=local_repo)
    assert "a - b" in sh("git", "show", "main:app.py", cwd=local_repo)
    assert sh("git", "branch", "--show-current", cwd=local_repo) == "experiment"


def test_medium_route_runs_analyst_and_spec(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    home.config_file.write_text("pipeline: {approval_gate: []}\n")
    fakes = Fakes().happy(triage={**TRIAGE_BUG, "size": "medium"})
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    names = [(s, st) for s, _, st in stages(db, tid)]
    assert names[:4] == [
        ("triage", "succeeded"),
        ("analyst", "succeeded"),
        ("approval", "skipped"),
        ("spec", "succeeded"),
    ]
    # spec's acceptance criteria reach the implementer's prompt
    assert "AC1: add adds" in fakes.codex.calls[0].prompt


def test_small_without_behaviour_change_drops_optional_analyst(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy(triage={**TRIAGE_BUG, "size": "small", "behaviour_change": False})
    tid = new_task(db, gh_repo)
    engine(db, home, fakes).run(tid)
    assert "analyst" not in [s for s, _, _ in stages(db, tid)]
    assert task_of(db, tid).route == ["implement", "review_loop", "verify_loop", "deliver"]


def test_explicit_size_overrides_triage(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    home.config_file.write_text("pipeline: {approval_gate: []}\n")
    tid = new_task(db, gh_repo, size=TaskSize.MEDIUM)
    engine(db, home, Fakes().happy()).run(tid)
    assert task_of(db, tid).size == "medium"
    assert "spec" in [s for s, _, _ in stages(db, tid)]


# ----------------------------------------------------------- questions/answers


def test_question_pauses_then_answer_resumes(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    fakes.gemini.script["triage"] = [
        step(artifact={**TRIAGE_BUG, "questions": ["Which function?"]}),
        step(artifact=TRIAGE_BUG),
    ]
    tid = new_task(db, gh_repo)
    eng = engine(db, home, fakes)
    assert eng.run(tid) == TaskStatus.NEEDS_INPUT
    assert stages(db, tid) == [("triage", "gemini", "waiting")]
    with db.session() as s:
        answer(s, get_task(s, tid), "add() in app.py")
    assert eng.run(tid) == TaskStatus.DONE
    second_prompt = fakes.gemini.calls[1].prompt
    assert "Which function?" in second_prompt and "add() in app.py" in second_prompt


def test_unclear_triage_without_questions_asks_anyway(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy(triage={**TRIAGE_BUG, "clear": False, "summary": "vague"})
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.NEEDS_INPUT
    with db.session() as s:
        q = get_task(s, tid).questions
        assert len(q) == 1 and "unclear" in q[0].text


def test_implement_question_discards_partial_changes(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    fakes.codex.script["implement"] = [
        step(files={"half.py": "x"}, artifact={**IMPL, "questions": ["Keep API?"]}),
        step(files=FIXED, artifact=IMPL),
    ]
    tid = new_task(db, gh_repo)
    eng = engine(db, home, fakes)
    assert eng.run(tid) == TaskStatus.NEEDS_INPUT
    ws = Workspace(home.workspaces / tid)
    assert not ws.is_dirty() and not (ws.path / "half.py").exists()
    with db.session() as s:
        answer(s, get_task(s, tid), "yes")
    assert eng.run(tid) == TaskStatus.DONE


# -------------------------------------------------------------------- loops


def test_review_fix_loop(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    fakes = Fakes().happy()
    fakes.gemini.script["review"] = [step(artifact=HIGH), step(artifact=APPROVE)]
    fakes.codex.script["implement"] = [
        step(files=FIXED, artifact=IMPL),
        step(files={"test_app.py": "t"}, artifact=IMPL),
    ]
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    assert [s for s, _, _ in stages(db, tid)][:5] == [
        "triage",
        "implement",
        "review-1",
        "fix-1",
        "review-2",
    ]
    fix_prompt = fakes.codex.calls[1].prompt
    assert "Fix round 1" in fix_prompt and "[HIGH] app.py:2 — no test" in fix_prompt
    # the review sees the implementer's diff
    assert "+    return a + b" in fakes.gemini.calls[1].prompt


def test_review_rounds_exhausted_continues_with_open_findings(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    home.config_file.write_text("pipeline: {fix_rounds: 1}\n")
    fakes = Fakes().happy()
    fakes.gemini.script["review"] = [step(artifact=HIGH)]
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    assert [s for s, _, _ in stages(db, tid)][2:5] == ["review-1", "fix-1", "review-2"]
    assert "Open review findings" in (home.tasks / tid / "delivery.md").read_text()


def test_verify_fail_then_fix_then_pass(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    fakes = Fakes().happy()
    fakes.claude.script["verify"] = [step(artifact=FAIL), step(artifact=PASS)]
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    assert ("verify-fix-1", "codex", "succeeded") in stages(db, tid)
    assert "test_add fails" in fakes.codex.calls[-1].prompt


def test_verify_never_passes_fails_task(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    home.config_file.write_text("pipeline: {fix_rounds: 1}\n")
    fakes = Fakes().happy()
    fakes.claude.script["verify"] = [step(artifact=FAIL)]
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.FAILED
    with db.session() as s:
        err = [e for e in get_task(s, tid).events if e.type == "task.failed"][-1]
        assert "verification still failing" in err.payload["error"]
    assert "a - b" in sh("git", "show", "main:app.py", cwd=github(gh_repo))  # nothing merged


def test_manual_criteria_do_not_fail_verification(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    fakes.claude.script["verify"] = [
        step(artifact={"verdict": "pass", "results": [{"criterion_id": "AC1", "status": "MANUAL"}]})
    ]
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE


# ----------------------------------------------------- errors and fallbacks


def test_invalid_artifact_gets_one_corrective_retry(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    fakes.gemini.script["triage"] = [step(message="I think it's a bug."), step(artifact=TRIAGE_BUG)]
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    assert stages(db, tid)[:2] == [
        ("triage", "gemini", "failed"),
        ("triage", "gemini", "succeeded"),
    ]
    assert "## Correction" in fakes.gemini.calls[1].prompt
    assert "no JSON object" in fakes.gemini.calls[1].prompt


def test_schema_mismatch_reports_fields(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    fakes = Fakes().happy()
    fakes.gemini.script["triage"] = [step(artifact={"clear": True}), step(artifact=TRIAGE_BUG)]
    tid = new_task(db, gh_repo)
    engine(db, home, fakes).run(tid)
    assert "size" in fakes.gemini.calls[1].prompt.split("## Correction")[1]


def test_auth_error_falls_back_immediately(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    fakes = Fakes().happy()
    fakes.codex.script["implement"] = [step(error=ErrorKind.AUTH, stderr="Not logged in")]
    fakes.claude.script["implement"] = [step(files=FIXED, artifact=IMPL)]
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    impl = [x for x in stages(db, tid) if x[0] == "implement"]
    assert impl == [("implement", "codex", "failed"), ("implement", "claude", "succeeded")]
    with db.session() as s:
        inv = s.scalars(select(Invocation).where(Invocation.backend == "claude")).all()
        assert any(i.fallback for i in inv)


def test_config_error_falls_back_immediately(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    fakes.codex.script["implement"] = [step(error=ErrorKind.CONFIG, stderr="model_not_found")]
    fakes.claude.script["implement"] = [step(files=FIXED, artifact=IMPL)]
    tid = new_task(db, gh_repo)
    engine(db, home, fakes).run(tid)
    impl = [x[1:] for x in stages(db, tid) if x[0] == "implement"]
    assert impl == [("codex", "failed"), ("claude", "succeeded")]


def test_timeout_retries_same_backend_then_falls_back(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    fakes.codex.script["implement"] = [step(error=ErrorKind.TIMEOUT)]
    fakes.claude.script["implement"] = [step(files=FIXED, artifact=IMPL)]
    tid = new_task(db, gh_repo)
    engine(db, home, fakes).run(tid)
    impl = [x[1:] for x in stages(db, tid) if x[0] == "implement"]
    assert impl == [("codex", "failed"), ("codex", "failed"), ("claude", "succeeded")]


def test_failed_write_attempt_is_rolled_back(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    fakes.codex.script["implement"] = [
        step(files={"junk.py": "x"}, message="oops"),
        step(files=FIXED, artifact=IMPL),
    ]
    tid = new_task(db, gh_repo)
    engine(db, home, fakes).run(tid)
    files = sh("git", "ls-tree", "-r", "--name-only", "main", cwd=github(gh_repo)).split()
    assert "junk.py" not in files


def test_all_backends_failing_fails_task_then_retry_resumes(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    fakes.codex.script["implement"] = [step(error=ErrorKind.RATE_LIMIT)]
    fakes.claude.script["implement"] = [step(error=ErrorKind.RATE_LIMIT)]
    tid = new_task(db, gh_repo)
    eng = engine(db, home, fakes)
    assert eng.run(tid) == TaskStatus.FAILED
    with db.session() as s:
        prepare_retry(s, get_task(s, tid))
    fakes.codex.script["implement"] = [step(files=FIXED, artifact=IMPL)]
    fakes.codex._cursor.clear()
    assert eng.run(tid) == TaskStatus.DONE
    assert len(fakes.gemini.calls) == 2  # triage reused from checkpoint: 1 triage + 1 review


def test_retry_from_stage_resets_workspace(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    fakes = Fakes().happy()
    fakes.claude.script["verify"] = [step(artifact=FAIL)] * 2  # fails, so it can be retried
    home.config_file.write_text("pipeline: {fix_rounds: 1}\n")
    tid = new_task(db, gh_repo)
    eng = engine(db, home, fakes)
    assert eng.run(tid) == TaskStatus.FAILED
    ws = Workspace(home.workspaces / tid)
    with db.session() as s:
        sha = prepare_retry(s, get_task(s, tid), "implement")
    assert sha
    assert ws.restore_to(sha, "restore") is not None
    assert "a - b" in (ws.path / "app.py").read_text()
    fakes.codex._cursor.clear()
    fakes.claude.script["verify"] = [step(artifact=PASS)]
    fakes.claude._cursor.clear()
    assert eng.run(tid) == TaskStatus.DONE
    with db.session() as s:
        statuses = [r.status for r in get_task(s, tid).stage_runs if r.stage == "implement"]
        assert statuses == [StageStatus.SUPERSEDED, StageStatus.SUCCEEDED]


def test_a_merged_task_cannot_be_retried(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    tid = new_task(db, gh_repo)
    assert engine(db, home, Fakes().happy()).run(tid) == TaskStatus.DONE
    with db.session() as s, pytest.raises(TaskError, match="already merged"):
        prepare_retry(s, get_task(s, tid))


def test_readonly_stage_changes_are_reverted(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    fakes.gemini.script["review"] = [step(files={"app.py": "hacked"}, artifact=APPROVE)]
    tid = new_task(db, gh_repo)
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    assert "a + b" in sh(
        "git",
        "show",
        "main:app.py",
        cwd=github(gh_repo),
    )
    with db.session() as s:
        ev = s.scalars(select(Event).where(Event.type == "stage.readonly_violation")).all()
        assert ev and ev[0].payload["files"] == ["app.py"]


def test_daily_cap_uses_fallback(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    home.config_file.write_text("backends: {gemini: {daily_cap: 0}}\n")
    fakes = Fakes().happy()
    fakes.claude.script["triage"] = [step(artifact=TRIAGE_BUG)]
    fakes.claude.script["review"] = [step(artifact=APPROVE)]
    tid = new_task(db, gh_repo)
    # review falls back to claude; allowed because implement is codex
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    assert fakes.gemini.calls == []
    assert stages(db, tid)[0] == ("triage", "claude", "succeeded")


def test_foreman_failure_uses_the_task_title(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    fakes.claude.script["foreman"] = [step(message="not json")]
    fakes.gemini.script["foreman"] = [step(message="not json")]
    tid = new_task(db, gh_repo, text="Fix add()\nmore detail")
    assert engine(db, home, fakes).run(tid) == TaskStatus.DONE
    subject = sh("git", "log", "-1", "--format=%s", "main", cwd=github(gh_repo))
    assert subject == "Fix add()"


# ------------------------------------------------------- lifecycle and locking


def test_cancelled_task_does_not_run(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    tid = new_task(db, gh_repo)
    with db.session() as s:
        cancel(s, get_task(s, tid))
    fakes = Fakes().happy()
    assert engine(db, home, fakes).run(tid) == TaskStatus.CANCELLED
    assert fakes.gemini.calls == []


def test_cancel_between_stages(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    fakes = Fakes().happy()
    tid = new_task(db, gh_repo)
    original = fakes.codex.invoke

    def cancel_during_implement(req: Any, ex: Any) -> Any:
        with db.session() as s:
            cancel(s, get_task(s, tid))
        return original(req, ex)

    fakes.codex.invoke = cancel_during_implement  # type: ignore[method-assign]
    assert engine(db, home, fakes).run(tid) == TaskStatus.CANCELLED
    assert "review-1" not in [s for s, _, _ in stages(db, tid)]


def test_interrupt_marks_failed_and_is_resumable(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    tid = new_task(db, gh_repo)

    def boom(req: Any, ex: Any) -> Any:
        raise KeyboardInterrupt

    original = fakes.codex.invoke
    fakes.codex.invoke = boom  # type: ignore[method-assign]
    eng = engine(db, home, fakes)
    with pytest.raises(KeyboardInterrupt):
        eng.run(tid)
    assert task_of(db, tid).status == TaskStatus.FAILED
    fakes.codex.invoke = original  # type: ignore[method-assign]
    with db.session() as s:
        prepare_retry(s, get_task(s, tid))
    assert eng.run(tid) == TaskStatus.DONE


def test_project_lock_prevents_parallel_runs(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    import fcntl

    tid = new_task(db, gh_repo)
    with db.session() as s:
        pid = get_task(s, tid).project_id
    (home.home / "locks").mkdir(exist_ok=True)
    with open(home.home / "locks" / f"{pid}.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        with pytest.raises(EngineBusy):
            engine(db, home, Fakes().happy()).run(tid)
    assert task_of(db, tid).status == TaskStatus.QUEUED


def test_logs_and_prompts_written(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    tid = new_task(db, gh_repo)
    engine(db, home, Fakes().happy()).run(tid)
    root = home.tasks / tid
    assert (root / "logs" / "triage-1.log").exists()
    assert (root / "in" / "implement" / "prompt-1.md").read_text().count("Output format") == 1
    assert (root / "out" / "verify-1" / "verify-1.json").exists()
    assert oct((root / "logs" / "implement-1.log").stat().st_mode)[-3:] == "600"


def test_non_queued_task_is_left_alone(db: Database, home: FactoryPaths, gh_repo: Path) -> None:
    tid = new_task(db, gh_repo)
    eng = engine(db, home, Fakes().happy())
    eng.run(tid)
    assert eng.run(tid) == TaskStatus.DONE  # second call is a no-op


# --------------------------------------------------------------- runtimes (M2)


class MappedExecutor:
    """Host executor that pretends the workspace/task dir are mounted elsewhere."""

    sandboxed = True

    def __init__(self, env: TaskEnv) -> None:
        self.mounts = {env.workspace: Path("/workspace"), env.task_dir: Path("/factory")}

    def agent_path(self, host_path: Path) -> Path:
        for host, inside in self.mounts.items():
            if host_path.is_relative_to(host):
                return inside / host_path.relative_to(host)
        raise AssertionError(f"unmapped {host_path}")

    def run(self, argv: list[str], *, stdin: str | None, cwd: Path, timeout_s: int) -> Any:
        raise AssertionError("fake backends never execute")


class RecordingRuntime:
    def __init__(self, fail_prepare: Exception | None = None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.env: TaskEnv | None = None
        self.fail_prepare = fail_prepare

    def prepare(self, env: TaskEnv) -> MappedExecutor:
        self.calls.append(("prepare", env.task_id))
        self.env = env
        if self.fail_prepare:
            raise self.fail_prepare
        return MappedExecutor(env)

    def pause(self, task_id: str) -> None:
        self.calls.append(("pause", task_id))

    def release(self, task_id: str, *, keep: bool) -> None:
        self.calls.append(("release", task_id, "keep" if keep else "remove"))


def rt_engine(db: Database, home: FactoryPaths, fakes: Fakes, rt: RecordingRuntime) -> Engine:
    return Engine(db=db, paths=home, backends=fakes.registry(), runtime=rt)


def test_agents_see_container_paths_and_run_sandboxed(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    rt = RecordingRuntime()
    tid = new_task(db, gh_repo)
    assert rt_engine(db, home, fakes, rt).run(tid) == TaskStatus.DONE

    req = fakes.codex.calls[0]
    assert req.workspace == Path("/workspace") and req.sandboxed
    assert req.out_dir == Path("/factory/out/implement")
    assert req.host_workspace == home.workspaces / tid
    assert "/factory/out/implement" in req.prompt and str(home.home) not in req.prompt
    # the fix was written through the host path, committed and merged
    assert "a + b" in sh("git", "show", "main:app.py", cwd=github(gh_repo))
    assert rt.calls == [("prepare", tid), ("release", tid, "remove")]
    assert rt.env is not None and rt.env.workspace == home.workspaces / tid
    assert rt.env.task_dir == home.tasks / tid


def test_container_paused_while_waiting_and_resumed(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    fakes = Fakes().happy()
    fakes.gemini.script["triage"] = [
        step(artifact={**TRIAGE_BUG, "questions": ["Which function?"]}),
        step(artifact=TRIAGE_BUG),
    ]
    rt = RecordingRuntime()
    tid = new_task(db, gh_repo)
    eng = rt_engine(db, home, fakes, rt)
    assert eng.run(tid) == TaskStatus.NEEDS_INPUT
    assert rt.calls == [("prepare", tid), ("pause", tid)]
    with db.session() as s:
        answer(s, get_task(s, tid), "add() in app.py")
    assert eng.run(tid) == TaskStatus.DONE
    assert rt.calls[2:] == [("prepare", tid), ("release", tid, "remove")]


def test_failed_task_keeps_container_for_inspection(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    home.config_file.write_text("pipeline: {fix_rounds: 1}\n")
    fakes = Fakes().happy()
    fakes.claude.script["verify"] = [step(artifact=FAIL)]
    rt = RecordingRuntime()
    tid = new_task(db, gh_repo)
    assert rt_engine(db, home, fakes, rt).run(tid) == TaskStatus.FAILED
    assert rt.calls[-1] == ("release", tid, "keep")


def test_docker_problem_fails_task_with_clear_error(
    db: Database, home: FactoryPaths, gh_repo: Path
) -> None:
    rt = RecordingRuntime(fail_prepare=DockerError("Docker is not running — start Docker"))
    tid = new_task(db, gh_repo)
    assert rt_engine(db, home, Fakes().happy(), rt).run(tid) == TaskStatus.FAILED
    with db.session() as s:
        err = [e for e in get_task(s, tid).events if e.type == "task.failed"][-1]
        assert "Docker is not running" in err.payload["error"]
    assert rt.calls[-1] == ("release", tid, "keep")


def test_runtime_mode_comes_from_config(home: FactoryPaths) -> None:
    from factory.containers.runtime import ContainerRuntime, runtime_for
    from factory.core.config import load_config

    home.ensure()
    assert isinstance(runtime_for(load_config(home), home), ContainerRuntime)
    home.config_file.write_text("runtime: {mode: host}\n")
    assert isinstance(runtime_for(load_config(home), home), HostRuntime)
