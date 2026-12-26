"""Issue-first work (DESIGN §20).

For a project with a GitHub repo, every piece of work starts as a GitHub issue, so each
change has its discussion and history there:

- a *backlog* issue has no watch label: nothing happens until it is pulled in;
- *starting* an issue adds the label (and watches the project); the watcher turns it into a
  task, talks in its comments and reports the merge (M5, §22).

Runs on the host through ``gh``; the token never reaches a container.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from factory.core.config import TaskSize
from factory.core.models import GitHubLink, Project
from factory.core.projects import set_watched
from factory.git.repo import github_slug
from factory.github.client import IssueClient
from factory.github.watcher import size_label

TITLE_MAX = 100


class BacklogError(Exception):
    pass


@dataclass(frozen=True)
class Filed:
    repo: str
    number: int
    url: str
    title: str
    started: bool


def issue_first(project: Project) -> bool:
    """Work on this project starts from a GitHub issue (it has a GitHub remote)."""
    return github_slug(project.remote) is not None


def repo_of(project: Project) -> str:
    repo = github_slug(project.remote)
    if repo is None:
        raise BacklogError(
            f"{project.name} has no GitHub remote ({project.remote or 'none'}); "
            "issues need a GitHub repo"
        )
    return repo


def _clean(line: str) -> str:
    """A title from a Markdown line: no list marker, heading hashes, emphasis or code ticks."""
    line = line.strip().lstrip("#").strip()
    for marker in ("- ", "* ", "+ "):
        if line.startswith(marker):
            line = line[2:]
    if line[:1].isdigit() and line.split(" ", 1)[0].rstrip(".)").isdigit() and " " in line:
        line = line.split(" ", 1)[1]
    for token in ("**", "__", "`"):
        line = line.replace(token, "")
    return " ".join(line.split())


def split_text(text: str) -> tuple[str, str]:
    """``(title, body)`` from a task description: the first line is the title (shortened at a
    word if needed, then the whole text is the body); the rest is the body."""
    lines = text.strip().splitlines()
    if not lines or not lines[0].strip():
        raise BacklogError("describe the work")
    title = _clean(lines[0]) or "Untitled"
    rest = "\n".join(lines[1:]).strip()
    if len(title) > TITLE_MAX:
        title = title[: TITLE_MAX - 1].rsplit(" ", 1)[0] + "…"
        rest = text.strip()
    return title, rest


def file_issue(
    client: IssueClient,
    s: Session,
    project: Project,
    title: str,
    body: str,
    *,
    label: str,
    start: bool,
    size: TaskSize | None = None,
) -> Filed:
    """Open an issue; ``start`` adds the watch label and watches the project, otherwise the
    issue waits in the backlog. ``size`` becomes a ``size:<size>`` label."""
    repo = repo_of(project)
    if not title.strip():
        raise BacklogError("an issue needs a title")
    if size == TaskSize.ANALYSIS:
        raise BacklogError("analysis isn't issue work: use the project's Analyze action")
    labels = ([label] if start else []) + ([size_label(size)] if size else [])
    issue = client.create_issue(repo, title.strip(), body.strip(), tuple(labels))
    if start:
        set_watched(s, project.id, True)
    return Filed(repo, issue.number, issue.url, issue.title, start)


def start_issue(
    client: IssueClient, s: Session, project: Project, number: int, *, label: str
) -> None:
    """Pull a backlog issue in: label it and watch the project, so the watcher picks it up."""
    repo = repo_of(project)
    client.add_labels(repo, number, (label,))
    set_watched(s, project.id, True)


def task_for_issue(s: Session, repo: str, number: int) -> str | None:
    """The task the watcher made from this issue, if it has picked it up."""
    return s.scalar(
        select(GitHubLink.task_id).where(GitHubLink.repo == repo, GitHubLink.issue_number == number)
    )
