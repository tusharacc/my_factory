"""Compare two revisions of ``use-cases.yaml`` by ID (design §10.4, AC-ANL-2)."""

from __future__ import annotations

from dataclasses import dataclass, field

from factory.requirements.schema import Requirements, RequirementsError, UseCase

# Fields that are bookkeeping, not content.
_IGNORED = {"history"}


@dataclass
class ReqDiff:
    added: list[str] = field(default_factory=list)
    changed: dict[str, list[str]] = field(default_factory=dict)  # id → changed fields
    retired: list[str] = field(default_factory=list)
    actors_added: list[str] = field(default_factory=list)
    actors_changed: list[str] = field(default_factory=list)

    @property
    def affected(self) -> list[str]:
        return sorted({*self.added, *self.changed, *self.retired})

    @property
    def empty(self) -> bool:
        return not (
            self.added or self.changed or self.retired or self.actors_added or self.actors_changed
        )

    def summary(self) -> str:
        parts = []
        if self.added:
            parts.append("added " + ", ".join(self.added))
        if self.changed:
            parts.append("changed " + ", ".join(self.changed))
        if self.retired:
            parts.append("retired " + ", ".join(self.retired))
        if self.actors_added:
            parts.append("new actors " + ", ".join(self.actors_added))
        return "; ".join(parts) or "no changes"


def _content(uc: UseCase) -> dict[str, object]:
    return uc.model_dump(mode="json", exclude=_IGNORED | {"status"})


def diff(old: Requirements | None, new: Requirements) -> ReqDiff:
    d = ReqDiff()
    old_ucs = {u.id: u for u in old.use_cases} if old else {}
    for uc in new.use_cases:
        prev = old_ucs.get(uc.id)
        if prev is None:
            d.added.append(uc.id)
            continue
        if uc.status == "retired" and prev.status == "active":
            d.retired.append(uc.id)
            continue
        a, b = _content(prev), _content(uc)
        fields = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
        if fields:
            d.changed[uc.id] = fields
    old_actors = {a.id: a for a in old.actors} if old else {}
    for actor in new.actors:
        if actor.id not in old_actors:
            d.actors_added.append(actor.id)
        elif actor != old_actors[actor.id]:
            d.actors_changed.append(actor.id)
    return d


def check_evolution(old: Requirements | None, new: Requirements) -> None:
    """IDs are stable and never reused: nothing may disappear or come back from retirement."""
    if old is None:
        return
    problems: list[str] = []
    new_ucs = {u.id: u for u in new.use_cases}
    for uc in old.use_cases:
        cur = new_ucs.get(uc.id)
        if cur is None:
            problems.append(f"use case {uc.id} was deleted; set `status: retired` instead")
        elif uc.status == "retired" and cur.status == "active":
            problems.append(
                f"use case {uc.id} is retired and cannot be reactivated; add a new "
                f"use case ({new.next_uc_id()}) instead"
            )
    new_actor_ids = {a.id for a in new.actors}
    used = {a for u in old.use_cases for a in [u.primary_actor, *u.secondary_actors]}
    for a in old.actors:
        if a.id not in new_actor_ids and a.id in used:
            problems.append(f"actor {a.id} was deleted but earlier use cases reference it")
    if problems:
        raise RequirementsError("; ".join(problems))
