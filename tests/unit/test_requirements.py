"""Living requirements (M3): schema, diff, renderings, Excalidraw layouts and merging."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from factory.requirements import excalidraw as ex
from factory.requirements import layout_sequence, layout_usecase, render
from factory.requirements.diff import check_evolution, diff
from factory.requirements.generate import iterate, regenerate
from factory.requirements.schema import RequirementsError, dump, parse

BASE = """
system: { name: Shop, description: "Sells things" }
actors:
  - { id: A-customer, name: Customer }
  - { id: A-admin, name: Store Admin }
  - { id: A-pay, name: Payment Gateway, kind: system }
use_cases:
  - id: UC-001
    title: Place order
    goal: Buy the cart
    primary_actor: A-customer
    secondary_actors: [A-pay]
    stakeholders: [{ who: Customer, interest: "Correct charge" }]
    preconditions: ["Cart is not empty"]
    trigger: "Customer clicks Place order"
    main_flow: ["Customer confirms", "System charges", "System confirms"]
    extensions: [{ at: 2a, condition: "Declined", steps: ["System shows reason"] }]
    errors: [{ at: 2, condition: "Gateway down", steps: ["System asks to retry"] }]
    postconditions: { success: ["Order stored"], failure: ["No charge"] }
    acceptance_criteria: [{ id: UC-001-AC1, text: "Stored only after payment" }]
    nfr: ["p95 < 500 ms"]
    relations: [{ type: include, target: UC-002 }, { type: extend, target: UC-003 }]
    sequence:
      participants:
        - { id: c, actor: A-customer }
        - { id: api, name: "Shop API" }
        - { id: pay, actor: A-pay }
      steps:
        - { from: c, to: api, msg: "POST /orders" }
        - { from: api, to: api, msg: "validate" }
        - { from: api, to: pay, msg: "charge" }
        - alt:
            - { when: ok, steps: [{ from: pay, to: api, msg: "ok", reply: true }] }
            - { when: declined, steps: [{ from: pay, to: api, msg: "no", reply: true }] }
        - opt: { when: "newsletter", steps: [{ from: api, to: c, msg: "offer" }] }
        - loop: { when: "each item", steps: [{ from: api, to: api, msg: "reserve" }] }
        - { from: api, to: c, msg: "201", reply: true }
  - id: UC-002
    title: Check stock
    level: subfunction
    primary_actor: A-customer
    main_flow: ["System checks stock"]
  - id: UC-003
    title: Apply coupon
    primary_actor: A-customer
    main_flow: ["Customer enters a code"]
  - id: UC-004
    title: Manage products
    primary_actor: A-admin
    main_flow: ["Admin edits"]
    relations: [{ type: generalize, target: UC-001 }]
"""


@pytest.fixture
def req_dir(tmp_path: Path) -> Path:
    d = tmp_path / "docs" / "requirements"
    d.mkdir(parents=True)
    (d / "use-cases.yaml").write_text(BASE)
    return d


# ---------------------------------------------------------------------- schema


class TestSchema:
    def test_valid_document_round_trips(self) -> None:
        req = parse(BASE)
        assert req.use_case("UC-001") is not None and req.actor("A-pay") is not None
        assert parse(dump(req)) == req
        assert dump(req).startswith("version: 1\n")
        assert req.next_uc_id() == "UC-005"

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            (("primary_actor: A-admin", "primary_actor: A-nobody"), "unknown actor 'A-nobody'"),
            (("target: UC-003", "target: UC-009"), "unknown use case 'UC-009'"),
            (("id: UC-001-AC1", "id: AC1"), "must look like UC-001-AC1"),
            (("- id: UC-003", "- id: UC-002"), "duplicate use case ids: UC-002"),
            (("{ from: c, to: api,", "{ from: zz, to: api,"), "unknown participant 'zz'"),
            (('{ id: api, name: "Shop API" }', "{ id: api }"), "needs `actor` or `name`"),
            (("id: UC-004", "id: UC-4"), "should match pattern"),
            (("title: Check stock", "title: Check stock\n    colour: red"), "Extra inputs"),
        ],
    )
    def test_errors_name_the_problem(self, change: tuple[str, str], message: str) -> None:
        with pytest.raises(RequirementsError, match=message):
            parse(BASE.replace(*change, 1))

    def test_not_yaml_or_not_mapping(self) -> None:
        with pytest.raises(RequirementsError, match="not valid YAML"):
            parse("a: [")
        with pytest.raises(RequirementsError, match="mapping"):
            parse("- 1")

    def test_self_relation_rejected(self) -> None:
        with pytest.raises(RequirementsError, match="cannot relate to itself"):
            parse(BASE.replace("target: UC-001", "target: UC-004"))


# ------------------------------------------------------------------------ diff


class TestDiff:
    def test_added_changed_retired(self) -> None:
        old = parse(BASE)
        new_text = (
            BASE.replace("title: Apply coupon", "title: Apply a coupon").replace(
                "    title: Manage products", "    title: Manage products\n    status: retired"
            )
            + "  - { id: UC-005, title: Track order, primary_actor: A-customer, main_flow: [x] }\n"
        )
        d = diff(old, parse(new_text))
        assert d.added == ["UC-005"] and d.retired == ["UC-004"]
        assert d.changed == {"UC-003": ["title"]}
        assert d.affected == ["UC-003", "UC-004", "UC-005"]
        assert "added UC-005" in d.summary() and "retired UC-004" in d.summary()
        assert diff(old, old).empty and diff(old, old).summary() == "no changes"
        assert diff(None, old).added == ["UC-001", "UC-002", "UC-003", "UC-004"]

    def test_history_is_not_a_change(self) -> None:
        old = parse(BASE)
        new = parse(BASE)
        new.use_cases[0].history = []
        new.use_cases[1].history.append(
            type(new.use_cases[0])
            .model_fields["history"]
            .annotation.__args__[0](  # type: ignore[union-attr]
                version=2, change="x"
            )
        )
        assert diff(old, new).empty

    def test_evolution_rules(self) -> None:
        old = parse(BASE)
        check_evolution(None, old)
        gone = parse(BASE.split("  - id: UC-004")[0])
        with pytest.raises(RequirementsError, match="UC-004 was deleted"):
            check_evolution(old, gone)
        retired_text = BASE.replace(
            "    title: Check stock", "    title: Check stock\n    status: retired"
        )
        retired = parse(retired_text)
        check_evolution(old, retired)
        with pytest.raises(RequirementsError, match=r"cannot be reactivated.*UC-005"):
            check_evolution(retired, old)


# -------------------------------------------------------------------- renderings


class TestRender:
    def test_use_case_markdown_follows_cockburn(self) -> None:
        req = parse(BASE)
        md = render.use_case_md(req, req.use_cases[0])
        for heading in (
            "Stakeholders and interests",
            "Preconditions",
            "Main success scenario",
            "Extensions",
            "Error flows",
            "Postconditions",
            "Acceptance criteria",
            "Non-functional requirements",
            "Related use cases",
            "Sequence",
            "Change history",
        ):
            assert f"## {heading}" in md, heading
        assert "1. Customer confirms" in md and "**2a. Declined**" in md
        assert "Payment Gateway (`A-pay`)" in md and "«include» [UC-002](UC-002.md)" in md
        assert "```mermaid" in md and md.startswith(render.GENERATED)

    def test_retired_banner(self) -> None:
        req = parse(
            BASE.replace("    title: Check stock", "    title: Check stock\n    status: retired")
        )
        assert "**Retired.**" in render.use_case_md(req, req.use_cases[1])

    def test_mermaid(self) -> None:
        req = parse(BASE)
        assert req.use_cases[0].sequence is not None
        mmd = render.sequence_mermaid(req, req.use_cases[0].sequence)
        assert "    actor c as Customer" in mmd and "    participant pay as Payment Gateway" in mmd
        assert "api->>api: validate" in mmd and "pay-->>api: ok" in mmd
        assert "    alt ok\n" in mmd and "    else declined\n" in mmd
        assert "    opt newsletter\n" in mmd and "    loop each item\n" in mmd

    def test_index(self) -> None:
        idx = render.index_md(parse(BASE))
        assert "| [UC-001](use-cases/UC-001.md) | Place order | Customer | active |" in idx

    def test_changelog_is_newest_first_and_idempotent(self) -> None:
        d = diff(None, parse(BASE))
        e1 = render.changelog_entry(1, "t-1", "2026-12-12", d, "First.")
        log = render.prepend_changelog(None, e1, 1)
        e2 = render.changelog_entry(2, "t-2", "2026-12-13", d, "Second.")
        log = render.prepend_changelog(log, e2, 2)
        assert log.index("## v2") < log.index("## v1")
        again = render.prepend_changelog(log, e2.replace("Second.", "Second, revised."), 2)
        assert again.count("## v2") == 1 and "revised" in again and "## v1" in again
        assert render.prepend_changelog("old notes\n", e1, 1).startswith("# Requirements")


# ------------------------------------------------------------------- layouts


def _ids(elements: list[ex.Element]) -> dict[str, ex.Element]:
    return {e["id"]: e for e in elements}


class TestUseCaseLayout:
    def test_elements_and_bindings(self) -> None:
        els = _ids(layout_usecase.layout(parse(BASE)))
        for i in (
            "sys:boundary",
            "sys:boundary:label",
            "uc:UC-001",
            "uc:UC-001:text",
            "actor:A-customer",
            "actor:A-customer:label",
            "edge:A-customer>UC-001",
            "edge:A-pay>UC-001",
            "rel:UC-001:include:UC-002",
            "rel:UC-001:include:UC-002:label",
            "rel:UC-004:generalize:UC-001",
        ):
            assert i in els, i
        uc = els["uc:UC-001"]
        assert {"type": "text", "id": "uc:UC-001:text"} in uc["boundElements"]
        assert els["uc:UC-001:text"]["containerId"] == "uc:UC-001"
        edge = els["edge:A-customer>UC-001"]
        assert edge["endBinding"]["elementId"] == "uc:UC-001" and edge["endArrowhead"] is None
        assert els["rel:UC-001:include:UC-002"]["strokeStyle"] == "dashed"
        assert els["rel:UC-004:generalize:UC-001"]["endArrowhead"] == "triangle"
        # primary actors left of the boundary, system actors right of it
        b = els["sys:boundary"]
        assert els["actor:A-customer"]["x"] < b["x"] < b["x"] + b["width"] < els["actor:A-pay"]["x"]
        # every use case inside the boundary
        for u in ("UC-001", "UC-002", "UC-003", "UC-004"):
            e = els[f"uc:{u}"]
            assert b["x"] <= e["x"] and e["x"] + e["width"] <= b["x"] + b["width"]
            assert b["y"] <= e["y"] and e["y"] + e["height"] <= b["y"] + b["height"]

    def test_deterministic(self) -> None:
        assert layout_usecase.layout(parse(BASE)) == layout_usecase.layout(parse(BASE))

    def test_retired_is_grey_and_dashed(self) -> None:
        req = parse(
            BASE.replace("    title: Apply coupon", "    title: Apply coupon\n    status: retired")
        )
        els = _ids(layout_usecase.layout(req))
        assert els["uc:UC-003"]["strokeStyle"] == "dashed"
        assert els["uc:UC-003"]["strokeColor"] == ex.GREY

    def test_many_use_cases_use_columns(self) -> None:
        extra = "".join(
            f"  - {{ id: UC-{i:03d}, title: Thing {i}, primary_actor: A-admin, main_flow: [x] }}\n"
            for i in range(5, 12)
        )
        els = _ids(layout_usecase.layout(parse(BASE + extra)))
        xs = {round(els[f"uc:UC-{i:03d}"]["x"]) for i in range(1, 12)}
        assert len(xs) >= 2
        boxes = [els[f"uc:UC-{i:03d}"] for i in range(1, 12)]
        for a in boxes:
            for b in boxes:
                if a is not b:
                    assert not ex.Box(a["x"], a["y"], a["width"], a["height"]).overlaps(
                        ex.Box(b["x"], b["y"], b["width"], b["height"]), margin=0
                    )

    def test_merge_keeps_user_geometry_style_and_drawings(self) -> None:
        req = parse(BASE)
        els = layout_usecase.layout(req)
        by = _ids(els)
        by["uc:UC-002"].update(x=1500, y=900, width=300, strokeColor="#e03131")
        for part in ("actor:A-admin", "actor:A-admin:body", "actor:A-admin:label"):
            by[part]["x"] -= 200  # the user dragged the actor group
        by["sys:boundary"].update(width=2000, height=1400)
        note = {**by["uc:UC-001:text"], "id": "aZ09userNote", "containerId": None}
        prev = ex.Previous({e["id"]: e for e in [*els, note]})
        again = _ids(layout_usecase.layout(req, prev))
        assert (again["uc:UC-002"]["x"], again["uc:UC-002"]["y"]) == (1500, 900)
        assert again["uc:UC-002"]["width"] == 300
        assert again["uc:UC-002"]["strokeColor"] == "#e03131"
        assert again["actor:A-admin"]["x"] == by["actor:A-admin"]["x"]
        assert again["actor:A-admin:label"]["x"] == pytest.approx(by["actor:A-admin:label"]["x"])
        assert again["sys:boundary"]["width"] >= 2000
        assert "aZ09userNote" in again
        # the include edge follows the moved use case
        edge = again["rel:UC-001:include:UC-002"]
        end_x = edge["x"] + edge["points"][-1][0]
        assert end_x > 1400

    def test_removed_elements_disappear(self) -> None:
        els = layout_usecase.layout(parse(BASE))
        stale = {**els[0], "id": "uc:UC-999"}
        prev = ex.Previous({e["id"]: e for e in [*els, stale]})
        assert "uc:UC-999" not in _ids(layout_usecase.layout(parse(BASE), prev))


class TestSequenceLayout:
    def test_elements(self) -> None:
        req = parse(BASE)
        els = _ids(layout_sequence.layout(req, req.use_cases[0]))
        for i in (
            "seq:UC-001:title",
            "seq:UC-001:p:c",
            "seq:UC-001:p:api",
            "seq:UC-001:p:api:text",
            "seq:UC-001:life:api",
            "seq:UC-001:m:1",
            "seq:UC-001:m:1:label",
            "seq:UC-001:f:1",
            "seq:UC-001:f:1:sep:1",
            "seq:UC-001:f:2",
            "seq:UC-001:f:3",
        ):
            assert i in els, i
        assert "seq:UC-001:p:pay" in els and els["seq:UC-001:p:pay"]["type"] == "rectangle"
        assert els["seq:UC-001:p:c"]["type"] == "ellipse"  # human actor: stick figure head
        assert len(els["seq:UC-001:m:2"]["points"]) == 4  # self-message loop
        assert els["seq:UC-001:m:4"]["strokeStyle"] == "dashed"  # reply
        ys = [els[f"seq:UC-001:m:{n}"]["y"] for n in range(1, 9)]
        assert ys == sorted(ys)
        assert els["seq:UC-001:f:1:label"]["text"] == "alt [ok]"

    def test_no_sequence_keeps_only_user_elements(self) -> None:
        req = parse(BASE)
        note = {"id": "free1", "type": "text", "x": 0, "y": 0, "width": 1, "height": 1}
        assert layout_sequence.layout(req, req.use_cases[1], ex.Previous({"free1": note})) == [note]

    def test_merge_keeps_participant_x_and_reflows_y(self) -> None:
        req = parse(BASE)
        uc = req.use_cases[0]
        els = layout_sequence.layout(req, uc)
        by = _ids(els)
        by["seq:UC-001:p:pay"].update(x=2000, y=999, backgroundColor="#d3f9d8")
        prev = ex.Previous({e["id"]: e for e in els})
        again = _ids(layout_sequence.layout(req, uc, prev))
        assert again["seq:UC-001:p:pay"]["x"] == 2000
        assert again["seq:UC-001:p:pay"]["y"] != 999
        assert again["seq:UC-001:p:pay"]["backgroundColor"] == "#d3f9d8"
        life = again["seq:UC-001:life:pay"]
        assert life["x"] == pytest.approx(2000 + by["seq:UC-001:p:pay"]["width"] / 2)


class TestExcalidrawHelpers:
    def test_scene_and_loading(self) -> None:
        doc = ex.scene([ex.rect("a:1", 0, 0, 10, 10)])
        assert doc["type"] == "excalidraw" and doc["version"] == 2
        raw = ex.dumps(doc)
        assert "a:1" in ex.load_elements(raw)
        assert ex.load_elements("not json") == {} and ex.load_elements(None) == {}
        deleted = json.dumps({"elements": [{"id": "x", "isDeleted": True}]})
        assert ex.load_elements(deleted) == {}

    def test_edge_points_and_placement(self) -> None:
        circle = ex.Box(0, 0, 100, 100, round_=True)
        x, y = circle.edge_point(1000, 50)
        assert (round(x), round(y)) == (100, 50)
        assert circle.edge_point(50, 50) == (50, 50)
        taken = [ex.Box(0, 0, 100, 100)]
        slots = [ex.Box(0, 0, 100, 100), ex.Box(300, 0, 100, 100)]
        assert ex.place(ex.Box(0, 0, 100, 100), taken, slots).x == 300
        full = ex.place(ex.Box(0, 0, 100, 100), [*taken, slots[1]], slots)
        assert full.y > 100

    def test_wrap(self) -> None:
        assert ex.wrap("one two three four", 9) == "one two\nthree\nfour"


# -------------------------------------------------------------------- generate


class TestGenerate:
    def test_iterate_writes_everything_and_versions(self, req_dir: Path) -> None:
        r = iterate(
            req_dir, base=None, task_id="t-1", rationale="Initial.", today=date(2026, 12, 12)
        )
        assert r.version == 1 and r.diff.added
        for rel in (
            "README.md",
            "CHANGELOG.md",
            "use-cases/UC-001.md",
            "diagrams/use-case.excalidraw",
            "diagrams/seq-UC-001.excalidraw",
            "diagrams/sequences/UC-001.mmd",
        ):
            assert (req_dir / rel).exists(), rel
        assert not (req_dir / "diagrams/seq-UC-002.excalidraw").exists()
        text = (req_dir / "use-cases.yaml").read_text()
        assert "version: 1" in text and "task: t-1" in text and "change: Added" in text
        assert "## v1 — 2026-12-12 — task `t-1`" in (req_dir / "CHANGELOG.md").read_text()

        # next iteration from the committed v1
        base = parse((req_dir / "use-cases.yaml").read_text())
        (req_dir / "use-cases.yaml").write_text(
            text.replace("title: Check stock", "title: Check stock levels")
        )
        r2 = iterate(req_dir, base=base, task_id="t-2", today=date(2026, 12, 13))
        assert r2.version == 2 and r2.diff.changed == {"UC-002": ["title"]}
        assert "Changed: title" in (req_dir / "use-cases.yaml").read_text()
        assert (req_dir / "CHANGELOG.md").read_text().count("## v") == 2

    def test_no_change_keeps_version_and_changelog(self, req_dir: Path) -> None:
        iterate(req_dir, base=None, task_id="t-1")
        base = parse((req_dir / "use-cases.yaml").read_text())
        log = (req_dir / "CHANGELOG.md").read_text()
        r = iterate(req_dir, base=base, task_id="t-2")
        assert r.version == 1 and r.diff.empty and r.files == []
        assert (req_dir / "CHANGELOG.md").read_text() == log

    def test_regenerate_is_stable(self, req_dir: Path) -> None:
        assert regenerate(req_dir).files
        assert regenerate(req_dir).files == []
