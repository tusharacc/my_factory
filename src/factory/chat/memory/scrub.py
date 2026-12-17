"""Keep secrets out of memory (AC-19.7): token-shaped strings and the credentials the factory
holds (stored logins, keys in the environment)."""

from __future__ import annotations

import os

from factory.core.paths import FactoryPaths
from factory.redact import redact

SECRET_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY")


def known_secrets(paths: FactoryPaths) -> list[str]:
    values = [os.environ.get(k, "") for k in SECRET_ENV]
    if paths.secrets.is_dir():
        for f in paths.secrets.iterdir():
            if f.is_file():
                values.append(f.read_text(encoding="utf-8", errors="replace").strip())
    return sorted({v for v in values if len(v) >= 12}, key=len, reverse=True)


def scrub(text: str, paths: FactoryPaths, known: list[str] | None = None) -> str:
    clean = redact(text)
    for value in known if known is not None else known_secrets(paths):
        clean = clean.replace(value, "[REDACTED]")
    return clean
