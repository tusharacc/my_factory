from pathlib import Path

import pytest

from factory.core.config import Role, TaskSize, load_config
from factory.core.db import Database
from factory.core.models import Invocation, StageRun, StageStatus, TaskStatus
from factory.core.paths import FactoryPaths
from factory.core.projects import (
    ProjectError,
    detect_stack,
    get_project,
    list_projects,
    register,
    unregister,
)
from factory.core.tasks import (
    TaskError,
    answer,
    cancel,
    create_task,
    get_task,
    latest_run,
    list_tasks,
    prepare_retry,
    title_from,
)
from factory.git.delivery import DeliveryError, deliver
from factory.git.repo import GitError, Workspace, default_branch, github_slug, toplevel
from factory.metering import candidates, near_cap, over_cap, used_today
from tests.conftest import FakeGitHub, sh


@pytest.fixture
def db(home: FactoryPaths) -> Database:
    d = Database(home.db_file)
    d.migrate()
    return d


class TestProjects:
    def test_register_detects_metadata(self, db: Database, gh_repo: Path) -> None:
        (gh_repo / "package.json").write_text("{}")
        with db.session() as s:
            p, created = register(s, gh_repo / ".")
            assert created and p.name == "app" and not p.watched  # watching is opt-in
            assert p.remote == "https://github.com/o/r.git"
            assert p.default_branch == "main"
            assert p.stack == {"languages": ["node"]}

    def test_register_from_subdir_and_refresh(self, db: Database, local_repo: Path) -> None:
        (local_repo / "src").mkdir()
        with db.session() as s:
            p1, _ = register(s, local_repo, watched=False)
            p2, created = register(s, local_repo / "src", watched=True)
            assert not created and p1.id == p2.id and p2.watched

    def test_not_a_repo(self, db: Database, tmp_path: Path) -> None:
        with pytest.raises(ProjectError, match="not inside a git repository"), db.session() as s:
            register(s, tmp_path)

    def test_lookup_by_id_name_path(self, db: Database, local_repo: Path) -> None:
        with db.session() as s:
            p, _ = register(s, local_repo)
            assert get_project(s, p.id) is p
            assert get_project(s, "app") is p
            assert get_project(s, str(local_repo)) is p
            with pytest.raises(ProjectError, match="unknown project"):
                get_project(s, "nope")

    def test_unregister_keeps_history(self, db: Database, local_repo: Path) -> None:
        with db.session() as s:
            p, _ = register(s, local_repo)
            create_task(s, p, "x")
            unregister(s, p.id)
            assert list_projects(s)[0].watched is False

    def test_unregister_deletes_without_history(self, db: Database, local_repo: Path) -> None:
        with db.session() as s:
            p, _ = register(s, local_repo)
            unregister(s, p.id)
            assert list_projects(s) == []

    def test_detect_stack_multi(self, tmp_path: Path) -> None:
        (tmp_path / "go.mod").write_text("")
        (tmp_path / "pyproject.toml").write_text("")
        assert detect_stack(tmp_path) == ["python", "go"]


class TestTasks:
    def test_title_from(self) -> None:
        assert title_from("\n\n# Add login\nmore") == "Add login"
        assert title_from("x" * 100).endswith("…") and len(title_from("x" * 100)) == 72
        assert title_from("   ") == "Untitled"

    def test_create_list_get(self, db: Database, local_repo: Path) -> None:
        with db.session() as s:
            p, _ = register(s, local_repo)
            t = create_task(s, p, "Fix it", size=TaskSize.BUG)
            assert t.status == TaskStatus.QUEUED and t.size == "bug"
            assert get_task(s, t.id[-4:]) is t  # unique suffix lookup
            assert list_tasks(s, p) == [t]
            assert list_tasks(s, status=TaskStatus.DONE) == []
            with pytest.raises(TaskError, match="empty"):
                create_task(s, p, "  ")
            with pytest.raises(TaskError, match="unknown task"):
                get_task(s, "zzzz")

    def test_answer_flow(self, db: Database, local_repo: Path) -> None:
        from factory.core.models import Question

        with db.session() as s:
            p, _ = register(s, local_repo)
            t = create_task(s, p, "x")
            with pytest.raises(TaskError, match="not waiting"):
                answer(s, t, "a")
            t.questions += [
                Question(stage="triage", text="q1"),
                Question(stage="triage", text="q2"),
            ]
            t.status = TaskStatus.NEEDS_INPUT
            s.flush()
            answer(s, t, "one", question_id=t.questions[0].id)
            assert t.status == TaskStatus.NEEDS_INPUT
            with pytest.raises(TaskError, match="no pending question"):
                answer(s, t, "x", question_id=t.questions[0].id)
            answer(s, t, "two")
            assert t.status == TaskStatus.QUEUED

    def test_cancel_and_retry(self, db: Database, local_repo: Path) -> None:
        with db.session() as s:
            p, _ = register(s, local_repo)
            t = create_task(s, p, "x")
            cancel(s, t)
            with pytest.raises(TaskError, match="already"):
                cancel(s, t)
            t.stage_runs += [
                StageRun(stage="triage", status=StageStatus.SUCCEEDED, head_before="a1"),
                StageRun(stage="review-1", status=StageStatus.SUCCEEDED, head_before="b2"),
            ]
            t.route = ["implement"]
            assert prepare_retry(s, t, "review") == "b2"
            assert t.status == TaskStatus.QUEUED
            assert [r.status for r in t.stage_runs] == [
                StageStatus.SUCCEEDED,
                StageStatus.SUPERSEDED,
            ]
            assert latest_run(t, "review-1") is None
            assert prepare_retry(s, t, "triage") == "a1" and t.route == []
            with pytest.raises(TaskError, match="has not run"):
                prepare_retry(s, t, "spec")
            t.status = TaskStatus.RUNNING
            with pytest.raises(TaskError, match="cancel it first"):
                prepare_retry(s, t)


class TestMetering:
    def test_caps(self, db: Database, home: FactoryPaths) -> None:
        home.config_file.parent.mkdir(parents=True, exist_ok=True)
        home.config_file.write_text("backends: {gemini: {daily_cap: 5}}\n")
        cfg = load_config(home)
        assert [c.backend for c in candidates(cfg, Role.REVIEW)] == ["gemini", "claude"]
        with db.session() as s:
            assert used_today(s, "gemini") == 0
            assert not near_cap(s, cfg, "gemini")
            from factory.core.models import Project, Task, TaskSource

            s.add(Project(id="p", name="p", path="/p"))
            s.add(Task(id="t", project_id="p", title="t", body="t", source=TaskSource.CLI))
            run = StageRun(task_id="t", stage="x")
            s.add(run)
            s.flush()
            for _ in range(4):
                run.invocations.append(Invocation(backend="gemini"))
            s.flush()
            assert near_cap(s, cfg, "gemini") and not over_cap(s, cfg, "gemini")
            run.invocations.append(Invocation(backend="gemini"))
            s.flush()
            assert over_cap(s, cfg, "gemini")
            assert not over_cap(s, cfg, "unknown-backend")


class TestGitHelpers:
    @pytest.mark.parametrize(
        ("url", "slug"),
        [
            ("https://github.com/o/r.git", "o/r"),
            ("git@github.com:o/r.git", "o/r"),
            ("https://github.com/o/r", "o/r"),
            ("https://gitlab.com/o/r.git", None),
            (None, None),
        ],
    )
    def test_github_slug(self, url: str | None, slug: str | None) -> None:
        assert github_slug(url) == slug

    def test_default_branch_is_the_main_line_not_the_checked_out_branch(
        self, gh_repo: Path
    ) -> None:
        # pushed without cloning: no origin/HEAD, and a feature branch is checked out
        sh("git", "checkout", "--quiet", "-b", "feature/investing-tab", cwd=gh_repo)
        assert default_branch(gh_repo) == "main"
        sh("git", "remote", "set-head", "origin", "main", cwd=gh_repo)
        assert default_branch(gh_repo) == "main"

    def test_default_branch_without_a_remote(self, local_repo: Path) -> None:
        sh("git", "checkout", "--quiet", "-b", "feature/x", cwd=local_repo)
        assert default_branch(local_repo) == "main"  # a local main still wins
        sh("git", "branch", "-m", "main", "trunk", cwd=local_repo)
        assert default_branch(local_repo) == "feature/x"  # no main line to find

    def test_toplevel_error(self, tmp_path: Path) -> None:
        with pytest.raises(GitError):
            toplevel(tmp_path)

    def test_delivery_refuses_default_branch(self, local_repo: Path) -> None:
        with pytest.raises(DeliveryError, match="never 'main'"):
            deliver(
                Workspace(local_repo),
                branch="main",
                default_branch="main",
                branch_prefix="factory/",
                github_repo=None,
                title="t",
                body="b",
                github=FakeGitHub(),
            )
        with pytest.raises(DeliveryError, match="only factory/"):
            deliver(
                Workspace(local_repo),
                branch="feature/x",
                default_branch="main",
                branch_prefix="factory/",
                github_repo=None,
                title="t",
                body="b",
                github=FakeGitHub(),
            )


def test_stack_falls_back_to_source_files(tmp_path: Path) -> None:
    from factory.core.projects import detect_stack
    from tests.conftest import sh

    repo = tmp_path / "loose"
    repo.mkdir()
    (repo / "calc.py").write_text("x = 1\n")
    (repo / "test_calc.py").write_text("x = 1\n")
    (repo / "notes.js").write_text("1\n")
    assert detect_stack(repo) == ["python"]  # not a git repo: files on disk
    sh("git", "init", "-q", cwd=repo)
    sh("git", "add", "calc.py", cwd=repo)
    assert detect_stack(repo) == ["python"]
    (repo / "package.json").write_text("{}")
    assert detect_stack(repo) == ["node"]  # manifests win
    assert detect_stack(tmp_path / "missing") == []
