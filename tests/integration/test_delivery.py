"""Merge-based delivery (design §22) with real git repositories: the edge cases.

The common paths run through the engine in ``test_engine.py``. Here ``deliver`` is called
directly; the install command is used to change the world between the merge and the push.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from factory.git.delivery import (
    DeliveryError,
    MergeConflict,
    _explain_push,
    _text,
    deliver,
    leftover_markers,
    run_install,
    start_merge,
)
from factory.git.repo import GitError, Workspace, create_workspace
from tests.conftest import sh

BRANCH = "factory/t-1-fix"


def task_workspace(repo: Path, tmp_path: Path, github: bool = True) -> Workspace:
    ws, _ = create_workspace(
        repo, tmp_path / "ws", BRANCH, "main", "https://github.com/o/r.git" if github else None
    )
    (ws.path / "app.py").write_text("def add(a, b):\n    return a + b\n")
    ws.commit_all("fix add")
    return ws


def run(ws: Workspace, repo: Path, github: bool = True, **kw: object) -> object:
    return deliver(
        ws,
        branch=BRANCH,
        default_branch="main",
        branch_prefix="factory/",
        project_path=repo,
        github_repo="o/r" if github else None,
        message="fix add\n\nCloses #7\n",
        **kw,  # type: ignore[arg-type]
    )


def other_clone(tmp_path: Path, name: str = "other") -> Path:
    other = tmp_path / name
    sh("git", "clone", "--quiet", "https://github.com/o/r.git", str(other), cwd=tmp_path)
    return other


def test_push_retries_after_github_moved_and_brings_the_checkout_along(
    gh_repo: Path, gitenv: Path, tmp_path: Path
) -> None:
    ws = task_workspace(gh_repo, tmp_path)
    other = other_clone(tmp_path)
    (other / "NOTES.md").write_text("theirs\n")
    sh("git", "add", "-A", cwd=other)
    sh("git", "commit", "--quiet", "-m", "theirs", cwd=other)
    # the install runs after the merge, before the push: GitHub moves in between
    result = run(ws, gh_repo, install=f"git -C {other} push --quiet origin main")
    head = sh("git", "rev-parse", "main", cwd=gitenv)
    assert result.url == f"https://github.com/o/r/commit/{head}"  # type: ignore[attr-defined]
    assert sh("git", "show", "main:NOTES.md", cwd=gitenv) == "theirs"
    assert "a + b" in sh("git", "show", "main:app.py", cwd=gitenv)
    assert sh("git", "rev-parse", "HEAD", cwd=gh_repo) == head  # synced again after the retry
    assert result.installed is True and result.notes == []  # type: ignore[attr-defined]


def test_push_retry_that_conflicts_pushes_nothing(
    gh_repo: Path, gitenv: Path, tmp_path: Path
) -> None:
    ws = task_workspace(gh_repo, tmp_path)
    other = other_clone(tmp_path)
    (other / "app.py").write_text("def add(a, b):\n    return b + a  # theirs\n")
    sh("git", "commit", "--quiet", "-am", "theirs", cwd=other)
    before = sh("git", "rev-parse", "HEAD", cwd=gh_repo)
    with pytest.raises(MergeConflict, match="changed on GitHub while delivering") as err:
        run(ws, gh_repo, install=f"git -C {other} push --quiet origin main")
    assert err.value.files == ["app.py"] and err.value.target == "origin/main"
    assert "theirs" in sh("git", "show", "main:app.py", cwd=gitenv)
    assert sh("git", "branch", "--show-current", cwd=ws.path) == BRANCH  # ready for a retry
    # the unpushed merge was taken out of the checkout, so the next delivery can sync it
    assert sh("git", "rev-parse", "HEAD", cwd=gh_repo) == before


def test_start_merge_leaves_the_conflict_for_an_agent(
    gh_repo: Path, gitenv: Path, tmp_path: Path
) -> None:
    ws = task_workspace(gh_repo, tmp_path)
    other = other_clone(tmp_path)
    (other / "app.py").write_text("def add(a, b):\n    return b + a  # theirs\n")
    (other / "NOTES.md").write_text("theirs\n")
    sh("git", "add", "-A", cwd=other)
    sh("git", "commit", "--quiet", "-m", "theirs", cwd=other)
    sh("git", "push", "--quiet", "origin", "main", cwd=other)
    with pytest.raises(MergeConflict) as err:
        run(ws, gh_repo)
    task_head = ws.head()

    assert start_merge(ws, err.value.target) == ["UU app.py"]
    assert ws.head() == task_head  # nothing committed yet
    assert (ws.path / "NOTES.md").read_text() == "theirs\n"  # the clean part is in
    assert leftover_markers(ws, ["app.py", "gone.py"]) == ["app.py"]
    # an interrupted merge is started over, not stacked
    assert start_merge(ws, err.value.target) == ["UU app.py"]

    (ws.path / "app.py").write_text("def add(a, b):\n    return a + b  # both\n")
    assert leftover_markers(ws, ["app.py"]) == []
    ws.commit_all("resolve")
    parents = sh("git", "rev-list", "--parents", "-n", "1", "HEAD", cwd=ws.path).split()
    assert parents[1:] == [task_head, sh("git", "rev-parse", "origin/main", cwd=ws.path)]
    result = run(ws, gh_repo)
    assert result.kind == "merged"  # type: ignore[attr-defined]
    assert "# both" in sh("git", "show", "main:app.py", cwd=gitenv)
    assert sh("git", "show", "main:NOTES.md", cwd=gitenv) == "theirs"


def test_push_failure_is_reported(gh_repo: Path, gitenv: Path, tmp_path: Path) -> None:
    ws = task_workspace(gh_repo, tmp_path)
    with pytest.raises(DeliveryError, match="pushing main to GitHub failed") as exc:
        run(ws, gh_repo, install=f"mv {gitenv} {gitenv}.gone")
    assert "push it yourself" in str(exc.value)


def test_install_timeout(gh_repo: Path, gitenv: Path, tmp_path: Path) -> None:
    ws = task_workspace(gh_repo, tmp_path)
    before = sh("git", "rev-parse", "HEAD", cwd=gh_repo)
    log = tmp_path / "install.log"
    with pytest.raises(DeliveryError, match=r"timed out after 1s"):
        run(ws, gh_repo, install="echo started; sleep 5", install_timeout=1, install_log=log)
    assert "[timed out after 1s]" in log.read_text()
    assert sh("git", "rev-parse", "HEAD", cwd=gh_repo) == before


def test_install_that_commits_can_not_be_rolled_back(
    gh_repo: Path, gitenv: Path, tmp_path: Path
) -> None:
    ws = task_workspace(gh_repo, tmp_path)
    with pytest.raises(DeliveryError, match="couldn't be put back"):
        run(ws, gh_repo, install="git commit --quiet --allow-empty -m mine && exit 1")
    assert sh("git", "log", "-1", "--format=%s", cwd=gh_repo) == "mine"  # left as it was


def test_detached_checkout_is_left_alone(gh_repo: Path, gitenv: Path, tmp_path: Path) -> None:
    ws = task_workspace(gh_repo, tmp_path)
    sh("git", "checkout", "--quiet", "--detach", cwd=gh_repo)
    result = run(ws, gh_repo)
    assert "detached HEAD" in result.notes[0]  # type: ignore[attr-defined]
    assert "a + b" in sh("git", "show", "main:app.py", cwd=gitenv)


def test_checkout_with_unpushed_commits_is_left_alone(
    gh_repo: Path, gitenv: Path, tmp_path: Path
) -> None:
    ws = task_workspace(gh_repo, tmp_path)
    sh("git", "commit", "--quiet", "--allow-empty", "-m", "local only", cwd=gh_repo)
    result = run(ws, gh_repo, install="touch installed")
    notes = result.notes  # type: ignore[attr-defined]
    assert "commits the merge doesn't include" in notes[0] and "didn't run" in notes[1]
    assert not (gh_repo / "installed").exists()
    assert sh("git", "log", "-1", "--format=%s", cwd=gh_repo) == "local only"


def test_fetch_failure_changes_nothing(gh_repo: Path, gitenv: Path, tmp_path: Path) -> None:
    ws = task_workspace(gh_repo, tmp_path)
    gitenv.rename(gitenv.with_suffix(".gone"))
    with pytest.raises(DeliveryError, match="couldn't fetch main from GitHub"):
        run(ws, gh_repo)
    assert sh("git", "branch", "--show-current", cwd=ws.path) == BRANCH


def test_no_commits_means_nothing_to_deliver(gh_repo: Path, tmp_path: Path) -> None:
    ws, base = create_workspace(
        gh_repo, tmp_path / "ws", BRANCH, "main", "https://github.com/o/r.git"
    )
    assert run(ws, gh_repo, base=base).kind == "none"  # type: ignore[attr-defined]


def test_local_branch_push_failure(local_repo: Path, tmp_path: Path) -> None:
    ws = task_workspace(local_repo, tmp_path, github=False)
    sh("git", "checkout", "--quiet", "-b", "elsewhere", cwd=local_repo)
    # a branch of that name already exists in the user's repo with other history
    sh("git", "branch", BRANCH, cwd=local_repo)
    sh("git", "commit", "--quiet", "--allow-empty", "-m", "x", cwd=local_repo)
    sh("git", "branch", "-f", BRANCH, "HEAD", cwd=local_repo)
    with pytest.raises(DeliveryError, match="never force-pushes"):
        run(ws, local_repo, github=False)


def test_run_install_without_a_log(tmp_path: Path) -> None:
    ok, tail = run_install("true", tmp_path, 10, None)
    assert ok and tail == "[exit 0]"


def test_helpers() -> None:
    assert _text(None) == "" and _text(b"\xff") == "\ufffd" and _text("s") == "s"
    assert _explain_push(GitError("boom"), BRANCH) == "boom"
    assert "never force-pushes" in _explain_push(GitError("! [rejected] non-fast-forward"), BRANCH)


def test_sync_refuses_a_dirty_checkout(gh_repo: Path, tmp_path: Path) -> None:
    from factory.git.delivery import sync_checkout

    (gh_repo / "app.py").write_text("mine\n")
    with pytest.raises(GitError, match="uncommitted changes"):
        sync_checkout(gh_repo, "main", gh_repo, "HEAD")
    subprocess.run(["git", "checkout", "--", "app.py"], cwd=gh_repo, check=True)
