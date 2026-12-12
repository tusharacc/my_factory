"""Daily invocation caps and backend choice for a role (design §7.5, AC-14.2)."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from factory.core.config import FactoryConfig, Role
from factory.core.models import Invocation, utcnow

WARN_RATIO = 0.8


def used_today(session: Session, backend: str) -> int:
    today = utcnow().date()
    return (
        session.scalar(
            select(func.count())
            .select_from(Invocation)
            .where(Invocation.backend == backend, Invocation.day == today)
        )
        or 0
    )


@dataclass
class Choice:
    backend: str
    fallback: bool
    reason: str = ""


def candidates(cfg: FactoryConfig, role: Role) -> list[Choice]:
    """Primary then fallback (deduplicated)."""
    rc = cfg.roles[role]
    out = [Choice(rc.backend.value, fallback=False)]
    if rc.fallback and rc.fallback != rc.backend:
        out.append(Choice(rc.fallback.value, fallback=True))
    return out


def over_cap(session: Session, cfg: FactoryConfig, backend: str) -> bool:
    bc = cfg.backends.get(backend)  # type: ignore[call-overload]
    return bc is not None and used_today(session, backend) >= bc.daily_cap


def near_cap(session: Session, cfg: FactoryConfig, backend: str) -> bool:
    bc = cfg.backends.get(backend)  # type: ignore[call-overload]
    return (
        bc is not None
        and bc.daily_cap > 0
        and used_today(session, backend) >= WARN_RATIO * bc.daily_cap
    )
