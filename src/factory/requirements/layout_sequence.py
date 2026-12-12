"""Sequence diagram layout (design §10.2).

Participants along the top (stick figure for human actors, box otherwise), dashed lifelines,
messages stacked vertically (solid call, dashed reply, self-messages as loops), and
``alt``/``opt``/``loop`` frames with branch separators. Horizontal participant positions the
user set are kept; vertical positions always re-flow from the message order.
"""

from __future__ import annotations

from factory.requirements import excalidraw as ex
from factory.requirements.excalidraw import Element, Previous
from factory.requirements.layout_usecase import ACTOR_W, actor_anchor, stick_figure
from factory.requirements.schema import (
    AltFrame,
    Branch,
    LoopFrame,
    Message,
    OptFrame,
    Requirements,
    Step,
    UseCase,
)

TOP = 40
BOX_H = 60
SPACING = 240
ROW = 56
FRAME_HEAD = 34
FRAME_PAD_X = 30


def pid(uc: str, part: str) -> str:
    return f"seq:{uc}:p:{part}"


def layout(req: Requirements, uc: UseCase, prev: Previous | None = None) -> list[Element]:
    prev = prev or Previous()
    seq = uc.sequence
    if seq is None:
        return prev.user_elements()
    els: list[Element] = []

    # participants: keep the user's x, re-flow y
    centers: dict[str, float] = {}
    heads: dict[str, Element] = {}
    title = ex.text(f"seq:{uc.id}:title", 0, 0, f"{uc.id}: {uc.title}", size=20, align="left")
    els.append(prev.keep_style(title))
    next_x = 0.0
    figures: list[tuple[str, float, str, bool]] = []  # (participant, x, label, is_actor)
    for p in seq.participants:
        actor = req.actor(p.actor) if p.actor else None
        label = p.name or (actor.name if actor else p.id)
        human = actor is not None and actor.kind != "system"
        if human:
            anchor = actor_anchor(prev, pid(uc.id, p.id))
            x = anchor[0] if anchor else next_x + (SPACING - ACTOR_W) / 2 - 40
            centers[p.id] = x + ACTOR_W / 2
        else:
            w = max(160, ex.text_size(ex.wrap(label, 20), 16)[0] + 40)
            g = prev.geometry(pid(uc.id, p.id))
            x = g.x if g else next_x + (SPACING - w) / 2 - 40
            w = g.w if g else w
            centers[p.id] = x + w / 2
        figures.append((p.id, x, label, human))
        next_x = max(next_x + SPACING, centers[p.id] + SPACING / 2)

    for part, x, label, human in figures:
        if human:
            fig = stick_figure(pid(uc.id, part), x, TOP, label, style=prev.style(pid(uc.id, part)))
            heads[part] = fig[0]
            els += fig
        else:
            g = prev.geometry(pid(uc.id, part))
            wrapped = ex.wrap(label, 20)
            w = g.w if g else max(160, ex.text_size(wrapped, 16)[0] + 40)
            box = prev.keep_style(
                ex.rect(pid(uc.id, part), x, TOP + 30, w, BOX_H, backgroundColor="#fff3bf")
            )
            txt = prev.keep_style(
                ex.centered_text(
                    f"{pid(uc.id, part)}:text", x + w / 2, TOP + 30 + BOX_H / 2, wrapped
                )
            )
            ex.bind_text(box, txt)
            heads[part] = box
            els += [box, txt]

    # messages and frames, top to bottom
    y = TOP + 30 + BOX_H + 50
    counter = {"m": 0, "f": 0}
    left_edge = min(centers.values()) - FRAME_PAD_X - 40
    right_edge = max(centers.values()) + FRAME_PAD_X + 40

    def message(m: Message) -> None:
        nonlocal y
        counter["m"] += 1
        n = counter["m"]
        eid = f"seq:{uc.id}:m:{n}"
        x1, x2 = centers[m.from_], centers[m.to]
        style = {"strokeStyle": "dashed"} if m.reply else {}
        label = f"{n}. {m.msg}"
        if m.from_ == m.to:
            pts: list[tuple[float, float]] = [
                (x1, y),
                (x1 + 60, y),
                (x1 + 60, y + 26),
                (x1 + 4, y + 26),
            ]
            arrow = ex.polyline(eid, pts, kind="arrow", **style)
            txt = ex.text(f"{eid}:label", x1 + 70, y - 2, label, size=14, align="left")
            y += 26
        else:
            arrow = ex.polyline(eid, [(x1, y), (x2, y)], kind="arrow", **style)
            tw, _ = ex.text_size(label, 14)
            txt = ex.text(f"{eid}:label", (x1 + x2) / 2 - tw / 2, y - 22, label, size=14)
        prev.keep_style(arrow)
        if m.reply:
            arrow["strokeStyle"] = "dashed"
        els.extend([arrow, prev.keep_style(txt)])
        y += ROW

    def frame(kind: str, branches: list[Branch]) -> None:
        nonlocal y
        counter["f"] += 1
        fid = f"seq:{uc.id}:f:{counter['f']}"
        top = y - 30
        y += FRAME_HEAD - 10
        separators: list[tuple[float, str]] = []
        for i, b in enumerate(branches):
            if i > 0:
                separators.append((y - 20, b.when))
                y += 16
            walk(b.steps)
        bottom = y - 20
        box = prev.keep_style(
            ex.rect(
                fid,
                left_edge,
                top,
                right_edge - left_edge,
                bottom - top,
                roundness=None,
                strokeStyle="dashed",
                strokeWidth=1,
            )
        )
        els.append(box)
        head = f"{kind} [{branches[0].when}]" if branches[0].when else kind
        els.append(
            prev.keep_style(
                ex.text(f"{fid}:label", left_edge + 8, top + 6, head, size=14, align="left")
            )
        )
        for i, (sy, when) in enumerate(separators, 1):
            els.append(
                prev.keep_style(
                    ex.polyline(
                        f"{fid}:sep:{i}",
                        [(left_edge, sy), (right_edge, sy)],
                        strokeStyle="dashed",
                        strokeWidth=1,
                    )
                )
            )
            els.append(
                prev.keep_style(
                    ex.text(
                        f"{fid}:sep:{i}:label",
                        left_edge + 8,
                        sy + 4,
                        f"[{when}]",
                        size=14,
                        align="left",
                    )
                )
            )
        y += 30

    def walk(steps: list[Step]) -> None:
        for s in steps:
            if isinstance(s, Message):
                message(s)
            elif isinstance(s, AltFrame):
                frame("alt", s.alt)
            elif isinstance(s, OptFrame):
                frame("opt", [s.opt])
            elif isinstance(s, LoopFrame):
                frame("loop", [s.loop])

    walk(seq.steps)

    # lifelines down to the last message
    bottom = y + 10
    for part, _x, _label, human in figures:
        start = TOP + 130 if human else TOP + 30 + BOX_H
        cx = centers[part]
        els.append(
            prev.keep_style(
                ex.polyline(
                    f"seq:{uc.id}:life:{part}",
                    [(cx, start), (cx, bottom)],
                    strokeStyle="dashed",
                    strokeWidth=1,
                    strokeColor=ex.GREY,
                )
            )
        )
    # lifelines first so messages draw on top
    lifelines = [e for e in els if ":life:" in e["id"]]
    rest = [e for e in els if ":life:" not in e["id"]]
    return lifelines + rest + prev.user_elements()
