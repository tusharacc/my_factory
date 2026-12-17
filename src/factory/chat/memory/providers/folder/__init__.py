"""Folder memory (design §21.3): the agent keeps its own notes in a per-project folder.

Anthropic's memory-tool pattern: the agent gets a directory that persists across sessions and
is told to read it first and keep it up to date; the factory doesn't decide what is remembered.
The folder is ``~/.factory/chat/<project>/memory``, mounted writable at ``/memory`` (the code
stays read-only). After each answer the folder is scanned for secrets.
"""

from __future__ import annotations

import os
import shutil
from importlib.resources import files
from pathlib import Path, PurePosixPath

from jinja2 import Environment, StrictUndefined
from pydantic import BaseModel, ConfigDict, Field

from factory.chat.memory.base import (
    MemoryContext,
    MemoryError,
    MemoryFile,
    MemoryPlan,
    MemoryView,
    Mount,
)
from factory.redact import redact

INSIDE = Path("/memory")
README = """# Memory index

One line per file: what it holds. Read this first; keep it current.

(nothing remembered yet)
"""
MAX_FILES = 200
MAX_VIEW_BYTES = 256 * 1024  # per file, shown in the dashboard
SECRET_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY")


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_kb: int = Field(default=256, ge=16, le=4096)


class FolderMemory:
    name = "folder"
    title = "Memory folder"
    description = "The agent keeps its own notes for the project in a folder you can edit."
    editable = True
    options_model: type[BaseModel] = Options

    # ------------------------------------------------------------ interface

    def prepare(self, ctx: MemoryContext, question: str) -> MemoryPlan:
        root = self.root(ctx)
        root.mkdir(parents=True, exist_ok=True)
        if not (root / "README.md").exists():
            (root / "README.md").write_text(README, encoding="utf-8")
        size = self._size(root)
        max_kb = ctx.options.max_kb
        prompt = _render(
            path=str(INSIDE if ctx.container else root),
            max_kb=max_kb,
            size_kb=round(size / 1024, 1),
            over=size > max_kb * 1024,
        )
        n = len(self._files(root))
        return MemoryPlan(
            prompt=prompt,
            mounts=[Mount(root, INSIDE, writable=True)],
            writable=[root],
            used=f"memory folder: {n} file{'s' if n != 1 else ''}, {size / 1024:.1f} KB",
        )

    def record(self, ctx: MemoryContext, question: str, answer: str) -> None:
        """The agent has written what it wanted; make sure no secret stayed in it."""
        known = _known_secrets(ctx)
        for path in self._files(self.root(ctx)):
            text = path.read_text(encoding="utf-8", errors="replace")
            clean = redact(text)
            for value in known:
                clean = clean.replace(value, "[REDACTED]")
            if clean != text:
                path.write_text(clean, encoding="utf-8")

    def view(self, ctx: MemoryContext) -> MemoryView:
        root = self.root(ctx)
        out = []
        for path in self._files(root):
            raw = path.read_bytes()
            out.append(
                MemoryFile(
                    name=path.relative_to(root).as_posix(),
                    size=len(raw),
                    text=raw[:MAX_VIEW_BYTES].decode("utf-8", errors="replace"),
                )
            )
        out.sort(key=lambda f: (f.name != "README.md", f.name))
        return MemoryView(kind="files", files=out, total=len(out))

    def clear(self, ctx: MemoryContext) -> None:
        shutil.rmtree(self.root(ctx), ignore_errors=True)

    def write(self, ctx: MemoryContext, name: str, text: str) -> None:
        root = self.root(ctx)
        target = self._inside(root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            raise MemoryError(f"{name} is a link; only plain files can be edited")
        target.write_text(text, encoding="utf-8")

    # ------------------------------------------------------------ helpers

    def root(self, ctx: MemoryContext) -> Path:
        return ctx.home / "memory"

    def _files(self, root: Path) -> list[Path]:
        """Plain files only: a link the agent made could point anywhere on the host."""
        if not root.is_dir():
            return []
        found = []
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
            for f in filenames:
                p = Path(dirpath) / f
                if p.is_file() and not p.is_symlink():
                    found.append(p)
                if len(found) >= MAX_FILES:
                    return found
        return found

    def _size(self, root: Path) -> int:
        return sum(p.stat().st_size for p in self._files(root))

    @staticmethod
    def _inside(root: Path, name: str) -> Path:
        rel = PurePosixPath(name)
        if not name or rel.is_absolute() or ".." in rel.parts or name.startswith("~"):
            raise MemoryError(f"invalid memory file name: {name!r}")
        target = (root / rel).resolve()
        if root.resolve() not in target.parents:
            raise MemoryError(f"invalid memory file name: {name!r}")
        return target


def _render(**context: object) -> str:
    template = (files(__package__) / "prompt.md").read_text(encoding="utf-8")
    env = Environment(undefined=StrictUndefined, keep_trailing_newline=True, autoescape=False)
    return env.from_string(template).render(**context)


def _known_secrets(ctx: MemoryContext) -> list[str]:
    """Credential values the factory holds: stored logins and keys in the environment."""
    values = [os.environ.get(k, "") for k in SECRET_ENV]
    if ctx.paths.secrets.is_dir():
        for f in ctx.paths.secrets.iterdir():
            if f.is_file():
                values.append(f.read_text(encoding="utf-8", errors="replace").strip())
    return sorted({v for v in values if len(v) >= 12}, key=len, reverse=True)
