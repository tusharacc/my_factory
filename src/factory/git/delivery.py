"""Host-side delivery: push the task branch and open a draft PR (design §9, AC-11.2/11.3).

Only this module talks to GitHub. Containers never receive GitHub credentials.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from factory.git.repo import GitError, Workspace, git


class DeliveryError(Exception):
    pass


@dataclass
class DeliveryResult:
    url: str  # PR URL, a description of the local branch, or "" when nothing changed
    kind: str  # "pr" | "local" | "none" (no commits: nothing to push or review)


class GitHubClient(Protocol):
    def find_pr(self, repo: str, branch: str) -> str | None: ...
    def create_draft_pr(self, repo: str, head: str, base: str, title: str, body: str) -> str: ...
    def update_pr(self, repo: str, url: str, title: str, body: str) -> None: ...


class GhCli:
    """GitHubClient backed by the authenticated ``gh`` CLI."""

    def _gh(self, *args: str) -> str:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise DeliveryError(
                f"gh {args[0]} {args[1] if len(args) > 1 else ''} failed: {proc.stderr.strip()}"
            )
        return proc.stdout.strip()

    def find_pr(self, repo: str, branch: str) -> str | None:
        out = self._gh(
            "pr",
            "list",
            "--repo",
            repo,
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "url",
            "--limit",
            "1",
        )
        items = json.loads(out or "[]")
        return items[0]["url"] if items else None

    def create_draft_pr(self, repo: str, head: str, base: str, title: str, body: str) -> str:
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(body)
            body_file = f.name
        try:
            return self._gh(
                "pr",
                "create",
                "--repo",
                repo,
                "--draft",
                "--head",
                head,
                "--base",
                base,
                "--title",
                title,
                "--body-file",
                body_file,
            )
        finally:
            Path(body_file).unlink(missing_ok=True)

    def update_pr(self, repo: str, url: str, title: str, body: str) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(body)
            body_file = f.name
        try:
            self._gh("pr", "edit", url, "--repo", repo, "--title", title, "--body-file", body_file)
        finally:
            Path(body_file).unlink(missing_ok=True)


def deliver(
    ws: Workspace,
    *,
    branch: str,
    default_branch: str,
    branch_prefix: str,
    github_repo: str | None,
    title: str,
    body: str,
    github: GitHubClient,
    base: str | None = None,
) -> DeliveryResult:
    """Push ``branch`` and open/update a draft PR, or hand the branch to the local repo.

    A branch with no commits beyond ``base`` (the task found nothing to change, e.g. a
    check that passed) is neither pushed nor proposed: GitHub refuses a PR without commits.
    """
    if branch == default_branch or not branch.startswith(branch_prefix):
        raise DeliveryError(
            f"refusing to deliver branch {branch!r}: only {branch_prefix}* "
            f"branches are pushed, never {default_branch!r}"
        )
    if base is not None and commits_ahead(ws, base) == 0:
        return DeliveryResult("", "none")
    if github_repo:
        if base is not None and base.startswith("local/") and not _on_remote(ws, default_branch):
            # The task started from a branch GitHub doesn't have: pushing would publish its
            # unpushed commits, and GitHub can't open a PR against it.
            raise DeliveryError(
                f"the base branch {default_branch!r} is not on GitHub ({github_repo}), so no "
                "pull request can target it, and pushing would publish its unpushed commits. "
                "Nothing was pushed. Push that branch first, or if it isn't the project's main "
                "branch, re-register the project (`factory add <path>`) and run the task again."
            )
        try:
            git("push", "--quiet", "-u", "origin", f"{branch}:{branch}", cwd=ws.path)
        except GitError as exc:
            raise DeliveryError(_explain_push(exc, branch)) from exc
        existing = github.find_pr(github_repo, branch)
        if existing:
            github.update_pr(github_repo, existing, title, body)
            return DeliveryResult(existing, "pr")
        return DeliveryResult(
            github.create_draft_pr(github_repo, branch, default_branch, title, body), "pr"
        )
    # No GitHub remote: create/update the branch in the user's repo (their checkout is untouched).
    try:
        git("push", "--quiet", "local", f"{branch}:{branch}", cwd=ws.path)
    except GitError as exc:
        raise DeliveryError(_explain_push(exc, branch)) from exc
    return DeliveryResult(f"local branch {branch}", "local")


def _on_remote(ws: Workspace, branch: str) -> bool:
    """Whether GitHub has ``branch`` (True when that can't be checked: push decides then)."""
    proc = subprocess.run(
        ["git", "ls-remote", "--exit-code", "--heads", "origin", branch],
        cwd=ws.path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc.returncode != 2  # 2: reachable, no such branch


def commits_ahead(ws: Workspace, base: str) -> int | None:
    """Commits on HEAD that ``base`` lacks; None when ``base`` can't be resolved."""
    out = git("rev-list", "--count", f"{base}..HEAD", cwd=ws.path, check=False)
    return int(out) if out.strip().isdigit() else None


def _explain_push(exc: GitError, branch: str) -> str:
    msg = str(exc)
    if "non-fast-forward" in msg or "rejected" in msg:
        return (
            f"{msg}\nThe branch {branch} was rewritten (e.g. by `factory retry --from`). "
            "The factory never force-pushes: delete the old branch, then retry `deliver`."
        )
    return msg
