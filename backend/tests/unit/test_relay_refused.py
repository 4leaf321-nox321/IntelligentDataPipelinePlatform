"""대상이 거부한 행 — 그 행만 빼고 나머지를 보내고, 원인이 풀리면 다음 실행이 스스로 보낸다
(`relay_core.refused`).

대상 SP 의 묶음은 전부 아니면 무라, 예전에는 행 하나가 나머지를 모두 막았다(2026-12-22). 여기의
가짜 대상(`Deny`)은 미리 보기의 답을 **SP 의 모양 그대로** 짓고, 거부된 행은 엔진이 읽는다.
"""

from __future__ import annotations

import dataclasses
import json
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from relay_core import autoapply, baseline, parts, refused, runner, sp, unread, withheld
from relay_core.definition import Pipeline
from relay_core.diff import _edge_id
from relay_core.reconcile import resync
from relay_core.records import SourceRecord
from relay_core.refused import Refused, in_the_way, refused_in, unfit
from relay_core.retract import Scope, retract
from relay_core.state import Workdir
from relay_core.submit import Plan
from relay_core.trace import trace
from tests.unit import test_relay_parts as split_tests
from tests.unit import test_relay_reconcile as reconcile_tests
from tests.unit import test_relay_retract as retract_tests
from tests.unit.test_relay_intake import _Adapter, _model, _pipeline, _trend
from tests.unit.test_relay_parts import small_parts  # noqa: F401 - 픽스처
from tests.unit.test_relay_rest import FakeSubmitter

Why = Callable[[str, str, dict[str, Any]], str]


def _answer(run: Any, why: Why) -> dict[str, Any]:
    """SP 의 미리 보기 답 — `why` 가 글을 돌려주는 행이 오류다. 무덤은 객체 다음에 관계를 이어
    센다."""

    def plan(whys: list[str]) -> dict[str, Any]:
        rows = [
            {"row": n, "action": "error" if one else "update", "message": one}
            for n, one in enumerate(whys, start=1)
        ]
        return {"rows": rows, "errors": [], "counts": {}}

    out: dict[str, Any] = {
        kind: [
            {
                "type_slug": batch.type_slug,
                "plan": plan([why(kind, batch.type_slug, row) for row in batch.rows]),
                "error": None,
            }
            for batch in getattr(run, kind)
        ]
        for kind in ("objects", "relations")
    }
    graves = run.tombstones or {}
    out["tombstones"] = plan(
        [
            why(f"gone {kind}", str(one["type_slug"]), one)
            for kind in ("objects", "relations")
            for one in graves.get(kind) or []
        ]
    )
    plans = [one["plan"] for one in (*out["objects"], *out["relations"])] + [out["tombstones"]]
    out["ok"] = not any(row["action"] == "error" for one in plans for row in one["rows"])
    return out


class Deny(FakeSubmitter):
    """`why(갈래, 타입, 행)` 이 글을 돌려주는 행을 받지 않는 대상."""

    def __init__(self, why: Why = lambda *_: "") -> None:
        super().__init__()
        self.why = why

    def preview(self, run: Path, *, origin: dict[str, str] | None = None) -> Plan:
        plan = super().preview(run, origin=origin)
        loaded = sp.pipeline.load(run)
        result = _answer(loaded, self.why)
        if result["ok"]:
            return plan
        return dataclasses.replace(
            plan, ok=False, summary="오류", refused=refused_in(loaded, result)
        )


def _keys_denied(*keys: str) -> Why:
    return lambda kind, _slug, row: "권한 없음" if row.get("key") in keys else ""


def _loaded(tmp_path: Path, count: int = 10) -> tuple[_Adapter, Pipeline, Workdir, Deny]:
    """원천 `count` 행을 첫 적재해 적용까지 해 둔다 — 그때는 대상이 다 받는다."""
    adapter = _Adapter()
    adapter.records = [_model(n) for n in range(1, count + 1)]
    pipeline = _pipeline(tmp_path, adapter)
    work, fake = Workdir(tmp_path / "work", "t"), Deny()
    assert runner.run(pipeline, work, fake).status == "planned"  # type: ignore[arg-type]
    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    return adapter, pipeline, work, fake


def _run(
    adapter: _Adapter, pipeline: Pipeline, work: Workdir, fake: Deny, *rows: Any, **more: Any
) -> runner.Outcome:
    adapter.full, adapter.records = False, list(rows)
    return runner.run(pipeline, work, fake, **more)  # type: ignore[arg-type]


def _renamed(number: int, name: str = "새 이름", **over: Any) -> SourceRecord:
    one = _model(number, **over)
    return SourceRecord(key=one.key, values={**one.values, "MODEL_NAME": name})


def _objects(folder: Path) -> dict[str, dict[str, Any]]:
    return {
        str(row["key"]): row
        for batch in sp.pipeline.load(folder).objects
        for row in batch.rows
    }


def _links(folder: Path) -> set[tuple[str, str]]:
    return {
        (row["src"], row["dst"])
        for batch in sp.pipeline.load(folder).relations
        for row in batch.rows
    }


# --- 답 읽기 ---------------------------------------------------------------------------


def _bundle(folder: Path, **files: Any) -> Any:
    folder.mkdir(parents=True)
    head = {"format": sp.pipeline.FORMAT, "source": "plm", "objects_order": ["b", "a"]}
    (folder / "bundle.json").write_text(json.dumps(head), encoding="utf-8")
    for name, body in files.items():
        path = folder / f"{name.replace('__', '/')}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return sp.pipeline.load(folder)


def _edge(src: str, dst: str, **over: Any) -> dict[str, Any]:
    return {"src": src, "relation": "r", "dst": dst, **over}


def _three_kinds(folder: Path) -> Any:
    return _bundle(
        folder,
        objects__a={"type_slug": "a", "rows": [{"key": "A1"}, {"key": "A2"}]},
        objects__b={"type_slug": "b", "rows": [{"key": "B1"}, {"key": "B2"}]},
        relations__r={"type_slug": "a", "rows": [_edge("A1", "B1"), _edge("A2", "B9")]},
        tombstones={
            "objects": [{"type_slug": "a", "key": "A8"}, {"type_slug": "a", "key": "A9"}],
            "relations": [
                {**_edge("A1", "B2"), "type_slug": "a"},
                {**_edge("A2", "B2", valid_from="2026-01-01"), "type_slug": "a"},
            ],
        },
    )


def test_객체는_처음_막힌_배치의_것만_객체가_다_되면_관계와_무덤을_한꺼번에(
    tmp_path: Path,
) -> None:
    run = _three_kinds(tmp_path / "send")

    def both(kind: str, _slug: str, row: dict[str, Any]) -> str:
        return "없음" if row.get("key") in ("A2", "B1") or row.get("dst") == "B9" else ""

    # 차례는 `objects_order`(b 가 먼저) — a 의 오류는 b 의 객체를 못 찾은 것일 수 있다.
    found = refused_in(run, _answer(run, both))
    assert [(one.kind, one.slug, one.ident) for one in found] == [("objects", "b", "B1")]

    def late(kind: str, _slug: str, row: dict[str, Any]) -> str:
        if kind == "gone objects":
            return "잠김" if row["key"] == "A9" else ""
        if kind == "gone relations":
            return "잠김" if row.get("valid_from") else ""
        return "찾을 수 없습니다" if row.get("dst") == "B9" else ""

    found = refused_in(run, _answer(run, late))
    assert [(one.kind, one.ident, one.gone) for one in found] == [
        ("relations", ("A2", "r", "B9", None, None), False),
        ("objects", "A9", True),
        ("relations", ("A2", "r", "B2", "2026-01-01", None), True),
    ]
    assert [one.owner for one in found] == ["관계 r", "a", "관계 r"]
    assert [one.text for one in found] == ["A2 → B9", "A9", "A2 → B2"]


@pytest.mark.parametrize("where", ["errors", "ontology", "batch", "plan", "row", "short"])
def test_행의_것이_아닌_오류가_하나라도_있으면_아무_행도_빼지_않는다(
    tmp_path: Path, where: str
) -> None:
    run = _three_kinds(tmp_path / "send")
    result = _answer(run, _keys_denied("B1"))
    assert refused_in(run, result)
    if where == "errors":
        result["errors"] = ["묶음 전체의 오류"]
    elif where == "ontology":
        result["ontology"] = {"errors": ["속성 x: data_type 은 …"]}
    elif where == "batch":  # 둘째 배치에 권한이 없다 — 첫 배치의 행을 빼도 낫지 않는다
        result["objects"][1].update(plan=None, error="권한이 없습니다")
    elif where == "plan":
        result["relations"][0]["plan"]["errors"] = ["모르는 열: x"]
    elif where == "row":  # 보낸 적이 없는 번호 — 어느 행인지 모른다
        result["objects"][0]["plan"]["rows"][0]["row"] = 9
    else:
        result["objects"].pop()
    assert refused_in(run, result) == ()


def test_보내기_전에_아는_것을_빼면_틀의_검사를_지난다(tmp_path: Path) -> None:
    """틀의 검사가 행 하나로 묶음을 막는 것과 `unfit` 이 고르는 것이 같다 — 틀을 새로 가져와
    검사가 늘면 여기서 안다."""
    rows = [
        {"key": "A1", "label": "멀쩡함", "status": "active", "valid_from_year": "2024"},
        {"key": "A2", "label": ""},
        {"key": "A3", "label": ""},  # 대상에 있다 — 이름 없이도 고치는 행이다
        {"key": "A4", "label": "폐기", "status": "폐기"},
        {"key": "A5", "label": "언젠가", "valid_to_year": "미정"},
    ]
    folder = tmp_path / "send"
    run = _bundle(folder, objects__a={"type_slug": "a", "rows": rows})

    def known(_slug: str, keys: list[str]) -> set[str]:
        return {"A3"} & set(keys)

    assert sp.pipeline.validate(run, known=known).errors
    found = unfit(run, known)
    assert [one.ident for one in found] == ["A2", "A4", "A5"]
    assert found[1].message.endswith(": 폐기") and found[2].message.endswith(": 미정")
    refused.drop(folder, found)
    left = sp.pipeline.load(folder)
    assert [row["key"] for row in left.objects[0].rows] == ["A1", "A3"]
    assert sp.pipeline.validate(left, known=known).errors == []


def test_줄이_다_빠진_파일은_지운다(tmp_path: Path) -> None:
    folder = tmp_path / "send"
    run = _three_kinds(folder)
    every = refused_in(run, _answer(run, lambda kind, *_: "" if kind == "objects" else "x"))
    refused.drop(folder, every)
    assert not list((folder / "relations").glob("*.json"))
    assert not (folder / "tombstones.json").exists() and refused.has_rows(folder)
    refused.drop(folder, [Refused("objects", "a", key, "") for key in ("A1", "A2")])
    assert [one.name for one in (folder / "objects").glob("*.json")] == ["b.json"]
    refused.drop(folder, [Refused("objects", "b", key, "") for key in ("B1", "B2")])
    assert not refused.has_rows(folder)


# --- 실행 ------------------------------------------------------------------------------


def test_행_하나를_거부해도_나머지는_보내고_원인이_풀리면_스스로_다시_보낸다(
    tmp_path: Path,
) -> None:
    adapter, pipeline, work, fake = _loaded(tmp_path)
    fake.why = _keys_denied("M002", "M011")

    rows = [_renamed(n) for n in range(1, 6)] + [_model(11), _model(12)]
    outcome = _run(adapter, pipeline, work, fake, *rows)
    assert outcome.status == "planned", outcome.message
    assert "대상이 거부한 행 2건을 제외했습니다" in outcome.message
    assert "plm_model M002: 권한 없음" in outcome.message
    pending = work.load_state().pending
    assert pending is not None and pending.ok
    assert set(_objects(work.path(pending.send))) == {"M001", "M003", "M004", "M005", "M012"}
    # 건수는 보내는 것만 — 새 객체 1(M012), 변경 4.
    counts = outcome.counts["objects"]["plm_model"]
    assert (counts["created"], counts["changed"], counts["gone"]) == (1, 4, 0)
    assert _trend(work)[-1]["withheld"] == 2
    report = work.read_json(withheld.FILE)
    assert (report["count"], report["refused"], report["unread"]) == (2, 2, 0)
    (group,) = report["refusals"]
    assert group["owner"] == "plm_model" and group["rows"] == 2
    assert group["examples"][0] == {"key": "M002", "why": "권한 없음"}

    # 원천이 그대로면 같은 계획이다 — 뺀 행까지 넣어 견준다. 거부된 행도 계속 보인다.
    asked = len(fake.previews)
    again = _run(adapter, pipeline, work, fake, recheck=False)
    assert again.status == "waiting" and "거부한 행 2건" in again.message, again.message
    assert again.withheld["refused"] == 2 and len(fake.previews) == asked

    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    baseline = _objects(work.path(str(work.load_state().applied_run)))
    assert baseline["M001"]["label"] == "새 이름"
    assert baseline["M002"]["label"] == "모델 2" and "M011" not in baseline
    # 거꾸로 보기가 까닭을 말한다.
    fields = {one.name: one for one in trace(work, None, "plm_model", "M002").fields}
    assert fields["key"].kept == "대상이 거부한 행: 권한 없음"
    assert fields["label"].value == "모델 2"

    # 대상이 아직 받지 않으면 보낼 것이 없다 — 막히지도, 기준이 바뀌지도 않는다.
    still = _run(adapter, pipeline, work, fake)
    assert still.status == "nothing" and "거부된 행을 제외하면" in still.message
    assert still.counts["objects"]["plm_model"]["changed"] == 0
    assert work.load_state().pending is None
    # 원인이 풀렸다 — 원천은 그대로인데 그 행이 간다.
    fake.why = lambda *_: ""
    done = _run(adapter, pipeline, work, fake)
    assert done.status == "planned", done.message
    pending = work.load_state().pending
    assert pending and set(_objects(work.path(pending.send))) == {"M002", "M011"}
    runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
    assert work.read_json(withheld.FILE)["count"] == 0
    assert _run(adapter, pipeline, work, fake).status == "nothing"


def test_적용을_기다리는_계획이_뺀_행도_다시_물으면_그_계획에_들어간다(tmp_path: Path) -> None:
    """사람이 돌리거나 후속 실행일 때 — 그 계획을 적용하고 나서야 묻는다면, 그 사이 대상에 생긴
    객체를 가리키던 행은 다음 차례까지 기다린다."""
    adapter, pipeline, work, fake = _loaded(tmp_path, count=3)
    absent = {"M010"}
    fake.why = lambda kind, _slug, row: (
        "「M010」 을 찾을 수 없습니다." if kind == "relations" and row["dst"] in absent else ""
    )
    rows = (_renamed(1), _model(2, base="M010"))
    first = _run(adapter, pipeline, work, fake, *rows, recheck=False)
    assert first.status == "planned" and first.withheld["refused"] == 1
    assert withheld.awaiting(work.read_json(withheld.FILE)) == 1
    old = work.load_state().pending
    assert old is not None and not _links(work.path(old.send))

    absent.clear()  # 다른 파이프라인이 M010 을 넣었다
    assert _run(adapter, pipeline, work, fake, recheck=False).status == "waiting"
    again = _run(adapter, pipeline, work, fake)
    assert again.status == "planned" and not again.withheld["count"], again.message
    new = work.load_state().pending
    assert new is not None and new.job_id != old.job_id
    assert _links(work.path(new.send)) == {("M002", "M010")}
    assert withheld.awaiting(work.read_json(withheld.FILE)) == 0
    # 뺀 행이 없으면 다시 물을 것도 없다 — 같은 계획을 또 만들지 않는다.
    assert _run(adapter, pipeline, work, fake).status == "waiting"


def test_다른_파이프라인이_풀어_줄_것만_센다() -> None:
    """못 읽은 값 · 권한 · 무덤은 다시 돌려도 그대로다 — 후속 실행의 까닭이 아니다."""
    from relay_core.unread import ABSENT

    report = withheld.Report(at="", run="runs/x")
    report.places = [
        {"owner": "a", "name": "ref", "why": ABSENT, "rows": 3},
        {"owner": "a", "name": "kind", "why": "값 매핑에 없는 값", "rows": 5},
    ]
    gone = "「B2」 을 찾을 수 없습니다."
    report.refuse(
        [
            Refused("objects", "a", "A1", "기준: 「B1」 을 b 에서 찾을 수 없습니다."),
            Refused("objects", "a", "A2", "권한 없음"),
            Refused("objects", "a", "A3", gone, gone=True),
        ],
        "d",
        at="",
        whole=False,
    )
    assert withheld.awaiting(report.to_json()) == 3 + 1
    assert withheld.awaiting(None) == 0


def test_막힌_객체를_가리키는_관계도_같이_빠졌다가_같이_들어간다(tmp_path: Path) -> None:
    adapter, pipeline, work, fake = _loaded(tmp_path, count=3)
    blocked = {"M010"}

    def why(kind: str, _slug: str, row: dict[str, Any]) -> str:
        if kind == "objects":
            return "권한 없음" if row["key"] in blocked else ""
        return "객체를 찾을 수 없습니다" if row.get("dst") in blocked else ""

    fake.why = why
    outcome = _run(
        adapter,
        pipeline,
        work,
        fake,
        _model(10),
        _model(1, base="M010"),
        _model(2, base="M003"),
    )
    # 객체를 뺀 다음의 답에서 관계를 뺀다 — 세 번 묻는다(첫 적재의 한 번은 앞서).
    assert outcome.status == "planned" and len(fake.previews) == 1 + 3, outcome.message
    pending = work.load_state().pending
    assert pending and _links(work.path(pending.send)) == {("M002", "M003")}
    owners = {one["owner"]: one["examples"] for one in outcome.withheld["refusals"]}
    assert owners["관계 plm_derived_from"] == [
        {"key": "M001 → M010", "why": "객체를 찾을 수 없습니다"}
    ]
    runner.apply(pipeline, work, fake)  # type: ignore[arg-type]

    blocked.clear()
    assert _run(adapter, pipeline, work, fake).status == "planned"
    pending = work.load_state().pending
    assert pending and set(_objects(work.path(pending.send))) == {"M010"}
    assert _links(work.path(pending.send)) == {("M001", "M010")}


def test_거부된_삭제는_기준에_남아_다음에_다시_지운다(tmp_path: Path) -> None:
    adapter, pipeline, work, fake = _loaded(tmp_path)
    fake.why = lambda kind, _slug, row: "잠김" if kind == "gone objects" else ""

    def gone(number: int) -> SourceRecord:
        return SourceRecord(key=f"M{number:03d}", deleted=True)

    outcome = _run(adapter, pipeline, work, fake, gone(1), gone(2), _renamed(3))
    assert outcome.status == "planned", outcome.message
    assert outcome.counts["objects"]["plm_model"]["gone"] == 0
    assert outcome.withheld["refusals"][0]["gone"] is True
    runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
    baseline = _objects(work.path(str(work.load_state().applied_run)))
    assert baseline["M001"]["label"] == "모델 1" and "_source" not in baseline["M001"]

    fake.why = lambda *_: ""
    assert _run(adapter, pipeline, work, fake).status == "planned"
    graves = sp.pipeline.load(fake.previews[-1]).tombstones
    assert [one["key"] for one in graves["objects"]] == ["M001", "M002"]
    runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
    assert set(_objects(work.path(str(work.load_state().applied_run)))) == {
        f"M{n:03d}" for n in range(3, 11)
    }


def test_첫_적재를_전부_거부하면_변경_없음이_아니라_중단이다(tmp_path: Path) -> None:
    adapter = _Adapter()
    adapter.records = [_model(n) for n in range(1, 4)]
    pipeline, work = _pipeline(tmp_path, adapter), Workdir(tmp_path / "work", "t")
    fake = Deny(lambda *_: "권한 없음")
    outcome = runner.run(pipeline, work, fake)  # type: ignore[arg-type]
    assert outcome.status == "blocked" and "대상이 거부한 행 3건" in outcome.message
    state = work.load_state()
    assert state.pending is None and state.applied_run is None
    fake.why = lambda *_: ""
    assert runner.run(pipeline, work, fake).status == "planned"  # type: ignore[arg-type]


def test_바뀐_것을_모두_거부하면_남아_있던_옛_계획을_거둔다(tmp_path: Path) -> None:
    """그 계획을 적용하면 지금 원천에 없는 옛 이름이 들어간다."""
    adapter, pipeline, work, fake = _loaded(tmp_path)
    assert _run(adapter, pipeline, work, fake, _renamed(1, "중간 이름")).status == "planned"
    fake.why = _keys_denied("M001")
    outcome = _run(adapter, pipeline, work, fake, _renamed(1, "마지막 이름"))
    assert outcome.status == "nothing" and work.load_state().pending is None
    assert "변경 사항을 대상이 모두 거부하여 대기 계획" in outcome.message


def test_타이머는_방금_전부_거부한_내용을_다시_묻지_않는다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, pipeline, work, fake = _loaded(tmp_path)
    fake.why = _keys_denied("M001")
    timer = {"recheck": False}
    assert _run(adapter, pipeline, work, fake, _renamed(1), **timer).status == "nothing"
    asked = len(fake.previews)

    quiet = _run(adapter, pipeline, work, fake, **timer)
    assert quiet.status == "nothing" and len(fake.previews) == asked
    assert "거부한 행 1건" in quiet.message and quiet.withheld["count"] == 1  # 그래도 말한다
    # 사람이 누르면 묻는다.
    assert _run(adapter, pipeline, work, fake).status == "nothing"
    assert len(fake.previews) == asked + 1
    # 원천이 바뀌면 묻는다 — 내용이 다르다.
    _run(adapter, pipeline, work, fake, _renamed(1, "또 새 이름"), **timer)
    assert len(fake.previews) == asked + 2
    # 한 시간이 지나면 묻는다.
    monkeypatch.setattr(withheld, "RECHECK_SECONDS", 0)
    _run(adapter, pipeline, work, fake, **timer)
    assert len(fake.previews) == asked + 3


def test_행의_문제가_아니거나_너무_많으면_예전처럼_멈춘다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, pipeline, work, fake = _loaded(tmp_path)
    monkeypatch.setattr(refused, "MAX_ROWS", 3)
    fake.why = _keys_denied(*(f"M{n:03d}" for n in range(1, 5)))
    rows = [_renamed(n) for n in range(1, 8)]
    outcome = _run(adapter, pipeline, work, fake, *rows)
    assert outcome.status == "blocked", outcome.message
    pending = work.load_state().pending
    assert pending is not None and not pending.ok
    assert len(_objects(work.path(pending.send))) == 7  # 하나도 빼지 않았다

    class Closed(Deny):
        def preview(self, run: Path, *, origin: dict[str, str] | None = None) -> Plan:
            plan = super().preview(run, origin=origin)
            return dataclasses.replace(plan, ok=False, refused=())

    closed = Closed()
    assert _run(adapter, pipeline, work, closed).status == "blocked"
    assert len(closed.previews) == 1


def test_자동_적용은_거부된_행도_전송_보류로_센다(tmp_path: Path) -> None:
    adapter, pipeline, work, fake = _loaded(tmp_path)
    fake.why = _keys_denied("M001", "M002", "M003")
    outcome = _run(adapter, pipeline, work, fake, *(_renamed(n) for n in range(1, 8)))
    strict = autoapply.Policy(after_manual=1, max_withheld=2)
    held = autoapply.after_run(pipeline, work, outcome, strict, fake)  # type: ignore[arg-type]
    assert held.status == "planned" and "전송 보류가 마지막 적용보다 3건 늘어" in held.message
    loose = autoapply.Policy(after_manual=1, max_withheld=3)
    done = autoapply.after_run(pipeline, work, outcome, loose, fake)  # type: ignore[arg-type]
    assert done.status == "applied", done.message
    # 적용한 뒤에는 그 3건이 기준이다 — 다음 날 늘지 않으면 문제로 세지 않는다.
    assert withheld.growth(_run(adapter, pipeline, work, fake).withheld) == 0


# --- 값 충돌 ---------------------------------------------------------------------------


def test_값이_갈린_칸_하나가_나머지를_막지_않는다(tmp_path: Path) -> None:
    adapter, pipeline, work, fake = _loaded(tmp_path)
    twice = SourceRecord(key="M001-2", values={**_model(1).values, "KIND": "B"})
    outcome = _run(adapter, pipeline, work, fake, twice, _renamed(2))
    assert outcome.status == "planned", outcome.message
    assert "값 충돌 1건을 전송하지 않았습니다(plm_model.model_kind: 값 충돌 1건)" in (
        outcome.message
    )
    pending = work.load_state().pending
    assert pending and set(_objects(work.path(pending.send))) == {"M002"}
    (place,) = work.read_json(withheld.FILE)["places"]
    assert place["examples"] == [{"text": "양산 / 선행", "rows": 1}] and place["kept"] == 1
    runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
    fields = {one.name: one for one in trace(work, None, "plm_model", "M001").fields}
    assert (fields["model_kind"].value, fields["model_kind"].kept) == ("양산", "값 충돌")

    # 이름이 갈린 새 객체는 이름 없이 만들 수 없다 — 그 행만 빠진다(진짜 제출기는 `unfit`).
    named = SourceRecord(key="M020-2", values={**_model(20).values, "MODEL_NAME": "딴 이름"})
    fake.why = lambda kind, _slug, row: (
        "" if kind != "objects" or row.get("label") else refused.UNNAMED
    )
    outcome = _run(adapter, pipeline, work, fake, _model(20), named, _model(21))
    assert outcome.status == "planned", outcome.message
    pending = work.load_state().pending
    assert pending and set(_objects(work.path(pending.send))) == {"M021"}


def test_읽지_못하는_미해결이_있으면_보내지_않는다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """어느 객체의 어느 칸인지 모른 채 보내면 그 칸의 대상 값이 지워진다."""
    from relay_core import inbox

    adapter, pipeline, work, fake = _loaded(tmp_path)
    twice = SourceRecord(key="M001-2", values={**_model(1).values, "KIND": "B"})
    before = len(fake.previews)
    monkeypatch.setattr(inbox, "_SPLIT", inbox._REFERENCE)
    outcome = _run(adapter, pipeline, work, fake, twice)
    assert outcome.status == "blocked" and "미해결을 해석하지 못해" in outcome.message
    assert len(fake.previews) == before
    assert inbox.open_run(work) is not None


# --- 나눠 보내기 -----------------------------------------------------------------------


def _split(
    tmp_path: Path, why: Why = lambda *_: ""
) -> tuple[Pipeline, Workdir, Deny, list[Path]]:
    pipeline = split_tests._split_pipeline(tmp_path, split_tests._rows())
    work, fake = Workdir(tmp_path / "work", "t"), Deny(why)
    outcome = runner.run(pipeline, work, fake)  # type: ignore[arg-type]
    pending = work.load_state().pending
    assert outcome.status == "planned" and pending is not None, outcome.message
    return pipeline, work, fake, [work.path(one) for one in pending.parts]


@pytest.mark.usefixtures("small_parts")
def test_뒤_조각에서_거부된_행은_적용하며_빼고_기준과_보고에_적는다(tmp_path: Path) -> None:
    pipeline, work, fake, folders = _split(tmp_path)
    second = sorted(_objects(folders[1]))
    first_link = min(_links(work.path(str(work.load_state().pending.send))))  # type: ignore[union-attr]

    def why(kind: str, _slug: str, row: dict[str, Any]) -> str:
        if kind == "relations":
            return "찾을 수 없습니다" if (row["src"], row["dst"]) == first_link else ""
        return "권한 없음" if row["key"] == second[0] else ""

    fake.why = why
    done = runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
    assert done.status == "applied", done.message
    assert "대상이 거부한 행 2건을 제외했습니다" in done.message
    state = work.load_state()
    assert state.applied_run is not None and state.applied_run.endswith("-kept")
    baseline = work.path(state.applied_run)
    assert second[0] not in _objects(baseline) and len(_objects(baseline)) == 59
    assert first_link not in _links(baseline) and len(_links(baseline)) == 29
    assert withheld.count_in(baseline) == 2
    assert work.read_json(withheld.FILE)["refused"] == 2 == done.withheld["refused"]

    # 다음 실행이 그 둘을 다시 보낸다.
    fake.why = lambda *_: ""
    assert runner.run(pipeline, work, fake).status == "planned"  # type: ignore[arg-type]
    pending = work.load_state().pending
    assert pending is not None
    assert set(_objects(work.path(pending.send))) == {second[0]}
    assert _links(work.path(pending.send)) == {first_link}


@pytest.mark.usefixtures("small_parts")
def test_조각_하나를_통째로_거부하면_그_조각을_건너뛴다(tmp_path: Path) -> None:
    pipeline, work, fake, folders = _split(tmp_path)
    second = set(_objects(folders[1]))
    fake.why = lambda kind, _slug, row: "권한 없음" if row.get("key") in second else ""
    done = runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
    assert done.status == "applied", done.message
    assert len(fake.applied_jobs) == len(folders) - 1
    state = work.load_state()
    assert state.pending is None
    assert not second & set(_objects(work.path(str(state.applied_run))))


@pytest.mark.usefixtures("small_parts")
def test_첫_조각을_통째로_거부하면_다음_조각이_첫_조각이_된다(tmp_path: Path) -> None:
    pipeline, _work, _fake, folders = _split(tmp_path)
    gone = set(_objects(folders[0]))
    work = Workdir(tmp_path / "again", "t")
    fake = Deny(lambda kind, _slug, row: "권한 없음" if row.get("key") in gone else "")
    outcome = runner.run(pipeline, work, fake)  # type: ignore[arg-type]
    pending = work.load_state().pending
    assert outcome.status == "planned" and pending is not None, outcome.message
    assert outcome.withheld["refused"] == len(gone)
    assert pending.job_id and pending.total == len(folders) - 1
    assert not gone & set(_objects(work.path(pending.parts[0])))
    again = runner.run(pipeline, work, fake, recheck=False)  # type: ignore[arg-type]
    assert again.status == "waiting"
    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    baseline = set(_objects(work.path(str(work.load_state().applied_run))))
    assert len(baseline) == 60 - len(gone) and not gone & baseline


@pytest.mark.usefixtures("small_parts")
def test_빼다가_죽어도_대상에_없는_행이_기준에_남지_않는다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pipeline, work, fake, folders = _split(tmp_path)
    victim = min(_objects(folders[1]))
    fake.why = _keys_denied(victim)
    real = refused.drop

    def dies(folder: Path, rows: Any) -> None:
        real(folder, rows)
        raise KeyboardInterrupt  # 조각에서는 뺐는데 그 계획은 아직 상태에 없다

    monkeypatch.setattr(refused, "drop", dies)
    with pytest.raises(KeyboardInterrupt):
        runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
    monkeypatch.setattr(refused, "drop", real)
    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    baseline = work.path(str(work.load_state().applied_run))
    assert victim not in _objects(baseline)


@pytest.mark.usefixtures("small_parts")
def test_일부만_들어간_계획을_접을_때도_거부된_행은_빠져_있다(tmp_path: Path) -> None:
    pipeline, work, fake, folders = _split(tmp_path)
    victim, blocked = min(_objects(folders[1])), set(_objects(folders[2]))

    class Halts(Deny):
        def preview(self, run: Path, *, origin: dict[str, str] | None = None) -> Plan:
            plan = super().preview(run, origin=origin)
            if set(_objects(run)) & blocked:  # 행의 문제가 아니다 — 여기서 멈춘다
                return dataclasses.replace(plan, ok=False, refused=())
            return plan

    halts = Halts(_keys_denied(victim))
    halts.previews, halts.applied_jobs = fake.previews, fake.applied_jobs
    stopped = runner.apply(pipeline, work, halts)  # type: ignore[arg-type]
    assert stopped.status == "blocked" and "분할 번들 3/" in stopped.message

    state = work.load_state()
    baseline.fold(work, state)
    folded = _objects(work.path(str(state.applied_run)))
    applied = set(_objects(folders[0])) | set(_objects(folders[1]))
    assert set(folded) == applied and victim not in folded


@pytest.mark.usefixtures("small_parts")
def test_자동_적용은_뒤_조각에서도_기준보다_많이_빼지_않는다(tmp_path: Path) -> None:
    work = Workdir(tmp_path / "work", "t")
    split_tests._manually_applied_once(work)
    fake = Deny()
    pipeline = split_tests._split_pipeline(tmp_path, split_tests._rows())
    outcome = runner.run(pipeline, work, fake)  # type: ignore[arg-type]
    pending = work.load_state().pending
    assert pending is not None
    fake.why = _keys_denied(*list(_objects(work.path(pending.parts[1])))[:3])
    policy = autoapply.Policy(after_manual=1, max_changes=None, max_withheld=2)
    stopped = autoapply.after_run(pipeline, work, outcome, policy, fake)  # type: ignore[arg-type]
    assert stopped.status == "blocked" and "분할 번들 2/" in stopped.message
    # 사람의 [적용] 은 그 행을 빼고 잇는다.
    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    assert work.read_json(withheld.FILE)["refused"] == 3


# --- 옛 관계를 끊은 뒤에 맺는 관계 ----------------------------------------------------------


class OneBase(Deny):
    """원 모델을 **하나만** 맺고 순환을 막는 대상 — SP 의 차례대로 새 선을 먼저 보고 무덤은
    그다음에 본다. 그래서 상대가 바뀐 선은 옛 선이 있는 한 거부된다."""

    def __init__(self) -> None:
        super().__init__()
        self.base: dict[str, str] = {}
        self.after: dict[str, dict[str, str]] = {}

    def preview(self, run: Path, *, origin: dict[str, str] | None = None) -> Plan:
        now, loaded = dict(self.base), sp.pipeline.load(run)
        wrong: dict[tuple[str, str], str] = {}
        for row in (row for batch in loaded.relations for row in batch.rows):
            src, dst = str(row["src"]), str(row["dst"])
            up: str | None = dst
            while up is not None and up != src:
                up = now.get(up)
            if now.get(src) == dst:
                continue
            if src in now:
                wrong[src, dst] = "원 모델은 하나만 맺을 수 있습니다. 있는 것을 먼저 끊으세요."
            elif up == src:
                wrong[src, dst] = "이으면 원 모델에 순환이 생깁니다."
            else:
                now[src] = dst
        self.why = lambda kind, _slug, row: (
            wrong.get((row["src"], row["dst"]), "") if kind == "relations" else ""
        )
        plan = super().preview(run, origin=origin)
        for grave in (loaded.tombstones or {}).get("relations") or []:
            if now.get(grave["src"]) == grave["dst"]:
                del now[grave["src"]]
        self.after[plan.job_id] = now
        return plan

    def apply(self, job_id: str) -> dict[str, Any]:
        self.base = self.after[job_id]
        return super().apply(job_id)


def _family(
    tmp_path: Path, bases: dict[int, str]
) -> tuple[_Adapter, Pipeline, Workdir, OneBase]:
    """모델 여섯 — `bases` 의 원 모델까지 첫 적재해 적용해 둔다."""
    adapter = _Adapter()
    adapter.records = [_model(n, base=bases.get(n, "")) for n in range(1, 7)]
    pipeline = _pipeline(tmp_path, adapter)
    work, fake = Workdir(tmp_path / "work", "t"), OneBase()
    assert runner.run(pipeline, work, fake).status == "planned"  # type: ignore[arg-type]
    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    assert fake.base == {f"M{n:03d}": base for n, base in bases.items()}
    return adapter, pipeline, work, fake


def test_원_모델이_바뀌면_옛_관계를_끊고_새_관계까지_한_번의_적용으로_잇는다(
    tmp_path: Path,
) -> None:
    adapter, pipeline, work, fake = _family(tmp_path, {3: "M001", 4: "M001"})
    outcome = _run(adapter, pipeline, work, fake, _model(3, base="M002"), _renamed(5))
    assert outcome.status == "planned", outcome.message
    # 평범한 변경이다 — 거부된 행도 전송 보류도 아니다.
    assert "거부한 행" not in outcome.message and outcome.withheld["count"] == 0
    counts = outcome.counts["relations"]["plm_model"]
    assert (counts["created"], counts["gone"]) == (1, 1)
    pending = work.load_state().pending
    assert pending is not None and pending.total == 2
    assert "기존 관계를 해제한 후 연결하는 관계 1건은 마지막 번들" in pending.summary
    first, last = (work.path(one) for one in pending.parts)
    assert _links(first) == set() and _links(last) == {("M003", "M002")}
    assert set(_objects(first)) == {"M005"} and not sp.pipeline.load(last).tombstones
    # 대상 화면에서 승인하는 사람도 뒤가 더 있는지 안다.
    titles = [sp.pipeline.load(one).manifest["title"] for one in (first, last)]
    assert [one.rsplit(" — ", 1)[1] for one in titles] == ["분할 번들 1/2", "분할 번들 2/2"]

    # 원천이 그대로면 같은 계획이다. [적용] 한 번이 둘을 잇는다.
    assert _run(adapter, pipeline, work, fake).status == "waiting"
    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    assert fake.base == {"M003": "M002", "M004": "M001"}
    state = work.load_state()
    assert state.applied_run == pending.run and not pending.run.endswith("-kept")
    assert _run(adapter, pipeline, work, fake).status == "nothing"


def test_원_모델과_파생_모델이_뒤바뀌어도_한_번의_적용으로_잇는다(tmp_path: Path) -> None:
    adapter, pipeline, work, fake = _family(tmp_path, {2: "M001"})
    outcome = _run(adapter, pipeline, work, fake, _model(1, base="M002"), _model(2))
    assert outcome.status == "planned" and outcome.withheld["count"] == 0, outcome.message
    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    assert fake.base == {"M001": "M002"}


def test_이_계획이_끊지_않는_관계에_막힌_것은_거부된_행이다(tmp_path: Path) -> None:
    adapter, pipeline, work, fake = _family(tmp_path, {3: "M001"})
    fake.base["M004"] = "M002"  # 대상에서 사람이 이은 관계 — relay 는 모른다
    outcome = _run(adapter, pipeline, work, fake, _model(4, base="M005"), _renamed(6))
    assert outcome.status == "planned" and "거부한 행 1건" in outcome.message
    pending = work.load_state().pending
    assert pending is not None and pending.total == 1

    # 끊는 관계와 한 끝이 같으면 이어 보내 보고, 또 막히면 그때 거부된 행으로 센다.
    outcome = _run(
        adapter, pipeline, work, fake, _model(3, base="M002"), _model(4, base="M001")
    )
    assert outcome.status == "planned" and outcome.withheld["count"] == 0, outcome.message
    done = runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
    assert done.status == "applied" and "거부한 행 1건" in done.message, done.message
    assert fake.base == {"M003": "M002", "M004": "M002"}
    state = work.load_state()
    assert state.applied_run is not None and state.pending is None
    assert _links(work.path(state.applied_run)) == {("M003", "M002")}
    # 사람이 그 관계를 끊으면 다음 실행이 스스로 잇는다.
    del fake.base["M004"]
    assert _run(adapter, pipeline, work, fake).status == "planned"
    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    assert fake.base == {"M003": "M002", "M004": "M001"}


@pytest.mark.parametrize("moved_on", [False, True])
def test_대상_화면에서_앞의_것만_적용해도_새_관계를_빠뜨리지_않는다(
    tmp_path: Path, moved_on: bool
) -> None:
    adapter, pipeline, work, fake = _family(tmp_path, {3: "M001"})
    assert _run(adapter, pipeline, work, fake, _model(3, base="M002")).status == "planned"
    pending = work.load_state().pending
    assert pending is not None
    fake.apply(pending.job_id)
    assert fake.base == {}
    if moved_on:  # 원천이 또 바뀌었다 — 들어간 것을 기준에 접고 나머지로 새 계획을 세운다
        outcome = _run(adapter, pipeline, work, fake, _renamed(5))
        assert outcome.status == "planned", outcome.message
    else:
        outcome = _run(adapter, pipeline, work, fake)
        assert outcome.status == "waiting" and "번들 1/2까지 적용" in outcome.message
    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    assert fake.base == {"M003": "M002"}
    assert _run(adapter, pipeline, work, fake).status == "nothing"


def test_나눠_보내는_계획에서는_적용하며_마지막_조각으로_옮긴다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, pipeline, work, fake = _family(tmp_path, {n: "M001" for n in range(2, 7)})
    monkeypatch.setattr(parts, "MAX_EDGES", 2)
    fake.previews.clear()
    moved = [_model(n, base="M003") for n in (2, 4, 5, 6)]
    outcome = _run(adapter, pipeline, work, fake, *moved, _renamed(1))
    assert outcome.status == "planned" and outcome.withheld["count"] == 0, outcome.message
    pending = work.load_state().pending
    assert pending is not None
    before = pending.total
    done = runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
    assert done.status == "applied" and "거부한 행" not in done.message, done.message
    assert fake.base == {f"M{n:03d}": "M003" if n != 3 else "M001" for n in range(2, 7)}
    # 옮긴 관계도 한 번에 보내는 수(2건)를 넘지 않는다.
    assert before >= 3 and f"분할 번들 {before + 1}개를" in done.message, done.message
    assert all(len(_links(folder)) <= 2 for folder in fake.previews)
    assert _run(adapter, pipeline, work, fake).status == "nothing"


def test_마지막_조각에서_옮긴_관계도_빠뜨리지_않고_적용한다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """옮기면 조각이 하나 는다 — 는 것을 모르고 끝내면 보내지 않은 관계가 기준에 남아 다시는
    보내지 않는다."""
    adapter, pipeline, work, fake = _family(tmp_path, {3: "M001"})
    monkeypatch.setattr(parts, "MAX_EDGES", 1)
    changed = [_model(2, base="M001"), _model(3, base="M002")]
    assert _run(adapter, pipeline, work, fake, *changed).status == "planned"
    pending = work.load_state().pending
    assert pending is not None and pending.total == 2
    last = work.path(pending.parts[-1])  # 막히는 관계와 그것이 기다리는 무덤이 함께 있다
    assert _links(last) == {("M003", "M002")} and sp.pipeline.load(last).tombstones
    # 거부된 행이 아니므로 뺄 수 있는 행이 하나도 남지 않았어도(`room`) 옮긴다.
    done = runner.apply(pipeline, work, fake, room=0)  # type: ignore[arg-type]
    assert done.status == "applied" and "분할 번들 3개를" in done.message, done.message
    assert fake.base == {"M002": "M001", "M003": "M002"}
    assert _run(adapter, pipeline, work, fake).status == "nothing"


def test_상대가_바뀐_관계가_많아도_거부된_행의_상한에_걸리지_않는다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, pipeline, work, fake = _family(tmp_path, {n: "M001" for n in range(3, 7)})
    monkeypatch.setattr(refused, "MAX_ROWS", 1)
    moved = [_model(n, base="M002") for n in range(3, 7)]
    outcome = _run(adapter, pipeline, work, fake, *moved)
    assert outcome.status == "planned" and outcome.withheld["count"] == 0, outcome.message
    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    assert fake.base == {f"M{n:03d}": "M002" for n in range(3, 7)}


def test_이_계획이_끊는_관계와_종류와_한_끝이_같은_새_관계만_이어_보낸다() -> None:
    ends = {("r_base", "A"), ("r_base", "B")}

    def later(src: str, relation: str, dst: str, **other: Any) -> bool:
        said = {"kind": "relations", "message": "있는 것을 먼저 끊으세요.", **other}
        return in_the_way(Refused(slug="t", ident=(src, relation, dst, None), **said), ends)

    assert later("A", "r_base", "C") and later("C", "r_base", "B")
    assert later("A", "r_base", "C", message="이으면 순환이 생깁니다.")
    assert not later("C", "r_base", "D")  # 이 계획이 끊는 것과 상관없다
    assert not later("A", "r_other", "C")
    assert not later("A", "r_base", "C", message="대상에 없는 객체입니다.")
    # 해제할 관계의 줄이다 — 옮기면 옛 관계가 끊기지 않은 채 잊힌다.
    assert not later("A", "r_base", "B", gone=True)
    assert not in_the_way(Refused("objects", "t", "A", "있는 것을 먼저 끊으세요."), ends)


@pytest.mark.parametrize("seed", range(6))
def test_원_모델이_날마다_바뀌어도_대상은_그날의_원천과_같다(
    tmp_path: Path, seed: int
) -> None:
    """한 번의 적용으로 같아진다. 순환이 서로 얽혀 못 푼 것만 다음 실행에서 — 그때는 거부된
    행으로 센다."""
    rng = random.Random(seed)
    adapter, pipeline, work, fake = _family(tmp_path, {2: "M001", 3: "M002", 4: "M002"})
    source = dict(fake.base)
    names = [f"M{n:03d}" for n in range(1, 7)]
    late = moved = 0
    for _ in range(25):
        wanted = dict(source)
        for name in rng.sample(names, rng.randint(1, 3)):
            wanted.pop(name, None)
            above = [one for one in names if one != name and not _under(wanted, one, name)]
            if above and rng.random() < 0.85:
                wanted[name] = rng.choice(above)
        rows = [
            _model(int(name[1:]), base=wanted.get(name, ""))
            for name in names
            if wanted.get(name) != source.get(name)
        ]
        source = wanted
        for turn in range(4):
            outcome = _run(adapter, pipeline, work, fake, *(rows if not turn else []))
            if outcome.status == "nothing":
                break
            assert outcome.status == "planned", outcome.message
            pending = work.load_state().pending
            moved += bool(pending and pending.total > 1)
            done = runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
            assert done.status == "applied", done.message
            if fake.base != source:
                assert "거부한 행" in outcome.message + done.message
                late += 1
        assert fake.base == source
    assert moved > 5 and late < 5, (moved, late)


def _under(bases: dict[str, str], one: str, top: str) -> bool:
    """`one` 의 원 모델을 따라 올라가면 `top` 이 있나."""
    up: str | None = one
    while up is not None and up != top:
        up = bases.get(up)
    return up == top


# --- 보정 · 회수 -----------------------------------------------------------------------


def test_보정_계획도_거부된_행만_빼고_기준은_그대로_둔다(tmp_path: Path) -> None:
    pipeline, work, _fake = reconcile_tests._applied(tmp_path)
    baseline = work.load_state().applied_run
    item = reconcile_tests._item
    reader = reconcile_tests.FakeReader(
        {"plm_model": [item("M3", "딴 이름", "양산")]}, {"plm_model": "plm"}
    )
    fake: Any = Deny(_keys_denied("M1"))
    outcome = resync(pipeline, work, reader, fake)
    assert outcome.status == "planned" and "거부한 행 1건" in outcome.message, outcome.message
    counts = outcome.counts["objects"]["plm_model"]
    assert (counts["created"], counts["changed"]) == (1, 1)  # M1 은 빠짐(생성)이었다
    state = work.load_state()
    assert state.pending is not None and state.pending.run == baseline
    assert set(_objects(work.path(state.pending.send))) == {"M2", "M3"}
    assert runner.apply(pipeline, work, fake).status == "applied"
    assert work.load_state().applied_run == baseline  # 다음 대조가 M1 을 다시 말한다

    fake.why = lambda *_: "권한 없음"
    refused_all = resync(pipeline, work, reader, fake)
    assert refused_all.status == "blocked" and "남은 항목이 없습니다" in refused_all.message
    assert work.load_state().pending is None


def test_회수는_일부만_하지_않는다(tmp_path: Path) -> None:
    pipeline, work, _fake = retract_tests._applied(tmp_path)
    baseline = work.load_state().applied_run
    fake: Any = Deny(lambda kind, _slug, row: "잠김" if row.get("key") == "M1" else "")
    scope = Scope(types=frozenset({"plm_model"}))
    outcome = retract(pipeline, work, scope, submit=fake, by="시험", ends=retract_tests.ENDS)
    assert outcome.status == "blocked" and len(fake.previews) == 1, outcome.message
    state = work.load_state()
    assert state.pending is None and state.applied_run == baseline and not state.stopped


def test_회수한_뒤의_기준도_마지막_적용_때의_전송_보류를_안다(tmp_path: Path) -> None:
    """모르면 재개한 뒤의 첫 실행이 늘 있던 보류를 「모두 늘었다」 고 세고, 못 읽던 칸을 원천이
    비워도 대상의 값을 남긴다."""
    pipeline, work, fake = retract_tests._applied(tmp_path)
    cells = {"plm_model": {"model_kind": ["M2"]}}
    work.write_json(f"{work.load_state().applied_run}/{withheld.FILE}", {"count": 7})
    work.write_json(f"{work.load_state().applied_run}/{unread.FILE}", cells)
    scope = Scope.of({"keys": {"plm_model": ["M1"]}})
    outcome = retract(pipeline, work, scope, submit=fake, by="시험", ends=retract_tests.ENDS)
    assert outcome.status == "planned", outcome.message
    pending = work.load_state().pending
    assert pending is not None and withheld.count_in(work.path(pending.run)) == 7
    assert work.read_json(f"{pending.run}/{unread.FILE}") == cells


# --- 되돌리기 --------------------------------------------------------------------------


def test_되돌리기는_여러_번_불러도_같고_파일이_나뉘어도_찾는다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sp.pipeline, "MAX_ROWS", 2)

    def out(name: str, keys: list[str], label: str, links: list[tuple[str, str]]) -> Path:
        folder = tmp_path / name
        rows = [{"key": key, "label": f"{key} {label}", "_source": {"row": 1}} for key in keys]
        files: dict[str, Any] = {
            f"objects__a-{at // 2 + 1:03d}": {
                "type_slug": "a",
                "workspace_slug": "부서",
                "rows": rows[at : at + 2],
            }
            for at in range(0, len(rows), 2)
        }
        files["relations__r"] = {"type_slug": "a", "rows": [_edge(*one) for one in links]}
        _bundle(folder, **files)
        return folder

    before = out("before", ["A1", "A2", "A3", "A4", "A5"], "옛", [("A1", "A2"), ("A4", "A5")])
    now = out("now", ["A1", "A2", "A3", "A9"], "새", [("A1", "A2"), ("A9", "A1")])
    standing = tmp_path / "now-kept"
    rows = [
        Refused("objects", "a", "A2", "이유"),  # 바뀐 행
        Refused("objects", "a", "A9", "이유"),  # 새 행
        *(Refused("objects", "a", key, "이유", gone=True) for key in ("A4", "A5")),
        Refused("relations", "a", ("A9", "r", "A1", None, None), "이유"),
        Refused("relations", "a", ("A4", "r", "A5", None, None), "이유", gone=True),
    ]
    less = refused.put_back(now, standing, before, rows)
    assert {at: dict(one) for at, one in less.items()} == {
        ("objects", "a"): {"changed": 1, "created": 1, "gone": 2},
        ("relations", "a"): {"created": 1, "gone": 1},
    }

    def shown() -> dict[str, Any]:
        return {
            path.relative_to(standing).as_posix(): json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(standing.rglob("*.json"))
        }

    first = shown()
    old = {key: f"{key} 옛" for key in ("A1", "A2", "A3", "A4", "A5")}
    labels = {key: row["label"] for key, row in _objects(standing).items()}
    assert labels == {**old, "A1": "A1 새", "A3": "A3 새"}
    assert _links(standing) == {("A1", "A2"), ("A4", "A5")}
    assert first["objects/a-kept-001.json"]["workspace_slug"] == "부서"
    # 바뀐 행은 지금 원천에도 있으니 출처를 두고, 사라진 행은 출처가 없다.
    assert "_source" in _objects(standing)["A2"] and "_source" not in _objects(standing)["A4"]
    refused.put_back(now, standing, before, rows)
    assert shown() == first
    # 다른 조각에서 또 거부되면 파일을 이어 센다.
    more = [Refused("objects", "a", "A1", "이유"), Refused("objects", "a", "A3", "이유")]
    refused.put_back(now, standing, before, more)
    labels = {key: row["label"] for key, row in _objects(standing).items()}
    assert labels == old
    assert _edge_id(_edge("a", "b")) == ("a", "r", "b", None, None)
