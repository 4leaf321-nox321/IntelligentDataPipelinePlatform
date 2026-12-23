"""전송 보류가 사람에게 닿는 자리 — 작업 기록 · 상세 · 지도 · 운영 요약 · 일일 요약 · 홈 ·
알림 · 레시피의 시험 변환.

실행이 보내지 않고 남긴 것(변환하지 못한 값 · 값 충돌 · 대상이 거부한 행)은 **조용하면 안
된다** — 전에는 서버의 보고서 파일에만 있어 아무도 몰랐다(2026-12-22 점검). 그렇다고 늘 못
읽는 값이 몇 건 있는 원천을 밤마다 알려도 안 된다. 엔진의 규칙은
`tests/unit/test_relay_unread.py` · `test_relay_refused.py` 가 본다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.modules.jobs.models import Job
from app.modules.notifications.models import Notification
from app.modules.relay import alerts, digest, overview, services
from relay_core import inbox, refused, runner, withheld
from relay_core.mirror import Mirror
from relay_core.records import SourceRecord
from relay_core.runner import Outcome
from relay_core.state import Workdir
from tests.api.conftest import Signed
from tests.api.test_relay import _definition, _slug
from tests.api.test_relay_alerts import _bell, _timer
from tests.api.test_relay_recipes import _draft
from tests.unit.test_relay_core import RECIPE

SECRET = "원천의 날것"


def _report(unread: int = 0, denied: int = 0, *, before: int = 0) -> dict[str, Any]:
    """`withheld.json` 의 모양 — 엔진이 쓰는 것 그대로(`Report.to_json`)."""
    report = withheld.Report(at="20261223T010000000000Z", run="runs/r", before=before)
    if unread:
        report.unread, report.kept = unread, unread
        report.places = [
            {
                "owner": "plm_model",
                "name": "model_kind",
                "why": "값 매핑에 없는 값",
                "rows": unread,
                "kinds": 1,
                "more": False,
                "examples": [{"text": SECRET, "rows": unread}],
                "kept": unread,
            }
        ]
    rows = [
        refused.Refused("objects", "plm_model", f"M{n}", "이름이 비어 있습니다")
        for n in range(denied)
    ]
    if rows:
        report.refuse(rows, "d", at="2026-12-23T01:00:00Z", whole=False)
    return report.to_json()


def _put(slug: str, report: dict[str, Any], *, event: str = "applied") -> None:
    """마지막 실행이 `report` 를 남기고 잘 끝난 파이프라인. 마지막 적용 때의 건수(`before`)는
    기준 출력의 보고에 있다."""
    work = Workdir(get_settings().relay_work_dir, slug)
    work.write_json(withheld.FILE, report)
    _applied(work, report["before"])
    state = work.load_state()
    state.history = [{"event": event, "at": "2026"}]
    work.save_state(state)


def _applied(work: Workdir, count: int) -> None:
    """전송 보류가 `count` 건인 실행이 적용돼 기준이 됐다."""
    run = f"runs/base-{count}"
    work.path(run).mkdir(parents=True, exist_ok=True)
    work.write_json(f"{run}/{withheld.FILE}", {"count": count})
    state = work.load_state()
    state.applied_run = run
    work.save_state(state)


def _node(client: TestClient, who: Signed, slug: str) -> dict[str, Any]:
    nodes = client.get("/api/relay/map", headers=who.headers).json()["nodes"]
    (found,) = [one for one in nodes if one["id"] == f"pipeline:{slug}"]
    detail: dict[str, Any] = found["detail"]
    return {**detail, "status": found["status"]}


def test_상세는_사유와_건수를_보이고_원천의_예시_값은_관리자만_본다(
    client: TestClient, registry: Path, admin: Signed, member: Signed
) -> None:
    slug = _slug()
    _definition(registry, slug)
    empty = client.get(f"/api/relay/pipelines/{slug}", headers=admin.headers).json()
    assert empty["withheld"] is None and empty["retry"] is None
    _put(slug, _report(40, 2))

    seen = client.get(f"/api/relay/pipelines/{slug}", headers=admin.headers).json()
    held = seen["withheld"]
    assert (held["count"], held["unread"], held["refused"], held["kept"]) == (42, 40, 2, 40)
    (place,) = held["places"]
    assert (place["why"], place["rows"]) == ("값 매핑에 없는 값", 40)
    assert place["examples"] == [{"text": SECRET, "rows": 40}] and not held["examples_hidden"]
    (denied,) = held["refusals"]
    assert denied["examples"][0] == {"key": "M0", "why": "이름이 비어 있습니다"}

    got = client.get(f"/api/relay/pipelines/{slug}", headers=member.headers)
    assert got.status_code == 200 and SECRET not in got.text
    held = got.json()["withheld"]
    assert held["count"] == 42 and held["examples_hidden"]
    assert held["places"][0]["why"] == "값 매핑에 없는 값"


def test_지도_요약_홈은_늘어난_것만_확인할_일로_센다(
    client: TestClient, registry: Path, db: Session, admin: Signed
) -> None:
    grown, steady = _slug(), _slug()
    for slug, before in ((grown, 3), (steady, 40)):
        _definition(registry, slug)
        _put(slug, _report(40, before=before))

    node = _node(client, admin, grown)
    assert (node["status"], node["withheld"], node["withheld_new"]) == ("ok", 40, 37)
    node = _node(client, admin, steady)
    assert (node["withheld"], node["withheld_new"]) == (40, 0)

    summary = overview.build(db)
    listed = {one.slug: one for one in summary.attention}
    assert steady not in listed
    item = listed[grown]
    assert (item.withheld_new, item.drift, item.status) == (37, False, "ok")
    assert item.reason == "전송 보류 40건(마지막 적용 이후 37건 증가)"
    _title, body = digest.message(summary)
    assert "전송 보류 증가 1" in body and "대상 불일치" not in body

    def home() -> int:
        items = client.get("/api/server/maintenance", headers=admin.headers).json()
        found = [one for one in items if one["key"] == "relay_withheld"]
        assert all(one["link"] == "/relay/pipelines?view=attention" for one in found)
        return sum(int(one["count"]) for one in found)

    assert home() == 1
    # 사람이 그 계획을 적용했다 — 다음 실행을 기다리지 않고 바로 확인할 일에서 빠진다.
    _applied(Workdir(get_settings().relay_work_dir, grown), 40)
    node = _node(client, admin, grown)
    assert (node["withheld"], node["withheld_new"]) == (40, 0)
    assert grown not in {one.slug for one in overview.build(db).attention}
    assert home() == 0


def _held_runs(monkeypatch: pytest.MonkeyPatch, slug: str, plan: list[Any]) -> None:
    """실행마다 (결과, 전송 보류의 보고)를 차례로 — 엔진처럼 보고를 작업 폴더에 쓴다."""

    def run(pipeline: Any, work: Workdir, *_args: Any, **_kwargs: Any) -> Outcome:
        if pipeline.slug != slug:
            return Outcome("nothing", "다른 시험의 작업")
        status, report = plan.pop(0)
        work.write_json(withheld.FILE, report)
        return Outcome(status, withheld.sentence(report) or "변경 없음", withheld=report)

    monkeypatch.setattr(runner, "run", run)


def test_새_자리가_생기거나_크게_늘_때만_알린다(
    registry: Path, db: Session, admin: Signed, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = _slug()
    _definition(registry, slug)
    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    plan = [
        ("nothing", _report(3)),  # 새 자리 → 알림
        ("nothing", _report(3)),  # 그대로 → 조용
        ("nothing", _report(9)),  # 6건 늘었다 → 조용(알린 수는 3 그대로)
        ("nothing", _report(13)),  # 알린 뒤로 10건 → 알림
        ("nothing", _report()),  # 모두 풀렸다 → 조용
        ("nothing", _report(2)),  # 다시 생겼다 → 알림
        ("blocked", _report(2, 1)),  # 중단 — 본문에 같은 문장이 있다. 하나만.
        ("nothing", _report(2, 1)),  # 복구만
    ]
    _held_runs(monkeypatch, slug, plan)
    counts: list[int] = []
    for _ in range(len(plan)):
        _timer(db, services.RUN_KIND, slug)
        counts.append(len(_bell(db, admin.email, slug)))
    assert counts == [1, 1, 1, 2, 2, 3, 4, 5]
    assert _bell(db, admin.email, slug) == [
        ("relay.withheld", f"{slug} 전송 보류 3건"),
        ("relay.withheld", f"{slug} 전송 보류 13건"),
        ("relay.withheld", f"{slug} 전송 보류 2건"),
        ("relay.run.failed", f"{slug} 실행 중단"),
        ("relay.run.recovered", f"{slug} 실행 복구"),
    ]
    body = db.scalars(
        select(Notification.body).where(Notification.title == f"{slug} 전송 보류 13건")
    ).first()
    assert body is not None and "plm_model.model_kind: 값 매핑에 없는 값 13건" in body
    assert "대상의 기존 값 13건은 유지합니다" in body and "[전송 보류]" in body
    # 알림 · 작업 기록은 원천의 값을 싣지 않는다 — 건수와 사유만.
    job = db.scalars(
        select(Job)
        .where(Job.params["slug"].as_string() == slug)
        .order_by(Job.created_at.desc())
    ).first()
    assert job is not None and SECRET not in body + json.dumps(job.result, ensure_ascii=False)
    assert (job.result or {})["withheld"] == {
        "count": 3, "before": 0, "unread": 2, "conflicts": 0, "refused": 1, "kept": 2,
    }  # fmt: skip


def test_같은_자리의_조금씩_느는_것도_쌓이면_알린다() -> None:
    now = alerts._withheld_now(_report(1000, 5))
    assert now == {
        "plm_model.model_kind: 값 매핑에 없는 값": 1000,
        f"plm_model: {refused.WHY}": 5,
    }
    place = "plm_model.model_kind: 값 매핑에 없는 값"
    assert alerts._grew({place: 1000}, {})
    assert not alerts._grew({place: 1000}, {place: 1000})
    assert not alerts._grew({place: 1099}, {place: 1000})  # 10% 에 못 미친다
    assert alerts._grew({place: 1100}, {place: 1000})
    assert not alerts._grew({}, {place: 1000})


def _mirror(slug: str, *kinds: tuple[str, str]) -> None:
    rows = [
        SourceRecord(
            key=f"R{number}",
            values={"MODEL_ID": key, "MODEL_NAME": f"모델 {key}", "KIND": kind, "BASE": ""},
        )
        for number, (key, kind) in enumerate(kinds)
    ]
    Workdir(get_settings().relay_work_dir, slug).save_mirror(Mirror(rows))


def test_시험_변환은_이_레시피로_보내지_않을_것을_센다(
    client: TestClient, registry: Path, admin: Signed, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = _slug()
    _definition(registry, slug)
    _draft(client, admin.headers, slug, RECIPE)
    # M2 는 매핑에 없는 코드, M3 은 행마다 값이 다르다.
    _mirror(slug, ("M1", "A"), ("M2", "새 코드"), ("M3", "A"), ("M3", "B"))
    test = f"/api/relay/pipelines/{slug}/recipes/1/test"
    result = client.post(test, headers=admin.headers).json()
    assert result["rows"] == {"plm_model": 3}
    held = result["withheld"]
    assert (held["count"], held["unread"], held["conflicts"], held["kept"]) == (2, 1, 1, 0)
    assert {one["why"] for one in held["places"]} == {"값 매핑에 없는 값", "값 충돌"}
    assert result["would_send"]["objects"]["plm_model"]["created"] == 3

    # 어느 칸의 미해결인지 읽지 못하면 실행은 중단된다 — 시험이 먼저 말한다.
    monkeypatch.setattr(inbox, "_SPLIT", inbox._REFERENCE)
    result = client.post(test, headers=admin.headers).json()
    assert result["clean"] is False and "사용하면 실행이 중단됩니다" in result["error"]
