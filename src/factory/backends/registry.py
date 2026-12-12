"""Backend lookup. Tests and ``FACTORY_FAKE_SCRIPT`` swap in the fake backend."""

from __future__ import annotations

import os
from pathlib import Path

from factory.backends.base import Backend
from factory.backends.cli import ClaudeBackend, CodexBackend, GeminiBackend
from factory.backends.fake import FakeBackend

ENV_FAKE = "FACTORY_FAKE_SCRIPT"


class BackendUnavailable(Exception):
    pass


class BackendRegistry:
    def __init__(self, backends: dict[str, Backend] | None = None):
        self._backends: dict[str, Backend] = (
            backends
            if backends is not None
            else {
                "claude": ClaudeBackend(),
                "codex": CodexBackend(),
                "gemini": GeminiBackend(),
            }
        )

    @classmethod
    def from_env(cls) -> BackendRegistry:
        """Real backends, or every name mapped to one fake when FACTORY_FAKE_SCRIPT is set."""
        script = os.environ.get(ENV_FAKE)
        if script:
            fake = FakeBackend.from_file(Path(script))
            return cls({n: fake for n in ("claude", "codex", "gemini", "local", "fake")})
        return cls()

    def get(self, name: str) -> Backend:
        try:
            return self._backends[name]
        except KeyError:
            raise BackendUnavailable(
                f"backend {name!r} is not available yet"
                + (" (the local backend arrives in M6)" if name == "local" else "")
            ) from None

    def has(self, name: str) -> bool:
        return name in self._backends
