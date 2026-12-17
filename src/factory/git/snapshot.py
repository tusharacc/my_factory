"""A read-only view of a project's default branch (design §19.2, ADR-16).

Chat and on-demand helpers (Archify) read the code from here, never from the user's checkout
(uncommitted edits stay out, nothing in it can change) or a task workspace. The snapshot is a
local clone under ``~/.factory/chat/<project>/repo``, moved to the branch's newest commit before
each use; inside containers it is mounted read-only.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from factory.core.paths import FactoryPaths
from factory.git.repo import GitError, cloud_only_files, git


@dataclass(frozen=True)
class Snapshot:
    path: Path
    branch: str
    commit: str

    @property
    def short(self) -> str:
        return self.commit[:12]


def snapshot_dir(paths: FactoryPaths, project_id: str) -> Path:
    return paths.home / "chat" / project_id / "repo"


@contextmanager
def _locked(paths: FactoryPaths, project_id: str) -> Iterator[None]:
    lock_dir = paths.home / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / f"snapshot-{project_id}.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)  # updates take seconds; wait instead of failing
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def refresh(paths: FactoryPaths, project_id: str, repo: Path, branch: str) -> Snapshot:
    """Bring the snapshot to the newest commit of ``branch`` in ``repo`` and return it."""
    dest = snapshot_dir(paths, project_id)
    with _locked(paths, project_id):
        if not (dest / ".git").is_dir():
            offline = cloud_only_files(repo)
            if offline:
                raise GitError(
                    f"{repo} is stored in iCloud and some of its git files are not on this Mac "
                    f"(e.g. {offline[0].relative_to(repo)}). In Finder, right-click the folder → "
                    "Keep Downloaded (or move the repo out of iCloud Drive), then retry."
                )
            shutil.rmtree(dest, ignore_errors=True)
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                git(
                    "clone",
                    "--quiet",
                    "--local",
                    "--no-checkout",
                    str(repo),
                    str(dest),
                    cwd=dest.parent,
                )
            except BaseException:
                shutil.rmtree(dest, ignore_errors=True)
                raise
        remote = f"refs/remotes/origin/{branch}"
        try:
            git("fetch", "--quiet", "--force", "origin", f"+refs/heads/{branch}:{remote}", cwd=dest)
        except GitError as exc:
            raise GitError(f"branch {branch!r} not found in {repo}: {exc}") from exc
        commit = git("rev-parse", remote, cwd=dest)
        # always (cheap: unchanged files are only stat'ed): a fresh --no-checkout clone has an
        # empty index, and a reader on the host may have changed tracked files
        git("checkout", "--quiet", "--force", "--detach", commit, cwd=dest)
        git("clean", "-fdxq", cwd=dest)  # nothing written by an earlier reader survives
        return Snapshot(dest, branch, commit)


def behind_remote(snap: Snapshot, url: str, timeout: int = 20) -> int | None:
    """How many commits ``url``'s copy of the snapshot's branch has that the snapshot lacks.

    Checked when the chat answers (no polling): GitHub's branch is fetched into the snapshot
    (``refs/remotes/github/<branch>``), never into the user's checkout. None when it can't be
    told: offline, no access, a timeout. Never prompts for credentials."""
    ref = f"refs/remotes/github/{snap.branch}"
    try:
        fetched = subprocess.run(
            ["git", "fetch", "--quiet", "--no-tags", url, f"+refs/heads/{snap.branch}:{ref}"],
            cwd=snap.path,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if fetched.returncode != 0:
        return None
    out = git("rev-list", "--count", f"{snap.commit}..{ref}", cwd=snap.path, check=False)
    return int(out) if out.isdigit() else None


def remove(paths: FactoryPaths, project_id: str) -> None:
    shutil.rmtree(snapshot_dir(paths, project_id).parent, ignore_errors=True)
