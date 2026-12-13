from pathlib import Path

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError

from factory.core.db import Database, current_revision, head_revision
from factory.core.models import (
    Event,
    GitHubLink,
    Invocation,
    Project,
    Question,
    StageRun,
    StageStatus,
    Task,
    TaskSource,
    TaskStatus,
)
from factory.core.paths import FactoryPaths

EXPECTED_TABLES = {
    "projects",
    "tasks",
    "stage_runs",
    "invocations",
    "questions",
    "events",
    "github_links",
}


@pytest.fixture
def db(home: FactoryPaths) -> Database:
    d = Database(home.db_file)
    d.migrate()
    return d


def add_task(db: Database, task_id: str = "t-20261212-0001") -> None:
    with db.session() as s:
        s.add(Project(id="p1", name="demo", path="/tmp/demo"))
        s.add(Task(id=task_id, project_id="p1", title="Fix", body="Fix it", source=TaskSource.CLI))


def test_migration_creates_schema(db: Database) -> None:
    tables = set(inspect(db.engine).get_table_names())
    assert tables >= EXPECTED_TABLES
    assert current_revision(db.engine) == head_revision(db.engine) == "0003"


def test_migrate_is_idempotent(db: Database) -> None:
    db.migrate()
    assert current_revision(db.engine) == "0003"


def test_wal_and_foreign_keys_enabled(db: Database) -> None:
    with db.engine.connect() as conn:
        assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1


def test_task_defaults_and_relationships(db: Database) -> None:
    add_task(db)
    with db.session() as s:
        task = s.get(Task, "t-20261212-0001")
        assert task is not None
        assert task.status == TaskStatus.QUEUED
        assert task.route == []
        run = StageRun(stage="triage", backend="gemini")
        task.stage_runs.append(run)
        run.invocations.append(Invocation(backend="gemini", exit_code=0, seconds=1.5))
        task.questions.append(Question(stage="triage", text="Which endpoint?"))
        task.events.append(Event(type="task.created", payload={"source": "cli"}))
        task.github_link = GitHubLink(repo="o/r", issue_number=7)
    with db.session() as s:
        task = s.get(Task, "t-20261212-0001")
        assert task is not None
        assert task.stage_runs[0].status == StageStatus.RUNNING
        assert task.stage_runs[0].invocations[0].day is not None
        assert task.questions[0].answer is None
        assert task.events[0].payload == {"source": "cli"}
        assert task.github_link is not None and task.github_link.issue_number == 7
        assert task.project.name == "demo"


def test_github_issue_is_unique(db: Database) -> None:
    add_task(db, "t-20261212-0001")
    with db.session() as s:
        s.add(
            Task(
                id="t-20261212-0002", project_id="p1", title="b", body="b", source=TaskSource.GITHUB
            )
        )
        s.add(GitHubLink(task_id="t-20261212-0001", repo="o/r", issue_number=1))
    with pytest.raises(IntegrityError), db.session() as s:
        s.add(GitHubLink(task_id="t-20261212-0002", repo="o/r", issue_number=1))


def test_foreign_key_enforced(db: Database) -> None:
    with pytest.raises(IntegrityError), db.session() as s:
        s.add(Task(id="t-x", project_id="missing", title="a", body="a", source=TaskSource.CLI))


def test_session_rolls_back_on_error(db: Database) -> None:
    with pytest.raises(RuntimeError), db.session() as s:
        s.add(Project(id="p2", name="x", path="/tmp/x"))
        s.flush()
        raise RuntimeError("boom")
    with db.session() as s:
        assert s.scalars(select(Project)).all() == []


def test_upgrade_from_0002_keeps_links(tmp_path: Path) -> None:
    """Existing ~/.factory databases (M4) upgrade in place."""
    from factory.core.db import upgrade

    db = Database(tmp_path / "old.db")
    upgrade(db.engine, "0002")
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO projects (id, name, path, watched, stack, created_at) "
                "VALUES ('p1', 'demo', '/tmp/demo', 1, '{}', '2026-12-12 00:00:00')"
            )
        )
    db.migrate()
    cols = {c["name"] for c in inspect(db.engine).get_columns("github_links")}
    assert {"last_event_id", "closed_at"} <= cols
    with db.engine.connect() as conn:
        assert conn.execute(text("SELECT name FROM projects")).scalar() == "demo"
