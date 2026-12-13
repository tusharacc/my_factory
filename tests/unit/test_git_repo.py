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
