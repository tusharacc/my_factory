"""GitHub issue watcher (DESIGN §12, US-3).

Each poll, for every watched project with a GitHub remote:

- an open issue with the label and no task yet becomes a task (one per issue, AC-3.2), with a
  "picked up" comment; images in the issue are downloaded as attachments (AC-3.5);
- task progress becomes comments: questions, requirements to approve, delivered, failed (AC-3.3);
- while the task waits, later comments are answers, or ``/approve`` / ``/changes <text>`` at the
  approval gate (AC-3.4). The factory posts as the user, so its own comments carry a hidden
  marker; only comments from people with write access count (others could steer the agents);
- the label removed (or the issue closed) before the task started cancels it (AC-3.6);
- once the PR is merged or closed, the task's container and workspace are removed.

Everything runs on the host through ``gh``; nothing here reaches a task container.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from factory.containers.docker import Docker
from factory.core.config import TaskSize
from factory.core.db import Database
from factory.core.models import (
    Event,
    GitHubLink,
    Project,
    Task,
    TaskSource,
    TaskStatus,
    utcnow,
)
from factory.core.paths import FactoryPaths
from factory.core.tasks import TaskError, answer, approve, cancel, create_task, request_changes
from factory.git.repo import github_slug
from factory.github.client import GitHubError, IssueClient, attachment_allowed
from factory.pipeline.actions import release_task
from factory.pipeline.engine import ATTACHMENTS

MARKER_RE = re.compile(r"<!--\s*factory:")
TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_IMG_MD = re.compile(r"!\[[^\]]*\]\((https://[^)\s]+)")
_IMG_HTML = re.compile(r"<img\b[^>]*\bsrc=[\"'](https://[^\"']+)[\"']", re.IGNORECASE)
_MAGIC = {
    b"\x89PNG\r\n\x1a\n": ".png",
    b"\xff\xd8\xff": ".jpg",
    b"GIF87a": ".gif",
    b"GIF89a": ".gif",
}
MAX_ATTACHMENTS = 10
MAX_BACKOFF_S = 1800


def marker(task_id: str) -> str:
    return f"<!-- factory:{task_id} -->"


def image_urls(text: str) -> list[str]:
    found = _IMG_MD.findall(text) + _IMG_HTML.findall(text)
    return list(dict.fromkeys(u for u in found if attachment_allowed(u)))


def _image_suffix(data: bytes) -> str | None:
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return next((ext for magic, ext in _MAGIC.items() if data.startswith(magic)), None)


SIZE_LABEL = "size:"
SUMMARY_MAX = 6000  # a no-change task's findings in its issue comment


def size_label(size: TaskSize | str) -> str:
    """The label that carries a task size on an issue (``size:small``)."""
    return SIZE_LABEL + (size.value if isinstance(size, TaskSize) else size)


def size_from_labels(labels: tuple[str, ...]) -> TaskSize | None:
    """``size:<bug|small|medium|large>`` skips triage's size guess; anything else is ignored."""
    for label in labels:
        if label.lower().startswith(SIZE_LABEL):
            value = label[len(SIZE_LABEL) :].strip().lower()
            if value in {"bug", "small", "medium", "large"}:
                return TaskSize(value)
    return None


@dataclass
class PollResult:
    created: list[str] = field(default_factory=list)
    queued: list[str] = field(default_factory=list)  # tasks to start (new or resumed)
    commented: int = 0
    errors: list[str] = field(default_factory=list)


class Watcher:
    def __init__(
        self,
        db: Database,
        paths: FactoryPaths,
        client: IssueClient,
        *,
        label: str = "factory",
        dashboard_url: str | None = None,
        docker: Docker | None = None,
        on_queued: Callable[[str], object] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.db, self.paths, self.client = db, paths, client
        self.label = label
        self.dashboard_url = dashboard_url.rstrip("/") if dashboard_url else None
        self.docker = docker
        self.on_queued = on_queued
        self.log = log or (lambda _m: None)
        self.last_poll: str | None = None
        self.last_error: str | None = None

    # -- polling -----------------------------------------------------------------------

    def poll(self) -> PollResult:
        """One pass over every watched project. Raises GitHubError only when rate limited."""
        result = PollResult()
        with self.db.session() as s:
            projects = [
                (p.id, slug)
                for p in s.scalars(select(Project).where(Project.watched.is_(True)))
                if (slug := github_slug(p.remote))
            ]
        for project_id, repo in projects:
            try:
                self._poll_project(project_id, repo, result)
            except GitHubError as exc:
                result.errors.append(f"{repo}: {exc}")
                self.log(f"github: {repo}: {exc}")
                if exc.rate_limited:
                    self.last_error = str(exc)
                    raise
        self.last_poll = utcnow().isoformat(timespec="seconds")
        self.last_error = "; ".join(result.errors) or None
        for task_id in result.queued:
            if self.on_queued:
                self.on_queued(task_id)
        return result

    def poll_project(self, project_id: str) -> PollResult:
        """Poll one project now (an issue was just filed or labelled), even if it isn't
        watched yet; queues what it picks up like :meth:`poll`."""
        result = PollResult()
        with self.db.session() as s:
            project = s.get(Project, project_id)
            repo = github_slug(project.remote) if project else None
        if repo is None:
            result.errors.append(f"{project_id}: no GitHub remote")
            return result
        try:
            self._poll_project(project_id, repo, result)
        except GitHubError as exc:
            result.errors.append(f"{repo}: {exc}")
            self.log(f"github: {repo}: {exc}")
        for task_id in result.queued:
            if self.on_queued:
                self.on_queued(task_id)
        return result

    def run_forever(self, stop: threading.Event, interval_s: int) -> None:
        """Poll until ``stop`` is set; back off (doubling, ≤30 min) on rate limits."""
        delay = interval_s
        while not stop.is_set():
            try:
                self.poll()
                delay = interval_s
            except GitHubError:
                delay = min(delay * 2, MAX_BACKOFF_S)
            except Exception as exc:  # keep watching: one bad issue must not stop the loop
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.log(f"github watcher: {self.last_error}")
            stop.wait(delay)

    def _poll_project(self, project_id: str, repo: str, result: PollResult) -> None:
        issues = self.client.open_issues(repo, self.label)
        with self.db.session() as s:
            known = set(s.scalars(select(GitHubLink.issue_number).where(GitHubLink.repo == repo)))
            active = list(
                s.scalars(
                    select(GitHubLink.task_id)
                    .join(Task)
                    .where(
                        GitHubLink.repo == repo,
                        GitHubLink.closed_at.is_(None),
                        Task.project_id == project_id,
                    )
                )
            )
        for issue in issues:
            if issue.number not in known:
                self._pick_up(
                    project_id,
                    repo,
                    issue.number,
                    issue.title,
                    issue.body,
                    result,
                    size=size_from_labels(issue.labels),
                )
        open_numbers = {i.number for i in issues}
        for task_id in active:
            self._sync(task_id, repo, open_numbers, result)

    # -- new issues --------------------------------------------------------------------

    def _pick_up(
        self,
        project_id: str,
        repo: str,
        number: int,
        title: str,
        body: str,
        result: PollResult,
        *,
        size: TaskSize | None = None,
    ) -> None:
        text = f"{title}\n\n{body.strip()}\n\n(GitHub issue {repo}#{number})"
        try:
            with self.db.session() as s:
                project = s.get(Project, project_id)
                assert project is not None
                task = create_task(s, project, text, size=size, source=TaskSource.GITHUB)
                link = GitHubLink(task_id=task.id, repo=repo, issue_number=number)
                s.add(link)
                s.flush()
                link.last_event_id = self._max_event(s, task.id)
                task_id = task.id
        except IntegrityError:
            return  # another watcher took it (the link is unique per issue)
        result.created.append(task_id)
        saved = self._save_images(task_id, body)
        where = (
            f" Follow it on the factory's dashboard: {self.dashboard_url}/tasks/{task_id}"
            if self.dashboard_url
            else ""
        )
        note = f" {saved} image(s) attached for the agents." if saved else ""
        self._post(
            task_id,
            repo,
            number,
            f"🏭 Picked up as **{task_id}**.{where}{note}\n\n"
            "I'll comment here when I need your input, when the requirements are ready for "
            "your approval, and when there's a pull request.",
            result,
            mark_read=True,
        )
        result.queued.append(task_id)
        self.log(f"github: {repo}#{number} → {task_id}")

    # -- existing tasks ----------------------------------------------------------------

    def _sync(self, task_id: str, repo: str, open_numbers: set[int], result: PollResult) -> None:
        with self.db.session() as s:
            task = s.get(Task, task_id)
            assert task is not None and task.github_link is not None
            link = task.github_link
            number, status, started = link.issue_number, task.status, bool(task.stage_runs)
            after = link.last_event_id or 0
            events = [
                (e.id, e.type, dict(e.payload or {}))
                for e in s.scalars(
                    select(Event)
                    .where(Event.task_id == task_id, Event.id > after)
                    .order_by(Event.id)
                )
            ]
        # AC-3.6: the label removed (or the issue closed) before the task started
        if status == TaskStatus.QUEUED and not started and number not in open_numbers:
            with self.db.session() as s:
                task = s.get(Task, task_id)
                assert task is not None and task.github_link is not None
                cancel(s, task)
                s.flush()
                task.github_link.last_event_id = self._max_event(s, task_id)
                task.github_link.closed_at = utcnow()
            self._post(
                task_id,
                repo,
                number,
                f"🛑 Cancelled **{task_id}**: the `{self.label}` label was removed (or the issue "
                "was closed) before work started. Add the label again to start over.",
                result,
            )
            return
        for event_id, type_, payload in events:
            body = self._progress(task_id, type_, payload)
            if body:
                waiting = type_ in {"task.needs_input", "task.awaiting_approval"}
                self._post(task_id, repo, number, body, result, mark_read=waiting)
            with self.db.session() as s:
                seen = s.get(GitHubLink, task_id)
                assert seen is not None
                seen.last_event_id = event_id
        if status in {TaskStatus.NEEDS_INPUT, TaskStatus.AWAITING_APPROVAL}:
            self._read_replies(task_id, repo, number, result)
        elif status == TaskStatus.DONE:
            self._check_pr(task_id, repo, number, result)

    def _progress(self, task_id: str, type_: str, p: dict[str, object]) -> str | None:
        if type_ == "task.needs_input":
            raw = p.get("questions")
            qs = [str(q) for q in raw] if isinstance(raw, list) else []
            lines = "\n".join(f"{i}. {q}" for i, q in enumerate(qs, 1))
            return (
                f"❓ **{task_id}** needs your input ({p.get('stage', '?')}):\n\n{lines}\n\n"
                "Reply with a comment: your whole comment is the answer."
            )
        if type_ == "task.awaiting_approval":
            version = f" v{p['version']}" if p.get("version") else ""
            gaps = int(str(p.get("gaps") or 0))
            gap_note = (
                f"\n\nThe analysis also found {gaps} documentation gap(s); they're listed on "
                "the dashboard and in the PR."
                if gaps
                else ""
            )
            return (
                f"📋 Requirements{version} for **{task_id}** are ready for your review: "
                f"{p.get('summary') or 'see the dashboard'}{gap_note}\n\n"
                "Reply `/approve` to continue, or `/changes <what should change>`."
            )
        if type_ == "task.done":
            if p.get("kind") == "none":
                summary = str(p.get("summary") or "").strip()
                if len(summary) > SUMMARY_MAX:
                    summary = summary[: SUMMARY_MAX - 1].rsplit("\n", 1)[0] + "\n…"
                return (
                    f"✅ **{task_id}** finished without code changes: nothing needed changing, "
                    "so there is no pull request. What the agents found:\n\n"
                    f"{summary}\n\nClose this issue if that settles it, or reply and retry "
                    "with more detail."
                )
            if p.get("kind") == "pr":
                return f"✅ Done: draft pull request {p.get('url')}"
            return f"✅ Done: {p.get('url')}"
        if type_ == "task.failed":
            return (
                f"✖ **{task_id}** stopped: {p.get('error')}\n\n"
                f"Retry it from the dashboard or with `factory retry {task_id}`."
            )
        if type_ == "task.cancelled":
            return f"🛑 **{task_id}** was cancelled."
        return None

    def _read_replies(self, task_id: str, repo: str, number: int, result: PollResult) -> None:
        with self.db.session() as s:
            link = s.get(GitHubLink, task_id)
            assert link is not None
            after = link.last_comment_id
        for c in self.client.comments(repo, number, after):
            with self.db.session() as s:
                link = s.get(GitHubLink, task_id)
                assert link is not None
                link.last_comment_id = c.id
            if MARKER_RE.search(c.body):
                continue  # the factory's own comment
            if c.association not in TRUSTED:
                self.log(f"github: ignored a comment by {c.author} ({c.association}) on {task_id}")
                continue
            self._save_images(task_id, c.body)
            if self._act(task_id, c.body.strip()):
                result.queued.append(task_id)
                return  # one reply resumes the task; later ones wait for the next question

    def _act(self, task_id: str, text: str) -> bool:
        """Apply a reply. True if the task was re-queued."""
        first = text.split(maxsplit=1)
        command = first[0].lower() if first else ""
        rest = first[1].strip() if len(first) > 1 else ""
        try:
            with self.db.session() as s:
                task = s.get(Task, task_id)
                assert task is not None
                if task.status == TaskStatus.AWAITING_APPROVAL:
                    if command == "/approve":
                        approve(s, task, via="github")
                    elif command == "/changes":
                        request_changes(s, task, rest, via="github")
                    else:
                        return False  # discussion, not a decision
                elif task.status == TaskStatus.NEEDS_INPUT:
                    answer(s, task, text, via="github")
                else:
                    return False
                return str(task.status) == TaskStatus.QUEUED  # every reply that applies re-queues
        except TaskError as exc:
            self.log(f"github: {task_id}: {exc}")
            return False

    def _check_pr(self, task_id: str, repo: str, number: int, result: PollResult) -> None:
        with self.db.session() as s:
            task = s.get(Task, task_id)
            assert task is not None
            url = task.pr_url
        if not url or not url.startswith("https://"):
            self._close(task_id)  # delivered without a PR: nothing to wait for
            return
        state = self.client.pr_state(repo, url)
        if state not in {"MERGED", "CLOSED"}:
            return
        release_task(self.paths, task_id, self.docker)
        self._close(task_id)
        verb = "merged" if state == "MERGED" else "closed without merging"
        self._post(
            task_id,
            repo,
            number,
            f"🧹 The pull request was {verb}; removed the task's workspace and container.",
            result,
        )

    # -- helpers -----------------------------------------------------------------------

    def _close(self, task_id: str) -> None:
        with self.db.session() as s:
            link = s.get(GitHubLink, task_id)
            assert link is not None
            link.closed_at = utcnow()

    def _post(
        self,
        task_id: str,
        repo: str,
        number: int,
        body: str,
        result: PollResult,
        *,
        mark_read: bool = False,
    ) -> None:
        """Comment on the issue. With ``mark_read``, replies count from this comment on."""
        comment_id = self.client.comment(repo, number, f"{body}\n\n{marker(task_id)}")
        result.commented += 1
        if mark_read:
            with self.db.session() as s:
                link = s.get(GitHubLink, task_id)
                assert link is not None
                link.last_comment_id = comment_id

    def _save_images(self, task_id: str, text: str) -> int:
        folder = self.paths.tasks / task_id / "in" / ATTACHMENTS
        have = len(list(folder.iterdir())) if folder.is_dir() else 0
        saved = 0
        for url in image_urls(text)[: max(0, MAX_ATTACHMENTS - have)]:
            try:
                data = self.client.download(url)
            except GitHubError as exc:
                self.log(f"github: attachment skipped ({exc})")
                continue
            suffix = _image_suffix(data)
            if suffix is None:
                continue  # only images go to the agents
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"{have + saved + 1:02d}{suffix}"
            target.write_bytes(data)
            saved += 1
        return saved

    @staticmethod
    def _max_event(s: Session, task_id: str) -> int | None:
        return s.scalar(select(func.max(Event.id)).where(Event.task_id == task_id))
