"""Daily invocation caps and backend choice for a role (design §7.5, AC-14.2)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from factory.core.config import FactoryConfig, Role
from factory.core.models import Invocation, StageRun, StageStatus, Task, utcnow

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


_ROUND = re.compile(r"-\d+$")


def stage_family(stage: str) -> str:
    """``review-2`` → ``review``, ``verify-fix-1`` → ``verify-fix``."""
    return _ROUND.sub("", stage)


def _seconds(start: datetime, end: datetime | None) -> float | None:
    return (end - start).total_seconds() if end else None


def history(session: Session, days: int = 30, *, today: date | None = None) -> dict[str, Any]:
    """Usage over the last ``days`` days (design §13 "Stats"; the dashboard's Stats page).

    - ``backends``: calls, failed calls, fallback calls and agent time per backend;
    - ``days``: calls per backend per day (every day in the window, zeros included);
    - ``stages``: runs, successes, failures and average duration per stage family;
    - ``tasks``: tasks created in the window, by status and by size.
    """
    today = today or utcnow().date()
    since = today - timedelta(days=days - 1)
    since_dt = datetime.combine(since, datetime.min.time())

    backends: dict[str, dict[str, Any]] = {}
    per_day: dict[date, dict[str, int]] = {since + timedelta(d): {} for d in range(days)}
    for inv in session.scalars(select(Invocation).where(Invocation.day >= since)):
        b = backends.setdefault(
            inv.backend,
            {"name": inv.backend, "calls": 0, "failed": 0, "fallback": 0, "seconds": 0.0},
        )
        b["calls"] += 1
        b["failed"] += 1 if inv.exit_code not in (0, None) else 0
        b["fallback"] += 1 if inv.fallback else 0
        b["seconds"] += inv.seconds or 0.0
        if inv.day in per_day:
            day = per_day[inv.day]
            day[inv.backend] = day.get(inv.backend, 0) + 1
    for b in backends.values():
        b["avg_seconds"] = round(b["seconds"] / b["calls"], 1) if b["calls"] else 0.0
        b["seconds"] = round(b["seconds"], 1)

    stages: dict[str, dict[str, Any]] = {}
    durations: dict[str, list[float]] = {}
    for run in session.scalars(
        select(StageRun).where(StageRun.started_at >= since_dt, StageRun.backend.is_not(None))
    ):
        fam = stage_family(run.stage)
        st = stages.setdefault(fam, {"stage": fam, "runs": 0, "succeeded": 0, "failed": 0})
        st["runs"] += 1
        st["succeeded"] += 1 if run.status == StageStatus.SUCCEEDED else 0
        st["failed"] += 1 if run.status == StageStatus.FAILED else 0
        took = _seconds(run.started_at, run.ended_at)
        if took is not None and run.status == StageStatus.SUCCEEDED:
            durations.setdefault(fam, []).append(took)
    # calls outside the pipeline (chat, extensions) count as one run each, by purpose
    for inv in session.scalars(
        select(Invocation).where(Invocation.day >= since, Invocation.purpose.is_not(None))
    ):
        fam = str(inv.purpose)
        st = stages.setdefault(fam, {"stage": fam, "runs": 0, "succeeded": 0, "failed": 0})
        st["runs"] += 1
        ok = inv.exit_code == 0
        st["succeeded"] += 1 if ok else 0
        st["failed"] += 0 if ok else 1
        if ok and inv.seconds is not None:
            durations.setdefault(fam, []).append(inv.seconds)
    for fam, st in stages.items():
        d = durations.get(fam, [])
        st["avg_seconds"] = round(sum(d) / len(d), 1) if d else None

    by_status: dict[str, int] = {}
    by_size: dict[str, int] = {}
    for task in session.scalars(select(Task).where(Task.created_at >= since_dt)):
        by_status[task.status] = by_status.get(task.status, 0) + 1
        size = task.size or "untriaged"
        by_size[size] = by_size.get(size, 0) + 1

    return {
        "since": since.isoformat(),
        "until": today.isoformat(),
        "backends": sorted(backends.values(), key=lambda b: -b["calls"]),
        "days": [{"day": d.isoformat(), "calls": c} for d, c in sorted(per_day.items())],
        "stages": sorted(stages.values(), key=lambda s: s["stage"]),
        "tasks": {"by_status": by_status, "by_size": by_size, "total": sum(by_status.values())},
    }
