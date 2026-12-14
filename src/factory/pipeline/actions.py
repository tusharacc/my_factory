"""Task actions shared by the CLI and the server."""

from __future__ import annotations

import shutil

from factory.containers.docker import Docker, DockerError
from factory.containers.runtime import chat_container_name, container_name
from factory.core.db import Database
from factory.core.paths import FactoryPaths
from factory.core.tasks import get_task, prepare_retry
from factory.git.repo import Workspace


def retry_task(
    paths: FactoryPaths, db: Database, ref: str, from_stage: str | None
) -> tuple[str, str | None]:
    """Re-queue a task; with ``from_stage`` also restore the workspace tree (ADR-7).

    Returns (task id, the new restore commit or None).
    """
    with db.session() as s:
        task = get_task(s, ref)
        reset_sha = prepare_retry(s, task, from_stage)
        task_id = task.id
    ws_path = paths.workspaces / task_id
    restored = None
    if reset_sha and (ws_path / ".git").exists():
        restored = Workspace(ws_path).restore_to(
            reset_sha, f"factory: restore tree before {from_stage} (retry)"
        )
    return task_id, restored


def forget_files(
    paths: FactoryPaths, project_id: str, task_ids: list[str], docker: Docker | None
) -> None:
    """Delete what a removed project left in the factory home: its tasks' containers,
    workspaces, logs and artifacts, and its chat snapshot. Best effort, never the repo."""
    for task_id in task_ids:
        release_task(paths, task_id, docker)
        shutil.rmtree(paths.tasks / task_id, ignore_errors=True)
    if docker is not None:
        try:
            if docker.running():
                docker.remove(chat_container_name(project_id))
        except DockerError:
            pass
    shutil.rmtree(paths.home / "chat" / project_id, ignore_errors=True)


def release_task(paths: FactoryPaths, task_id: str, docker: Docker | None) -> None:
    """Free what a finished task holds: its task container and workspace clone. Logs,
    artifacts and history (``tasks/<id>``, the database) are kept."""
    if docker is not None:
        try:
            if docker.running():
                docker.remove(container_name(task_id))
        except DockerError:
            pass  # cleanup is best effort; `factory cleanup` catches leftovers
    shutil.rmtree(paths.workspaces / task_id, ignore_errors=True)
