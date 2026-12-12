"""Runs tasks submitted through the server in background threads (design §11).

Concurrency is ``limits.max_concurrent_tasks``; tasks of one project still serialize through the
engine's project lock. Engine progress lines become ``log.line`` events, so the dashboard can
show them live (SSE reads the event table, which also covers tasks run from the CLI).
"""

from __future__ import annotations

import threading
import traceback
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor

from factory.core.db import Database
from factory.core.models import Task, TaskStatus
from factory.core.paths import FactoryPaths
from factory.core.tasks import emit
from factory.pipeline.engine import Engine, EngineBusy

EngineFactory = Callable[[Database, FactoryPaths, Callable[[str], None]], Engine]


def default_engine(db: Database, paths: FactoryPaths, on_event: Callable[[str], None]) -> Engine:
    return Engine(db=db, paths=paths, on_event=on_event)


class TaskRunner:
    def __init__(
        self,
        db: Database,
        paths: FactoryPaths,
        *,
        max_workers: int = 2,
        engine_factory: EngineFactory = default_engine,
        busy_retry_s: float = 5.0,
    ) -> None:
        self.db = db
        self.paths = paths
        self.engine_factory = engine_factory
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="task")
        self._lock = threading.Lock()
        self._active: dict[str, Future[None]] = {}
        self.busy_retry_s = busy_retry_s
        self._timers: list[threading.Timer] = []

    def submit(self, task_id: str) -> bool:
        """Start a queued task unless it's already running here. Returns True if started."""
        with self._lock:
            running = self._active.get(task_id)
            if running is not None and not running.done():
                return False
            self._active[task_id] = self._pool.submit(self._run, task_id)
            return True

    def active(self) -> list[str]:
        with self._lock:
            return [t for t, f in self._active.items() if not f.done()]

    def _log(self, task_id: str, line: str) -> None:
        with self.db.session() as s:
            emit(s, s.get(Task, task_id), "log.line", text=line)

    def _run(self, task_id: str) -> None:
        engine = self.engine_factory(self.db, self.paths, lambda m: self._log(task_id, m))
        try:
            engine.run(task_id)
        except EngineBusy as exc:
            # another task of this project holds its lock (possibly a CLI run): try again soon
            self._log(task_id, f"⏳ {exc}; it starts when that one finishes")
            self._retry_later(task_id)
        except Exception as exc:
            with self.db.session() as s:
                task = s.get(Task, task_id)
                if task is not None and task.status not in (TaskStatus.DONE, TaskStatus.CANCELLED):
                    task.status = TaskStatus.FAILED
                emit(
                    s,
                    task,
                    "task.failed",
                    error=f"internal error: {exc}",
                    trace=traceback.format_exc()[-2000:],
                )

    def _retry_later(self, task_id: str) -> None:
        timer = threading.Timer(self.busy_retry_s, self._retry_if_queued, args=(task_id,))
        timer.daemon = True
        with self._lock:
            self._timers = [t for t in self._timers if t.is_alive()] + [timer]
        timer.start()

    def _retry_if_queued(self, task_id: str) -> None:
        with self.db.session() as s:
            task = s.get(Task, task_id)
            if task is None or task.status != TaskStatus.QUEUED:
                return
        self.submit(task_id)

    def wait_idle(self, timeout: float = 60) -> None:
        """Block until every submitted task has finished this run (tests, shutdown)."""
        import concurrent.futures

        with self._lock:
            futures = list(self._active.values())
        concurrent.futures.wait(futures, timeout=timeout)

    def shutdown(self) -> None:
        with self._lock:
            for t in self._timers:
                t.cancel()
        self._pool.shutdown(wait=False, cancel_futures=True)
