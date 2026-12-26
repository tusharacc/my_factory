"""Compare memory providers on the same facts and questions (design §21.6, AC-19.8).

Each provider runs in its own scratch factory home (database, repo, config) under
``~/.factory/eval/memory/<provider>``, so real projects, their chats and their memory are
untouched; the chat runs on the host. Conversation A tells the facts, ``settle`` waits until
the provider can recall them, a new conversation B asks the questions, and each answer is
scored by its expected terms. Real model calls: this runs only when asked, never in tests.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from factory.backends.registry import BackendRegistry
from factory.chat.memory.base import MemoryError
from factory.chat.memory.registry import PROVIDERS, open_memory
from factory.chat.service import ChatError, ChatService, create_chat
from factory.containers.runtime import ChatRuntime, HostRuntime
from factory.core.config import ConfigError, load_config
from factory.core.db import Database
from factory.core.paths import FactoryPaths
from factory.core.projects import register

README = """# LED sign

A retro LED sign for the living room: animations, a clock and scenes switched from home
automation. Early days: only the entry point exists.
"""
MAIN = """def main() -> None:
    print("LED sign: nothing to show yet")


if __name__ == "__main__":
    main()
"""


@dataclass
class Check:
    ask: str
    expect: list[str]
    forbid: list[str] = field(default_factory=list)
    correction: bool = False


@dataclass
class Script:
    facts: list[str]
    questions: list[Check]


@dataclass
class Answer:
    question: str
    text: str
    passed: bool
    missing: list[str]
    forbidden: list[str]
    memory: str | None
    seconds: float


@dataclass
class ProviderResult:
    provider: str
    answers: list[Answer] = field(default_factory=list)
    tell_s: float = 0.0
    settle_s: float = 0.0
    ask_s: float = 0.0
    error: str = ""
    note: str = ""  # e.g. "3 fact extraction(s) failed"
    home: str = ""

    @property
    def score(self) -> int:
        return sum(a.passed for a in self.answers)

    @property
    def used_memory(self) -> int:
        return sum(bool(a.memory) and "unavailable" not in (a.memory or "") for a in self.answers)


def load_script(path: Path | None = None) -> Script:
    text = (
        path.read_text(encoding="utf-8")
        if path
        else (files(__package__) / "script.yaml").read_text(encoding="utf-8")
    )
    raw = YAML(typ="safe").load(text)
    return Script(
        facts=[str(f) for f in raw["facts"]],
        questions=[Check(**q) for q in raw["questions"]],
    )


def score(check: Check, answer: str) -> tuple[bool, list[str], list[str]]:
    """(passed, missing terms, forbidden terms found). Case-insensitive; '|' = alternatives."""
    low = _norm(answer)
    missing = [t for t in check.expect if not any(_norm(alt) in low for alt in t.split("|"))]
    found = [t for t in check.forbid if any(_norm(alt) in low for alt in t.split("|"))]
    return not missing and not found, missing, found


def _norm(text: str) -> str:
    """Lower case, no markdown; the multiplication sign counts as x (64x32)."""
    text = text.lower().replace("**", "").replace("`", "").replace("\u00d7", "x")
    return re.sub(r"\s+", " ", text)


def run_eval(
    paths: FactoryPaths,
    providers: list[str],
    *,
    backend: str | None = None,
    script: Script | None = None,
    on_line: Callable[[str], None] = print,
    backends: BackendRegistry | None = None,
    runtime: ChatRuntime | None = None,
    settle_timeout_s: float = 3600,
) -> list[ProviderResult]:
    unknown = [p for p in providers if p not in PROVIDERS]
    if unknown:
        raise ConfigError(f"unknown memory provider(s): {', '.join(unknown)}")
    script = script or load_script()
    base = _base_config(paths)
    results = []
    for name in providers:
        on_line(f"── {name}")
        result = ProviderResult(provider=name)
        try:
            _run_one(
                paths,
                name,
                base,
                backend,
                script,
                result,
                on_line,
                backends,
                runtime,
                settle_timeout_s,
            )
        except (ChatError, ConfigError, MemoryError, OSError, subprocess.CalledProcessError) as exc:
            result.error = str(exc)
            on_line(f"   failed: {exc}")
        results.append(result)
    return results


def _run_one(
    paths: FactoryPaths,
    name: str,
    base: dict[str, Any],
    backend: str | None,
    script: Script,
    result: ProviderResult,
    on_line: Callable[[str], None],
    backends: BackendRegistry | None,
    runtime: ChatRuntime | None,
    settle_timeout_s: float,
) -> None:
    scratch = FactoryPaths(home=paths.home / "eval" / "memory" / name)
    shutil.rmtree(scratch.home, ignore_errors=True)
    scratch.ensure()
    result.home = str(scratch.home)
    with scratch.config_file.open("w", encoding="utf-8") as fh:
        YAML(typ="safe", pure=True).dump(_config(base, name, backend), fh)
    repo = _repo(scratch.home / "led-sign")
    db = Database(scratch.db_file)
    db.migrate()
    with db.session() as s:
        project, _ = register(s, repo, watched=False)
        pid, pname = project.id, project.name
        chat_a = create_chat(s, project).id
        chat_b = create_chat(s, project).id
    cfg = load_config(scratch, repo)
    provider, ctx = open_memory(scratch, cfg, pid, pname, container=False)
    started = time.monotonic()
    with suppress(MemoryError):
        provider.clear(ctx)  # an earlier run's memory and queued work: never wait on those
    provider.settle(ctx, settle_timeout_s)  # e.g. start Hindsight before the first fact
    provider.clear(ctx)
    svc = ChatService(
        db=db,
        paths=scratch,
        backends=backends or BackendRegistry.from_env(),
        runtime=runtime or HostRuntime(),
        idle_stop=False,
        memory_async=False,
    )
    try:
        for i, fact in enumerate(script.facts, 1):
            reply = svc.ask(chat_a, fact)
            if reply["role"] != "assistant":
                raise ChatError(f"telling fact {i} failed: {reply['text']}")
            on_line(f"   told {i}/{len(script.facts)}")
        result.tell_s = time.monotonic() - started
        mark = time.monotonic()
        on_line("   waiting for the memory to settle…")
        result.note = provider.settle(ctx, settle_timeout_s)
        if result.note:
            on_line(f"   {result.note}")
        result.settle_s = time.monotonic() - mark
        mark = time.monotonic()
        for i, check in enumerate(script.questions, 1):
            t0 = time.monotonic()
            reply = svc.ask(chat_b, check.ask)
            text = reply["text"] if reply["role"] == "assistant" else f"(error) {reply['text']}"
            passed, missing, found = score(check, text)
            result.answers.append(
                Answer(
                    check.ask,
                    text,
                    passed,
                    missing,
                    found,
                    reply.get("memory"),
                    time.monotonic() - t0,
                )
            )
            on_line(f"   asked {i}/{len(script.questions)}: {'pass' if passed else 'FAIL'}")
        result.ask_s = time.monotonic() - mark
    finally:
        svc.shutdown()


def _base_config(paths: FactoryPaths) -> dict[str, Any]:
    """Your machine config (roles, models, caps, memory options) as the starting point."""
    if not paths.config_file.exists():
        return {}
    raw = YAML(typ="safe").load(paths.config_file.read_text(encoding="utf-8")) or {}
    return raw if isinstance(raw, dict) else {}


def _config(base: dict[str, Any], provider: str, backend: str | None) -> dict[str, Any]:
    cfg = {k: v for k, v in base.items() if k not in ("server", "github")}
    cfg["runtime"] = {**(cfg.get("runtime") or {}), "mode": "host"}
    if backend:
        cfg["roles"] = {**(cfg.get("roles") or {}), "chat": {"backend": backend}}
    chat = dict(cfg.get("chat") or {})
    mine = chat.get("memory") or {}
    options = mine.get("options", {}) if mine.get("provider") == provider else {}
    chat["memory"] = {"provider": provider, "options": options}
    cfg["chat"] = chat
    return cfg


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    (path / "README.md").write_text(README, encoding="utf-8")
    (path / "main.py").write_text(MAIN, encoding="utf-8")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "factory eval",
        "GIT_AUTHOR_EMAIL": "eval@factory.local",
        "GIT_COMMITTER_NAME": "factory eval",
        "GIT_COMMITTER_EMAIL": "eval@factory.local",
    }
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "LED sign"]):
        subprocess.run(["git", *args], cwd=path, env=env, check=True, capture_output=True)
    return path
