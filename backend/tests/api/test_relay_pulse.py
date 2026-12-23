"""실행 주기 타이머와 작업 워커가 서로를 본다(`relay/pulse.py`).

타이머가 멈추면 실행도, 실행이 없다는 알림도 함께 멈춘다 — 그래서 워커가 본다. 워커가 멈추면
타이머가 본다. 둘 다 멈추면 안에서는 알릴 수 없어 바깥의 감시가 `/api/relay/health` 를 본다.
"""

from __future__ import annotations

import errno
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.modules.jobs.models import WorkerHeartbeat
from app.modules.relay import alerts, digest, pulse, services, shared, webhook
from tests.api.conftest import Signed, maintenance_counts
from tests.api.test_relay import _definition, _slug
from tests.api.test_relay_timer import _broken, _due_script

NOW = datetime(2026, 12, 23, 3, 0, tzinfo=UTC)


class _Clock:
    """단조 시계 — 시험이 민다."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def forward(self, minutes: float) -> None:
        self.now += minutes * 60


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    made = _Clock()
    monkeypatch.setattr(pulse, "time", SimpleNamespace(monotonic=lambda: made.now))
    return made


@pytest.fixture
def workers(db: Session) -> Iterator[Any]:
    """살아 있는 워커의 수를 정한다 — 시험 DB 에는 앞 시험의 워커 박동이 남아 있다."""

    def set_to(count: int) -> None:
        db.execute(delete(WorkerHeartbeat))
        for n in range(count):
            db.add(
                WorkerHeartbeat(
                    worker_id=f"w{n}", host="h", pid=n, last_seen=datetime.now(UTC)
                )
            )
        db.commit()

    yield set_to
    db.execute(delete(WorkerHeartbeat))
    db.commit()


def _host(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(pulse, "socket", SimpleNamespace(gethostname=lambda: name))


def _beat(db: Session, at: datetime, *skipped: str) -> None:
    pulse.beat(db, list(skipped), now=at)
    db.commit()


def _watch(db: Session) -> None:
    pulse.watch_timer(db)
    db.commit()


def _service_bell(db: Session, email: str) -> list[str]:
    """그 사람이 받은 타이머 · 워커 알림의 제목."""
    from app.modules.accounts.models import User
    from app.modules.notifications.models import Notification

    db.expire_all()
    user_id = db.scalar(select(User.id).where(User.email == email))
    rows = db.scalars(
        select(Notification)
        .where(Notification.user_id == user_id, Notification.kind.startswith("relay.service."))
        .order_by(Notification.created_at)
    )
    return sorted(one.title for one in rows)


def _bodies(db: Session, email: str) -> list[str]:
    """그 사람이 받은 타이머 · 워커 알림의 본문 — 생긴 차례로."""
    from app.modules.accounts.models import User
    from app.modules.notifications.models import Notification

    rows = db.scalars(
        select(Notification.body)
        .join(User, User.id == Notification.user_id)
        .where(User.email == email, Notification.kind.startswith("relay.service."))
        .order_by(Notification.created_at)
    )
    return [one or "" for one in rows]


def _forget_unwritable(db: Session) -> None:
    """앞 시험이 보낸 것 — 하루 안이라 다시 보내지 않는다."""
    from app.modules.notifications.models import Notification

    db.execute(delete(Notification).where(Notification.title == alerts.UNWRITABLE))
    db.commit()


def test_타이머가_멈추면_워커가_한_번_알리고_다시_돌면_알린다(
    registry: Path, db: Session, admin: Signed, member: Signed, clock: _Clock, workers: Any
) -> None:
    workers(1)
    _definition(registry, _slug(), schedule={"daily_at": "01:00"})
    _beat(db, NOW)
    for _ in range(4):  # 한 바퀴가 늦는 것은 멈춘 것이 아니다
        _watch(db)
        clock.forward(4.9)
    assert _service_bell(db, admin.email) == []

    for _ in range(3):
        clock.forward(5)
        _watch(db)
    assert _service_bell(db, admin.email) == ["실행 주기 타이머 중단"]
    assert _service_bell(db, member.email) == []  # 고칠 수 없는 사람에게는 안 간다

    pulse._watching = None  # 워커를 다시 띄워도 또 알리지 않는다
    clock.forward(60)
    _watch(db)
    assert len(_service_bell(db, admin.email)) == 1

    _beat(db, NOW + timedelta(hours=2))
    _watch(db)
    _watch(db)
    assert _service_bell(db, admin.email) == ["실행 주기 타이머 재개", "실행 주기 타이머 중단"]


def test_서버를_껐다_켜면_타이머의_첫_바퀴를_기다려_준다(
    registry: Path, db: Session, admin: Signed, clock: _Clock, workers: Any
) -> None:
    """벽시계로 재면 두 시간 꺼져 있던 서버에서 워커가 타이머보다 먼저 떠 '중단' 을 알린다."""
    workers(1)
    _definition(registry, _slug(), schedule={"daily_at": "01:00"})
    _beat(db, datetime.now(UTC) - timedelta(hours=2))
    _watch(db)
    clock.forward(3)
    _watch(db)
    assert _service_bell(db, admin.email) == []


def test_타이머의_기록이_아예_없어도_기다려_본_뒤_알린다(
    registry: Path, db: Session, admin: Signed, clock: _Clock
) -> None:
    """타이머를 켜지 않은 설치 — 기록이 없는 것만으로는 방금 설치한 것과 가를 수 없다."""
    _definition(registry, _slug(), schedule={"daily_at": "01:00"})
    _watch(db)
    assert not pulse.timer().stopped and pulse.timer().at is None
    clock.forward(21)
    _watch(db)
    assert _service_bell(db, admin.email) == ["실행 주기 타이머 중단"]
    assert pulse.timer().stopped


def test_실행_주기가_있는_파이프라인이_없으면_알리지_않는다(
    registry: Path, db: Session, admin: Signed, clock: _Clock
) -> None:
    _watch(db)
    clock.forward(120)
    _watch(db)
    assert _service_bell(db, admin.email) == []


def test_이중화에서_한_대의_타이머만_멈추면_중단이_아니다(
    registry: Path,
    db: Session,
    admin: Signed,
    clock: _Clock,
    workers: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workers(2)
    _definition(registry, _slug(), schedule={"daily_at": "01:00"})
    _host(monkeypatch, "relay-a")
    _beat(db, NOW)
    _host(monkeypatch, "relay-b")
    for n in range(8):
        _beat(db, NOW + timedelta(minutes=5 * n))
        _watch(db)
        clock.forward(5)
    assert _service_bell(db, admin.email) == []
    assert pulse.timer(NOW + timedelta(minutes=36)).alive == 1


def test_같은_것을_계속_건너뛰면_타이머_오류를_한_번_알린다(
    registry: Path, db: Session, admin: Signed, workers: Any
) -> None:
    workers(1)
    line = "p1(실행 등록: Expecting value)"
    for n in range(4):
        _beat(db, NOW + timedelta(minutes=5 * n), line)
    assert _service_bell(db, admin.email) == []  # 잠깐의 오류는 다음 바퀴가 푼다
    for n in range(4, 8):
        _beat(db, NOW + timedelta(minutes=5 * n), line)
    assert _service_bell(db, admin.email) == ["실행 주기 타이머 오류"]
    assert pulse.timer(NOW + timedelta(minutes=36)).skipping == [line]

    _beat(db, NOW + timedelta(minutes=40))
    _beat(db, NOW + timedelta(minutes=45))
    assert _service_bell(db, admin.email) == [
        "실행 주기 타이머 오류",
        "실행 주기 타이머 오류 해소",
    ]


def test_새로_건너뛰는_것은_다른_오류가_이어지는_중에도_알린다(
    registry: Path, db: Session, admin: Signed, workers: Any
) -> None:
    """파이프라인 하나가 몇 주째 오류인 동안 모든 실행의 등록이 실패해도 조용했다."""
    workers(1)

    def at(n: int, *lines: str) -> None:
        # 오류 글은 바퀴마다 다르다 — 같은 것인지는 이름으로 본다.
        _beat(db, NOW + timedelta(minutes=5 * n), *(f"{one}: 오류 {n})" for one in lines))

    old, new = "p1(실행 등록", "실행 등록"
    for n in range(8):
        at(n, old)
    for n in range(8, 16):
        at(n, old, new)
    assert _service_bell(db, admin.email) == ["실행 주기 타이머 오류"] * 2
    assert _bodies(db, admin.email)[-1].splitlines()[1:] == [f"- {new}: 오류 12)"]

    for n in range(16, 24):  # 하나가 풀린 것은 아직 해소가 아니다
        at(n, new)
    assert len(_service_bell(db, admin.email)) == 2
    for n in range(24, 32):  # 풀렸다가 다시 이어지면 새로 생긴 것이다
        at(n, old, new)
    assert len(_service_bell(db, admin.email)) == 3
    at(32)
    at(33)
    assert _service_bell(db, admin.email).count("실행 주기 타이머 오류 해소") == 1


def test_건너뛴_것이_많으면_알림은_열_건만_적는다(
    registry: Path, db: Session, admin: Signed, workers: Any
) -> None:
    workers(1)
    for n in range(6):
        _beat(db, NOW + timedelta(minutes=5 * n), *(f"p{k}(지연 감시: x)" for k in range(14)))
    assert _bodies(db, admin.email)[-1].splitlines()[-1] == "외 4건"
    assert len(pulse.timer(NOW + timedelta(minutes=26)).skipping) == 14


@pytest.fixture
def full(monkeypatch: pytest.MonkeyPatch) -> Any:
    """디스크가 가득 찬 것처럼 — 부르면 파일에 아무것도 적을 수 없고, 다시 부르면 풀린다."""
    real = Path.write_text

    def no(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(errno.ENOSPC, "No space left on device")

    def fill(on: bool = True) -> None:
        monkeypatch.setattr(Path, "write_text", no if on else real)

    return fill


def test_작업_폴더에_쓸_수_없으면_그_사실_하나를_하루_한_번_알린다(
    registry: Path,
    db: Session,
    admin: Signed,
    clock: _Clock,
    workers: Any,
    full: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """알린 것을 적지 못하면 화면의 알림은 함께 되돌아가고 웹훅만 1분마다 나갔다."""
    workers(1)
    _forget_unwritable(db)
    _definition(registry, _slug(), schedule={"daily_at": "01:00"})
    _beat(db, NOW)
    _watch(db)
    sent: list[str] = []
    monkeypatch.setattr(webhook, "send", lambda **k: sent.append(k["title"]))
    full()
    for _ in range(60):  # 타이머는 시각을 적지 못하고, 워커에게는 멈춘 것으로 보인다
        clock.forward(1)
        _watch(db)
        alerts.watch_folder(db)
        db.commit()
    assert _service_bell(db, admin.email) == [alerts.UNWRITABLE] and sent == [
        alerts.UNWRITABLE
    ]
    assert "No space left on device" in _bodies(db, admin.email)[-1]
    with pytest.raises(OSError, match="No space"):
        pulse.beat(db, ["p1(실행 등록: x)"], now=NOW + timedelta(hours=1))
    db.rollback()
    late = NOW + timedelta(hours=1)
    assert "쓸 수 없습니다" in pulse.problems(late)[0]

    full(False)  # 자리가 났다 — 타이머의 다음 바퀴가 시각을 적고, 멈췄다는 말은 없다
    _beat(db, late)
    _watch(db)
    assert _service_bell(db, admin.email) == [alerts.UNWRITABLE]
    assert pulse.problems(late) == []


def test_쓸_수_없는_동안에는_일일_요약도_되풀이하지_않는다(
    registry: Path, db: Session, admin: Signed, full: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(webhook, "send", lambda **k: sent.append(k["title"]))
    noon = datetime.now().astimezone().replace(hour=12)
    full()
    assert [digest.send_if_due(db, noon) for _ in range(3)] == [None] * 3 and sent == []
    full(False)
    assert digest.send_if_due(db, noon) is not None
    assert digest.send_if_due(db, noon) is None


def test_워커가_두_바퀴_잇따라_없으면_타이머가_알린다(
    registry: Path, db: Session, admin: Signed, workers: Any
) -> None:
    _definition(registry, _slug(), schedule={"daily_at": "01:00"})
    workers(0)
    _beat(db, NOW)  # 갱신 중일 수 있다
    _beat(db, NOW + timedelta(minutes=1))  # 이중화의 다른 타이머가 곧바로 봤다
    assert _service_bell(db, admin.email) == []
    for n in (1, 2, 3):
        _beat(db, NOW + timedelta(minutes=5 * n))
    assert _service_bell(db, admin.email) == ["작업 워커 중단"]

    workers(1)
    _beat(db, NOW + timedelta(minutes=20))
    _beat(db, NOW + timedelta(minutes=25))
    assert _service_bell(db, admin.email) == ["작업 워커 재개", "작업 워커 중단"]


def test_갱신으로_워커가_잠깐_없던_것은_알리지_않는다(
    registry: Path, db: Session, admin: Signed, workers: Any
) -> None:
    _definition(registry, _slug(), schedule={"daily_at": "01:00"})
    workers(0)
    _beat(db, NOW)
    workers(1)
    _beat(db, NOW + timedelta(minutes=5))
    workers(0)
    _beat(db, NOW + timedelta(minutes=10))
    assert _service_bell(db, admin.email) == []


def test_상태_확인_주소는_로그인_없이_멈춘_것을_503_으로_말한다(
    client: TestClient, registry: Path, db: Session, workers: Any
) -> None:
    slug = _slug()
    _definition(registry, slug, schedule={"daily_at": "01:00"})
    workers(1)
    _beat(db, datetime.now(UTC), f"{slug}(실행 등록: 비밀일 수 있는 글)")
    fine = client.get("/api/relay/health")
    assert fine.status_code == 200, fine.text
    assert fine.json()["status"] == "ok" and fine.json()["workers"] == 1

    workers(0)
    _beat(
        db, datetime.now(UTC) - timedelta(minutes=30), f"{slug}(실행 등록: 비밀일 수 있는 글)"
    )
    bad = client.get("/api/relay/health")
    assert bad.status_code == 503
    assert bad.json()["stopped"] == ["timer", "worker"]
    # 로그인 없이 부르는 주소다 — 이름 · 오류 글을 내주지 않는다.
    assert slug not in bad.text and "비밀" not in bad.text
    # 웹 서버만 보는 주소는 그대로다.
    assert client.get("/api/health").status_code == 200


def test_할_일이_없는_설치는_멈춰_있어도_정상이다(
    client: TestClient, registry: Path, workers: Any
) -> None:
    workers(0)
    assert client.get("/api/relay/health").status_code == 200


def test_홈과_지도와_서버_화면이_멈춘_타이머를_말한다(
    client: TestClient, registry: Path, db: Session, admin: Signed, workers: Any
) -> None:
    workers(1)
    _definition(registry, _slug(), schedule={"daily_at": "01:00"})

    def shown() -> tuple[int, list[str], dict[str, int]]:
        problems = client.get("/api/relay/map", headers=admin.headers).json()["problems"]
        counts = client.get("/api/server/status", headers=admin.headers).json()["counts"]
        return (
            maintenance_counts(client, admin).get("relay_timer", 0),
            [one for one in problems if "타이머" in one],
            {one["label"]: one["count"] for one in counts},
        )

    _beat(db, datetime.now(UTC))
    item, problems, counts = shown()
    assert (item, problems) == (0, [])
    assert counts["실행 주기 타이머(동작 중)"] == 1

    _beat(db, datetime.now(UTC) - timedelta(hours=1))
    item, problems, counts = shown()
    assert item == 1 and "동작하지 않습니다" in problems[0]
    assert counts["실행 주기 타이머(동작 중)"] == 0


def test_타이머_스크립트는_한_바퀴의_끝에_건너뛴_것까지_적는다(
    registry: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = _slug()
    _definition(registry, bad, schedule={"every_minutes": 60})
    _broken(bad)
    script = _due_script()
    monkeypatch.setattr(script.targets, "refresh", lambda *_a: {})
    monkeypatch.setattr(script.digest, "send_if_due", lambda *_a: None)
    assert script.main() == 1
    (entry,) = shared.read(pulse.FILE)["hosts"].values()
    assert any(name.startswith(bad) and one["since"] for name, one in entry["skipped"].items())


def test_기록이_깨져_있어도_다음_바퀴가_새로_적는다(registry: Path, db: Session) -> None:
    shared.path(pulse.FILE).parent.mkdir(parents=True, exist_ok=True)
    shared.path(pulse.FILE).write_text('{"hosts": ', encoding="utf-8")
    assert pulse.timer().at is None
    _beat(db, NOW)
    assert pulse.timer(NOW).alive == 1


def test_치운_서버의_줄은_일주일_뒤_지운다(
    registry: Path, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _host(monkeypatch, "old")
    _beat(db, NOW)
    _host(monkeypatch, "new")
    _beat(db, NOW + timedelta(days=8))
    assert list(shared.read(pulse.FILE)["hosts"]) == ["new"]


def test_대조만_있는_파이프라인도_타이머가_필요하다(registry: Path, db: Session) -> None:
    assert not pulse.needed(db)
    slug = _slug()
    _definition(registry, slug)  # 실행 주기 없음 — 대조는 서버 기본(7일마다)
    assert services.reconcile_rule(services.by_slug(slug)) is not None
    assert pulse.needed(db)
