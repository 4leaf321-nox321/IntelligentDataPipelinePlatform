"""틀의 정제 도구(사본 v0.4.122)와 맞물리는 자리 — 판을 올리며 바뀐 것(2026-12-18).

- 행의 근거(`sources`, 도구 v0.4.112)는 싣지 않는다 — 중계의 원천 사본은 실행마다 이름이 달라
  같은 내용도 지문이 달라진다.
- 적용 여부는 계획 작업의 `applied_by` 로(`plan_applied` 는 도구 v0.4.108 에서 없어졌다).
- 이름이 빈 행은 대상에 이미 있는 식별자면 된다(도구 v0.4.107 의 `known_on`).
- `number` 규칙(도구 v0.4.119)을 화면 · 거꾸로 보기가 말한다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from relay_core import bundle, describe, sp, trace
from relay_core.definition import Target
from relay_core.diff import write_batches
from relay_core.submit import Submitter


def _run(folder: Path, rows: list[dict[str, Any]]) -> Path:
    sp.pipeline.cmd_init(folder, title="시험 묶음")
    manifest = json.loads((folder / "bundle.json").read_text(encoding="utf-8"))
    manifest.update(objects_order=["t_model"], relations_order=[], source="plm")
    (folder / "bundle.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    write_batches(folder, "objects", {"t_model": rows}, {"t_model": None})
    return folder


def _models(source_file: str) -> list[dict[str, Any]]:
    return [
        {"key": f"M{n}", "label": f"모델 {n}", "_source": {"file": source_file, "row": n + 2}}
        for n in range(3)
    ]


def test_행의_근거는_싣지_않아_원천_사본의_이름이_달라도_지문이_같다(tmp_path: Path) -> None:
    first = _run(tmp_path / "a", _models("20260101T000000000000Z.source.csv"))
    second = _run(tmp_path / "b", _models("20260102T000000000000Z.source.csv"))
    body = sp.pipeline.payload(sp.pipeline.load(first))
    assert all("sources" not in batch for batch in body["objects"])
    assert all("_source" not in row for batch in body["objects"] for row in batch["rows"])
    again = sp.pipeline.payload(sp.pipeline.load(second))
    assert sp.pipeline.digest(body) == sp.pipeline.digest(again)
    # 흘려 재는 지문도 같은 모양(근거 없음)으로 잰다.
    assert bundle.payload(first).digest == sp.pipeline.digest(body)


def _submitter() -> Submitter:
    return Submitter(Target(name="sp", server="http://sp.test", token="t"))


def test_계획의_적용은_applied_by_로_보고_못_닿거나_JSON이_아니면_모른다(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[Any] = []

    def send(method: str, url: str, *_args: Any) -> tuple[int, Any]:
        assert (method, url) == ("GET", "http://sp.test/api/jobs/plan-1")
        one = answers.pop(0)
        if isinstance(one, Exception):
            raise one
        status, body = one
        return int(status), body

    monkeypatch.setattr(sp.pipeline, "SEND", send)
    answers.extend(
        [
            (200, {"applied_by": "apply-1"}),
            (200, {"applied_by": None}),
            (404, {"error": {"message": "없음"}}),
            OSError("닿지 않음"),
            # 포털의 로그인 화면(2xx · HTML) — 틀의 전송이 `Stop` 을 던진다(도구 v0.4.108).
            sp.pipeline.Stop("플랫폼이 JSON 이 아닌 답을 보냈습니다"),
        ]
    )
    submit = _submitter()
    assert [submit.applied("plan-1") for _ in range(5)] == [True, False, None, None, None]


def test_이름이_빈_행은_대상에_있는_식별자면_미리_볼_수_있다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run(tmp_path / "send", [{"key": "M1", "label": ""}, {"key": "M2", "label": ""}])
    there: set[str] = {"M1"}
    asked: list[tuple[str, list[str]]] = []

    def resolve(_server: str, _token: str, type_slug: str, names: list[str]) -> Any:
        asked.append((type_slug, list(names)))
        return {
            name: {"match": "exact", "object": {"key": name}}
            for name in names
            if name in there
        }

    sent: list[dict[str, Any]] = []

    def post(_server: str, _token: str, body: dict[str, Any]) -> dict[str, Any]:
        sent.append(body)
        return {"ok": True, "job_id": "plan-1"}

    monkeypatch.setattr(sp.pipeline, "resolve_names", resolve)
    monkeypatch.setattr(sp.pipeline, "_post_bundle", post)
    # 새 객체인데 이름이 없는 행만 거부된 것으로 돌려준다 — 보내지 않고, 대상에는 한 번 묻는다.
    refused = _submitter().preview(run)
    assert not refused.ok and not refused.job_id
    assert [(one.slug, one.ident) for one in refused.refused] == [("t_model", "M2")]
    assert asked == [("t_model", ["M1", "M2"])] and not sent
    there.add("M2")  # 둘 다 대상에 있다 — 이름을 바꾸지 않는 고치기 행이다
    plan = _submitter().preview(run)
    assert plan.job_id == "plan-1" and len(sent) == 1


def test_숫자_규칙을_말한다() -> None:
    rule = {"unit": "kg", "accept": {"g": 0.001, "t": 1000}}
    assert trace.number_text(rule) == "숫자 변환(kg) · g, t → kg"
    assert trace.number_text({}) == "숫자 변환"
    assert trace.number_text({"scale": 100}) == "숫자 변환 · 100배"
    assert describe._transform({"column": "W", "number": rule}) == "숫자 변환(kg) · g, t → kg"
    said, columns = trace._rule({"column": "W", "number": {"unit": "kg"}}, {})
    assert (said, columns) == ("열 W · 숫자 변환(kg)", ["W"])
    # 식별자를 원천 행에서 다시 셀 때 단위 변환은 흉내 내지 않는다 — 모른다고 한다.
    with pytest.raises(trace._Cannot):
        trace._key_of_row({"column": "W", "number": {}}, {"W": "12kg"}, {})
