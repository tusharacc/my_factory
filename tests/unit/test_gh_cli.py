"""GhCli against a stand-in ``gh`` executable that records its arguments."""

import json
import os
from pathlib import Path

import pytest

from factory.git.delivery import DeliveryError, GhCli


@pytest.fixture
def fake_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh-calls.jsonl"
    script = bin_dir / "gh"
    script.write_text(f"""#!/usr/bin/env python3
import json, sys, os
args = sys.argv[1:]
body = ""
if "--body-file" in args:
    body = open(args[args.index("--body-file") + 1]).read()
open({str(log)!r}, "a").write(json.dumps({{"args": args, "body": body}}) + "\\n")
mode = os.environ.get("FAKE_GH_MODE", "ok")
if mode == "fail":
    sys.stderr.write("HTTP 403: forbidden\\n"); sys.exit(1)
if args[:2] == ["pr", "list"]:
    print(json.dumps([{{"url": "https://github.com/o/r/pull/7"}}] if mode == "existing" else []))
elif args[:2] == ["pr", "create"]:
    print("https://github.com/o/r/pull/8")
""")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return log


def calls(log: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_find_pr_none_and_existing(fake_gh: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert GhCli().find_pr("o/r", "factory/x") is None
    monkeypatch.setenv("FAKE_GH_MODE", "existing")
    assert GhCli().find_pr("o/r", "factory/x") == "https://github.com/o/r/pull/7"
    args = calls(fake_gh)[0]["args"]
    assert args[:2] == ["pr", "list"] and "--head" in args and "factory/x" in args  # type: ignore[operator]


def test_create_draft_pr_passes_body_file(fake_gh: Path) -> None:
    url = GhCli().create_draft_pr("o/r", "factory/x", "main", "fix: t", "## Body\nü")
    assert url == "https://github.com/o/r/pull/8"
    call = calls(fake_gh)[0]
    args = call["args"]
    assert "--draft" in args and args[args.index("--base") + 1] == "main"  # type: ignore[union-attr,operator]
    assert call["body"] == "## Body\nü"


def test_update_pr(fake_gh: Path) -> None:
    GhCli().update_pr("o/r", "https://github.com/o/r/pull/7", "t2", "b2")
    call = calls(fake_gh)[0]
    assert call["args"][:3] == ["pr", "edit", "https://github.com/o/r/pull/7"]  # type: ignore[index]
    assert call["body"] == "b2"


def test_gh_failure_raises(fake_gh: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_GH_MODE", "fail")
    with pytest.raises(DeliveryError, match="403"):
        GhCli().create_draft_pr("o/r", "h", "main", "t", "b")
