"""Host-side delivery: merge the task branch into the default branch, install, push (§22, ADR-21).

Personal projects use GitHub as storage, not as a review gate, so a finished task is merged
straight into the default branch:

1. **merge** in the task's workspace: ``git merge --no-ff`` of the task branch into the latest
   default branch (``origin/<main>``, or the local repository's without a GitHub remote). A
   conflict stops delivery with nothing changed and raises :class:`MergeConflict`: the engine
   then merges the default branch into the task branch (:func:`start_merge`), lets an agent
   resolve it, and delivers again;
2. **sync** the user's checkout: fast-forward it to the merge, but only when it is on the default
   branch with no uncommitted changes to tracked files; otherwise it is left alone and a note
   says so;
3. **install**: the project's ``commands.install`` runs in the synced checkout. If it fails, the
   checkout is moved back to where it was and nothing is pushed;
4. **push** the default branch to GitHub (one retry after merging what arrived meanwhile). The
   merge commit says ``Closes #n``, so GitHub closes the issue.

Only this module pushes. Containers never receive GitHub credentials, and nothing is ever
force-pushed.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from factory.git.repo import GitError, Workspace, git

INSTALL_TAIL = 40  # lines of a failed install's output quoted in the error


class DeliveryError(Exception):
    pass


class MergeConflict(DeliveryError):
    """The default branch moved since the task started and changed the same lines."""

    def __init__(self, message: str, files: list[str], target: str) -> None:
        super().__init__(message)
        self.files = files
        self.target = target  # the remote-tracking ref the task branch conflicts with


@dataclass
class DeliveryResult:
    # "merged": in the default branch and pushed to GitHub; "local": merged into the local
    # default branch (no GitHub remote); "branch": no GitHub remote and the checkout couldn't
    # be synced, so the task branch was left in the local repository; "none": no commits
    kind: str
    url: str = ""  # commit URL, a description of where the work is, or ""
    commit: str | None = None
    synced: bool = False
    installed: bool | None = None  # None: no install command, or the install was skipped
    notes: list[str] = field(default_factory=list)


def deliver(
    ws: Workspace,
    *,
    branch: str,
    default_branch: str,
    branch_prefix: str,
    project_path: Path,
    github_repo: str | None,
    message: str,
    install: str | None = None,
    install_timeout: int = 900,
    install_log: Path | None = None,
    base: str | None = None,
) -> DeliveryResult:
    """Merge ``branch`` into ``default_branch``, sync the checkout, install, then push."""
    if branch == default_branch or not branch.startswith(branch_prefix):
        raise DeliveryError(
            f"refusing to deliver branch {branch!r}: only {branch_prefix}* branches are merged"
        )
    if base is not None and commits_ahead(ws, base) == 0:
        return DeliveryResult("none")
    remote = "origin" if github_repo else "local"
    target = _fetch(ws, remote, default_branch)
    sha = _merge(ws, branch, default_branch, target, message)
    try:
        return _finish(
            ws,
            sha=sha,
            branch=branch,
            default_branch=default_branch,
            project_path=project_path,
            github_repo=github_repo,
            message=message,
            install=install,
            install_timeout=install_timeout,
            install_log=install_log,
        )
    except BaseException:
        # a retry continues on the task branch, not on the unpushed merge
        git("checkout", "--quiet", branch, cwd=ws.path, check=False)
        raise


def _finish(
    ws: Workspace,
    *,
    sha: str,
    branch: str,
    default_branch: str,
    project_path: Path,
    github_repo: str | None,
    message: str,
    install: str | None,
    install_timeout: int,
    install_log: Path | None,
) -> DeliveryResult:
    """Sync, install and push the merge ``sha`` (steps 2-4)."""
    result = DeliveryResult("merged" if github_repo else "local", commit=sha)

    previous: str | None = None
    try:
        previous = sync_checkout(project_path, default_branch, ws.path, sha)
        result.synced = True
    except GitError as exc:
        result.notes.append(f"Your checkout wasn't updated: {exc}")

    if install:
        if result.synced:
            ok, tail = run_install(install, project_path, install_timeout, install_log)
            if not ok:
                assert previous is not None
                rolled_back = _roll_back(project_path, sha, previous)
                where = (
                    "your checkout was put back where it was"
                    if rolled_back
                    else "your checkout couldn't be put back (it changed meanwhile)"
                )
                raise DeliveryError(
                    f"install failed: `{install}`; {where}, nothing was pushed, and the task "
                    f"branch {branch} is kept for a retry.\n\n{tail}"
                )
            result.installed = True
        else:
            result.notes.append(f"`{install}` didn't run: pull and install yourself.")

    if github_repo:
        try:
            sha = _push(ws, default_branch, branch, message)
        except MergeConflict:
            if previous is not None:
                # the unpushed merge would block the next sync: undo it (and its install)
                _roll_back(project_path, sha, previous)
            raise
        result.commit = sha
        result.url = f"https://github.com/{github_repo}/commit/{sha}"
        if result.synced and git("rev-parse", "HEAD", cwd=project_path) != sha:
            # the push merged commits that arrived meanwhile: bring the checkout along
            try:
                sync_checkout(project_path, default_branch, ws.path, sha)
            except GitError as exc:
                result.notes.append(f"Your checkout is behind GitHub: {exc}")
        return result
    if result.synced:
        result.url = f"local {default_branch} {sha[:7]}"
        return result
    # no GitHub and the checkout couldn't take the merge: leave the branch where the user is
    try:
        git("push", "--quiet", "local", f"{branch}:{branch}", cwd=ws.path)
    except GitError as exc:
        raise DeliveryError(_explain_push(exc, branch)) from exc
    result.kind = "branch"
    result.url = f"local branch {branch}"
    result.notes.append(f"Merge {branch} into {default_branch} yourself.")
    return result


# ---------------------------------------------------------------------------- steps


def _fetch(ws: Workspace, remote: str, branch: str) -> str:
    proc = subprocess.run(
        ["git", "fetch", "--quiet", "--no-tags", remote, branch],
        cwd=ws.path,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if proc.returncode != 0:
        where = "GitHub" if remote == "origin" else "your repository"
        raise DeliveryError(
            f"couldn't fetch {branch} from {where}: {(proc.stderr or proc.stdout).strip()}"
        )
    return f"{remote}/{branch}"


def _merge(ws: Workspace, branch: str, default: str, target: str, message: str) -> str:
    """Merge ``branch`` into ``default`` (reset to ``target``) in the workspace."""
    git("checkout", "--quiet", "-B", default, target, cwd=ws.path)
    proc = subprocess.run(
        ["git", "merge", "--no-ff", "--no-verify", "--quiet", "-m", message, branch],
        cwd=ws.path,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode != 0:
        conflicts = git("diff", "--name-only", "--diff-filter=U", cwd=ws.path, check=False)
        git("merge", "--abort", cwd=ws.path, check=False)
        git("checkout", "--quiet", branch, cwd=ws.path, check=False)
        if conflicts:
            files = conflicts.split()
            raise MergeConflict(
                f"{branch} conflicts with {default} ({', '.join(files)}): someone changed the "
                "same lines since the task started. Nothing was merged or pushed.",
                files,
                target,
            )
        raise DeliveryError(f"merging {branch} failed: {(proc.stderr or proc.stdout).strip()}")
    return git("rev-parse", "HEAD", cwd=ws.path)


def start_merge(ws: Workspace, target: str) -> list[str]:
    """Merge ``target`` into the task branch (checked out in ``ws``) without committing.

    Clean files are staged; conflicting ones are left with conflict markers for an agent to
    resolve. The merge stays in progress (``MERGE_HEAD``), so committing everything afterwards
    concludes it as an ordinary merge commit: history only moves forward. Returns
    ``git status`` lines of the conflicting paths (``UU file``, ``DU file``, ...)."""
    git("merge", "--abort", cwd=ws.path, check=False)  # a stale one from an interrupted run
    subprocess.run(
        ["git", "merge", "--no-commit", "--no-ff", "--no-verify", "--quiet", target],
        cwd=ws.path,
        capture_output=True,
        text=True,
        timeout=300,
    )
    status = git("status", "--porcelain", cwd=ws.path, check=False, strip=False)
    return [ln for ln in status.splitlines() if ln[:2] in _UNMERGED]


_UNMERGED = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
_MARKERS = ("<<<<<<< ", ">>>>>>> ")


def leftover_markers(ws: Workspace, paths: list[str]) -> list[str]:
    """Of ``paths``, those that still contain conflict markers."""
    left = []
    for rel in paths:
        f = ws.path / rel
        if not f.is_file():
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        if any(ln.startswith(_MARKERS) for ln in text.splitlines()):
            left.append(rel)
    return left


def sync_checkout(repo: Path, branch: str, source: Path, sha: str) -> str:
    """Fast-forward the user's ``branch`` to ``sha`` (fetched from ``source``). Returns the
    commit it was at. Raises GitError, changing nothing, unless ``branch`` is checked out with
    no uncommitted changes to tracked files and ``sha`` contains it."""
    current = git("branch", "--show-current", cwd=repo, check=False)
    if current != branch:
        raise GitError(f"it is on {current or 'a detached HEAD'!s}, not {branch}")
    if git("status", "--porcelain", "--untracked-files=no", cwd=repo, check=False):
        raise GitError("it has uncommitted changes")
    before = git("rev-parse", "HEAD", cwd=repo)
    git("fetch", "--quiet", "--no-tags", str(source), sha, cwd=repo)
    ahead = subprocess.run(
        ["git", "merge-base", "--is-ancestor", before, sha], cwd=repo, capture_output=True
    )
    if ahead.returncode != 0:
        raise GitError(f"its {branch} has commits the merge doesn't include")
    git("merge", "--ff-only", "--quiet", sha, cwd=repo)
    return before


def _roll_back(repo: Path, sha: str, previous: str) -> bool:
    """Undo the fast-forward, keeping any local changes (``reset --keep``)."""
    if git("rev-parse", "HEAD", cwd=repo, check=False) != sha:
        return False
    return (
        subprocess.run(
            ["git", "reset", "--quiet", "--keep", previous], cwd=repo, capture_output=True
        ).returncode
        == 0
    )


def run_install(command: str, cwd: Path, timeout: int, log: Path | None) -> tuple[bool, str]:
    """Run the project's install command in ``cwd``. Returns (ok, the end of its output)."""
    try:
        proc = subprocess.run(
            ["/bin/bash", "-c", command],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        output, ok = proc.stdout + proc.stderr, proc.returncode == 0
        status = f"exit {proc.returncode}"
    except subprocess.TimeoutExpired as exc:
        output = _text(exc.stdout) + _text(exc.stderr)
        ok, status = False, f"timed out after {timeout}s"
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"$ {command}\n{output}\n[{status}]\n", encoding="utf-8")
    tail = "\n".join(output.rstrip().splitlines()[-INSTALL_TAIL:])
    return ok, f"[{status}]\n```\n{tail}\n```" if tail else f"[{status}]"


def _text(data: bytes | str | None) -> str:
    if data is None:
        return ""
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else data


def _push(ws: Workspace, default: str, branch: str, message: str) -> str:
    """Push ``default`` to GitHub. When GitHub moved meanwhile, merge it in and retry once."""
    for attempt in (1, 2):
        proc = subprocess.run(
            ["git", "push", "--quiet", "origin", f"{default}:{default}"],
            cwd=ws.path,
            capture_output=True,
            text=True,
            timeout=300,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if proc.returncode == 0:
            return git("rev-parse", "HEAD", cwd=ws.path)
        err = (proc.stderr or proc.stdout).strip()
        rejected = "non-fast-forward" in err or "rejected" in err or "fetch first" in err
        if attempt == 2 or not rejected:
            raise DeliveryError(
                f"pushing {default} to GitHub failed: {err}. The merge is in your checkout "
                "if it was updated; push it yourself."
            )
        target = _fetch(ws, "origin", default)
        merged = subprocess.run(
            ["git", "merge", "--no-verify", "--quiet", "--no-edit", target],
            cwd=ws.path,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if merged.returncode != 0:
            conflicts = git("diff", "--name-only", "--diff-filter=U", cwd=ws.path, check=False)
            git("merge", "--abort", cwd=ws.path, check=False)
            raise MergeConflict(
                f"{default} changed on GitHub while delivering and conflicts with {branch}. "
                "Nothing was pushed.",
                conflicts.split(),
                target,
            )
    raise AssertionError("unreachable")


def commits_ahead(ws: Workspace, base: str) -> int | None:
    """Commits on HEAD that ``base`` lacks; None when ``base`` can't be resolved."""
    out = git("rev-list", "--count", f"{base}..HEAD", cwd=ws.path, check=False)
    return int(out) if out.strip().isdigit() else None


def _explain_push(exc: GitError, branch: str) -> str:
    msg = str(exc)
    if "non-fast-forward" in msg or "rejected" in msg:
        return (
            f"{msg}\nThe branch {branch} was rewritten (e.g. by `factory retry --from`). "
            "The factory never force-pushes: delete the old branch, then retry."
        )
    return msg
