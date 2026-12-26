"""SQLAlchemy ORM models (design §5)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON}  # noqa: RUF012 (SQLAlchemy API)


class TaskStatus(StrEnum):
    QUEUED = "queued"
    PREPARING = "preparing"
    RUNNING = "running"
    NEEDS_INPUT = "needs_input"
    AWAITING_APPROVAL = "awaiting_approval"
    DELIVERING = "delivering"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class StageStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    WAITING = "waiting"  # agent asked a question; re-runs after the answer
    SUPERSEDED = "superseded"  # replaced by `factory retry --from`


class TaskSource(StrEnum):
    CLI = "cli"
    CLAUDE_CODE = "claude_code"
    GITHUB = "github"
    DASHBOARD = "dashboard"


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str]
    path: Mapped[str] = mapped_column(unique=True)
    remote: Mapped[str | None]
    default_branch: Mapped[str | None]
    watched: Mapped[bool] = mapped_column(default=False)
    image_tag: Mapped[str | None]
    image_hash: Mapped[str | None]
    stack: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    tasks: Mapped[list[Task]] = relationship(back_populates="project")


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (Index("ix_tasks_project_status", "project_id", "status"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    title: Mapped[str]
    body: Mapped[str]
    source: Mapped[TaskSource] = mapped_column(String(16))
    size: Mapped[str | None] = mapped_column(String(16))
    status: Mapped[TaskStatus] = mapped_column(String(24), default=TaskStatus.QUEUED)
    current_stage: Mapped[str | None]
    branch: Mapped[str | None]
    delivery_url: Mapped[str | None]  # the merge commit on GitHub, or where the work is
    container_id: Mapped[str | None]
    route: Mapped[list[Any]] = mapped_column(default=list)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    project: Mapped[Project] = relationship(back_populates="tasks")
    stage_runs: Mapped[list[StageRun]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="StageRun.id"
    )
    questions: Mapped[list[Question]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="Question.id"
    )
    events: Mapped[list[Event]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="Event.id"
    )
    github_link: Mapped[GitHubLink | None] = relationship(
        back_populates="task", cascade="all, delete-orphan"
    )


class StageRun(Base):
    __tablename__ = "stage_runs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    stage: Mapped[str]
    attempt: Mapped[int] = mapped_column(default=1)
    status: Mapped[StageStatus] = mapped_column(String(16), default=StageStatus.RUNNING)
    backend: Mapped[str | None]
    model: Mapped[str | None]
    artifact_path: Mapped[str | None]
    head_before: Mapped[str | None]  # workspace commit when the stage started (for retry --from)
    started_at: Mapped[datetime] = mapped_column(default=utcnow)
    ended_at: Mapped[datetime | None]
    error: Mapped[str | None]

    task: Mapped[Task] = relationship(back_populates="stage_runs")
    invocations: Mapped[list[Invocation]] = relationship(
        back_populates="stage_run", cascade="all, delete-orphan"
    )


class Invocation(Base):
    __tablename__ = "invocations"
    __table_args__ = (Index("ix_invocations_backend_day", "backend", "day"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # NULL for calls outside the task pipeline (chat, extensions): ``purpose`` names them
    stage_run_id: Mapped[int | None] = mapped_column(ForeignKey("stage_runs.id"), index=True)
    purpose: Mapped[str | None] = mapped_column(String(32))
    backend: Mapped[str]
    model: Mapped[str | None]
    exit_code: Mapped[int | None]
    seconds: Mapped[float | None]
    fallback: Mapped[bool] = mapped_column(default=False)
    day: Mapped[date] = mapped_column(default=lambda: utcnow().date())

    stage_run: Mapped[StageRun | None] = relationship(back_populates="invocations")


class Question(Base):
    __tablename__ = "questions"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    stage: Mapped[str]
    text: Mapped[str]
    answer: Mapped[str | None]
    answered_via: Mapped[str | None]
    asked_at: Mapped[datetime] = mapped_column(default=utcnow)
    answered_at: Mapped[datetime | None]

    task: Mapped[Task] = relationship(back_populates="questions")


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("tasks.id"), index=True)
    type: Mapped[str]
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    at: Mapped[datetime] = mapped_column(default=utcnow)

    task: Mapped[Task | None] = relationship(back_populates="events")


class GitHubLink(Base):
    __tablename__ = "github_links"
    __table_args__ = (UniqueConstraint("repo", "issue_number", name="uq_github_issue"),)

    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), primary_key=True)
    repo: Mapped[str]
    issue_number: Mapped[int]
    last_comment_id: Mapped[int | None]
    # the watcher comments on the issue for each new event after this one (AC-3.3)
    last_event_id: Mapped[int | None]
    # set once the task is finished and the watcher has nothing more to report
    closed_at: Mapped[datetime | None]

    task: Mapped[Task] = relationship(back_populates="github_link")


class Chat(Base):
    """A conversation about one project (design §19.2)."""

    __tablename__ = "chats"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    title: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)

    messages: Mapped[list[ChatMessage]] = relationship(
        back_populates="chat", order_by="ChatMessage.id", cascade="all, delete-orphan"
    )


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    chat_id: Mapped[str] = mapped_column(ForeignKey("chats.id"), index=True)
    role: Mapped[str] = mapped_column(String(16))  # user | assistant | error
    text: Mapped[str]
    backend: Mapped[str | None]
    model: Mapped[str | None]
    commit: Mapped[str | None] = mapped_column(String(40))  # what the answer was read from
    # commits GitHub's default branch had that the answer's local branch lacked (None: unknown)
    behind: Mapped[int | None]
    memory: Mapped[str | None]  # what long-term memory did: "memory: 4 facts" or why not
    seconds: Mapped[float | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    chat: Mapped[Chat] = relationship(back_populates="messages")
    issues: Mapped[list[ChatIssue]] = relationship(
        back_populates="message", order_by="ChatIssue.id", cascade="all, delete-orphan"
    )


class ChatIssue(Base):
    """A GitHub issue filed from a chat answer (design §20): the answer keeps the link, so
    the conversation shows what became work. Whether it started is the issue's GitHubLink."""

    __tablename__ = "chat_issues"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("chat_messages.id"), index=True)
    repo: Mapped[str]
    number: Mapped[int]
    url: Mapped[str]
    title: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    message: Mapped[ChatMessage] = relationship(back_populates="issues")
