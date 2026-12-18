"""The interface between the chat and a memory provider (design §21.2, ADR-20).

The chat only ever calls these methods; a provider never sees the chat's internals. A
provider is a folder under ``providers/`` plus one line in ``registry.PROVIDERS``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from factory.containers.docker import Docker
from factory.core.paths import FactoryPaths


class MemoryError(Exception):
    """A provider couldn't do what was asked. ``str()`` is shown to the developer."""


@dataclass(frozen=True)
class Mount:
    """A host folder the chat container gets at ``inside`` (container mode only)."""

    host: Path
    inside: Path
    writable: bool = True


@dataclass
class MemoryContext:
    """Everything a provider may know about the question being answered."""

    project_id: str
    project_name: str
    chat_id: str
    paths: FactoryPaths
    options: Any  # the provider's validated options model
    container: bool  # the chat runs in a container (paths inside differ from the host's)
    docker: Docker | None = None

    @property
    def home(self) -> Path:
        """The provider's own storage for this project, under the factory home."""
        return self.paths.home / "chat" / self.project_id


@dataclass
class MemoryPlan:
    """What a provider gives one question."""

    prompt: str = ""  # added to the chat prompt under "Memory"
    mounts: list[Mount] = field(default_factory=list)
    writable: list[Path] = field(default_factory=list)  # host paths the agent may write
    used: str = ""  # shown under the answer, e.g. "memory: 4 facts"
    note: str = ""  # shown when memory failed, e.g. "memory unavailable: …"


@dataclass
class MemoryFile:
    name: str
    size: int
    text: str


@dataclass
class MemoryItem:
    id: str
    text: str
    type: str = ""
    when: str = ""


@dataclass
class MemoryView:
    """What the dashboard shows: the files the agent keeps, or the items a service holds."""

    kind: Literal["none", "files", "items"]
    files: list[MemoryFile] = field(default_factory=list)
    items: list[MemoryItem] = field(default_factory=list)
    total: int = 0
    note: str = ""


class MemoryProvider(Protocol):
    name: str
    title: str  # e.g. "Memory folder"
    description: str  # one line for the dashboard
    editable: bool  # the developer can edit what is remembered (``write``)
    options_model: type[BaseModel]

    def prepare(self, ctx: MemoryContext, question: str) -> MemoryPlan:
        """Before the answer: prompt text and mounts. May raise; the chat then answers
        without memory and shows why."""
        ...

    def record(self, ctx: MemoryContext, question: str, answer: str) -> None:
        """After the answer, in the background. Errors are logged, never shown as a failure."""
        ...

    def view(self, ctx: MemoryContext) -> MemoryView: ...

    def clear(self, ctx: MemoryContext) -> None: ...

    def write(self, ctx: MemoryContext, name: str, text: str) -> None:
        """Replace one remembered file (``editable`` providers only)."""
        ...

    def settle(self, ctx: MemoryContext, timeout_s: float) -> str:
        """Block until the provider is up and everything recorded so far can be recalled
        (the evaluation needs this; the chat never waits). Returns a note on what was lost
        ("" if nothing); raises MemoryError on timeout."""
        ...
