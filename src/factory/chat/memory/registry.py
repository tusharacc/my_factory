"""The memory providers (ADR-20). This dict is the only place a provider is named: adding or
removing one is its folder under ``providers/`` plus one line here."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from factory.chat.memory.base import MemoryContext, MemoryProvider
from factory.chat.memory.providers.folder import FolderMemory
from factory.chat.memory.providers.hindsight import HindsightMemory
from factory.chat.memory.providers.none import NoMemory
from factory.containers.docker import Docker
from factory.core.config import ConfigError, FactoryConfig
from factory.core.paths import FactoryPaths

PROVIDERS: dict[str, type[MemoryProvider]] = {
    "none": NoMemory,
    "folder": FolderMemory,
    "hindsight": HindsightMemory,
}


def provider_for(cfg: FactoryConfig) -> tuple[MemoryProvider, Any]:
    """The configured provider and its validated options. Errors name the config path."""
    name = cfg.chat.memory.provider
    cls = PROVIDERS.get(name)
    if cls is None:
        known = ", ".join(sorted(PROVIDERS))
        raise ConfigError(f"chat.memory.provider: unknown provider {name!r} (known: {known})")
    provider = cls()
    try:
        options = provider.options_model.model_validate(cfg.chat.memory.options)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        path = "chat.memory.options" + (f".{where}" if where else "")
        raise ConfigError(f"{path}: {first['msg']}") from exc
    return provider, options


def open_memory(
    paths: FactoryPaths,
    cfg: FactoryConfig,
    project_id: str,
    project_name: str,
    *,
    container: bool,
    docker: Docker | None = None,
    chat_id: str = "",
) -> tuple[MemoryProvider, MemoryContext]:
    """A project's memory: its provider and the context to call it with. Raises ConfigError."""
    provider, options = provider_for(cfg)
    ctx = MemoryContext(
        project_id=project_id,
        project_name=project_name,
        chat_id=chat_id,
        paths=paths,
        options=options,
        container=container,
        docker=docker,
    )
    return provider, ctx
