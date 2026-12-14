"""Mistake → correction lessons (design §13, ported from code-assistant's ``feedback/``).

At the end of a delivered task the engine extracts what went wrong and how it was fixed:

- a blocking review finding, then the fix stage that resolved it;
- a failing verify criterion that passed after a fix.

Each becomes one JSON line in ``~/.factory/feedback/feedback.jsonl``. Before an agent runs,
the most relevant lessons (same stage and stack; same project and shared words rank higher)
are shown to it as "common mistakes to avoid". Extraction is deterministic: no LLM call.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from factory.core.models import StageStatus, Task, utcnow

FEEDBACK_FILE = "feedback.jsonl"
# The mistakes recorded so far are all made while implementing; the stages that plan, write
# or check code see them.
LESSON_ROLES = frozenset({"spec", "implement", "review"})
_LESSON_STAGE = "implement"
_WORD = re.compile(r"[a-z][a-z0-9_]{3,}")
_STOP = frozenset(
    {
        "this",
        "that",
        "with",
        "from",
        "have",
        "should",
        "when",
        "then",
        "into",
        "only",
        "also",
        "were",
        "will",
        "been",
        "more",
        "than",
        "they",
        "them",
        "their",
        "there",
        "what",
        "which",
        "would",
        "could",
        "make",
        "sure",
        "test",
        "tests",
        "code",
        "file",
        "files",
    }
)


@dataclass
class Lesson:
    project: str
    stack: list[str]
    stage: str  # the stage whose output was wrong
    backend: str | None  # the backend that made the mistake
    mistake: str
    correction: str
    files: list[str] = field(default_factory=list)
    task: str = ""
    source: str = ""  # review | verify
    at: str = field(default_factory=lambda: utcnow().isoformat(timespec="seconds"))

    def line(self) -> str:
        where = f" ({', '.join(self.files)})" if self.files else ""
        return f"{self.mistake}{where} → {self.correction}"


def _load(path: str | None) -> dict[str, Any]:
    if not path or not Path(path).exists():
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _first_line(text: object, limit: int = 300) -> str:
    lines = str(text or "").strip().splitlines()
    return lines[0][:limit] if lines else ""


def extract(task: Task, stack: list[str]) -> list[Lesson]:
    """Lessons from one task's stage history (call with the session that loaded ``task``)."""
    runs = [r for r in task.stage_runs if r.status == StageStatus.SUCCEEDED and r.artifact_path]
    by_stage = {r.stage: r for r in runs}
    lessons: list[Lesson] = []
    coder: str | None = None  # backend of the last stage that wrote code
    for r in runs:
        if r.stage == "implement" or r.stage.startswith(("fix-", "verify-fix-")):
            if r.stage == "implement":
                coder = r.backend
            continue
        n = r.stage.rsplit("-", 1)[-1]
        if r.stage.startswith("review-"):
            fix = by_stage.get(f"fix-{n}")
            if fix is None:
                continue
            correction = _first_line(_load(fix.artifact_path).get("summary"))
            for f in _load(r.artifact_path).get("findings", []):
                if f.get("severity") not in ("HIGH", "MEDIUM") or not correction:
                    continue
                lessons.append(
                    Lesson(
                        project=task.project_id,
                        stack=stack,
                        stage=_LESSON_STAGE,
                        backend=coder,
                        mistake=_first_line(f.get("issue")),
                        correction=_first_line(f.get("suggestion")) or correction,
                        files=[f["file"]] if f.get("file") else [],
                        task=task.id,
                        source="review",
                    )
                )
            coder = fix.backend or coder
        elif r.stage.startswith("verify-") and n.isdigit():
            fix = by_stage.get(f"verify-fix-{n}")
            later = by_stage.get(f"verify-{int(n) + 1}")
            if fix is None or later is None:
                continue
            passed = {
                c.get("criterion_id")
                for c in _load(later.artifact_path).get("results", [])
                if c.get("status") == "PASS"
            }
            correction = _first_line(_load(fix.artifact_path).get("summary"))
            for c in _load(r.artifact_path).get("results", []):
                if c.get("status") != "FAIL" or c.get("criterion_id") not in passed:
                    continue
                lessons.append(
                    Lesson(
                        project=task.project_id,
                        stack=stack,
                        stage=_LESSON_STAGE,
                        backend=coder,
                        mistake=f"{c.get('criterion_id')} failed: {_first_line(c.get('evidence'))}",
                        correction=correction,
                        task=task.id,
                        source="verify",
                    )
                )
            coder = fix.backend or coder
    return [lesson for lesson in lessons if lesson.mistake and lesson.correction]


def append(folder: Path, lessons: list[Lesson]) -> int:
    """Add lessons, skipping ones already recorded for the project. Returns how many."""
    if not lessons:
        return 0
    folder.mkdir(parents=True, exist_ok=True)
    seen = {(x.project, x.mistake) for x in load(folder)}
    new = [x for x in lessons if (x.project, x.mistake) not in seen]
    with open(folder / FEEDBACK_FILE, "a", encoding="utf-8") as fh:
        for x in new:
            fh.write(json.dumps(asdict(x), ensure_ascii=False) + "\n")
    return len(new)


def load(folder: Path) -> list[Lesson]:
    path = folder / FEEDBACK_FILE
    if not path.exists():
        return []
    out: list[Lesson] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            data = json.loads(line)
            out.append(Lesson(**data))
        except (json.JSONDecodeError, TypeError):
            continue  # a hand-edited or truncated line never breaks a task
    return out


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP}


def relevant(
    folder: Path, *, project: str, stack: list[str], role: str, text: str, limit: int
) -> list[str]:
    """The ``limit`` most relevant lessons for an agent of ``role``, as one line each.

    Kept: lessons for the same stage whose stack overlaps (or is unknown). Ranked by project
    match (+3), then shared words between the task text and the lesson, then recency.
    """
    if limit <= 0 or role not in LESSON_ROLES:
        return []
    words = _words(text)
    wanted = {s.lower() for s in stack}
    scored: list[tuple[int, str, str]] = []
    for x in load(folder):
        if x.stage != _LESSON_STAGE:
            continue
        theirs = {s.lower() for s in x.stack}
        if wanted and theirs and not wanted & theirs:
            continue
        overlap = len(words & _words(f"{x.mistake} {x.correction} {' '.join(x.files)}"))
        score = (3 if x.project == project else 0) + overlap
        if score > 0:
            scored.append((score, x.at, x.line()))
    scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
    out: list[str] = []
    for _, _, line in scored:
        if line not in out:
            out.append(line)
        if len(out) == limit:
            break
    return out
