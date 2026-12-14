"""Extension actions run in the background (design §19.3).

One action at a time per extension and project (a file lock, so a CLI run and the server
can't overlap). Progress and results are ``ext.<name>.started|finished|failed`` events.
"""

from __future__ import annotations

import fcntl
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import IO

from factory.core.config import ConfigError, load_config
from factory.core.db import Database
from factory.core.models import Project
from factory.core.paths import FactoryPaths
from factory.core.tasks import emit
from factory.extensions import ExtensionError, ProjectInfo, Run, context_for, is_enabled, load


@contextmanager
def job_lock(paths: FactoryPaths, ext: str, project_id: str) -> Iterator[None]:
    lock_dir = paths.home / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    fh: IO[str]
    with open(lock_dir / f"ext-{ext}-{project_id}.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ExtensionError(
                f"{ext} is already working on {project_id}; wait for it to finish"
            ) from None
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def run_action(
    db: Database,
    paths: FactoryPaths,
    name: str,
    project_id: str,
    action: str,
    options: dict[str, str],
    say: Callable[[str], None] | None = None,
) -> Run:
    """Run one action now (in this thread); every outcome is also an event."""
    try:
        run = _run(db, paths, name, project_id, action, options, say)
    except Exception as exc:
        with db.session() as s:
            emit(
                s,
                None,
                f"ext.{name}.failed",
                project_id=project_id,
                action=action,
                error=str(exc)[:500],
            )
        raise
    with db.session() as s:
        emit(
            s,
            None,
            f"ext.{name}.finished",
            project_id=project_id,
            action=action,
            run=run.model_dump(),
        )
    return run


def _run(
    db: Database,
    paths: FactoryPaths,
    name: str,
    project_id: str,
    action: str,
    options: dict[str, str],
    say: Callable[[str], None] | None,
) -> Run:
    try:
        cfg = load_config(paths)
    except ConfigError as exc:
        raise ExtensionError(str(exc)) from exc
    if not is_enabled(cfg, name):
        raise ExtensionError(f"the {name} extension is off (factory ext install {name})")
    ext = load(name)
    ctx = context_for(ext, paths, db, cfg, say)
    with db.session() as s:
        project = s.get(Project, project_id)
        if project is None:
            raise ExtensionError(f"unknown project {project_id!r}")
        info = ProjectInfo.of(project)
    with job_lock(paths, name, project_id):
        with db.session() as s:
            emit(s, None, f"ext.{name}.started", project_id=project_id, action=action)
        return ext.run(ctx, info, action, options)


@dataclass
class ExtJobs:
    db: Database
    paths: FactoryPaths
    max_workers: int = 2
    _pool: ThreadPoolExecutor = field(init=False)
    _running: dict[tuple[str, str], str] = field(default_factory=dict, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def __post_init__(self) -> None:
        self._pool = ThreadPoolExecutor(self.max_workers, thread_name_prefix="ext")

    def running(self, name: str, project_id: str) -> str | None:
        """The action running for this extension and project, if any."""
        return self._running.get((name, project_id))

    def submit(
        self, name: str, project_id: str, action: str, options: dict[str, str]
    ) -> Future[Run | None]:
        key = (name, project_id)
        with self._lock:
            if key in self._running:
                raise ExtensionError(f"{name} is already working on this project")
            self._running[key] = action

        def work() -> Run | None:
            try:
                return run_action(self.db, self.paths, name, project_id, action, options)
            except Exception:
                return None  # reported as an ext.<name>.failed event
            finally:
                with self._lock:
                    self._running.pop(key, None)

        return self._pool.submit(work)

    def shutdown(self, wait: bool = False) -> None:
        self._pool.shutdown(wait=wait, cancel_futures=True)
