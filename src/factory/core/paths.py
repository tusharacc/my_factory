"""Locations of the factory's state home (``~/.factory`` by default).

``FACTORY_HOME`` overrides the location, which keeps tests isolated from the real home.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ENV_HOME = "FACTORY_HOME"
PROJECT_CONFIG_NAME = ".factory.yaml"


@dataclass(frozen=True)
class FactoryPaths:
    home: Path

    @classmethod
    def resolve(cls, home: Path | None = None) -> FactoryPaths:
        if home is None:
            env = os.environ.get(ENV_HOME)
            home = Path(env) if env else Path.home() / ".factory"
        return cls(home=home.expanduser().resolve())

    @property
    def config_file(self) -> Path:
        return self.home / "config.yaml"

    @property
    def db_file(self) -> Path:
        return self.home / "factory.db"

    @property
    def workspaces(self) -> Path:
        return self.home / "workspaces"

    @property
    def tasks(self) -> Path:
        return self.home / "tasks"

    @property
    def feedback(self) -> Path:
        return self.home / "feedback"

    @property
    def memory(self) -> Path:
        return self.home / "memory"

    @property
    def secrets(self) -> Path:
        return self.home / "secrets"

    def ensure(self) -> None:
        """Create the state home and its sub-directories (idempotent)."""
        for d in (self.home, self.workspaces, self.tasks, self.feedback, self.memory):
            d.mkdir(parents=True, exist_ok=True)
        self.secrets.mkdir(parents=True, exist_ok=True)
        self.secrets.chmod(0o700)
