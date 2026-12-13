"""The server's background task runner: busy projects, crashes, duplicates."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from factory.core.db import Database
from factory.core.models import Event, Task, TaskStatus
from factory.core.paths import FactoryPaths
from factory.core.projects import register
from factory.core.tasks import create_task
from factory.pipeline.engine import EngineBusy
from factory.server.runner import TaskRunner


def _task(db: Database, repo: Path) -> str:
    with db.session() as s:
        p, _ = register(s, repo)
        t = create_task(s, p, "Fix add()")
        return t.id


class _Engine:
    def __init__(self, behaviour: Any) -> None:
        self.behaviour = behaviour

    def run(self, task_id: str) -> Any:
        return self.behaviour(task_id)


def _events(db: Database, task_id: str) -> list[Event]:
    with db.session() as s:
        return list(s.query(Event).filter(Event.task_id == task_id).order_by(Event.id))


def test_busy_task_retries_until_the_project_is_free(
    home: FactoryPaths, db: Database, gh_repo: Path
) -> None:
    task_id = _task(db, gh_repo)
    calls: list[str] = []
    ran = threading.Event()

    def behaviour(tid: str) -> None:
        calls.append(tid)
        if len(calls) < 3:
            raise EngineBusy("another task of this project is running")
        with db.session() as s:
            s.get(Task, tid).status = TaskStatus.DONE  # type: ignore[union-attr]
        ran.set()

    runner = TaskRunner(
        db,
        home,
        engine_factory=lambda d, p, on: _Engine(behaviour),  # type: ignore[arg-type,return-value]
        busy_retry_s=0.05,
    )
    try:
        assert runner.submit(task_id)
        assert ran.wait(5), "the blocked task never ran"
        assert len(calls) == 3
        lines = [e.payload["text"] for e in _events(db, task_id) if e.type == "log.line"]
        assert any("starts when that one finishes" in line for line in lines)
    finally:
        runner.shutdown()


def test_busy_task_is_not_retried_once_cancelled(
    home: FactoryPaths, db: Database, gh_repo: Path
) -> None:
    task_id = _task(db, gh_repo)
    calls: list[str] = []

    def behaviour(tid: str) -> None:
        calls.append(tid)
        with db.session() as s:
            s.get(Task, tid).status = TaskStatus.CANCELLED  # type: ignore[union-attr]
        raise EngineBusy("busy")

    runner = TaskRunner(
        db,
        home,
        engine_factory=lambda d, p, on: _Engine(behaviour),  # type: ignore[arg-type,return-value]
        busy_retry_s=0.02,
    )
    try:
        runner.submit(task_id)
        time.sleep(0.3)
        assert calls == [task_id]
    finally:
        runner.shutdown()


def test_crash_marks_the_task_failed(home: FactoryPaths, db: Database, gh_repo: Path) -> None:
    task_id = _task(db, gh_repo)

    def behaviour(tid: str) -> None:
        raise RuntimeError("boom")

    runner = TaskRunner(db, home, engine_factory=lambda d, p, on: _Engine(behaviour))  # type: ignore[arg-type,return-value]
    try:
        runner.submit(task_id)
        runner.wait_idle(5)
        with db.session() as s:
            assert s.get(Task, task_id).status == TaskStatus.FAILED  # type: ignore[union-attr]
        failed = [e for e in _events(db, task_id) if e.type == "task.failed"]
        assert "internal error: boom" in failed[-1].payload["error"]
        assert "RuntimeError" in failed[-1].payload["trace"]
    finally:
        runner.shutdown()


def test_a_running_task_is_not_started_twice(
    home: FactoryPaths, db: Database, gh_repo: Path
) -> None:
    task_id = _task(db, gh_repo)
    release = threading.Event()

    def behaviour(tid: str) -> None:
        release.wait(5)

    runner = TaskRunner(db, home, engine_factory=lambda d, p, on: _Engine(behaviour))  # type: ignore[arg-type,return-value]
    try:
        assert runner.submit(task_id) is True
        assert runner.submit(task_id) is False
        assert runner.active() == [task_id]
        release.set()
        runner.wait_idle(5)
        assert runner.active() == []
        assert runner.submit(task_id) is True
        runner.wait_idle(5)
    finally:
        runner.shutdown()


def test_shutdown_does_not_wait_and_marks_running_tasks_failed(
    home: FactoryPaths, db: Database, gh_repo: Path
) -> None:
    task_id = _task(db, gh_repo)
    started = threading.Event()

    def behaviour(tid: str) -> None:
        with db.session() as s:
            s.get(Task, tid).status = TaskStatus.RUNNING  # type: ignore[union-attr]
        started.set()
        time.sleep(30)  # a long agent call

    runner = TaskRunner(db, home, engine_factory=lambda d, p, on: _Engine(behaviour))  # type: ignore[arg-type,return-value]
    runner.submit(task_id)
    assert started.wait(5)
    worker = next(t for t in threading.enumerate() if t.name == f"task-{task_id}")
    assert worker.daemon, "a running task must not keep the server process alive"
    t0 = time.monotonic()
    runner.shutdown()
    assert time.monotonic() - t0 < 2
    with db.session() as s:
        assert s.get(Task, task_id).status == TaskStatus.FAILED  # type: ignore[union-attr]
    failed = [e for e in _events(db, task_id) if e.type == "task.failed"]
    assert "retry to continue" in failed[-1].payload["error"]
    assert runner.submit(_task(db, gh_repo)) is False  # nothing new starts while stopping


def test_tasks_beyond_the_limit_wait_for_a_slot(
    home: FactoryPaths, db: Database, gh_repo: Path
) -> None:
    ids = [_task(db, gh_repo) for _ in range(3)]
    running = 0
    peak = 0
    lock = threading.Lock()

    def behaviour(tid: str) -> None:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.2)
        with lock:
            running -= 1

    runner = TaskRunner(db, home, max_workers=2, engine_factory=lambda d, p, on: _Engine(behaviour))  # type: ignore[arg-type,return-value]
    try:
        for tid in ids:
            assert runner.submit(tid)
        runner.wait_idle(5)
        assert peak == 2 and runner.active() == []
    finally:
        runner.shutdown()
