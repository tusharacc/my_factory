"""Hindsight memory (design §21.4): the factory decides what is remembered.

After each answer the exchange goes to Hindsight (retain: an LLM extracts facts, in Hindsight's
own queue); before each answer the facts relevant to the question are recalled into the prompt.
Hindsight runs in its own container (``service.py``); its API lives in ``client.py``. One bank
per project. With the default local Ollama model nothing leaves the Mac.
"""

from __future__ import annotations

import hashlib
import time
from datetime import UTC, datetime
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from factory.chat.memory.base import (
    MemoryContext,
    MemoryError,
    MemoryItem,
    MemoryPlan,
    MemoryView,
)
from factory.chat.memory.providers.hindsight import service
from factory.chat.memory.providers.hindsight.client import Fact, HindsightClient
from factory.chat.memory.scrub import scrub
from factory.containers.docker import Docker

IMAGE = (
    "images.hindsight.ai/hindsight:1.3.2"
    "@sha256:ca6b4698ea4ce9f1df45cd539fa3f558939ac4a6e6917af0f4c5c0603ec94272"
)
QUERY_CHARS = 1500  # Hindsight caps a recall query at 500 tokens
QUESTION_CHARS = 8_000  # what the developer said is what matters…
ANSWER_CHARS = 2_000  # …the answer's opening (summary first) is context, not the facts
CONTEXT = (
    "a conversation with the developer about the {project} project. Remember what the "
    "developer states, decides, prefers or corrects; the assistant's reply is context only, "
    "not facts to remember (it often just describes what the code does not contain yet)"
)


class LlmOptions(BaseModel):
    """The LLM Hindsight uses to extract facts (passed as HINDSIGHT_API_LLM_*)."""

    model_config = ConfigDict(extra="forbid")
    provider: Literal["ollama"] = "ollama"  # cloud providers need a key store: later
    model: str = "qwen2.5:14b-instruct"
    base_url: str = "http://host.docker.internal:11434/v1"  # Ollama on the Mac
    # Ollama's default context is too small for extraction (3k-token chunks + output); 16k
    # is enough and keeps a 14B model near 13 GB (32k took 18 GB and swapped a 36 GB Mac)
    num_ctx: int = Field(default=16384, ge=8192)
    max_completion_tokens: int = Field(default=8192, ge=4096)  # must exceed the 3000 chunk
    # Hindsight's defaults (32 calls at once, 120 s) suit a cloud API; one local model answers
    # one call at a time, so queued calls time out and facts are lost
    max_concurrent: int = Field(default=1, ge=1)
    timeout_s: int = Field(default=600, ge=60)


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str | None = None  # an existing Hindsight; then the factory runs no container
    image: str = IMAGE
    port: int = Field(default=4688, ge=1024, le=65535)  # published on 127.0.0.1 only
    ui_port: int = Field(default=4689, ge=0, le=65535)  # Hindsight's own UI; 0: not published
    memory: str = "3g"
    idle_minutes: int = Field(default=60, ge=0)  # stop the container when unused; 0: never
    budget: Literal["low", "mid", "high"] = "mid"
    max_tokens: int = Field(default=2000, ge=200, le=8000)  # recalled facts in the prompt
    start_wait_s: int = Field(default=300, ge=0)  # record() waits this long for a start
    worker_slots: int = Field(default=3, ge=3)  # Hindsight tasks at once (2 kept for upkeep)
    observations: bool = False  # Hindsight's consolidated insights: a second LLM pass each
    llm: LlmOptions = LlmOptions()


class HindsightMemory:
    name = "hindsight"
    title = "Hindsight"
    description = (
        "Facts are extracted from each exchange by a local model and the relevant ones are "
        "recalled before each answer (runs in its own container)."
    )
    editable = False
    options_model: type[BaseModel] = Options
    # tests replace these
    transport: httpx.BaseTransport | None = None
    docker: Docker | None = None
    poll_s: float = 3.0

    def __init__(self) -> None:
        self._failed_base: dict[str, int] = {}

    # ------------------------------------------------------------ interface

    def prepare(self, ctx: MemoryContext, question: str) -> MemoryPlan:
        client = self._client(ctx)
        try:
            if not client.healthy():
                raise MemoryError(self._not_up(ctx))
            self._touch(ctx)
            facts = client.recall(
                bank(ctx),
                question[:QUERY_CHARS],
                budget=ctx.options.budget,
                max_tokens=ctx.options.max_tokens,
            )
        finally:
            client.close()
        if not facts:
            return MemoryPlan(used="hindsight: nothing relevant remembered yet")
        n = len(facts)
        return MemoryPlan(
            prompt=_prompt(facts), used=f"hindsight: {n} fact{'s' if n != 1 else ''} recalled"
        )

    def record(self, ctx: MemoryContext, question: str, answer: str) -> None:
        client = self._client(ctx)
        try:
            deadline = time.monotonic() + ctx.options.start_wait_s
            while not client.healthy():  # e.g. the first question started it
                if time.monotonic() >= deadline:
                    raise MemoryError("Hindsight isn't running: this exchange wasn't remembered")
                time.sleep(self.poll_s)
            reply = answer if len(answer) <= ANSWER_CHARS else answer[:ANSWER_CHARS] + " […]"
            content = scrub(
                f"Developer: {question[:QUESTION_CHARS]}\n\nAssistant: {reply}", ctx.paths
            )
            client.ensure_bank(bank(ctx))
            client.retain(
                bank(ctx),
                content,
                context=CONTEXT.format(project=ctx.project_name),
                # the same question again in the same conversation replaces, never duplicates
                document_id=hashlib.sha256(f"{ctx.chat_id}\0{question}".encode()).hexdigest()[:24],
                timestamp=datetime.now(UTC).isoformat(timespec="seconds"),
                metadata={"source": "factory-chat", "chat_id": ctx.chat_id},
            )
        finally:
            client.close()

    def view(self, ctx: MemoryContext) -> MemoryView:
        note = self._ui_note(ctx)
        client = self._client(ctx)
        try:
            if not client.healthy():
                return MemoryView(kind="items", note=f"Hindsight isn't running. {note}".strip())
            facts, total = client.list(bank(ctx))
            failed = client.failed(bank(ctx))
        finally:
            client.close()
        items = [MemoryItem(id=f.id, text=f.text, type=f.type, when=f.when) for f in facts]
        if failed:
            lost = f"{failed} exchange(s) couldn't be turned into facts (see Hindsight's log)."
            note = f"{lost} {note}".strip()
        return MemoryView(kind="items", items=items, total=total, note=note)

    def clear(self, ctx: MemoryContext) -> None:
        client = self._client(ctx)
        try:
            if not client.healthy():
                raise MemoryError("Hindsight isn't running; start a chat to start it, then clear")
            client.delete_bank(bank(ctx))  # facts, documents and queued extractions
        finally:
            client.close()

    def write(self, ctx: MemoryContext, name: str, text: str) -> None:
        raise MemoryError("Hindsight's facts are edited in its own UI, not here")

    def settle(self, ctx: MemoryContext, timeout_s: float) -> str:
        """Start Hindsight if needed, then wait until fact extraction has caught up; say how
        many extractions failed since the first settle of this provider object."""
        deadline = time.monotonic() + timeout_s
        client = self._client(ctx)
        try:
            if ctx.options.url:
                if not client.healthy():
                    raise MemoryError(f"Hindsight at {ctx.options.url} doesn't answer")
            else:
                service.start(self._docker(ctx), ctx.options)  # (re)created if settings changed
            while not client.healthy():
                if time.monotonic() >= deadline:
                    raise MemoryError(f"Hindsight didn't come up within {timeout_s:.0f}s")
                time.sleep(self.poll_s)
            self._touch(ctx)
            while (left := client.pending(bank(ctx))) > 0:
                if time.monotonic() >= deadline:
                    raise MemoryError(f"Hindsight is still extracting facts ({left} left)")
                time.sleep(self.poll_s)
            failed = client.failed(bank(ctx))
        finally:
            client.close()
        base = self._failed_base.setdefault(bank(ctx), failed)
        n = failed - base
        return f"{n} fact extraction(s) failed" if n else ""

    # ------------------------------------------------------------ helpers

    def _client(self, ctx: MemoryContext) -> HindsightClient:
        url = ctx.options.url or f"http://127.0.0.1:{ctx.options.port}"
        return HindsightClient(url, transport=self.transport)

    def _docker(self, ctx: MemoryContext) -> Docker:
        return self.docker or ctx.docker or Docker()

    def _not_up(self, ctx: MemoryContext) -> str:
        if ctx.options.url:
            return f"Hindsight at {ctx.options.url} doesn't answer"
        err = service.take_error()
        if err:
            return f"Hindsight couldn't start: {err}"
        service.start_in_background(self._docker(ctx), ctx.options)
        return "Hindsight is starting (the first start downloads its models: a few minutes)"

    def _touch(self, ctx: MemoryContext) -> None:
        if ctx.options.url:
            return
        docker = self._docker(ctx)
        if service.outdated_once(docker, ctx.options):  # settings changed: recreate it
            service.start_in_background(docker, ctx.options)
        service.touch(docker, ctx.options.idle_minutes)

    @staticmethod
    def _ui_note(ctx: MemoryContext) -> str:
        if ctx.options.url or not ctx.options.ui_port:
            return ""
        return f"Browse and correct facts in Hindsight's UI: http://127.0.0.1:{ctx.options.ui_port}"


def bank(ctx: MemoryContext) -> str:
    return f"factory-{ctx.project_id}"


def _prompt(facts: list[Fact]) -> str:
    lines = [
        "## Memory",
        "",
        "Facts remembered from earlier conversations with the developer about this project "
        "(oldest first where dated). Use them when they bear on the question. They may be out "
        "of date: the code and the documents in the repository win when they disagree; say so.",
        "",
    ]
    for f in sorted(facts, key=lambda f: f.when or "~"):
        lines.append(f"- {f.text}" + (f" ({f.when})" if f.when else ""))
    return "\n".join(lines)
