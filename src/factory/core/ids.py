"""Short, sortable task IDs such as ``t-20261212-a3f9`` (design §5)."""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime

TASK_ID_RE = re.compile(r"^t-\d{8}-[0-9a-f]{4}$")


def new_task_id(now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return f"t-{now:%Y%m%d}-{secrets.token_hex(2)}"


def slugify(text: str, max_len: int = 40) -> str:
    """Lower-case, hyphenated, ASCII-only slug for branch names."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "task"
