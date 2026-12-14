"""Optional, removable features (design §19.3, ADR-18).

An extension is a module under ``factory/extensions/<name>/`` that exposes ``extension``, an
object following :class:`Extension`. ``REGISTRY`` below is the only place the core names one;
deleting an extension's folder and its line here removes it from the code. Whether it is on is
``extensions.<name>.enabled`` in ``~/.factory/config.yaml``.

The core gives every extension the same surface, so the dashboard holds no extension code:

- ``factory ext list | install <name> | remove <name>``;
- per-project actions run as background jobs (``extensions/jobs.py``) with ``ext.<name>.*``
  events;
- a per-project *view model* (actions, runs) shown by a generic dashboard tab;
- output files served from a sandboxed origin with signed links (``signing.py``, ADR-19).
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import typer
from pydantic import BaseModel, ValidationError
from ruamel.yaml import YAML

from factory.core.config import ExtensionConfig, FactoryConfig
from factory.core.db import Database
from factory.core.models import Project
from factory.core.paths import FactoryPaths

REGISTRY: dict[str, str] = {
    "archify": "factory.extensions.archify",
}


class ExtensionError(Exception):
    """A user-facing extension problem."""


@dataclass(frozen=True)
class ProjectInfo:
    id: str
    name: str
    path: Path
    branch: str | None
    stack: list[str]
    remote: str | None = None

    @classmethod
    def of(cls, p: Project) -> ProjectInfo:
        return cls(
            p.id, p.name, Path(p.path), p.default_branch, p.stack.get("languages", []), p.remote
        )


@dataclass
class ExtContext:
    paths: FactoryPaths
    db: Database
    cfg: FactoryConfig  # global configuration
    settings: Any  # the extension's validated settings model
    name: str
    say: Callable[[str], None] = field(default=lambda _m: None)

    @property
    def home(self) -> Path:
        """Where the extension keeps its files: ``~/.factory/extensions/<name>``."""
        return self.paths.home / "extensions" / self.name


class Action(BaseModel):
    id: str
    label: str
    hint: str = ""
    # option name → allowed values (the first is the default); shown as a picker
    options: dict[str, list[str]] = {}


class Run(BaseModel):
    """One output of an action, newest first in the view."""

    id: str
    title: str
    status: str  # ok | failed
    at: str | None = None
    commit: str | None = None
    message: str = ""
    path: str | None = None  # HTML entry, relative to the project's output folder
    log: str | None = None  # text log, relative to the project's output folder


class View(BaseModel):
    ready: bool  # installed and usable; otherwise ``message`` says what to do
    message: str = ""
    actions: list[Action] = []
    runs: list[Run] = []


class Extension(Protocol):
    name: str
    title: str
    description: str
    settings_model: type[BaseModel]

    def installed(self, ctx: ExtContext) -> bool: ...
    def install(self, ctx: ExtContext, ref: str | None) -> None: ...
    def remove(self, ctx: ExtContext, keep_outputs: bool) -> None: ...
    def output_dir(self, ctx: ExtContext, project_id: str) -> Path: ...
    def view(self, ctx: ExtContext, project: ProjectInfo) -> View: ...
    def run(
        self, ctx: ExtContext, project: ProjectInfo, action: str, options: dict[str, str]
    ) -> Run: ...
    def register_cli(self, app: typer.Typer) -> None: ...


def load(name: str) -> Extension:
    if name not in REGISTRY:
        known = ", ".join(sorted(REGISTRY)) or "none"
        raise ExtensionError(f"unknown extension {name!r} (available: {known})")
    module = importlib.import_module(REGISTRY[name])
    ext: Extension = module.extension
    return ext


def config_of(cfg: FactoryConfig, name: str) -> ExtensionConfig:
    return cfg.extensions.get(name) or ExtensionConfig()


def is_enabled(cfg: FactoryConfig, name: str) -> bool:
    return name in REGISTRY and config_of(cfg, name).enabled


def enabled(cfg: FactoryConfig) -> list[Extension]:
    unknown = sorted(n for n, c in cfg.extensions.items() if c.enabled and n not in REGISTRY)
    if unknown:
        raise ExtensionError(f"extensions.{unknown[0]}: no such extension is installed")
    return [load(n) for n in REGISTRY if is_enabled(cfg, n)]


def settings_for(ext: Extension, cfg: FactoryConfig) -> Any:
    raw = config_of(cfg, ext.name).settings
    try:
        return ext.settings_model.model_validate(raw)
    except ValidationError as exc:
        err = exc.errors()[0]
        loc = ".".join(str(p) for p in err["loc"])
        raise ExtensionError(f"extensions.{ext.name}.settings.{loc}: {err['msg']}") from exc


def context_for(
    ext: Extension,
    paths: FactoryPaths,
    db: Database,
    cfg: FactoryConfig,
    say: Callable[[str], None] | None = None,
) -> ExtContext:
    return ExtContext(paths, db, cfg, settings_for(ext, cfg), ext.name, say or (lambda _m: None))


def set_enabled(paths: FactoryPaths, name: str, on: bool) -> None:
    """Turn an extension on or off in ``~/.factory/config.yaml``, keeping comments."""
    yaml = YAML()  # round-trip: comments and order survive
    yaml.preserve_quotes = True
    path = paths.config_file
    data = yaml.load(path.read_text(encoding="utf-8")) if path.exists() else None
    if data is None:
        data = {}
    exts = data.setdefault("extensions", {})
    entry = exts.setdefault(name, {})
    entry["enabled"] = on
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        yaml.dump(data, fh)
