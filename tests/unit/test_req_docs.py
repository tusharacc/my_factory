"""Finding existing documentation for the analyst; analysis task text and focus."""

from __future__ import annotations

from pathlib import Path

from factory.requirements.docs import analysis_focus, analysis_text, find_docs
from tests.conftest import sh


def _repo(tmp_path: Path, files: list[str]) -> Path:
    r = tmp_path / "r"
    for f in files:
        (r / f).parent.mkdir(parents=True, exist_ok=True)
        (r / f).write_text("x\n")
    sh("git", "init", "-q", "-b", "main", cwd=r)
    sh("git", "add", "-A", cwd=r)
    return r


def test_finds_prose_in_doc_folders_and_api_specs(tmp_path: Path, gitenv: Path) -> None:
    repo = _repo(
        tmp_path,
        [
            "README.md",
            "CONTRIBUTING.md",
            "LICENSE.md",
            "notes.txt",
            "docs/guide/deep/page.md",
            "docs/api.md",
            "docs/adr/0001-db.md",
            "docs/img.png",
            "api/openapi.yaml",
            "services/pay/swagger.json",
            "src/app.py",
            "src/module/README.md",
            "docs/requirements/use-cases.yaml",
            "docs/requirements/README.md",
            "node_modules/lib/README.md",
            ".github/PULL_REQUEST_TEMPLATE.md",
        ],
    )
    got = find_docs(repo, "docs/requirements")
    assert got.files == [
        "README.md",
        "CONTRIBUTING.md",
        "notes.txt",
        "api/openapi.yaml",
        "docs/api.md",
        "docs/adr/0001-db.md",
        "services/pay/swagger.json",
        "docs/guide/deep/page.md",
    ]
    assert got.more == 0
    capped = find_docs(repo, "docs/requirements", limit=3)
    assert capped.files == ["README.md", "CONTRIBUTING.md", "notes.txt"] and capped.more == 5


def test_untracked_or_no_repo(tmp_path: Path, gitenv: Path) -> None:
    assert find_docs(tmp_path, "docs/requirements").files == []
    repo = _repo(tmp_path, ["src/a.py"])
    (repo / "README.md").write_text("not added\n")
    assert find_docs(repo, "docs/requirements").files == []


def test_analysis_text_and_focus() -> None:
    plain = analysis_text("shop")
    assert plain.startswith("Analyze the codebase and document its requirements\n")
    assert "report the gaps" in plain and analysis_focus(plain) is None
    focused = analysis_text("shop", "  billing and refunds ")
    assert (
        focused.splitlines()[0]
        == "Analyze the codebase and document its requirements: billing and refunds"
    )
    assert analysis_focus(focused) == "billing and refunds"
    assert analysis_focus(analysis_text("shop", "  ")) is None
