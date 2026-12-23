"""자동 재시도 — 타이머가 넣은 실행 · 대조가 실패하면 다음 차례(하루 · 한 주)를 기다리지 않고
다시 넣는다(`RELAY_RETRY_MINUTES`). 재시도가 남은 실패는 알리지 않고, 모두 실패하면 그때 한 번
알린다.

전에는 하루 한 번 도는 파이프라인이 새벽의 몇 분 장애로 실패하면 다음 날까지 다시 돌지 않았다
(2026-12-22 점검).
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
from app.modules.relay import overview, services
from relay_core import schedule
from relay_core.describe import Described
from relay_core.runner import Outcome
from relay_core.state import State, Workdir
from tests.api.conftest import Signed
from tests.api.test_relay import _definition, _slug
from tests.api.test_relay_alerts import _bell, _scripted, _timer

#: 일정(매일 01:00)대로 넣은 실행이 01:20 에 실패했다.
STARTED = datetime(2026, 12, 23, 1, 2).astimezone()
ENDED = STARTED.replace(minute=20)


def _ran(db: Session, slug: str, *, status: str = "failed", **over: Any) -> Job:
    params = {"slug": slug, "by": "timer", **over.pop("params", {})}
    given: dict[str, Any] = {
        "kind": services.RUN_KIND,
        "created_at": STARTED,
        "finished_at": ENDED,
        "error": "원천에 연결할 수 없습니다" if status == "failed" else None,
        **over,
    }
    job = Job(params=params, status=status, **given)
    db.add(job)
    db.commit()
    return job


def _queued(db: Session, slug: str) -> list[dict[str, Any]]:
    found = db.scalars(
        select(Job).where(Job.params["slug"].as_string() == slug, Job.status == "queued")
    )
    return [dict(one.params) for one in found]


def _daily(registry: Path, **over: Any) -> str:
    slug = _slug()
    _definition(registry, slug, **{"schedule": {"daily_at": "01:00"}, **over})
    return slug


def _tick(db: Session, slug: str, at: datetime) -> bool:
    return any(one.split("(")[0] == slug for one in services.enqueue_due(db, at))


def test_실패한_실행은_정한_만큼_기다렸다가_차례로_다시_넣는다(
    registry: Path, db: Session
) -> None:
    slug = _daily(registry)
    _ran(db, slug)

    assert not _tick(db, slug, ENDED + timedelta(minutes=9))
    assert _tick(db, slug, ENDED + timedelta(minutes=10))
    assert _queued(db, slug) == [{"slug": slug, "by": "timer", "retry": 1}]
    assert not _tick(db, slug, ENDED + timedelta(minutes=15))  # 이미 대기 중이다

    # 첫 재시도도 실패했다 — 그것이 **끝난 때**부터 30분, 다음은 60분.
    for number, wait in ((1, 30), (2, 60)):
        ended = ENDED + timedelta(hours=number)
        for one in db.scalars(select(Job).where(Job.params["slug"].as_string() == slug)):
            if one.status == "queued":
                one.status, one.created_at, one.finished_at = "failed", ended, ended
        db.commit()
        assert not _tick(db, slug, ended + timedelta(minutes=wait - 1))
        assert _tick(db, slug, ended + timedelta(minutes=wait))
        assert [one["retry"] for one in _queued(db, slug)] == [number + 1]

    # 세 번 모두 실패했다 — 다음 차례(이튿날 01:00)까지 기다리고, 그 실행은 처음부터 센다.
    last = ENDED + timedelta(hours=3)
    for one in db.scalars(select(Job).where(Job.params["slug"].as_string() == slug)):
        if one.status == "queued":
            one.status, one.created_at, one.finished_at = "failed", last, last
    db.commit()
    assert not _tick(db, slug, last + timedelta(hours=8))
    assert _tick(db, slug, STARTED + timedelta(days=1))
    assert _queued(db, slug) == [{"slug": slug, "by": "timer"}]


@pytest.mark.parametrize(
    "ran",
    [
        {"status": "done", "result": {"status": "blocked"}},  # 중단 — 사람이 볼 일이다
        {"status": "cancelled"},
        {"params": {"by": ""}},  # 사람이 시켰다 — 결과를 봤다
        {"params": {"retry": 3}},  # 다 썼다
    ],
)
def test_다시_돌려_풀릴_일이_아니면_넣지_않는다(
    registry: Path, db: Session, ran: dict[str, Any]
) -> None:
    slug = _daily(registry)
    _ran(db, slug, **ran)
    assert not _tick(db, slug, ENDED + timedelta(hours=5))


@pytest.mark.parametrize("lasts", [1, 4, 9, 14, 40])
def test_주기가_몇_분이든_계속_실패하면_알린다(
    monkeypatch: pytest.MonkeyPatch, lasts: int
) -> None:
    """15분마다 도는 파이프라인은 며칠을 실패해도 조용했다 — 재시도를 11분 뒤로 약속하고 알리지
    않는데, 5분 타이머의 다음 바퀴는 일정의 차례(15분)라 처음부터 다시 셌다. 주기 · 걸린 시간 ·
    바퀴의 어긋남을 넓게 돌려, 약속한 재시도가 반드시 오는지 본다."""
    jobs: list[Job] = []
    ends: list[datetime] = []
    monkeypatch.setattr(services, "recent_jobs", lambda *_a, **_k: jobs[-1:])
    monkeypatch.setattr(services, "reconcile_turn", lambda *_a: None)
    monkeypatch.setattr(services, "read_state", lambda *_a: {})
    monkeypatch.setattr(services, "resting", lambda *_a: False)

    def enqueue(_db: Any, *, kind: str, params: dict[str, Any], **_k: Any) -> None:
        ended = now + timedelta(minutes=lasts)
        jobs.append(
            Job(kind=kind, params=params, status="running", created_at=now, finished_at=ended)
        )
        ends.append(ended)

    for every in range(5, 181):
        found = Described(path=Path("p"), slug="p", schedule={"every_minutes": every})
        jobs.clear()
        now, told, promised = STARTED, None, None
        for tick in range(150):
            now = STARTED + timedelta(minutes=5 * tick, seconds=7 * tick)
            if jobs and jobs[-1].status == "running" and ends[-1] <= now:
                jobs[-1].status = "failed"
                if promised is not None:
                    assert jobs[-1].params.get("retry") == promised, every
                again = services.next_retry(found, jobs[-1])
                promised = again.number if again is not None else None
                if again is None:
                    told = now
                    break
            services._enqueue_one(None, found, [], now, enqueue, schedule.due)  # type: ignore[arg-type]
        assert told is not None, every
        # 재시도(10 · 30 · 60분)와 실행이 걸린 시간, 바퀴를 기다린 시간까지다.
        assert told - STARTED <= timedelta(minutes=100 + 4 * lasts + 5 * 10), every


def test_일정의_차례가_약속한_재시도를_이어받는다(registry: Path, db: Session) -> None:
    slug = _daily(registry, schedule={"every_minutes": 15})
    ended = STARTED + timedelta(minutes=1)
    _ran(db, slug, finished_at=ended, params={"follow": 1})
    assert not _tick(db, slug, STARTED + timedelta(minutes=10))  # 재시도는 11분 뒤다
    assert _tick(db, slug, STARTED + timedelta(minutes=15))
    assert _queued(db, slug) == [{"slug": slug, "by": "timer", "retry": 1, "follow": 1}]


def test_끄거나_다음_차례가_먼저거나_멈춘_파이프라인이면_재시도하지_않는다(
    registry: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    often = _daily(registry, schedule={"every_minutes": 10})
    _ran(db, often)
    found = services.by_slug(often, db)
    last = services.recent_jobs(db, often, limit=1)[0]
    assert services.next_retry(found, last) is None  # 10분 뒤의 다음 실행이 곧 재시도다

    stopped = _daily(registry)
    _ran(db, stopped)
    Workdir(get_settings().relay_work_dir, stopped).save_state(State(stopped={"at": "x"}))
    assert not _tick(db, stopped, ENDED + timedelta(hours=1))

    slug = _daily(registry)
    _ran(db, slug)
    monkeypatch.setattr(get_settings(), "relay_retry_minutes", "")
    assert not _tick(db, slug, ENDED + timedelta(hours=5))


@pytest.mark.parametrize("wrong", ["4", "10,x", "-5", "10,721", ",".join(["10"] * 11)])
def test_틀린_재시도_설정은_뜰_때_거절한다(wrong: str) -> None:
    with pytest.raises(ValidationError, match="RELAY_RETRY_MINUTES"):
        Settings(relay_retry_minutes=wrong)
    assert Settings(relay_retry_minutes=" 5, 20 ").relay_retry_delays == (5, 20)
    assert Settings(relay_retry_minutes="").relay_retry_delays == ()


def test_재시도가_남은_실패는_알리지_않고_모두_실패하면_한_번_알린다(
    registry: Path, db: Session, admin: Signed, monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = _daily(registry)
    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    down = RuntimeError("원천이 안 닿습니다")
    _scripted(monkeypatch, slug, [down, Outcome("nothing", "변경 없음"), down, down, down])

    _timer(db, services.RUN_KIND, slug)
    _timer(db, services.RUN_KIND, slug, retry=1)  # 첫 재시도에서 됐다
    assert _bell(db, admin.email, slug) == []  # 실패도 복구도 알릴 일이 아니다

    _timer(db, services.RUN_KIND, slug)
    _timer(db, services.RUN_KIND, slug, retry=1)
    assert _bell(db, admin.email, slug) == []
    _timer(db, services.RUN_KIND, slug, retry=3)
    assert _bell(db, admin.email, slug) == [("relay.run.failed", f"{slug} 실행 실패")]

    from app.modules.notifications.models import Notification

    body = db.scalars(
        select(Notification.body).where(Notification.title == f"{slug} 실행 실패")
    ).first()
    assert body == "자동 재시도 3회도 실패했습니다. RuntimeError: 원천이 안 닿습니다"


def test_화면과_요약은_다음_재시도를_말한다(
    client: TestClient, registry: Path, db: Session, admin: Signed
) -> None:
    slug = _daily(registry)
    now = datetime.now().astimezone()
    _ran(db, slug, created_at=now, finished_at=now, params={"retry": 1})

    detail = client.get(f"/api/relay/pipelines/{slug}", headers=admin.headers).json()
    assert detail["status"] == "failed"
    assert (detail["retry"]["number"], detail["retry"]["of"]) == (2, 3)
    at = datetime.fromisoformat(detail["retry"]["at"])
    assert at - now == timedelta(minutes=30)
    assert detail["jobs"][0]["retry"] == 1

    def reason() -> str:
        (item,) = [one for one in overview.build(db).attention if one.slug == slug]
        return item.reason

    assert reason().endswith(f"자동 재시도 2/3 예정({at.astimezone():%H:%M})")
    _ran(db, slug, created_at=now + timedelta(seconds=1), params={"retry": 3})
    assert reason().endswith("자동 재시도 3회 실패")


def test_실패한_대조도_한_주를_기다리지_않고_다시_한다(
    registry: Path, db: Session, admin: Signed
) -> None:
    slug = _slug()
    _definition(registry, slug, reconcile={"weekdays": ["wed"], "at": "01:00"})
    Workdir(get_settings().relay_work_dir, slug).save_state(
        State(applied_run="runs/r", applied_at="2026-12-01T00:00:00+00:00")
    )
    _ran(db, slug, kind=services.RECONCILE_KIND)
    found = services.by_slug(slug, db)

    assert services.reconcile_turn(db, found, ENDED + timedelta(minutes=9)) is None
    assert _tick(db, slug, ENDED + timedelta(minutes=10))
    assert _queued(db, slug) == [{"slug": slug, "by": "timer", "retry": 1}]
    mine = (Job.params["slug"].as_string() == slug, Job.status == "queued")
    assert db.scalars(select(Job.kind).where(*mine)).all() == [services.RECONCILE_KIND]
