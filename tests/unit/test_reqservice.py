"""Requirements reading/saving for the dashboard: the error paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from factory.server import reqservice as rs
from tests.conftest import sh


@pytest.fixture
def repo(tmp_path: Path, gitenv: Path) -> Path:
    r = tmp_path / "r"
    (r / "docs/requirements/diagrams").mkdir(parents=True)
    sh("git", "init", "-q", "-b", "main", cwd=r)
    (r / "docs/requirements/use-cases.yaml").write_text("version: [broken\n")
    (r / "docs/requirements/diagrams/use-case.excalidraw").write_text("{not json")
    sh("git", "add", "-A", cwd=r)
    sh("git", "commit", "-qm", "init", cwd=r)
    return r


def test_invalid_files_are_reported(repo: Path) -> None:
    for src in (
        rs.Source(repo, "docs/requirements", ref="main"),
        rs.Source(repo, "docs/requirements", workspace=repo),
    ):
        with pytest.raises(rs.ReqError):
            src.requirements()
        with pytest.raises(rs.ReqError, match="not valid JSON"):
            rs.diagram(src, "use-case.excalidraw")
        with pytest.raises(rs.ReqError, match="not a requirements diagram"):
            rs.diagram(src, "../../secrets.json")
        with pytest.raises(rs.ReqError, match="not found"):
            rs.diagram(src, "seq-UC-001.excalidraw")
    assert rs.versions(repo, "nope", "docs/requirements") == []
    assert rs.versions(repo, "main", "docs/requirements")[0]["version"] == 0
    empty = rs.Source(repo, "elsewhere", ref="main")
    assert empty.list_dir("diagrams") == []
    assert rs.Source(repo, "elsewhere", workspace=repo).list_dir("diagrams") == []
    with pytest.raises(rs.ReqError, match="newer revision"):
        rs.compare(empty, empty)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {"type": "other"},
        {"type": "excalidraw", "elements": [1]},
        {"type": "excalidraw", "elements": [{"x": 1}]},
    ],
)
def test_scene_validation(bad: object) -> None:
    with pytest.raises(rs.ReqError):
        rs.validate_scene(bad)


def test_scene_is_normalised() -> None:
    out = rs.validate_scene(
        {
            "type": "excalidraw",
            "elements": [{"id": "a"}, {"id": "b", "isDeleted": True}],
            "appState": {"zoom": 3},
        }
    )
    assert [e["id"] for e in out["elements"]] == ["a"]
    assert out["appState"] == {"viewBackgroundColor": "#ffffff", "gridSize": None}
    assert out["source"] == "my_factory"
