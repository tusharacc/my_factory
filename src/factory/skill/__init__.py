"""The Claude Code ``/factory`` skill (AC-2.1, AC-2.2): a data file, installed by
``factory skill install``."""

from __future__ import annotations

import shutil
from importlib.resources import files
from pathlib import Path

import factory

SKILL_NAME = "factory"


def factory_command() -> str:
    """How the skill should run the CLI: this checkout's ``bin/factory`` when run from a
    checkout, else ``factory`` on PATH (installed with ``uv tool install`` / pip)."""
    checkout = Path(factory.__file__).resolve().parents[2] / "bin" / "factory"
    if checkout.is_file():
        return str(checkout)
    return shutil.which("factory") or "factory"


def render(command: str | None = None) -> str:
    text = files("factory.skill").joinpath("SKILL.md").read_text(encoding="utf-8")
    return text.replace("{{factory}}", command or factory_command())


def install(target_root: Path, command: str | None = None) -> Path:
    """Write ``<target_root>/skills/factory/SKILL.md`` (``~/.claude`` or ``<repo>/.claude``)."""
    target = target_root / "skills" / SKILL_NAME / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render(command), encoding="utf-8")
    return target
