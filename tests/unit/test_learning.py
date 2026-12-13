"""Lesson ranking/storage and project memory (M6, design §13)."""

from __future__ import annotations

from pathlib import Path

from factory.learning import feedback, memory
from factory.learning.feedback import FEEDBACK_FILE, Lesson


def lesson(
    project: str, mistake: str, *, stack: list[str] | None = None, at: str = "2026-01-01"
) -> Lesson:
    return Lesson(
        project=project,
        stack=["python"] if stack is None else stack,
        stage="implement",
        backend="codex",
        mistake=mistake,
        correction="fixed",
        at=at,
    )


class TestLessons:
    def test_append_skips_duplicates_per_project(self, tmp_path: Path) -> None:
        assert feedback.append(tmp_path, [lesson("p", "no test"), lesson("q", "no test")]) == 2
        assert feedback.append(tmp_path, [lesson("p", "no test"), lesson("p", "other")]) == 1
        assert [(x.project, x.mistake) for x in feedback.load(tmp_path)] == [
            ("p", "no test"),
            ("q", "no test"),
            ("p", "other"),
        ]
        assert feedback.append(tmp_path, []) == 0

    def test_broken_lines_are_ignored(self, tmp_path: Path) -> None:
        feedback.append(tmp_path, [lesson("p", "no test")])
        with open(tmp_path / FEEDBACK_FILE, "a") as fh:
            fh.write("{not json\n" + '{"unexpected": 1}\n')
        assert [x.mistake for x in feedback.load(tmp_path)] == ["no test"]
        assert feedback.load(tmp_path / "missing") == []

    def test_ranking_prefers_project_then_shared_words_then_recency(self, tmp_path: Path) -> None:
        feedback.append(
            tmp_path,
            [
                lesson("other", "parser crashes on empty input", at="2026-01-01"),
                lesson("other", "forgot pagination", at="2026-01-02"),
                lesson("mine", "missing migration", at="2026-01-01"),
                lesson("other", "parser ignores unicode input", at="2026-01-03"),
                lesson("other", "go module path wrong", stack=["go"]),
            ],
        )
        found = feedback.relevant(
            tmp_path,
            project="mine",
            stack=["python"],
            role="implement",
            text="Fix the parser for empty input",
            limit=3,
        )
        assert found == [
            "parser crashes on empty input → fixed",
            "missing migration → fixed",
            "parser ignores unicode input → fixed",
        ]

    def test_filters(self, tmp_path: Path) -> None:
        feedback.append(tmp_path, [lesson("p", "parser crash"), lesson("p", "x", stack=[])])

        def find(role: str, stack: list[str], limit: int = 5) -> list[str]:
            return feedback.relevant(
                tmp_path, project="p", stack=stack, role=role, text="parser", limit=limit
            )

        assert find("triage", ["python"]) == []  # only spec, implement and review see lessons
        assert find("implement", ["python"], limit=0) == []
        # a lesson with an unknown stack still applies; one for another stack doesn't
        assert len(find("review", ["go"])) == 1
        assert len(find("spec", [])) == 2

    def test_line(self) -> None:
        x = lesson("p", "no test")
        x.files = ["a.py", "b.py"]
        assert x.line() == "no test (a.py, b.py) → fixed"


class TestMemory:
    def test_update_appends_dated_sections(self, tmp_path: Path) -> None:
        assert not memory.update(
            tmp_path, "p", task_id="t-1", title="T", notes=[" ", ""], max_chars=8000
        )
        assert memory.read(tmp_path, "p") == ""
        assert memory.update(
            tmp_path, "p", task_id="t-1", title="First", notes=["uses  uv"], max_chars=8000
        )
        memory.update(
            tmp_path, "p", task_id="t-2", title="Second", notes=["a", "b"], max_chars=8000
        )
        text = memory.read(tmp_path, "p")
        assert text.startswith(memory.HEADER)
        assert text.index("t-1: First") < text.index("t-2: Second")
        assert "- uses uv\n" in text and "- a\n- b\n" in text

    def test_oldest_sections_are_dropped_when_too_long(self, tmp_path: Path) -> None:
        for i in range(30):
            memory.update(
                tmp_path, "p", task_id=f"t-{i}", title="x", notes=["n" * 200], max_chars=1200
            )
        text = memory.read(tmp_path, "p")
        assert len(text) <= 1200
        assert text.startswith("# Project memory") and "t-29:" in text and "t-0:" not in text

    def test_trim_keeps_the_newest_section_even_if_too_long(self) -> None:
        text = "# H\n\n## old\n- a\n\n## new\n" + "- b\n" * 50
        out = memory.trim(text, 20)
        assert out.startswith("# H") and "## new" in out and "## old" not in out
        assert memory.trim("short", 100) == "short"
        assert memory.trim("x" * 50 + "\n## only\n", 10).endswith("## only\n")
