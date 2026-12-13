"""Workspace cloning guards."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform != "darwin", reason="file flags are macOS")
def test_clone_refuses_repo_with_icloud_only_files(
    local_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from factory.git import repo as repo_mod

    assert repo_mod.cloud_only_files(local_repo) == []
    # iCloud's "dataless" flag can't be set by hand: stand in with the hidden flag
    monkeypatch.setattr(repo_mod, "SF_DATALESS", 0x8000)
    obj = next(p for p in (local_repo / ".git" / "objects").rglob("*") if p.is_file())
    subprocess.run(["chflags", "hidden", str(obj)], check=True)
    assert repo_mod.cloud_only_files(local_repo) == [obj]
    with pytest.raises(repo_mod.GitError, match="Keep Downloaded"):
        repo_mod.create_workspace(local_repo, tmp_path / "ws", "factory/x", "main", None)
    assert not (tmp_path / "ws").exists()


def test_unfinished_workspace_is_replaced_and_finished_one_reused(
    local_repo: Path, tmp_path: Path
) -> None:
    from factory.git import repo as repo_mod

    dest = tmp_path / "ws"
    # what a clone that timed out leaves behind: a .git without any commit
    subprocess.run(["git", "init", "--quiet", str(dest)], check=True)
    _, base = repo_mod.create_workspace(local_repo, dest, "factory/x", "main", None)
    assert base == "local/main"
    assert repo_mod.git("rev-parse", "--abbrev-ref", "HEAD", cwd=dest) == "factory/x"
    (dest / "work.txt").write_text("in progress")
    again, _ = repo_mod.create_workspace(local_repo, dest, "factory/x", "main", None)
    assert again.path == dest and (dest / "work.txt").read_text() == "in progress"


def test_failed_clone_leaves_no_workspace(local_repo: Path, tmp_path: Path) -> None:
    from factory.git import repo as repo_mod

    dest = tmp_path / "ws"
    with pytest.raises(repo_mod.GitError):
        repo_mod.create_workspace(local_repo, dest, "factory/x", "no-such-branch", None)
    assert not dest.exists()
