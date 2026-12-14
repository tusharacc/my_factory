"""Project registry (US-5)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from factory.core.ids import slugify
from factory.core.models import Chat, Project, TaskStatus
from factory.git.repo import GitError, default_branch, git, github_slug, remote_url, toplevel

_STACK_MARKERS = {
    "node": ("package.json",),
    "python": ("pyproject.toml", "requirements.txt", "setup.py"),
    "go": ("go.mod",),
    "rust": ("Cargo.toml",),
    "java": ("pom.xml", "build.gradle", "build.gradle.kts"),
}


class ProjectError(Exception):
    pass


_EXTENSIONS = {
    ".py": "python",
    ".js": "node",
    ".mjs": "node",
    ".ts": "node",
    ".tsx": "node",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "java",
}


def detect_stack(repo: Path) -> list[str]:
    """Languages from manifest files; without any, the most common tracked source extension."""
    found = [
        name for name, files in _STACK_MARKERS.items() if any((repo / f).exists() for f in files)
    ]
    if found:
        return found
    try:
        tracked = git("ls-files", cwd=repo).splitlines()
    except (GitError, OSError):
        tracked = [str(p.relative_to(repo)) for p in repo.rglob("*") if p.is_file()][:5000]
    counts: dict[str, int] = {}
    for f in tracked:
        lang = _EXTENSIONS.get(Path(f).suffix)
        if lang:
            counts[lang] = counts.get(lang, 0) + 1
    return [max(counts, key=lambda k: counts[k])] if counts else []


def project_id_for(repo: Path) -> str:
    digest = hashlib.sha1(str(repo).encode()).hexdigest()[:6]
    return f"{slugify(repo.name, 30)}-{digest}"


def find_by_path(session: Session, path: Path) -> Project | None:
    try:
        repo = toplevel(path.expanduser().resolve())
    except Exception:
        return None
    return session.scalar(select(Project).where(Project.path == str(repo)))


def get_project(session: Session, ref: str) -> Project:
    """Look a project up by id, name or path."""
    p = session.get(Project, ref)
    if p:
        return p
    by_name = session.scalars(select(Project).where(Project.name == ref)).all()
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        raise ProjectError(f"several projects are named {ref!r}; use the id")
    by_path = find_by_path(session, Path(ref))
    if by_path:
        return by_path
    raise ProjectError(f"unknown project {ref!r} (see `factory projects`)")


def register(session: Session, path: Path, *, watched: bool = False) -> tuple[Project, bool]:
    """Register the repo containing ``path``. Returns (project, created).

    Re-registering refreshes remote/branch/stack and can turn watching on. Watching GitHub
    issues is opt-in (``factory watch``): the watcher comments on the repo's issues.
    """
    try:
        repo = toplevel(path.expanduser().resolve())
    except Exception as exc:
        raise ProjectError(str(exc)) from exc
    remote = remote_url(repo)
    existing = session.scalar(select(Project).where(Project.path == str(repo)))
    stack = {"languages": detect_stack(repo)}
    if existing:
        existing.remote = remote
        existing.default_branch = default_branch(repo)
        existing.stack = stack
        existing.watched = existing.watched or watched
        return existing, False
    project = Project(
        id=project_id_for(repo),
        name=repo.name,
        path=str(repo),
        remote=remote,
        default_branch=default_branch(repo),
        watched=watched,
        stack=stack,
    )
    session.add(project)
    session.flush()
    return project, True


# A task in one of these states is still being worked on: cancel it before removing.
ACTIVE = frozenset(
    {
        TaskStatus.QUEUED,
        TaskStatus.PREPARING,
        TaskStatus.RUNNING,
        TaskStatus.NEEDS_INPUT,
        TaskStatus.AWAITING_APPROVAL,
        TaskStatus.DELIVERING,
    }
)


def unregister(session: Session, ref: str, *, purge: bool = False) -> Project:
    """Stop tracking a project. Without ``purge``, a project with task history is kept
    (unwatched); with it, the project and its tasks, chats and history are deleted. Its
    repository, branches and pull requests are never touched. The caller removes the files
    (``pipeline.actions.forget_files``) once this has been committed."""
    project = get_project(session, ref)
    if project.tasks and not purge:
        project.watched = False  # keep history: stop watching instead of deleting
        return project
    active = [t.id for t in project.tasks if t.status in ACTIVE]
    if active:
        raise ProjectError(
            f"{project.name} has tasks in progress ({', '.join(active)}): "
            "cancel them first, then remove it"
        )
    for task in list(project.tasks):
        session.delete(task)  # stage runs, questions, events, GitHub links go with it
    for chat in session.scalars(select(Chat).where(Chat.project_id == project.id)):
        session.delete(chat)
    session.flush()
    session.delete(project)
    return project


def list_projects(session: Session) -> list[Project]:
    return list(session.scalars(select(Project).order_by(Project.name)))


def set_watched(session: Session, ref: str, on: bool) -> Project:
    """Turn the GitHub issue watcher on/off for a project (AC-3.1). Needs a GitHub remote."""
    project = get_project(session, ref)
    if on and not github_slug(project.remote):
        raise ProjectError(
            f"{project.name} has no GitHub remote ({project.remote or 'none'}); "
            "only GitHub repos can be watched"
        )
    project.watched = on
    return project
