"""M6 learning: lessons from review/verify fixes and project memory, end to end."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from factory.core.db import Database
from factory.core.models import Event
from factory.core.paths import FactoryPaths
from factory.core.tasks import get_task
from factory.learning.feedback import FEEDBACK_FILE
from factory.pipeline.engine import Engine
from tests.conftest import FakeGitHub
from tests.integration.test_engine import (
    APPROVE,
    FAIL,
    FIXED,
    HIGH,
    IMPL,
    PASS,
    SUMMARY,
    Fakes,
    engine,
    new_task,
    step,
)

NOTES = {**SUMMARY, "memory_notes": ["Tests live in test_app.py and run with pytest"]}


def _with_mistakes(fakes: Fakes) -> Fakes:
    """review-1 finds a HIGH issue, fix-1 resolves it; verify-1 fails, verify-fix-1 fixes it."""
    fakes.gemini.script["review"] = [step(artifact=HIGH), step(artifact=APPROVE)]
    fakes.codex.script["implement"] = [
        step(files=FIXED, artifact=IMPL),
        step(files={"test_app.py": "t"}, artifact={"summary": "add test_add for add()"}),
        step(files={"test_app.py": "tt"}, artifact={"summary": "make test_add import app"}),
    ]
    fakes.claude.script["verify"] = [step(artifact=FAIL), step(artifact=PASS)]
    fakes.claude.script["foreman"] = [step(artifact=NOTES)]
    return fakes


def _lessons(home: FactoryPaths) -> list[dict[str, object]]:
    path = home.feedback / FEEDBACK_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _project_id(db: Database, tid: str) -> str:
    with db.session() as s:
        return get_task(s, tid).project_id


def test_fixes_become_lessons_and_notes_become_memory(
    db: Database, home: FactoryPaths, gh_repo: Path, fake_github: FakeGitHub
) -> None:
    fakes = _with_mistakes(Fakes().happy())
    tid = new_task(db, gh_repo)
    engine(db, home, fakes, fake_github).run(tid)

    lessons = _lessons(home)
    assert [(x["source"], x["mistake"], x["correction"]) for x in lessons] == [
        ("review", "no test", "add test_add for add()"),
        ("verify", "AC1 failed: test_add fails", "make test_add import app"),
    ]
    assert lessons[0]["backend"] == "codex" and lessons[0]["files"] == ["app.py"]
    assert lessons[0]["stage"] == "implement" and lessons[0]["task"] == tid

    memory = (home.memory / f"{_project_id(db, tid)}.md").read_text()
    assert memory.startswith("# Project memory")
    assert f"{tid}: Fix add()" in memory
    assert "- Tests live in test_app.py and run with pytest" in memory
    with db.session() as s:
        learned = s.scalars(select(Event).where(Event.type == "task.learned")).one()
        assert learned.payload == {"lessons": 2, "memory_notes": 1}


def test_next_task_sees_lessons_and_memory(
    db: Database, home: FactoryPaths, gh_repo: Path, fake_github: FakeGitHub
) -> None:
    engine(db, home, _with_mistakes(Fakes().happy()), fake_github).run(new_task(db, gh_repo))

    fakes = Fakes().happy()
    engine(db, home, fakes, fake_github).run(new_task(db, gh_repo, "Fix add() for negatives"))
    implement = fakes.codex.calls[0].prompt
    assert "## Common mistakes to avoid" in implement
    assert "- no test (app.py) → add test_add for add()" in implement
    assert "## Project memory" in implement and "run with pytest" in implement
    review = fakes.gemini.calls[1].prompt
    assert "## Mistakes this factory has made before" in review
    triage = fakes.gemini.calls[0].prompt
    assert "Common mistakes" not in triage  # only spec, implement and review get lessons
    # the same mistake isn't recorded twice
    assert len(_lessons(home)) == 2


def test_learning_can_be_turned_off(
    db: Database, home: FactoryPaths, gh_repo: Path, fake_github: FakeGitHub
) -> None:
    home.config_file.write_text("learning: {enabled: false}\n")
    tid = new_task(db, gh_repo)
    engine(db, home, _with_mistakes(Fakes().happy()), fake_github).run(tid)
    assert _lessons(home) == []
    assert not (home.memory / f"{_project_id(db, tid)}.md").exists()


def test_learning_failure_never_fails_delivery(
    db: Database,
    home: FactoryPaths,
    gh_repo: Path,
    fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_: object, **__: object) -> int:
        raise OSError("disk full")

    monkeypatch.setattr("factory.learning.feedback.append", broken)
    said: list[str] = []
    tid = new_task(db, gh_repo)
    eng = Engine(
        db=db,
        paths=home,
        backends=_with_mistakes(Fakes().happy()).registry(),
        github=fake_github,
        runtime=engine(db, home, Fakes(), fake_github).runtime,
        on_event=said.append,
    )
    assert eng.run(tid) == "done"
    assert any("learning skipped: disk full" in m for m in said)


def test_failed_pr_summary_still_records_lessons(
    db: Database, home: FactoryPaths, gh_repo: Path, fake_github: FakeGitHub
) -> None:
    fakes = _with_mistakes(Fakes().happy())
    fakes.claude.script["foreman"] = [step(artifact={"nonsense": True})]
    fakes.gemini.script["foreman"] = [step(artifact={"nonsense": True})]
    tid = new_task(db, gh_repo)
    engine(db, home, fakes, fake_github).run(tid)
    assert len(_lessons(home)) == 2
    assert not (home.memory / f"{_project_id(db, tid)}.md").exists()
