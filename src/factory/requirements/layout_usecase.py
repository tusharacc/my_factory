"""Use-case diagram layout (design §10.2).

System boundary with use cases (ellipses) in a grid ordered by primary actor; primary actors as
stick figures on the left, secondary/system actors on the right; association edges;
«include»/«extend» dashed arrows; generalisation with a hollow triangle. Retired use cases are
grey and dashed. User edits to the previous diagram survive (see ``excalidraw.Previous``).
"""

from __future__ import annotations

from typing import Any

from factory.requirements import excalidraw as ex
from factory.requirements.excalidraw import Box, Element, Previous
from factory.requirements.schema import Actor, Requirements, UseCase

UC_W, UC_H = 220, 96
GAP_X, GAP_Y = 60, 50
PAD, TITLE_H = 50, 50
ORIGIN_X, ORIGIN_Y = 320, 60
ACTOR_W, ACTOR_H = 70, 120
ACTOR_GAP = 60  # between boundary and actor column


def boundary_id() -> str:
    return "sys:boundary"


def uc_id(uc: str) -> str:
    return f"uc:{uc}"


def actor_id(actor: str) -> str:
    return f"actor:{actor}"


def _ordered(req: Requirements) -> list[UseCase]:
    order = {a.id: i for i, a in enumerate(req.actors)}
    active = sorted(
        (u for u in req.use_cases if u.status == "active"),
        key=lambda u: (order.get(u.primary_actor, 999), u.id),
    )
    return active + [u for u in req.use_cases if u.status == "retired"]


def _uc_label(uc: UseCase) -> str:
    return f"{uc.id}\n{ex.wrap(uc.title, 22)}"


def _uc_size(uc: UseCase) -> tuple[float, float]:
    w, h = ex.text_size(_uc_label(uc), 16)
    return max(UC_W, w + 70), max(UC_H, h + 46)


def stick_figure(
    prefix: str,
    x: float,
    y: float,
    label: str,
    *,
    grey: bool = False,
    style: dict[str, object] | None = None,
) -> list[Element]:
    """A 70x120 actor glyph anchored at (x, y); the head carries the base id ``prefix``."""
    cx = x + ACTOR_W / 2
    group = [f"{prefix}:group"]
    common: dict[str, Any] = {"groupIds": group}
    if grey:
        common.update(strokeColor=ex.GREY, strokeStyle="dashed")
    if style:
        common.update(style)
    parts = [
        ex.ellipse(prefix, cx - 12, y, 24, 24, **common),
        ex.polyline(f"{prefix}:body", [(cx, y + 24), (cx, y + 58)], **common),
        ex.polyline(f"{prefix}:arms", [(cx - 20, y + 36), (cx + 20, y + 36)], **common),
        ex.polyline(
            f"{prefix}:legs", [(cx - 16, y + 82), (cx, y + 58), (cx + 16, y + 82)], **common
        ),
    ]
    label_el = ex.centered_text(
        f"{prefix}:label", cx, y + 100, ex.wrap(label, 16), size=16, groupIds=group
    )
    if grey:
        label_el["strokeColor"] = ex.GREY
    return [*parts, label_el]


def actor_anchor(prev: Previous, prefix: str) -> tuple[float, float] | None:
    head = prev.geometry(prefix)
    if head is None:
        return None
    return head.x - (ACTOR_W / 2 - 12), head.y


def layout(req: Requirements, prev: Previous | None = None) -> list[Element]:
    prev = prev or Previous()
    ucs = _ordered(req)
    # One column keeps every actor→use-case line clear of other ellipses; wider only when tall.
    cols = 1 if len(ucs) <= 6 else 2 if len(ucs) <= 14 else 3
    cell_w = max([UC_W, *(_uc_size(u)[0] for u in ucs)]) + GAP_X
    cell_h = max([UC_H, *(_uc_size(u)[1] for u in ucs)]) + GAP_Y
    prev_boundary = prev.geometry(boundary_id())
    ox, oy = (prev_boundary.x, prev_boundary.y) if prev_boundary else (ORIGIN_X, ORIGIN_Y)
    gx, gy = ox + PAD, oy + TITLE_H + PAD / 2

    def slot(i: int, w: float, h: float) -> Box:
        r, c = divmod(i, cols)
        return Box(gx + c * cell_w + (cell_w - GAP_X - w) / 2, gy + r * cell_h, w, h, True)

    # 1. use cases: keep user geometry, auto-place only new ones
    boxes: dict[str, Box] = {}
    for u in ucs:
        g = prev.geometry(uc_id(u.id))
        if g is not None:
            boxes[u.id] = Box(g.x, g.y, g.w, g.h, True)
    slots = [slot(i, UC_W, UC_H) for i in range(len(ucs) + 2 * cols)]
    for i, u in enumerate(ucs):
        if u.id not in boxes:
            w, h = _uc_size(u)
            boxes[u.id] = ex.place(
                slot(i, w, h), list(boxes.values()), [Box(s.x, s.y, w, h, True) for s in slots]
            )

    # 2. boundary: the user's, grown to contain every use case
    xs = [b.x for b in boxes.values()] or [gx]
    ys = [b.y for b in boxes.values()] or [gy]
    x2 = max([b.x + b.w for b in boxes.values()] or [gx + UC_W])
    y2 = max([b.y + b.h for b in boxes.values()] or [gy + UC_H])
    bx, by = min([ox, min(xs) - PAD]), min([oy, min(ys) - TITLE_H - PAD / 2])
    bw, bh = x2 + PAD - bx, y2 + PAD - by
    if prev_boundary:
        bw = max(bw, prev_boundary.x + prev_boundary.w - bx)
        bh = max(bh, prev_boundary.y + prev_boundary.h - by)
    boundary = Box(bx, by, bw, bh)

    # 3. actors: left (primary) and right (secondary/system) columns
    left = [a for a in req.actors if a.kind == "primary"]
    right = [a for a in req.actors if a.kind != "primary"]
    actor_boxes: dict[str, Box] = {}

    def column(actors: list[Actor], x: float) -> None:
        """Each actor sits level with the use cases it takes part in; overlaps push down."""
        wanted: list[tuple[float, Actor]] = []
        for i, a in enumerate(actors):
            linked = [
                boxes[u.id].cy for u in ucs if a.id == u.primary_actor or a.id in u.secondary_actors
            ]
            even = boundary.y + (i + 0.5) * boundary.h / max(len(actors), 1)
            cy = sum(linked) / len(linked) if linked else even
            wanted.append((cy - ACTOR_H / 2, a))
        floor = -1e9
        for y, a in sorted(wanted, key=lambda t: t[0]):
            anchor = actor_anchor(prev, actor_id(a.id))
            if anchor:
                actor_boxes[a.id] = Box(anchor[0], anchor[1], ACTOR_W, ACTOR_H)
                continue
            y = max(y, floor)
            actor_boxes[a.id] = Box(x, y, ACTOR_W, ACTOR_H)
            floor = y + ACTOR_H + 30

    column(left, boundary.x - ACTOR_GAP - ACTOR_W)
    column(right, boundary.x + boundary.w + ACTOR_GAP)

    # 4. elements
    els: list[Element] = []
    b_el = prev.keep_style(
        ex.rect(boundary_id(), boundary.x, boundary.y, boundary.w, boundary.h, roundness=None)
    )
    els.append(b_el)
    title_size = prev.font_size(f"{boundary_id()}:label") or 20
    els.append(
        prev.keep_style(
            ex.text(
                f"{boundary_id()}:label",
                boundary.x + 20,
                boundary.y + 14,
                req.system.name,
                size=title_size,
                align="left",
            )
        )
    )
    shapes: dict[str, Element] = {}
    for u in ucs:
        b = boxes[u.id]
        shape = prev.keep_style(
            ex.ellipse(uc_id(u.id), b.x, b.y, b.w, b.h, backgroundColor="#e7f5ff")
        )
        label = prev.keep_style(
            ex.centered_text(
                f"{uc_id(u.id)}:text",
                b.cx,
                b.cy,
                _uc_label(u),
                size=prev.font_size(f"{uc_id(u.id)}:text") or 16,
            )
        )
        if u.status == "retired":
            shape.update(strokeColor=ex.GREY, strokeStyle="dashed", backgroundColor="#f1f3f5")
            label["strokeColor"] = ex.GREY
        ex.bind_text(shape, label)
        shapes[uc_id(u.id)] = shape
        els += [shape, label]
    for a in req.actors:
        b = actor_boxes[a.id]
        figure = stick_figure(actor_id(a.id), b.x, b.y, a.name, style=prev.style(actor_id(a.id)))
        shapes[actor_id(a.id)] = figure[0]
        els += figure

    # 5. edges, recomputed from final positions
    for u in ucs:
        grey = u.status == "retired"
        for aid in [u.primary_actor, *u.secondary_actors]:
            if aid not in actor_boxes:
                continue
            eid = f"edge:{aid}>{u.id}"
            edge = prev.keep_style(ex.connect(eid, actor_boxes[aid], boxes[u.id], kind="arrow"))
            edge["endArrowhead"] = None
            if grey:
                edge.update(strokeColor=ex.GREY, strokeStyle="dashed")
            ex.bind_arrow(edge, shapes[actor_id(aid)], shapes[uc_id(u.id)])
            els.append(edge)
        for r in u.relations:
            if r.target not in boxes:
                continue
            eid = f"rel:{u.id}:{r.type}:{r.target}"
            edge = prev.keep_style(
                ex.connect(eid, boxes[u.id], boxes[r.target], kind="arrow", gap=6)
            )
            if r.type == "generalize":
                edge["endArrowhead"] = "triangle"
            else:
                edge["strokeStyle"] = "dashed"
                dx, dy = edge["points"][-1]
                mx, my = edge["x"] + dx / 2, edge["y"] + dy / 2
                label_text = f"«{r.type}»"
                lw, _ = ex.text_size(label_text, 14)
                # beside a mostly vertical edge, above a mostly horizontal one
                lx, ly = (mx + lw / 2 + 8, my) if abs(dy) > abs(dx) else (mx, my - 12)
                els.append(
                    prev.keep_style(ex.centered_text(f"{eid}:label", lx, ly, label_text, size=14))
                )
            if grey:
                edge["strokeColor"] = ex.GREY
            ex.bind_arrow(edge, shapes[uc_id(u.id)], shapes[uc_id(r.target)])
            els.append(edge)
    return els + prev.user_elements()
