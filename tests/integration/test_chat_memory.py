"""M8 chat memory (design §21): a provider plug-in behind ``chat.memory``; the folder provider."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel, ConfigDict

from factory.chat.memory import registry
from factory.chat.memory.base import MemoryContext, MemoryError, MemoryPlan, MemoryView, Mount
from factory.chat.memory.providers.folder import FolderMemory
from factory.chat.memory.registry import open_memory, provider_for
from factory.chat.service import ChatService, create_chat, get_chat
from factory.containers.runtime import HostRuntime
from factory.core.config import ConfigError, load_config
from factory.core.db import Database
from factory.core.paths import FactoryPaths
from factory.core.projects import register
from tests.integration.test_engine import Fakes, step

FOLDER = "chat: {memory: {provider: folder}}\n"


def _chat(db: Database, repo: Path) -> tuple[str, str]:
    with db.session() as s:
        project, _ = register(s, repo)
        return create_chat(s, project).id, project.id


def _service(db: Database, home: FactoryPaths, fakes: Fakes, **kw: Any) -> ChatService:
    return ChatService(
        db=db,
        paths=home,
        backends=fakes.registry(),
        runtime=HostRuntime(),
        idle_stop=False,
        memory_async=False,
        **kw,
    )


def _memory_dir(home: FactoryPaths, pid: str) -> Path:
    return home.home / "chat" / pid / "memory"


def _stored(db: Database, cid: str) -> list[Any]:
    with db.session() as s:
        return [(m.role, m.memory) for m in get_chat(s, cid).messages]


# ------------------------------------------------------------------ the default


def test_no_memory_by_default(db: Database, home: FactoryPaths, local_repo: Path) -> None:
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="an answer")]
    cid, pid = _chat(db, local_repo)
    reply = _service(db, home, fakes).ask(cid, "q")

    assert reply["memory"] is None
    req = fakes.claude.calls[0]
    assert "## Memory" not in req.prompt and req.writable_dirs == []
    assert not _memory_dir(home, pid).exists()


# ------------------------------------------------------------------ folder provider


def test_folder_memory_is_offered_written_and_carried_to_the_next_conversation(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    """AC-19.4: the agent is told about the folder, may write it, and what it wrote is there
    for a new conversation (the agent reads it itself)."""
    (local_repo / ".factory.yaml").write_text(FOLDER)
    cid, pid = _chat(db, local_repo)
    mem = _memory_dir(home, pid)
    led = "# Hardware\n\n- 64x32 HUB75 panel on GPIO; retro LED animation at 30 fps\n"
    fakes = Fakes()
    fakes.claude.script["chat"] = [
        step(message="noted", files={str(mem / "hardware.md"): led}),
        step(message="it's the 64x32 panel"),
    ]
    svc = _service(db, home, fakes)

    first = svc.ask(cid, "the panel is a 64x32 HUB75; animate at 30 fps")
    req = fakes.claude.calls[0]
    assert "## Memory" in req.prompt and str(mem) in req.prompt
    assert f"{mem}/README.md" in req.prompt
    assert req.writable_dirs == [mem]
    assert (mem / "README.md").read_text().startswith("# Memory index")
    assert first["memory"] == "memory folder: 1 file, 0.1 KB"

    with db.session() as s:
        from factory.core.models import Project

        other = create_chat(s, s.get(Project, pid)).id  # type: ignore[arg-type]
    second = svc.ask(other, "which panel do I have?")
    assert (mem / "hardware.md").read_text() == led
    assert second["memory"].startswith("memory folder: 2 files")
    assert _stored(db, other)[-1] == ("assistant", second["memory"])


def test_memory_prompt_asks_to_consolidate_when_over_the_limit(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    (local_repo / ".factory.yaml").write_text(
        "chat: {memory: {provider: folder, options: {max_kb: 16}}}\n"
    )
    cid, pid = _chat(db, local_repo)
    mem = _memory_dir(home, pid)
    mem.mkdir(parents=True)
    (mem / "notes.md").write_text("x" * 20_000)
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="ok")]
    _service(db, home, fakes).ask(cid, "q")
    assert "over the limit" in fakes.claude.calls[0].prompt


def test_secrets_the_agent_wrote_are_redacted(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    """AC-19.7: no secret stays in memory: token-shaped strings and stored credentials."""
    (local_repo / ".factory.yaml").write_text(FOLDER)
    home.ensure()
    home.secrets.mkdir(parents=True, exist_ok=True)
    stored = "plain-stored-secret-value-123"
    (home.secrets / "gemini.key").write_text(stored + "\n")
    cid, pid = _chat(db, local_repo)
    mem = _memory_dir(home, pid)
    leaked = f"token ghp_{'a' * 30} and key {stored}\n"
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="ok", files={str(mem / "env.md"): leaked})]
    _service(db, home, fakes).ask(cid, "here is my setup")

    text = (mem / "env.md").read_text()
    assert "ghp_" not in text and stored not in text
    assert text.count("[REDACTED]") == 2


def test_folder_view_write_and_clear(home: FactoryPaths, local_repo: Path, tmp_path: Path) -> None:
    """AC-19.6: the developer can see, edit and clear what is remembered."""
    cfg = load_config(home, local_repo).model_copy(deep=True)
    cfg.chat.memory.provider = "folder"
    provider, ctx = open_memory(home, cfg, "p1", "demo", container=False)
    assert provider.view(ctx).files == []

    plan = provider.prepare(ctx, "q")
    provider.write(ctx, "decisions/led.md", "use 30 fps\n")
    outside = tmp_path / "outside.txt"
    outside.write_text("host file")
    (ctx.home / "memory" / "link.md").symlink_to(outside)  # an agent-made link is never shown

    view = provider.view(ctx)
    assert [f.name for f in view.files] == ["README.md", "decisions/led.md"]
    assert view.files[1].text == "use 30 fps\n"
    assert plan.mounts == [Mount(ctx.home / "memory", Path("/memory"))]

    for bad in ("../escape.md", "/etc/passwd", "", "~/x", "link.md"):
        with pytest.raises(MemoryError):
            provider.write(ctx, bad, "x")
    assert outside.read_text() == "host file"

    provider.clear(ctx)
    assert not (ctx.home / "memory").exists()
    assert provider.view(ctx).files == []


def test_container_mode_names_the_mounted_path(home: FactoryPaths, local_repo: Path) -> None:
    cfg = load_config(home, local_repo).model_copy(deep=True)
    cfg.chat.memory.provider = "folder"
    provider, ctx = open_memory(home, cfg, "p1", "demo", container=True)
    plan = provider.prepare(ctx, "q")
    assert "`/memory`" in plan.prompt and str(home.home) not in plan.prompt


# ------------------------------------------------------------------ plug and play


class FakeOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fail: str = ""  # "prepare" | "record" | "slow"


class FakeMemory:
    """A provider registered only for the test: the chat knows nothing else about it."""

    name = "fake"
    title = "Fake memory"
    description = "for tests"
    editable = False
    options_model: type[BaseModel] = FakeOptions
    recorded: ClassVar[list[tuple[str, str]]] = []

    def prepare(self, ctx: MemoryContext, question: str) -> MemoryPlan:
        if ctx.options.fail == "prepare":
            raise RuntimeError("bank offline")
        if ctx.options.fail == "slow":
            time.sleep(2)
        return MemoryPlan(prompt="## Memory\n\n- the panel is 64x32", used="memory: 1 fact")

    def record(self, ctx: MemoryContext, question: str, answer: str) -> None:
        if ctx.options.fail == "record":
            raise RuntimeError("write failed")
        FakeMemory.recorded.append((question, answer))

    def view(self, ctx: MemoryContext) -> MemoryView:
        return MemoryView(kind="items", total=len(FakeMemory.recorded))

    def clear(self, ctx: MemoryContext) -> None:
        FakeMemory.recorded.clear()

    def write(self, ctx: MemoryContext, name: str, text: str) -> None:
        raise MemoryError("read-only")


@pytest.fixture
def fake_provider(monkeypatch: pytest.MonkeyPatch) -> type[FakeMemory]:
    """AC-19.3: a provider is one registry line; nothing else in the chat changes."""
    monkeypatch.setitem(registry.PROVIDERS, "fake", FakeMemory)
    FakeMemory.recorded = []
    return FakeMemory


def test_a_registered_provider_is_used_and_records_the_exchange(
    db: Database, home: FactoryPaths, local_repo: Path, fake_provider: type[FakeMemory]
) -> None:
    (local_repo / ".factory.yaml").write_text("chat: {memory: {provider: fake}}\n")
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="64x32, as you said")]
    cid, _ = _chat(db, local_repo)
    reply = _service(db, home, fakes).ask(cid, "which panel?")

    prompt = fakes.claude.calls[0].prompt
    assert "- the panel is 64x32" in prompt
    assert prompt.index("the panel is 64x32") < prompt.index("which panel?")
    assert reply["memory"] == "memory: 1 fact"
    assert fake_provider.recorded == [("which panel?", "64x32, as you said")]


@pytest.mark.parametrize(
    ("fail", "note"),
    [("prepare", "memory unavailable: bank offline"), ("slow", "memory unavailable: it took")],
)
def test_the_chat_answers_when_memory_fails(
    db: Database,
    home: FactoryPaths,
    local_repo: Path,
    fake_provider: type[FakeMemory],
    fail: str,
    note: str,
) -> None:
    """AC-19.5: memory down → the answer still comes, saying memory wasn't used."""
    (local_repo / ".factory.yaml").write_text(
        f"chat: {{memory: {{provider: fake, options: {{fail: {fail}}}}}}}\n"
    )
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="an answer")]
    cid, _ = _chat(db, local_repo)
    reply = _service(db, home, fakes, memory_timeout_s=0.2).ask(cid, "q")

    assert reply["role"] == "assistant" and reply["text"] == "an answer"
    assert reply["memory"].startswith(note)
    assert "the panel is 64x32" not in fakes.claude.calls[0].prompt


def test_a_failed_record_is_logged_not_shown(
    db: Database, home: FactoryPaths, local_repo: Path, fake_provider: type[FakeMemory]
) -> None:
    (local_repo / ".factory.yaml").write_text(
        "chat: {memory: {provider: fake, options: {fail: record}}}\n"
    )
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="an answer")]
    lines: list[str] = []
    cid, _ = _chat(db, local_repo)
    reply = _service(db, home, fakes, on_line=lines.append).ask(cid, "q")
    assert reply["role"] == "assistant"
    assert lines == ["memory: fake couldn't record: write failed"]


def test_nothing_is_recorded_for_an_error_reply(
    db: Database, home: FactoryPaths, local_repo: Path, fake_provider: type[FakeMemory]
) -> None:
    from factory.backends.base import ErrorKind

    (local_repo / ".factory.yaml").write_text("chat: {memory: {provider: fake}}\n")
    fakes = Fakes()
    for b in (fakes.claude, fakes.codex, fakes.gemini):
        b.script["chat"] = [step(error=ErrorKind.OTHER)]
    cid, _ = _chat(db, local_repo)
    reply = _service(db, home, fakes).ask(cid, "q")
    assert reply["role"] == "error" and fake_provider.recorded == []


def test_an_unknown_provider_names_the_known_ones(
    db: Database, home: FactoryPaths, local_repo: Path
) -> None:
    (local_repo / ".factory.yaml").write_text("chat: {memory: {provider: hindsite}}\n")
    cfg = load_config(home, local_repo)
    with pytest.raises(
        ConfigError, match=r"chat\.memory\.provider: unknown .*folder, hindsight, none"
    ):
        provider_for(cfg)

    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="still answered")]
    cid, _ = _chat(db, local_repo)
    reply = _service(db, home, fakes).ask(cid, "q")
    assert reply["text"] == "still answered"
    assert "unknown provider 'hindsite'" in reply["memory"]


def test_provider_options_are_validated_with_their_path(
    home: FactoryPaths, local_repo: Path
) -> None:
    (local_repo / ".factory.yaml").write_text(
        "chat: {memory: {provider: folder, options: {max_kb: 1}}}\n"
    )
    with pytest.raises(ConfigError, match=r"chat\.memory\.options\.max_kb"):
        provider_for(load_config(home, local_repo))
    (local_repo / ".factory.yaml").write_text(
        "chat: {memory: {provider: folder, options: {colour: red}}}\n"
    )
    with pytest.raises(ConfigError, match=r"chat\.memory\.options\.colour"):
        provider_for(load_config(home, local_repo))


def test_every_registered_provider_fits_the_interface(home: FactoryPaths) -> None:
    for name, cls in registry.PROVIDERS.items():
        p = cls()
        assert p.name == name and p.title and p.description
        assert p.options_model.model_validate({}) is not None
    assert isinstance(FolderMemory(), FolderMemory)
