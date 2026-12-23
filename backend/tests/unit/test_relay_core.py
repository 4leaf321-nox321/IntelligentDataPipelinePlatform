"""엔진(`relay_core`) — 미러 · 변환 · 출력 비교.

변환은 틀의 `sp_table.convert()` 를 **그대로** 부른다(고치지 않은 사본). 여기서 보는 것은 그
앞뒤다: 미러가 증분 · 전량을 어떻게 반영하나, 출력 비교가 바뀐 것과 사라진 것만 남기나, 그
결과가 틀의 검증(`sp_pipeline.validate`)을 통과하나.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from relay_core import sp
from relay_core.adapters.base import Fetched
from relay_core.convert import convert
from relay_core.diff import delta
from relay_core.mirror import Mirror
from relay_core.records import SourceRecord
from relay_core.state import Pending, State, Workdir

RECIPE: dict[str, Any] = {
    "format": "sp-table/1",
    "title": "개발모델 표(시험)",
    "types": [
        {
            "type_slug": "plm_model",
            "key": {"column": "MODEL_ID"},
            "label": {"column": "MODEL_NAME"},
            "fields": {"model_kind": {"column": "KIND", "map": {"A": "양산", "B": "선행"}}},
        }
    ],
    "relations": [
        {
            "relation": "plm_derived_from",
            "type_slug": "plm_model",
            "src": {"key_of": "plm_model"},
            "dst": {"column": "BASE"},
        }
    ],
}


def _model(key: str, name: str, kind: str, base: str = "") -> SourceRecord:
    return SourceRecord(
        key=key, values={"MODEL_ID": key, "MODEL_NAME": name, "KIND": kind, "BASE": base}
    )


@pytest.fixture
def recipe(tmp_path: Path) -> Path:
    path = tmp_path / "plm-models.table.json"
    path.write_text(json.dumps(RECIPE, ensure_ascii=False), encoding="utf-8")
    return path


def _rows(run: Path, folder: str) -> list[dict[str, object]]:
    loaded = sp.pipeline.load(run)
    batches = loaded.objects if folder == "objects" else loaded.relations
    return [row for batch in batches for row in batch.rows]


def test_미러는_증분이면_안_온_것을_두고_전량이면_뺀다() -> None:
    mirror = Mirror([_model("M1", "갤럭시", "A"), _model("M2", "폴드", "B")])
    got = mirror.apply(Fetched(records=[_model("M2", "폴드2", "B"), _model("M3", "링", "A")]))
    assert (got.added, got.changed, got.removed) == (1, 1, 0)
    assert [one.key for one in mirror.records()] == ["M1", "M2", "M3"]

    gone = mirror.apply(Fetched(records=[SourceRecord(key="M1", deleted=True)]))
    assert gone.removed == 1 and len(mirror) == 2

    # 전량을 끝까지 받았을 때만 「이번에 안 온 것」 을 지운 것으로 본다(부재 대조).
    half = mirror.apply(Fetched(records=[_model("M3", "링", "A")], full=True, complete=False))
    assert half.removed == 0 and len(mirror) == 2
    full = mirror.apply(Fetched(records=[_model("M3", "링", "A")], full=True, complete=True))
    assert full.removed == 1 and [one.key for one in mirror.records()] == ["M3"]

    assert Mirror.from_rows(mirror.to_rows()).records() == mirror.records()


def test_첫_적재는_전부_보내고_무덤이_없다(tmp_path: Path, recipe: Path) -> None:
    mirror = Mirror([_model("M1", "갤럭시", "A"), _model("M2", "갤럭시 엣지", "B", "M1")])
    made = convert(mirror, recipe, tmp_path / "run-1", work=tmp_path / "work")
    assert made.clean, made.report

    first = delta(None, made.run, tmp_path / "send-1", source="plm")
    assert first.objects["plm_model"].created == 2
    assert first.relations["plm_model"].created == 1
    rows = _rows(first.run, "objects")
    assert {row["key"]: row.get("model_kind") for row in rows} == {"M1": "양산", "M2": "선행"}
    assert not (first.run / "tombstones.json").exists()
    manifest = json.loads((first.run / "bundle.json").read_text(encoding="utf-8"))
    assert manifest["source"] == "plm"


def test_다음_실행은_바뀐_것과_사라진_것만_보낸다(tmp_path: Path, recipe: Path) -> None:
    before = Mirror(
        [
            _model("M1", "갤럭시", "A"),
            _model("M2", "갤럭시 엣지", "B", "M1"),
            _model("M3", "노트", "A"),
        ]
    )
    applied = convert(before, recipe, tmp_path / "run-1", work=tmp_path / "work").run

    after = Mirror(before.records())
    after.apply(
        Fetched(
            records=[
                _model("M1", "갤럭시", "B"),  # 바뀜
                _model("M2", "갤럭시 엣지", "B"),  # 파생 선이 끊김
                SourceRecord(key="M3", deleted=True),  # 원천에서 지움
                _model("M4", "링", "A"),  # 새것
            ]
        )
    )
    current = convert(after, recipe, tmp_path / "run-2", work=tmp_path / "work").run
    send = delta(applied, current, tmp_path / "send-2", source="plm")

    counts = send.objects["plm_model"]
    assert (counts.created, counts.changed, counts.unchanged, counts.gone) == (1, 1, 1, 1)
    assert sorted(str(row["key"]) for row in _rows(send.run, "objects")) == ["M1", "M4"]
    graves = json.loads((send.run / "tombstones.json").read_text(encoding="utf-8"))
    assert graves["objects"] == [{"type_slug": "plm_model", "key": "M3", "merged_into": None}]
    assert graves["relations"] == [
        {"type_slug": "plm_model", "src": "M2", "relation": "plm_derived_from", "dst": "M1"}
    ]

    # 결과는 틀의 도구가 그대로 받는 실행 폴더다 — 보내기 전 검사를 통과한다.
    report = sp.pipeline.validate(sp.pipeline.load(send.run))
    assert report.errors == [], report.errors


def test_기준에_없는_객체는_사용_중지를_푸는_상태를_싣는다(
    tmp_path: Path, recipe: Path
) -> None:
    """원천에서 지웠다 되살린 행 — 지난 삭제 반영으로 대상에 사용 중지로 남았다. 상태를 안
    실으면 대상은 같은 칸의 줄을 「그대로」 로 보고 사용 중지를 풀지 않는다(SP 0.4.121 로 확인,
    2026-12-18). 바뀐 줄 · 선에는 싣지 않는다."""
    mirror = Mirror([_model("M1", "갤럭시", "A"), _model("M2", "갤럭시 엣지", "B", "M1")])
    first = convert(mirror, recipe, tmp_path / "run-1", work=tmp_path / "work").run
    sent = delta(None, first, tmp_path / "send-1", source="plm")
    assert {str(row["key"]): row.get("status") for row in _rows(sent.run, "objects")} == {
        "M1": "active",
        "M2": "active",
    }
    assert all("status" not in row for row in _rows(sent.run, "relations"))

    mirror.apply(Fetched(records=[SourceRecord(key="M2", deleted=True)]))
    gone = convert(mirror, recipe, tmp_path / "run-2", work=tmp_path / "work").run
    mirror.apply(
        Fetched(records=[_model("M2", "갤럭시 엣지", "B", "M1"), _model("M1", "갤럭시", "B")])
    )
    back = convert(mirror, recipe, tmp_path / "run-3", work=tmp_path / "work").run
    again = delta(gone, back, tmp_path / "send-3", source="plm")

    counts = again.objects["plm_model"]
    assert (counts.created, counts.changed) == (1, 1)
    assert {str(row["key"]): row.get("status") for row in _rows(again.run, "objects")} == {
        "M1": None,  # 기준에 있던 객체의 바뀐 줄 — 상태는 건드리지 않는다
        "M2": "active",
    }
    report = sp.pipeline.validate(sp.pipeline.load(again.run))
    assert report.errors == [], report.errors


def test_같은_관계_종류를_두_절에_적어도_선이_사라지지_않는다(tmp_path: Path) -> None:
    """관계 파일은 `relations/<관계 종류>.json` 이다. 같은 종류를 출발 타입만 달리(또는 도착
    열만 달리) 두 절에 적으면 두 절이 같은 파일에 써서 **나중 것이 앞의 것을 말없이
    덮었다**(SP 틀 v0.4.110 이 고친 것). 종류가 겹치면 이름에 출발 타입을, 출발 타입까지
    같으면 `-2` 를 붙인다."""
    body = {
        **RECIPE,
        "types": [
            *RECIPE["types"],
            {"type_slug": "plm_site", "key": {"column": "SITE"}, "label": {"column": "SITE"}},
        ],
        "relations": [
            *RECIPE["relations"],
            {
                "relation": "plm_derived_from",
                "type_slug": "plm_site",
                "src": {"key_of": "plm_site"},
                "dst": {"column": "MODEL_ID"},
            },
            {
                "relation": "plm_derived_from",
                "type_slug": "plm_model",
                "src": {"key_of": "plm_model"},
                "dst": {"column": "ALT"},
            },
        ],
    }
    recipe = tmp_path / "twice.table.json"
    recipe.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    rows = [("M1", "", "", "S1"), ("M2", "M1", "M3", "S1"), ("M3", "", "M1", "S2")]
    mirror = Mirror(
        [
            SourceRecord(
                key=key,
                values={
                    "MODEL_ID": key,
                    "MODEL_NAME": key,
                    "KIND": "A",
                    "BASE": base,
                    "ALT": alt,
                    "SITE": site,
                },
            )
            for key, base, alt, site in rows
        ]
    )
    made = convert(mirror, recipe, tmp_path / "run-1", work=tmp_path / "work")
    assert made.clean, made.report
    names = sorted(path.name for path in (made.run / "relations").glob("*.json"))
    assert names == [
        "plm_derived_from--plm_model-2.json",
        "plm_derived_from--plm_model.json",
        "plm_derived_from--plm_site.json",
    ]
    edges = {(str(row["src"]), str(row["dst"])) for row in _rows(made.run, "relations")}
    assert edges == {
        ("M2", "M1"),  # 모델 → 원 모델
        ("S1", "M1"),  # 시험장 → 모델
        ("S1", "M2"),
        ("S2", "M3"),
        ("M2", "M3"),  # 모델 → 다른 열의 모델
        ("M3", "M1"),
    }
    sent = delta(None, made.run, tmp_path / "send-1", source="plm")
    assert sent.relations["plm_model"].created == 3 and sent.relations["plm_site"].created == 3
    report = sp.pipeline.validate(sp.pipeline.load(sent.run))
    assert report.errors == [], report.errors

    # 고치기 전의 출력이 기준이면 — 마지막 절만 `plm_derived_from.json` 에 남아 있었다. 비교는
    # 파일 이름이 아니라 출발 타입으로 묶으므로, 잃었던 선만 새로 가고 사라지는 것은 없다.
    old = tmp_path / "run-old"
    shutil.copytree(made.run, old)
    for path in (old / "relations").glob("*.json"):
        path.unlink()
    last = {
        "type_slug": "plm_model",
        "rows": [
            r
            for r in _rows(made.run, "relations")
            if (r["src"], r["dst"]) in {("M2", "M3"), ("M3", "M1")}
        ],
    }
    (old / "relations" / "plm_derived_from.json").write_text(
        json.dumps(last, ensure_ascii=False), encoding="utf-8"
    )
    healed = delta(old, made.run, tmp_path / "send-2", source="plm")
    assert (healed.relations["plm_model"].created, healed.relations["plm_model"].gone) == (
        1,
        0,
    )
    assert healed.relations["plm_site"].created == 3
    assert healed.objects["plm_model"].changed == 0


def test_빈_칸은_바뀐_것이_아니고_비워진_칸은_지우기로_보낸다(
    tmp_path: Path, recipe: Path
) -> None:
    """기준에도 이번 출력에도 값이 없는 칸(레시피에 새로 더한 칸)은 바뀐 것이 아니고, 원천에서
    값이 비워진 칸은 `\\null` 로 보내야 옛 값이 남지 않는다."""
    applied = convert(
        Mirror([_model("M1", "갤럭시", "A"), _model("M2", "엣지", "B")]),
        recipe,
        tmp_path / "a",
        work=tmp_path,
    ).run
    after = Mirror([_model("M1", "갤럭시", ""), _model("M2", "엣지", "B")])
    current = convert(after, recipe, tmp_path / "b", work=tmp_path).run
    sent = delta(applied, current, tmp_path / "send", source="plm")
    counts = sent.objects["plm_model"]
    assert (counts.changed, counts.unchanged) == (1, 1)
    (row,) = _rows(sent.run, "objects")
    assert row["key"] == "M1" and row["model_kind"] == "\\null"


def test_같은_입력이면_보낼_것이_없다(tmp_path: Path, recipe: Path) -> None:
    mirror = Mirror([_model("M1", "갤럭시", "A")])
    one = convert(mirror, recipe, tmp_path / "run-1", work=tmp_path / "work").run
    two = convert(mirror, recipe, tmp_path / "run-2", work=tmp_path / "work").run
    assert delta(one, two, tmp_path / "send", source="plm").empty


def test_묶음_칸을_실어_보낸다_사람이_고친_칸을_덮을지(tmp_path: Path, recipe: Path) -> None:
    run = convert(Mirror([_model("M1", "갤럭시", "A")]), recipe, tmp_path / "r", work=tmp_path)
    sent = delta(
        None, run.run, tmp_path / "send", source="plm", options={"human_edits": "overwrite"}
    )
    body = sp.pipeline.payload(sp.pipeline.load(sent.run))
    assert body["source"] == "plm" and body["human_edits"] == "overwrite"


def test_원천_이름_없이는_비교하지_않는다(tmp_path: Path, recipe: Path) -> None:
    run = convert(Mirror([_model("M1", "갤럭시", "A")]), recipe, tmp_path / "r", work=tmp_path)
    with pytest.raises(ValueError, match="source"):
        delta(None, run.run, tmp_path / "send", source=" ")


def test_엔진은_웹_앱을_모른다() -> None:
    """`relay_core` 는 DB 도 웹도 모른다 — CLI 와 웹 앱이 같은 함수를 부르려면 이쪽이 그쪽을
    import 하면 안 된다(방향이 거꾸로 서면 import 순서 하나로 워커가 안 뜬다)."""
    root = Path(__file__).resolve().parents[2] / "relay_core"
    offenders = [
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if any(
            line.strip().startswith(("from app", "import app"))
            for line in path.read_text(encoding="utf-8").splitlines()
        )
    ]
    assert offenders == []


def test_고정한_판을_안다() -> None:
    assert sp.version()["tag"].startswith("v")


def test_적용_작업이_끝났어도_적용하지_않았으면_기준을_올리지_않는다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """미리 본 뒤 대상이 바뀌면 SP 의 적용 작업은 아무것도 쓰지 않고 「끝남」 으로 끝난다
    (`applied: false`, 0.4.104 에서 확인). 적용된 것으로 여기면 그 변경이 영영 빠진다."""
    from relay_core import runner, sp, submit
    from tests.unit.test_relay_intake import _loaded, _model

    adapter, pipeline, work, fake = _loaded(tmp_path, count=10)
    adapter.full = False
    adapter.records = [_model(1, kind="B")]
    assert runner.run(pipeline, work, fake).status == "planned"  # type: ignore[arg-type]
    baseline = work.load_state().applied_run

    result = {
        "ok": False,
        "applied": False,
        "ontology": {"errors": ["속성 x: data_type 은 …"]},
        "objects": [{"type_slug": "plm_model", "rows": [{"key": "M1", "error": "대상 없음"}]}],
    }
    monkeypatch.setattr(sp.pipeline, "_send", lambda *a, **k: (202, {"id": "j"}))
    monkeypatch.setattr(sp.pipeline, "_wait_job", lambda *a, **k: {"result": result})
    real = submit.Submitter(pipeline.target)
    monkeypatch.setattr(real, "applied", lambda _job: False)
    outcome = runner.apply(pipeline, work, real)
    assert outcome.status == "blocked"
    assert "data_type" in outcome.message and "대상 없음" in outcome.message
    state = work.load_state()
    assert state.applied_run == baseline
    assert state.pending is not None and not state.pending.ok
    # 다음 실행은 같은 계획이어도 다시 미리 본다 — 기다리는 것으로 여기지 않는다.
    adapter.records = []
    assert runner.run(pipeline, work, fake).status == "planned"  # type: ignore[arg-type]
    # 옛 대상(칸이 없는 결과)은 지금처럼 적용된 것이다.
    result.pop("applied")
    assert submit.Submitter(pipeline.target).apply("j") == result


#: v0.2.25 가 아는 대기 계획의 칸 — 그 판은 다른 칸이 하나라도 있으면 상태를 읽지 못한다.
PENDING_V0_2_25 = {
    *("run", "send", "job_id", "ok", "digest", "summary", "at", "origin"),
    *("parts", "part", "folded"),
}


def test_되돌린_이전_판도_대기_계획이_있는_상태를_읽는다(tmp_path: Path) -> None:
    """롤백은 이미지만 되돌린다(`deploy.sh`) — 새 판이 적은 상태를 이전 판이 이어서 쓴다."""
    work = Workdir(tmp_path, "t")
    since = {"plm_model": "2026-12-23T01:00:00.000000Z"}
    pending = Pending(
        run="runs/a", send="sends/a", job_id="j", ok=True, digest="d", summary="", at=""
    )
    pending.since = since
    work.save_state(State(applied_run="runs/0", pending=pending, server="sp.test"))
    raw = json.loads(work.path("state.json").read_text(encoding="utf-8"))
    assert set(raw["pending"]) == PENDING_V0_2_25
    assert work.load_state().pending == pending  # 우리는 그대로 다시 읽는다

    # 거꾸로도 — 다음 판이 더한 칸은 모르는 채로 넘긴다.
    raw["pending"]["later"], raw["later"] = 1, {"x": 1}
    work.write_json("state.json", raw)
    again = work.load_state()
    assert again.pending == pending and again.applied_run == "runs/0"
    # 이전 판이 그 상태를 다시 적으면 새 칸은 사라진다 — 모르는 것으로 읽힌다.
    for name in ("pending_since", "server", "loaded", "landed", "auto"):
        raw.pop(name, None)
    work.write_json("state.json", raw)
    old = work.load_state()
    assert old.server == "" and old.pending is not None and old.pending.since == {}
