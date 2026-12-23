"""후속 실행 — 대상에 없는 객체를 가리켜 보내지 못한 것이 있는 파이프라인을, 같은 대상의 다른
파이프라인이 계획을 적용한 뒤 타이머가 한 번 더 돌린다(`services.follow_turn`).

전에는 새벽에 돈 모델의 그 행이, 아침에 사람이 과제의 계획을 적용한 뒤에도 다음 날 새벽까지
기다렸다(2026-12-23 분석). 거부된 행을 다시 묻는 엔진의 규칙은
`tests/unit/test_relay_refused.py` 가 본다.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.modules.jobs.models import Job
from app.modules.relay import services
from relay_core import refused, runner, unread, withheld
from relay_core.runner import Outcome
from relay_core.state import State, Workdir
from tests.api.conftest import Signed
from tests.api.test_relay import NOWHERE, _definition, _slug
from tests.api.test_relay_alerts import _timer
from tests.api.test_relay_retry import _queued, _ran, _tick

#: 매일 01:00 에 도는 모델이 01:02 에 돌았고, 과제의 계획은 08:50 에 적용됐다.
RAN = datetime(2026, 12, 23, 1, 2).astimezone()
APPLIED = RAN.replace(hour=8, minute=50)
MORNING = RAN.replace(hour=8, minute=55)


def _missing(slug: str, *, denied: int = 1, places: int = 0, other: int = 0) -> None:
    """마지막 실행의 보고 — 대상에 없는 참조 `denied` + `places` 건, 다른 까닭 `other` 건."""
    report = withheld.Report(at="2026-12-23T01:03:00Z", run="runs/r", unread=places)
    if places:
        report.places = [
            {"owner": "plm_model", "name": "base", "why": unread.ABSENT, "rows": places}
        ]
    absent = "「T1」 을 찾을 수 없습니다."
    rows = [refused.Refused("relations", "of", f"M{n} → T1", absent) for n in range(denied)]
    rows += [
        refused.Refused("objects", "plm_model", f"X{n}", "권한 없음") for n in range(other)
    ]
    if rows:
        report.refuse(rows, "d", at=report.at, whole=False)
    Workdir(get_settings().relay_work_dir, slug).write_json(withheld.FILE, report.to_json())


def _applied(slug: str, at: datetime = APPLIED) -> None:
    Workdir(get_settings().relay_work_dir, slug).save_state(
        State(applied_run="runs/a", applied_at=at.astimezone().isoformat())
    )


def _models(registry: Path, db: Session, **over: Any) -> str:
    """새벽에 돌아 과제 하나를 기다리는 모델 파이프라인."""
    slug = _slug()
    _definition(registry, slug, **{"schedule": {"daily_at": "01:00"}, **over})
    _ran(db, slug, status="done", created_at=RAN, finished_at=RAN + timedelta(minutes=1))
    _missing(slug)
    return slug


def _tasks(registry: Path, at: datetime = APPLIED, **over: Any) -> str:
    slug = _slug()
    _definition(registry, slug, **over)
    _applied(slug, at)
    return slug


def test_기다리던_객체가_들어가면_다음_차례를_기다리지_않는다(
    registry: Path, db: Session
) -> None:
    models = _models(registry, db)
    tasks = _tasks(registry, RAN - timedelta(hours=1))  # 어제 적용한 것 — 새벽에 이미 봤다
    assert not _tick(db, models, MORNING)

    _applied(tasks)
    assert _tick(db, models, MORNING)
    assert _queued(db, models) == [{"slug": models, "by": "timer", "follow": 1}]
    assert not _tick(db, models, MORNING)  # 이미 대기 중이다
    # 실행 주기가 없는 과제 파이프라인을 타이머가 돌리지는 않는다(주간 대조만 한다).
    assert services.recent_jobs(db, tasks, kinds=(services.RUN_KIND,)) == []


def _end(db: Session, slug: str, at: datetime, status: str = "done") -> None:
    for one in db.scalars(select(Job).where(Job.params["slug"].as_string() == slug)):
        if one.status == "queued":
            one.status, one.created_at, one.finished_at = status, at, at
    db.commit()


def test_서로를_가리키는_둘이_번갈아_돌지_않게_센다(
    registry: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "relay_follow_max", 2)
    models, tasks = _models(registry, db), _tasks(registry)
    for number in (1, 2):
        at = MORNING + timedelta(hours=number)
        assert _tick(db, models, at)
        assert [one["follow"] for one in _queued(db, models)] == [number]
        _end(db, models, at)
        assert not _tick(db, models, at + timedelta(minutes=5))  # 적용된 것이 더 없다
        _applied(tasks, at + timedelta(minutes=10))
    assert not _tick(db, models, MORNING + timedelta(hours=5))
    # 이튿날 일정대로 돌면 처음부터 센다.
    _end(db, models, MORNING)
    assert _tick(db, models, RAN + timedelta(days=1))
    assert _queued(db, models) == [{"slug": models, "by": "timer"}]


def test_실패한_후속_실행의_재시도도_후속_실행이다(registry: Path, db: Session) -> None:
    models = _models(registry, db)
    _tasks(registry)
    assert _tick(db, models, MORNING)
    _end(db, models, MORNING, "failed")
    assert _tick(db, models, MORNING + timedelta(minutes=10))
    assert _queued(db, models) == [{"slug": models, "by": "timer", "retry": 1, "follow": 1}]


@pytest.mark.parametrize(
    "why",
    [
        "다른 까닭",
        "다른 대상",
        "사용 전",
        "일정 없음",
        "쉬는 요일",
        "수신 검증",
        "정지",
        "미사용",
    ],
)
def test_다시_돌려_풀릴_일이_아니면_돌리지_않는다(
    registry: Path, db: Session, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """2026-12-23 은 수요일이다."""
    schedule: dict[str, Any] = {"daily_at": "01:00"}
    if why == "쉬는 요일":
        schedule["weekdays"] = ["mon"]
    models = _models(registry, db, schedule=None if why == "일정 없음" else schedule)
    other: dict[str, Any] = {}
    if why == "다른 대상":
        hub = {"name": "다른 허브", "server": f"{NOWHERE}/b", "token_env": "RELAY_T_TOKEN"}
        other["target"] = hub
    if why == "사용 전":
        _applied(_slug())  # 정의가 없는 작업 폴더
    else:
        _tasks(registry, **other)
    work = Workdir(get_settings().relay_work_dir, models)
    if why == "다른 까닭":
        _missing(models, denied=0, other=3)
    elif why == "수신 검증":
        work.save_state(State(held={"at": "x", "reasons": ["너무 많이 사라짐"]}))
    elif why == "정지":
        work.save_state(State(stopped={"at": "x"}))
    elif why == "미사용":
        monkeypatch.setattr(get_settings(), "relay_follow_max", 0)
    assert not _tick(db, models, MORNING)


def test_변환하지_못한_참조도_기다리는_것이다(registry: Path, db: Session) -> None:
    models = _models(registry, db)
    _missing(models, denied=0, places=2)
    _tasks(registry)
    assert _tick(db, models, MORNING)


def test_후속_실행은_거부된_행을_다시_묻는다(
    registry: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = _slug()
    _definition(registry, slug)
    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    asked: list[bool] = []

    def run(pipeline: Any, *_args: Any, **kwargs: Any) -> Outcome:
        if pipeline.slug == slug:
            asked.append(kwargs["recheck"])
        return Outcome("nothing", "변경 없음")

    monkeypatch.setattr(runner, "run", run)
    _timer(db, services.RUN_KIND, slug)
    _timer(db, services.RUN_KIND, slug, follow=1)
    _timer(db, services.RUN_KIND, slug, by="")  # 사람이 돌렸다
    assert asked == [False, True, True]


def test_상세는_기다리는_수와_후속_실행을_말한다(
    client: TestClient, registry: Path, db: Session, admin: Signed
) -> None:
    models = _models(registry, db)
    _missing(models, denied=2, places=1, other=4)
    _ran(db, models, status="done", created_at=MORNING, params={"follow": 1})

    def detail(slug: str) -> dict[str, Any]:
        got = client.get(f"/api/relay/pipelines/{slug}", headers=admin.headers)
        body: dict[str, Any] = got.json()
        return body

    found = detail(models)
    assert (found["withheld"]["awaiting"], found["withheld"]["follows"]) == (3, True)
    assert [one["follow"] for one in found["jobs"]] == [1, 0]
    # 실행 주기가 없으면 사람이 돌린다.
    by_hand = _models(registry, db, schedule=None)
    assert detail(by_hand)["withheld"]["follows"] is False


@pytest.mark.parametrize("wrong", [-1, 11])
def test_틀린_후속_실행_설정은_뜰_때_거절한다(wrong: int) -> None:
    with pytest.raises(ValidationError, match="RELAY_FOLLOW_MAX"):
        Settings(relay_follow_max=wrong)
