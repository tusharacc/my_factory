"""No long-term memory: the chat sees only the current conversation (the default)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from factory.chat.memory.base import MemoryContext, MemoryError, MemoryPlan, MemoryView


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoMemory:
    name = "none"
    title = "No memory"
    description = "Each conversation starts fresh; only its own earlier messages are sent."
    editable = False
    options_model: type[BaseModel] = Options

    def prepare(self, ctx: MemoryContext, question: str) -> MemoryPlan:
        return MemoryPlan()

    def record(self, ctx: MemoryContext, question: str, answer: str) -> None:
        pass

    def view(self, ctx: MemoryContext) -> MemoryView:
        return MemoryView(kind="none")

    def clear(self, ctx: MemoryContext) -> None:
        pass

    def settle(self, ctx: MemoryContext, timeout_s: float) -> str:
        return ""  # nothing runs after an answer: what was written is there

    def write(self, ctx: MemoryContext, name: str, text: str) -> None:
        raise MemoryError("there is no memory to edit: chat.memory.provider is 'none'")
