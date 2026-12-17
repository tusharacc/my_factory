"""A project's memory as JSON, shared by the API and the CLI (design §21.5)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from factory.chat.memory.base import MemoryContext, MemoryProvider
from factory.chat.memory.registry import PROVIDERS


def memory_view(provider: MemoryProvider, ctx: MemoryContext) -> dict[str, Any]:
    view = provider.view(ctx)
    return {
        "provider": provider.name,
        "title": provider.title,
        "description": provider.description,
        "editable": provider.editable,
        "providers": sorted(PROVIDERS),
        "view": asdict(view),
    }
