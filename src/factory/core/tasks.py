"""Task service: create, query, answer, cancel, retry (US-1, US-4)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from factory.core.config import TaskSize
from factory.core.ids import new_task_id
from factory.core.models import (
    Event,
    Project,
    Question,
    StageRun,
    StageStatus,
    Task,
    TaskSource,
    TaskStatus,
    utcnow,
)

TERMINAL = {TaskStatus.DONE, TaskStatus.CANCELLED}
WAITING = {TaskStatus.NEEDS_INPUT, TaskStatus.AWAITING_APPROVAL}


class TaskError(Exception):
    pass


def title_from(text: str, limit: int = 72) -> str:
    first = next((line.strip() for line in text.strip().splitlines() if line.strip()), "Untitled")
    first = first.lstrip("# ").strip() or "Untitled"
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def emit(session: Session, task: Task | None, type_: str, **payload: object) -> None:
    session.add(Event(task_id=task.id if task else None, type=type_, payload=dict(payload)))


def create_task(
    session: Session,
    project: Project,
    text: str,
    *,
    size: TaskSize | None = None,
    source: TaskSource = TaskSource.CLI,
) -> Task:
    if not text.strip():
        raise TaskError("task description is empty")
    task = Task(
        id=new_task_id(),
        project_id=project.id,
        title=title_from(text),
        body=text.strip(),
        source=source,
        size=size.value if size else None,
    )
    session.add(task)
    session.flush()
    emit(session, task, "task.created", source=source.value, size=task.size)
    return task


def get_task(session: Session, task_id: str) -> Task:
    task = session.get(Task, task_id)
    if task is None:
        # Allow unique prefixes such as the random suffix.
        matches = session.scalars(select(Task).where(Task.id.like(f"%{task_id}%"))).all()
        if len(matches) == 1:
            return matches[0]
        raise TaskError(
            f"unknown task {task_id!r}" if not matches else f"{task_id!r} matches several tasks"
        )
    return task


def list_tasks(
    session: Session,
    project: Project | None = None,
    status: TaskStatus | None = None,
    limit: int = 50,
) -> list[Task]:
    q = select(Task).order_by(Task.created_at.desc()).limit(limit)
    if project is not None:
        q = q.where(Task.project_id == project.id)
    if status is not None:
        q = q.where(Task.status == status)
    return list(session.scalars(q))


def pending_questions(task: Task) -> list[Question]:
    return [q for q in task.questions if q.answer is None]


def answer(
    session: Session, task: Task, text: str, *, via: str = "cli", question_id: int | None = None
) -> list[Question]:
    """Answer one question (by id) or all pending ones. Re-queues the task."""
    if task.status != TaskStatus.NEEDS_INPUT:
        raise TaskError(f"task {task.id} is not waiting for input (status: {task.status})")
    pending = pending_questions(task)
    if question_id is not None:
        pending = [q for q in pending if q.id == question_id]
        if not pending:
            raise TaskError(f"no pending question #{question_id} on {task.id}")
    for q in pending:
        q.answer, q.answered_via, q.answered_at = text, via, utcnow()
    if not pending_questions(task):
        task.status = TaskStatus.QUEUED
    emit(session, task, "task.answered", via=via, questions=[q.id for q in pending])
    return pending


APPROVAL_STAGE = "approval"


def _waiting_gate(task: Task) -> StageRun:
    if task.status != TaskStatus.AWAITING_APPROVAL:
        raise TaskError(f"task {task.id} is not awaiting approval (status: {task.status})")
    run = latest_run(task, APPROVAL_STAGE)
    if run is None or run.status != StageStatus.WAITING:
        raise TaskError(f"task {task.id} has no pending approval")
    return run


def approve(session: Session, task: Task, *, via: str = "cli") -> None:
    """Approve the requirements; the task continues with the next stage."""
    run = _waiting_gate(task)
    run.status, run.ended_at = StageStatus.SUCCEEDED, utcnow()
    task.status = TaskStatus.QUEUED
    emit(session, task, "task.approved", via=via)


def request_changes(session: Session, task: Task, comment: str, *, via: str = "cli") -> None:
    """Send the requirements back to the Analyst with the developer's comments (AC-ANL-9)."""
    if not comment.strip():
        raise TaskError("say what should change")
    run = _waiting_gate(task)
    run.status, run.ended_at = StageStatus.SUPERSEDED, utcnow()
    analyst = latest_run(task, "analyst")
    if analyst is not None and analyst.status == StageStatus.SUCCEEDED:
        analyst.status = StageStatus.SUPERSEDED
    task.questions.append(
        Question(
            stage=APPROVAL_STAGE,
            text="Requested changes to the requirements",
            answer=comment.strip(),
            answered_via=via,
            answered_at=utcnow(),
        )
    )
    task.status = TaskStatus.QUEUED
    emit(session, task, "task.changes_requested", via=via, comment=comment.strip())


def cancel(session: Session, task: Task) -> None:
    if task.status in TERMINAL:
        raise TaskError(f"task {task.id} is already {task.status}")
    task.status = TaskStatus.CANCELLED
    emit(session, task, "task.cancelled")


def prepare_retry(session: Session, task: Task, from_stage: str | None = None) -> str | None:
    """Re-queue a failed/cancelled/done task. With ``from_stage``, supersede that stage and
    every later one, and return the commit the workspace must be reset to.

    A merged task is final (§22): its work is in the default branch and its workspace is gone,
    so follow-up work is a new task."""
    if task.status in {TaskStatus.RUNNING, TaskStatus.PREPARING, TaskStatus.DELIVERING}:
        raise TaskError(f"task {task.id} is {task.status}; cancel it first")
    if task.status == TaskStatus.DONE and task.delivery_url:
        raise TaskError(
            f"task {task.id} is already merged ({task.delivery_url}): file a new issue or task "
            "for follow-up work"
        )
    reset_sha: str | None = None
    if from_stage:
        runs = [r for r in task.stage_runs if r.status != StageStatus.SUPERSEDED]
        idx = next(
            (
                i
                for i, r in enumerate(runs)
                if r.stage == from_stage or r.stage.split("-")[0] == from_stage
            ),
            None,
        )
        if idx is None:
            done = ", ".join(dict.fromkeys(r.stage for r in runs)) or "none"
            raise TaskError(f"stage {from_stage!r} has not run for {task.id} (ran: {done})")
        reset_sha = runs[idx].head_before
        for r in runs[idx:]:
            r.status = StageStatus.SUPERSEDED
        if from_stage == "triage":
            task.route = []
    task.status = TaskStatus.QUEUED
    emit(session, task, "task.retry", from_stage=from_stage)
    return reset_sha


def latest_run(task: Task, stage: str) -> StageRun | None:
    runs = [r for r in task.stage_runs if r.stage == stage and r.status != StageStatus.SUPERSEDED]
    return runs[-1] if runs else None
