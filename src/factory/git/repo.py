"""Thin, typed wrapper over the ``git`` CLI."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


class GitError(Exception):
    pass


def git(*args: str, cwd: Path, check: bool = True, timeout: int = 300, strip: bool = True) -> str:
    """Run ``git`` and return stripped stdout. Raises GitError on failure when ``check``."""
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=None,
    )
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout.strip() if strip else proc.stdout


def toplevel(path: Path) -> Path:
    try:
        return Path(git("rev-parse", "--show-toplevel", cwd=path))
    except (GitError, FileNotFoundError, NotADirectoryError) as exc:
        raise GitError(f"{path} is not inside a git repository") from exc


def remote_url(repo: Path, name: str = "origin") -> str | None:
    """The configured URL, as written (``git remote get-url`` would apply insteadOf rewrites)."""
    url = git("config", "--get", f"remote.{name}.url", cwd=repo, check=False)
    return url or None


def default_branch(repo: Path) -> str:
    """The repo's main line, never just the branch that happens to be checked out:
    origin/HEAD if known, else origin's main/master, else a local main/master, else the
    current branch (a repo whose only branch is e.g. ``trunk``), else 'main'.

    origin/HEAD is unset in a repo that was ``git init``-ed and pushed rather than cloned;
    taking the current branch there made a feature branch the base of every task."""
    ref = git("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", cwd=repo, check=False)
    if ref:
        return ref.removeprefix("refs/remotes/origin/")
    for name in ("main", "master"):
        if _has_ref(repo, f"refs/remotes/origin/{name}"):
            return name
    for name in ("main", "master"):
        if _has_ref(repo, f"refs/heads/{name}"):
            return name
    current = git("branch", "--show-current", cwd=repo, check=False)
    return current or "main"


def _has_ref(repo: Path, ref: str) -> bool:
    return bool(git("rev-parse", "--verify", "--quiet", ref, cwd=repo, check=False))


_GITHUB_RE = re.compile(r"github\.com[:/](?P<owner>[\w.-]+)/(?P<repo>[\w.-]+?)(?:\.git)?/?$")


def github_slug(url: str | None) -> str | None:
    """'owner/repo' for a GitHub remote URL (https or ssh), else None."""
    if not url:
        return None
    m = _GITHUB_RE.search(url.strip())
    return f"{m['owner']}/{m['repo']}" if m else None


# Build output agents create while running tests. Ignored locally in each task clone
# (.git/info/exclude is never committed), so it can't end up in a factory commit.
LOCAL_EXCLUDES = [
    "__pycache__/",
    "*.pyc",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".coverage",
    "htmlcov/",
    ".venv/",
    "venv/",
    "node_modules/",
    ".next/",
    "dist/",
    "build/",
    "target/",
    ".DS_Store",
    ".claude/checkpoints/",
]


@dataclass
class Workspace:
    """An isolated clone used by one task (design §9, ADR-1)."""

    path: Path

    def head(self) -> str:
        return git("rev-parse", "HEAD", cwd=self.path)

    def is_dirty(self) -> bool:
        return bool(git("status", "--porcelain", cwd=self.path))

    def changed_files(self) -> list[str]:
        out = git("status", "--porcelain", "--untracked-files=all", cwd=self.path, strip=False)
        return [line[3:] for line in out.splitlines() if line.strip()]

    def commit_all(self, message: str) -> str | None:
        """Stage and commit everything. Returns the new commit SHA, or None if nothing changed."""
        if not self.is_dirty():
            return None
        git("add", "-A", cwd=self.path)
        git("commit", "--quiet", "--no-verify", "-m", message, cwd=self.path)
        return self.head()

    def revert_changes(self) -> None:
        """Discard uncommitted changes, including untracked files."""
        git("reset", "--hard", "--quiet", cwd=self.path)
        git("clean", "-fdq", cwd=self.path)

    def read_at(self, rev: str, rel: str) -> str | None:
        """A file's content at ``rev``, or None if it doesn't exist there."""
        try:
            return git("show", f"{rev}:{rel}", cwd=self.path, strip=False)
        except GitError:
            return None

    def revert_paths(self, rels: list[str]) -> None:
        """Discard uncommitted changes to just these paths (tracked or untracked)."""
        for rel in rels:
            if git("ls-files", "--", rel, cwd=self.path):
                git("checkout", "HEAD", "--", rel, cwd=self.path)
            else:
                target = self.path / rel
                if target.is_file() or target.is_symlink():
                    target.unlink()

    def reset_to(self, sha: str) -> None:
        git("reset", "--hard", "--quiet", sha, cwd=self.path)
        git("clean", "-fdq", cwd=self.path)

    def restore_to(self, sha: str, message: str) -> str | None:
        """Make the tree match ``sha`` with a *new* commit, so history only moves forward
        and an already-pushed branch never needs a force-push. Returns the commit or None."""
        self.revert_changes()
        git("read-tree", "-u", "--reset", sha, cwd=self.path)
        return self.commit_all(message)

    def diff(self, base: str, max_chars: int = 60_000) -> str:
        text = git("diff", f"{base}...HEAD", cwd=self.path, check=False)
        if len(text) > max_chars:
            return text[:max_chars] + f"\n… (diff truncated, {len(text)} chars total)"
        return text

    def diff_stat(self, base: str) -> str:
        return git("diff", "--stat", f"{base}...HEAD", cwd=self.path, check=False)

    def current_branch(self) -> str:
        return git("branch", "--show-current", cwd=self.path)


SF_DATALESS = 0x40000000  # macOS: the file's content lives only in iCloud (sys/stat.h)


def cloud_only_files(repo: Path, limit: int = 3) -> list[Path]:
    """Git files of ``repo`` that iCloud ("Optimize Mac Storage") moved off this Mac.

    Reading one makes git wait for iCloud to download it, which can hang the clone. Only the
    file flags are read here, which never triggers a download."""
    found: list[Path] = []
    stack = [repo / ".git"]
    while stack and len(found) < limit:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if getattr(st, "st_flags", 0) & SF_DATALESS:
                found.append(Path(e.path))
                if len(found) >= limit:
                    break
            elif e.is_dir(follow_symlinks=False):
                stack.append(Path(e.path))
    return found


def create_workspace(
    project_path: Path,
    dest: Path,
    branch: str,
    default: str,
    github_url: str | None,
) -> tuple[Workspace, str]:
    """Clone ``project_path`` into ``dest`` and create ``branch``.

    The branch starts from the GitHub default branch when reachable (so a dirty or
    stale local checkout doesn't leak in), else from the local default branch.
    Returns the workspace and the base ref the branch was created from.
    The user's own repository is never modified.
    """
    if dest.exists() and (dest / ".git").exists():
        if _has_commit(dest):
            ws = Workspace(dest)
            return ws, _base_ref(ws, default)
        # an unfinished clone from an earlier attempt (e.g. one that timed out): it has no
        # commits, so nothing can be lost by starting over
        shutil.rmtree(dest)
    offline = cloud_only_files(project_path)
    if offline:
        raise GitError(
            f"{project_path} is stored in iCloud and some of its git files are not on this Mac "
            f"(e.g. {offline[0].relative_to(project_path)}), so copying it would hang. In Finder, "
            "right-click the folder → Keep Downloaded (or move the repo out of iCloud Drive), "
            "then retry."
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        return _clone(project_path, dest, branch, default, github_url)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)  # never leave a half-made workspace behind
        raise


def _has_commit(path: Path) -> bool:
    return (
        subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "HEAD"],
            cwd=path,
            capture_output=True,
            timeout=30,
            check=False,
        ).returncode
        == 0
    )


def _clone(
    project_path: Path, dest: Path, branch: str, default: str, github_url: str | None
) -> tuple[Workspace, str]:
    git(
        "clone",
        "--quiet",
        "--local",
        "--no-checkout",
        str(project_path),
        str(dest),
        cwd=dest.parent,
    )
    # Keep the local clone source reachable as 'local'; 'origin' becomes GitHub when known.
    git("remote", "rename", "origin", "local", cwd=dest)
    base = f"local/{default}"
    if github_url:
        git("remote", "add", "origin", github_url, cwd=dest)
        fetched = subprocess.run(
            ["git", "fetch", "--quiet", "origin", default],
            cwd=dest,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if fetched.returncode == 0:
            base = f"origin/{default}"
    git("checkout", "--quiet", "-b", branch, base, cwd=dest)
    git("config", "factory.base", base, cwd=dest)
    exclude = dest / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a", encoding="utf-8") as fh:
        fh.write("\n# added by my-factory\n" + "\n".join(LOCAL_EXCLUDES) + "\n")
    return Workspace(dest), base


def base_ref(ws: Workspace, default: str) -> str:
    """The ref the task branch was created from (``origin/main`` or ``local/main``)."""
    stored = git("config", "--get", "factory.base", cwd=ws.path, check=False)
    return stored or f"local/{default}"


_base_ref = base_ref


def update_local_branch(repo: Path, branch: str, timeout: int = 60) -> int:
    """Fast-forward the user's local ``branch`` to ``origin/<branch>``; returns how many
    commits it moved (0: already up to date). Raises GitError, changing nothing, when it can't.

    Only ever a fast-forward: no merge, no rebase, no force. When ``branch`` isn't checked out
    only its ref moves (``fetch origin b:b``), so the working tree and current branch stay as
    they are; when it is, it must have no uncommitted changes to tracked files."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, timeout=timeout, env=env
        )

    if not _has_ref(repo, f"refs/heads/{branch}"):
        raise GitError(f"there is no local branch {branch!r} in {repo}")
    before = git("rev-parse", f"refs/heads/{branch}", cwd=repo)
    checked_out = git("branch", "--show-current", cwd=repo, check=False) == branch
    if checked_out and git("status", "--porcelain", "--untracked-files=no", cwd=repo, check=False):
        raise GitError(
            f"{branch} is checked out in {repo} and has uncommitted changes: commit or "
            "stash them, then update again (nothing was changed)"
        )
    fetched = run("fetch", "--quiet", "--no-tags", "origin", branch)
    if fetched.returncode != 0:
        err = (fetched.stderr or fetched.stdout).strip()
        raise GitError(f"couldn't fetch {branch} from origin: {err or 'git failed'}")
    remote = git("rev-parse", "FETCH_HEAD", cwd=repo)
    if run("merge-base", "--is-ancestor", before, remote).returncode != 0:
        raise GitError(
            f"your local {branch} has commits GitHub's {branch} doesn't (they have diverged), "
            f"so it can't simply move forward. Nothing was changed: merge or rebase {branch} "
            "yourself."
        )
    if remote == before:
        return 0
    if checked_out:
        moved = run("merge", "--ff-only", remote)  # updates the working tree too
    else:
        moved = run("update-ref", f"refs/heads/{branch}", remote, before)  # only if unchanged
    if moved.returncode != 0:
        err = (moved.stderr or moved.stdout).strip()
        raise GitError(f"couldn't move {branch} forward: {err or 'git failed'}")
    after = git("rev-parse", f"refs/heads/{branch}", cwd=repo)
    if after == before:
        return 0
    return int(git("rev-list", "--count", f"{before}..{after}", cwd=repo))
