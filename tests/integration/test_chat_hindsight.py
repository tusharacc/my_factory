"""M8 Hindsight provider (design §21.4) against a fake Hindsight (HTTP) and a fake Docker."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from factory.chat.memory.base import MemoryError
from factory.chat.memory.providers.hindsight import HindsightMemory, bank, service
from factory.chat.memory.registry import open_memory
from factory.chat.service import ChatService, create_chat
from factory.containers.docker import Docker, Result
from factory.containers.runtime import HostRuntime
from factory.core.config import load_config
from factory.core.db import Database
from factory.core.paths import FactoryPaths
from factory.core.projects import register
from tests.integration.test_engine import Fakes, step

HINDSIGHT = "chat: {memory: {provider: hindsight, options: {start_wait_s: 0}}}\n"


class FakeHindsight:
    """Banks of facts; retain stores the content as one fact (the real one extracts several)."""

    def __init__(self) -> None:
        self.up = True
        self.banks: dict[str, list[dict[str, Any]]] = {}
        self.requests: list[tuple[str, str, Any]] = []
        self.pending = 0  # retains still being extracted
        self.failed = 0  # retains whose extraction failed

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.requests.append((request.method, path, body))
        if not self.up:
            raise httpx.ConnectError("connection refused")
        if path == "/health":
            return httpx.Response(200, json={"status": "healthy"})
        parts = path.split("/")  # ['', 'v1', 'default', 'banks', bank, ...]
        name, rest = parts[4], "/".join(parts[5:])
        facts = self.banks.get(name)
        if request.method == "PUT" and rest == "":
            self.banks.setdefault(name, [])
            return httpx.Response(200, json={"bank_id": name})
        if facts is None:
            return httpx.Response(404, json={"detail": "bank not found"})
        if request.method == "DELETE" and rest == "":
            del self.banks[name]
            self.failed = self.pending = 0
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and rest == "memories":
            for item in body["items"]:
                facts.append(
                    {
                        "id": f"m{len(facts) + 1}",
                        "text": item["content"],
                        "type": "world",
                        "mentioned_at": item["timestamp"],
                    }
                )
            return httpx.Response(200, json={"success": True, "operation_id": "op1"})
        if request.method == "POST" and rest == "memories/recall":
            words = set(body["query"].lower().split())
            hits = [f for f in facts if words & set(f["text"].lower().split())]
            return httpx.Response(200, json={"results": hits})
        if request.method == "GET" and rest == "memories/list":
            return httpx.Response(200, json={"items": facts, "total": len(facts)})
        if request.method == "GET" and rest == "operations":
            status = request.url.params["status"]
            assert request.url.params["type"] == "retain"
            if status == "failed":
                return httpx.Response(200, json={"operations": [], "total": self.failed})
            left = self.pending if status == "pending" else 0
            if self.pending:
                self.pending -= 1  # one poll later, one fewer
            return httpx.Response(200, json={"operations": [], "total": left})
        if request.method == "DELETE" and rest == "memories":
            facts.clear()
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404)


class FakeDocker(Docker):
    def __init__(self) -> None:
        super().__init__("docker")
        self.calls: list[tuple[str, ...]] = []
        self.containers: dict[str, dict[str, str]] = {}  # name → labels (+ state)
        self.images: set[str] = set()
        self.on_start: Any = None

    def run(
        self, *args: str, check: bool = True, timeout: int = 600, stdin: str | None = None
    ) -> Result:
        self.calls.append(args)
        if args[:1] == ("info",):
            return Result(0, "27\n", "")
        if args[:2] == ("image", "inspect"):
            return Result(0 if args[2] in self.images else 1, "", "")
        if args[:1] == ("pull",):
            self.images.add(args[1])
            return Result(0, "", "")
        if args[:2] == ("container", "inspect"):
            c = self.containers.get(args[-1])
            if c is None:
                return Result(1, "", "no such container")
            if "State" in args[3]:
                return Result(0, c["state"] + "\n", "")
            key = args[3].split('"')[1]
            return Result(0, c.get(key, "") + "\n", "")
        if args[:1] == ("create",):
            labels = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "--label")
            self.containers[args[args.index("--name") + 1]] = {**labels, "state": "created"}
            return Result(0, "id\n", "")
        if args[:1] == ("start",):
            self.containers[args[1]]["state"] = "running"
            if self.on_start:
                self.on_start()
            return Result(0, "", "")
        if args[:1] == ("rm",):
            self.containers.pop(args[-1], None)
            return Result(0, "", "")
        if args[:1] == ("stop",):
            if args[-1] in self.containers:
                self.containers[args[-1]]["state"] = "exited"
            return Result(0, "", "")
        return Result(0, "", "")

    def installed(self) -> bool:
        return True

    def verbs(self) -> list[str]:
        return [c[0] for c in self.calls if c[0] in ("pull", "create", "start", "rm", "stop")]


@pytest.fixture
def hs(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[FakeHindsight, FakeDocker]]:
    fake, docker = FakeHindsight(), FakeDocker()
    monkeypatch.setattr(HindsightMemory, "transport", httpx.MockTransport(fake.handler))
    monkeypatch.setattr(HindsightMemory, "docker", docker)
    monkeypatch.setattr(HindsightMemory, "poll_s", 0.01)
    service.reset()
    yield fake, docker
    service.reset()


def _chat(db: Database, repo: Path) -> tuple[str, str]:
    with db.session() as s:
        project, _ = register(s, repo)
        return create_chat(s, project).id, project.id


def _service(db: Database, home: FactoryPaths, fakes: Fakes) -> ChatService:
    return ChatService(
        db=db,
        paths=home,
        backends=fakes.registry(),
        runtime=HostRuntime(),
        idle_stop=False,
        memory_async=False,
    )


def test_exchanges_are_retained_and_recalled_into_later_answers(
    db: Database, home: FactoryPaths, local_repo: Path, hs: tuple[FakeHindsight, FakeDocker]
) -> None:
    fake, _ = hs
    (local_repo / ".factory.yaml").write_text(HINDSIGHT)
    cid, pid = _chat(db, local_repo)
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="Noted."), step(message="A 64x32 panel.")]
    svc = _service(db, home, fakes)

    first = svc.ask(cid, "my panel is a 64x32 hub75")
    assert first["memory"] == "hindsight: nothing relevant remembered yet"
    assert "## Memory" not in fakes.claude.calls[0].prompt
    retained = [b for m, p, b in fake.requests if m == "POST" and p.endswith("/memories")]
    assert len(retained) == 1 and retained[0]["async"] is True
    item = retained[0]["items"][0]
    assert item["content"] == "Developer: my panel is a 64x32 hub75\n\nAssistant: Noted."
    assert "Remember what the developer states" in item["context"]
    assert item["metadata"] == {"source": "factory-chat", "chat_id": cid}
    assert "factory-" + pid in fake.banks

    second = svc.ask(cid, "which panel do I have?")
    prompt = fakes.claude.calls[1].prompt
    assert "## Memory" in prompt and "64x32 hub75" in prompt
    assert prompt.index("## Memory") < prompt.index("which panel do I have?")
    assert second["memory"] == "hindsight: 1 fact recalled"
    recall = next(b for m, p, b in fake.requests if p.endswith("/recall"))
    assert recall["budget"] == "mid" and recall["max_tokens"] == 2000


def test_secrets_never_reach_hindsight(
    db: Database, home: FactoryPaths, local_repo: Path, hs: tuple[FakeHindsight, FakeDocker]
) -> None:
    fake, _ = hs
    (local_repo / ".factory.yaml").write_text(HINDSIGHT)
    cid, _ = _chat(db, local_repo)
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="ok")]
    _service(db, home, fakes).ask(cid, f"my token is ghp_{'b' * 30}")
    item = next(b for m, p, b in fake.requests if m == "POST" and p.endswith("/memories"))
    assert "ghp_" not in json.dumps(item) and "[REDACTED]" in item["items"][0]["content"]


def test_down_hindsight_is_started_in_the_background_and_the_chat_still_answers(
    db: Database, home: FactoryPaths, local_repo: Path, hs: tuple[FakeHindsight, FakeDocker]
) -> None:
    """AC-19.5: the first question starts the container; this answer comes without memory."""
    fake, docker = hs
    fake.up = False
    started = threading.Event()

    def boot() -> None:
        fake.up = True
        started.set()

    docker.on_start = boot
    (local_repo / ".factory.yaml").write_text(
        "chat: {memory: {provider: hindsight, options: {start_wait_s: 5}}}\n"
    )
    cid, _ = _chat(db, local_repo)
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="an answer")]
    reply = _service(db, home, fakes).ask(cid, "q")

    assert reply["text"] == "an answer"
    assert reply["memory"].startswith("memory unavailable: Hindsight is starting")
    assert started.wait(5)
    assert docker.verbs() == ["pull", "create", "start"]
    create = next(c for c in docker.calls if c[0] == "create")
    joined = " ".join(create)
    assert "-p 127.0.0.1:4688:8888" in joined and "-p 127.0.0.1:4689:9999" in joined
    assert "-v factory-hindsight-data:/home/hindsight/.pg0" in joined
    assert "HINDSIGHT_API_LLM_PROVIDER=ollama" in joined
    assert "HINDSIGHT_API_LLM_BASE_URL=http://host.docker.internal:11434/v1" in joined
    assert "HINDSIGHT_API_LLM_OLLAMA_NUM_CTX=16384" in joined
    # one local model: one call at a time, a long timeout, no second (observation) pass
    assert "HINDSIGHT_API_LLM_MAX_CONCURRENT=1" in joined
    assert "HINDSIGHT_API_LLM_TIMEOUT=600" in joined
    assert "HINDSIGHT_API_WORKER_MAX_SLOTS=3" in joined
    assert "HINDSIGHT_API_ENABLE_OBSERVATIONS=false" in joined
    assert create[-1].startswith("images.hindsight.ai/hindsight:1.3.2@sha256:")
    assert not any(k in a for a in create for k in ("API_KEY", "GH_TOKEN", "OAUTH"))
    # recording waited for the start, so this exchange is remembered after all
    assert any(m == "POST" and p.endswith("/memories") for m, p, _ in fake.requests)


def test_a_failed_start_is_reported_once_then_retried(
    home: FactoryPaths, local_repo: Path, hs: tuple[FakeHindsight, FakeDocker]
) -> None:
    fake, docker = hs
    fake.up = False
    provider, ctx = _open(home, local_repo)

    real = docker.run

    def broken(*args: str, **kw: Any) -> Result:
        if args[0] == "pull":
            from factory.containers.docker import DockerError

            raise DockerError("docker pull failed: no space left on device")
        return real(*args, **kw)

    docker.run = broken  # type: ignore[method-assign]
    with pytest.raises(MemoryError, match="starting"):
        provider.prepare(ctx, "q")
    assert service._starting is not None
    service._starting.join(5)
    with pytest.raises(MemoryError, match="couldn't start: docker pull failed"):
        provider.prepare(ctx, "q")
    with pytest.raises(MemoryError, match="starting"):  # the next question tries again
        provider.prepare(ctx, "q")


def test_a_changed_config_recreates_the_container_and_keeps_the_data(
    home: FactoryPaths, hs: tuple[FakeHindsight, FakeDocker]
) -> None:
    _, docker = hs
    docker.images.add(HindsightMemory.options_model.model_validate({}).image)  # type: ignore[attr-defined]
    opts = HindsightMemory.options_model.model_validate({})
    service.start(docker, opts)
    service.start(docker, opts)  # same config: nothing to do
    assert docker.verbs() == ["create", "start"]
    other = HindsightMemory.options_model.model_validate({"llm": {"model": "gemma3:12b"}})
    service.start(docker, other)
    assert docker.verbs() == ["create", "start", "rm", "create", "start"]
    assert not any(c[0] == "volume" for c in docker.calls)


def test_idle_container_is_stopped(hs: tuple[FakeHindsight, FakeDocker]) -> None:
    _, docker = hs
    service.touch(docker, 0)
    assert service._timer is None
    service.touch(docker, 1)
    assert service._timer is not None
    service._timer.cancel()
    service._timer.function(*service._timer.args)  # type: ignore[attr-defined]
    assert ("stop", "-t", "5", "factory-hindsight") in docker.calls


def _open(home: FactoryPaths, repo: Path, **options: Any) -> tuple[Any, Any]:
    cfg = load_config(home, repo).model_copy(deep=True)
    cfg.chat.memory.provider = "hindsight"
    cfg.chat.memory.options = {"start_wait_s": 0, **options}
    return open_memory(home, cfg, "p1", "demo", container=False, chat_id="c1")


def test_view_and_clear(
    home: FactoryPaths, local_repo: Path, hs: tuple[FakeHindsight, FakeDocker]
) -> None:
    fake, _ = hs
    provider, ctx = _open(home, local_repo)
    assert provider.view(ctx).items == []  # no bank yet
    provider.record(ctx, "the panel is 64x32", "noted")
    view = provider.view(ctx)
    assert view.kind == "items" and view.total == 1
    assert view.items[0].text.startswith("Developer: the panel is 64x32")
    assert view.items[0].type == "world" and len(view.items[0].when) == 10
    assert "http://127.0.0.1:4689" in view.note
    with pytest.raises(MemoryError, match="own UI"):
        provider.write(ctx, "x", "y")
    provider.clear(ctx)
    assert provider.view(ctx).total == 0 and bank(ctx) == "factory-p1"

    fake.up = False
    assert "isn't running" in provider.view(ctx).note
    with pytest.raises(MemoryError, match="isn't running"):
        provider.clear(ctx)
    with pytest.raises(MemoryError, match="wasn't remembered"):
        provider.record(ctx, "q", "a")


def test_an_external_hindsight_is_used_as_is(
    home: FactoryPaths, local_repo: Path, hs: tuple[FakeHindsight, FakeDocker]
) -> None:
    fake, docker = hs
    provider, ctx = _open(home, local_repo, url="http://hindsight.lan:8888")
    provider.record(ctx, "q one", "a")
    assert provider.prepare(ctx, "q one").used == "hindsight: 1 fact recalled"
    assert provider.view(ctx).note == ""  # no UI of ours to point at
    fake.up = False
    with pytest.raises(MemoryError, match=r"hindsight\.lan:8888 doesn't answer"):
        provider.prepare(ctx, "q")
    assert docker.calls == []  # the factory doesn't manage someone else's service


def test_errors_from_hindsight_become_memory_errors(
    home: FactoryPaths, local_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200)
        return httpx.Response(500, text="LLM verification failed")

    monkeypatch.setattr(HindsightMemory, "transport", httpx.MockTransport(handler))
    monkeypatch.setattr(HindsightMemory, "docker", FakeDocker())
    provider, ctx = _open(home, local_repo)
    with pytest.raises(MemoryError, match="500 LLM verification failed"):
        provider.prepare(ctx, "q")


def test_the_cli_waits_for_memory_to_be_saved(
    db: Database, home: FactoryPaths, local_repo: Path, hs: tuple[FakeHindsight, FakeDocker]
) -> None:
    fake, _ = hs
    (local_repo / ".factory.yaml").write_text(HINDSIGHT)
    cid, _ = _chat(db, local_repo)
    fakes = Fakes()
    fakes.claude.script["chat"] = [step(message="ok")]
    svc = ChatService(
        db=db, paths=home, backends=fakes.registry(), runtime=HostRuntime(), idle_stop=False
    )
    svc.ask(cid, "remember me")
    assert svc.wait_memory(5) and not svc.recording
    assert any(m == "POST" and p.endswith("/memories") for m, p, _ in fake.requests)


def test_settle_starts_hindsight_and_waits_for_extraction(
    home: FactoryPaths, local_repo: Path, hs: tuple[FakeHindsight, FakeDocker]
) -> None:
    """The evaluation's wait (design §21.6): up, then no retain pending or processing."""
    fake, docker = hs
    fake.up = False
    fake.banks["factory-p1"], fake.failed = [], 2  # an earlier run's failures: not counted
    docker.on_start = lambda: setattr(fake, "up", True)
    provider, ctx = _open(home, local_repo)
    assert provider.settle(ctx, 5) == ""
    assert docker.verbs() == ["pull", "create", "start"]
    provider.record(ctx, "the panel is 64x32", "noted")
    fake.pending = 3
    assert provider.settle(ctx, 5) == ""
    assert fake.pending == 0
    fake.failed = 5
    assert provider.settle(ctx, 5) == "3 fact extraction(s) failed"
    assert "5 exchange(s) couldn't be turned into facts" in provider.view(ctx).note
    assert provider.prepare(ctx, "the panel").used == "hindsight: 1 fact recalled"

    fake.pending = 10_000
    with pytest.raises(MemoryError, match="still extracting facts"):
        provider.settle(ctx, 0.05)
    fake.up = False
    docker.on_start = None
    with pytest.raises(MemoryError, match="didn't come up"):
        provider.settle(ctx, 0.05)
    _, ext = _open(home, local_repo, url="http://hindsight.lan:8888")
    with pytest.raises(MemoryError, match="doesn't answer"):
        provider.settle(ext, 1)


def test_long_answers_are_trimmed_before_retaining(
    home: FactoryPaths, local_repo: Path, hs: tuple[FakeHindsight, FakeDocker]
) -> None:
    fake, _ = hs
    provider, ctx = _open(home, local_repo)
    provider.record(ctx, "q" * 9000, "a" * 5000)
    item = next(b for m, p, b in fake.requests if m == "POST" and p.endswith("/memories"))
    content = item["items"][0]["content"]
    assert content == f"Developer: {'q' * 8000}\n\nAssistant: {'a' * 2000} […]"


def test_changed_settings_recreate_a_running_container(
    home: FactoryPaths, local_repo: Path, hs: tuple[FakeHindsight, FakeDocker]
) -> None:
    """A healthy Hindsight with other settings is recreated: by the first chat question of a
    process (in the background) and by every settle (the evaluation)."""
    _, docker = hs
    old = HindsightMemory.options_model.model_validate({"llm": {"num_ctx": 32768}})
    docker.images.add(old.image)  # type: ignore[attr-defined]
    service.start(docker, old)
    assert docker.verbs() == ["create", "start"]

    provider, ctx = _open(home, local_repo)
    provider.prepare(ctx, "q")  # healthy: answers with memory, and notices the change
    assert service._starting is not None
    service._starting.join(5)
    assert docker.verbs() == ["create", "start", "rm", "create", "start"]
    provider.prepare(ctx, "q")  # checked once per process
    assert docker.verbs().count("create") == 2

    service.start(docker, old)
    provider.settle(ctx, 5)
    assert docker.verbs()[-3:] == ["rm", "create", "start"]
