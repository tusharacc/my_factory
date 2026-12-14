"""Per-project memory: ``~/.factory/memory/<project>.md`` (design §13).

At delivery the Foreman returns a few durable notes (architecture, conventions, pitfalls);
they are appended as a dated section for the task. When the file grows past the configured
size, the oldest sections are dropped (ADR-14: trimming instead of an LLM summary keeps it
deterministic and cheap; the newest knowledge is the most likely to still be true).
"""

from __future__ import annotations

import re
from pathlib import Path

from factory.core.models import utcnow

HEADER = (
    "# Project memory\n\n"
    "Notes the factory keeps about this project (newest last). Edit freely; "
    "oldest sections are dropped when the file gets too long.\n"
)
_SECTION = re.compile(r"^## ", re.M)


def read(folder: Path, project_id: str) -> str:
    path = folder / f"{project_id}.md"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def update(
    folder: Path,
    project_id: str,
    *,
    task_id: str,
    title: str,
    notes: list[str],
    max_chars: int,
) -> bool:
    """Append ``notes`` for a task. Returns False when there was nothing to add."""
    notes = [" ".join(n.split()) for n in notes if n and n.strip()]
    if not notes:
        return False
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{project_id}.md"
    text = path.read_text(encoding="utf-8") if path.exists() else HEADER
    section = f"\n## {utcnow().date().isoformat()} · {task_id}: {title[:80]}\n" + "".join(
        f"- {n[:400]}\n" for n in notes[:8]
    )
    path.write_text(trim(text.rstrip("\n") + "\n" + section, max_chars), encoding="utf-8")
    return True


def trim(text: str, max_chars: int) -> str:
    """Drop the oldest ``## `` sections until ``text`` fits (the newest section always stays)."""
    if len(text) <= max_chars:
        return text
    starts = [m.start() for m in _SECTION.finditer(text)]
    if len(starts) < 2:
        return text
    head = text[: starts[0]]
    sections = [text[a:b] for a, b in zip(starts, [*starts[1:], len(text)], strict=True)]
    while len(sections) > 1 and len(head) + sum(map(len, sections)) > max_chars:
        sections.pop(0)
    return head + "".join(sections)
