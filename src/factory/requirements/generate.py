"""Regenerate everything under ``docs/requirements`` from ``use-cases.yaml`` (design §10.2).

```
use-cases.yaml ─validate─► use-cases/UC-###.md, README.md          (render)
              ├──────────► diagrams/sequences/UC-###.mmd             (render)
              ├──────────► diagrams/use-case.excalidraw              (layout_usecase + merge)
              ├──────────► diagrams/seq-UC-###.excalidraw            (layout_sequence + merge)
              └──────────► CHANGELOG.md                              (one entry per iteration)
```
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from factory.requirements import excalidraw as ex
from factory.requirements import layout_sequence, layout_usecase, render
from factory.requirements.diff import ReqDiff, check_evolution, diff
from factory.requirements.schema import HistoryEntry, Requirements, dump, load

YAML_NAME = "use-cases.yaml"


@dataclass
class GenerateResult:
    requirements: Requirements
    diff: ReqDiff
    version: int
    files: list[Path] = field(default_factory=list)


def _write(path: Path, content: str, files: list[Path]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.read_text(encoding="utf-8") != content:
        path.write_text(content, encoding="utf-8")
        files.append(path)


def _merge_diagram(path: Path) -> ex.Previous:
    raw = path.read_text(encoding="utf-8") if path.exists() else None
    return ex.Previous(ex.load_elements(raw))


def iterate(
    req_dir: Path,
    *,
    base: Requirements | None,
    task_id: str | None,
    rationale: str = "",
    today: date | None = None,
) -> GenerateResult:
    """After the Analyst edited the YAML: validate, version, record history, regenerate."""
    req = load(req_dir / YAML_NAME)
    check_evolution(base, req)
    d = diff(base, req)
    base_version = base.version if base else 0
    version = base_version + 1 if not d.empty else max(base_version, req.version)
    for uc in req.use_cases:
        uc.history = [h for h in uc.history if not (task_id and h.task == task_id)]
        if uc.id in d.added:
            change = "Added"
        elif uc.id in d.retired:
            change = "Retired"
        elif uc.id in d.changed:
            change = "Changed: " + ", ".join(d.changed[uc.id])
        else:
            continue
        uc.history.append(HistoryEntry(version=version, task=task_id, change=change))
    req.version = version
    files: list[Path] = []
    _write(req_dir / YAML_NAME, dump(req), files)
    files += _render_all(req_dir, req)
    if not d.empty:
        log = req_dir / "CHANGELOG.md"
        entry = render.changelog_entry(
            version, task_id, (today or date.today()).isoformat(), d, rationale
        )
        existing = log.read_text(encoding="utf-8") if log.exists() else None
        _write(log, render.prepend_changelog(existing, entry, version), files)
    return GenerateResult(req, d, version, files)


def regenerate(req_dir: Path) -> GenerateResult:
    """Re-render derived files from the YAML as it is (no version bump, no history)."""
    req = load(req_dir / YAML_NAME)
    return GenerateResult(req, ReqDiff(), req.version, _render_all(req_dir, req))


def _render_all(req_dir: Path, req: Requirements) -> list[Path]:
    files: list[Path] = []
    _write(req_dir / "README.md", render.index_md(req), files)
    for uc in req.use_cases:
        _write(req_dir / "use-cases" / f"{uc.id}.md", render.use_case_md(req, uc), files)
        if uc.sequence:
            _write(
                req_dir / "diagrams" / "sequences" / f"{uc.id}.mmd",
                render.sequence_mermaid(req, uc.sequence),
                files,
            )
            seq_path = req_dir / "diagrams" / f"seq-{uc.id}.excalidraw"
            elements = layout_sequence.layout(req, uc, _merge_diagram(seq_path))
            _write(seq_path, ex.dumps(ex.scene(elements)), files)
    uc_path = req_dir / "diagrams" / "use-case.excalidraw"
    elements = layout_usecase.layout(req, _merge_diagram(uc_path))
    _write(uc_path, ex.dumps(ex.scene(elements)), files)
    return files
