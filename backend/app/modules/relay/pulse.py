"""실행 주기 타이머와 작업 워커가 **서로를 본다.**

중계를 움직이는 것은 둘이다. 타이머(`scripts/relay_due.py`, 5분마다)가 차례가 된 실행을 넣고,
워커(`app.worker`)가 그것을 돌린다. 타이머가 멈추면 실행만이 아니라 **실행이 없다는 것을
알리는 지연 감시 · 일일 요약까지** 함께 멈춘다 — 실패한 것이 없으니 아무 알림도 없고, 화면을
열어야만 '지연' 이 보였다(2026-12-23 분석).

    타이머 → 파일   한 바퀴가 끝날 때마다 시각과 건너뛴 것을 적는다(`beat`, `timer.json`).
    워커 → 타이머   그 시각이 `STALE` 동안 그대로면 '실행 주기 타이머 중단'(`watch_timer` —
                    워커의 살림이 1분마다 부른다).
    타이머 → 워커   살아 있는 워커가 두 바퀴 잇따라 없으면 '작업 워커 중단'.
    타이머 스스로   같은 것을 `STALE` 넘게 건너뛰면 '실행 주기 타이머 오류' — 종료 코드 1 은
                    서버의 journal 에만 남아 아무도 모른다.

**둘 다 멈췄으면 안에서는 알릴 수 없다**(서버가 꺼졌거나 배포가 잘못됐다) — 바깥의 감시가
`GET /api/relay/health` 를 본다(`health`, 멈췄으면 503).

**벽시계로 재지 않는다.** 워커는 같은 시각을 **본 지** 얼마나 됐나를 단조 시계로 잰다. 벽시계로
재면 서버를 두 시간 껐다 켰을 때 워커가 타이머의 첫 바퀴보다 먼저 떠 '두 시간째 멈췄다' 고
알리고, 시계가 뛰어도(WSL2 · NTP) 그렇다. 화면과 `health` 는 기억이 없는 웹 프로세스라 벽시계로
보되, 워커가 알린 상태를 먼저 믿는다.

알림은 상태가 바뀔 때 한 번이다. 이중화면 두 서버의 타이머 · 워커가 같은 파일을 쓰므로 자문
잠금 안에서 고친다.
"""

from __future__ import annotations

import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.modules.jobs import services as job_services
from app.modules.jobs.models import WorkerHeartbeat
from app.modules.notifications import services as notifications
from app.modules.relay import alerts, services, shared
from relay_core.describe import Described

FILE = "timer.json"
LOCK = "datarelay:relay_timer"
#: 타이머가 이만큼 말이 없으면 멈춘 것이다 — 5분마다 도는 것이 네 번 빠졌다. 원천 · 대상이
#: 많아 한 바퀴가 몇 분 걸려도 넘지 않게 넉넉히.
STALE = timedelta(minutes=20)
#: 워커가 없다고 처음 본 뒤 이만큼 지난 바퀴에서도 없으면 알린다 — 다음 바퀴(5분)다. 갱신
#: (`deploy.sh update`)이 워커를 잠깐 내린 것 · 서버가 막 깨어난 것을 알리지 않게.
CONFIRM = timedelta(minutes=4)
#: 이만큼 말이 없는 서버의 줄은 지운다(치운 서버).
FORGET = timedelta(days=7)
#: 건너뛴 것 하나에 적는 글자 수와, 알림 · 화면에 늘어놓는 수.
SKIPPED_LENGTH, LISTED = 200, 10

#: 이 프로세스가 같은 '마지막 바퀴' 를 보기 시작한 때 — (그 시각, 단조 시계).
_watching: tuple[str, float] | None = None


def _load() -> dict[str, Any]:
    """`{"hosts": {서버: {at, skipped: {이름: {line, since}}}}, "told": {갈래: 상태}}`."""
    body = shared.read(FILE)
    return {
        key: {
            name: one for name, one in (body.get(key) or {}).items() if isinstance(one, dict)
        }
        for key in ("hosts", "told")
    }


def _lock(db: Session) -> None:
    """이중화의 두 타이머 · 두 워커가 같은 파일을 고친다 — 커밋에서 풀린다."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": LOCK})


def _at(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _newest(hosts: Mapping[str, dict[str, Any]]) -> datetime | None:
    """어느 서버든 마지막으로 끝난 바퀴."""
    return max((at for one in hosts.values() if (at := _at(one.get("at")))), default=None)


def _shown(moment: datetime | None) -> str:
    return f"{moment.astimezone():%m-%d %H:%M}" if moment else "없음"


def needed(db: Session, catalog: list[Described] | None = None) -> bool:
    """타이머가 할 일이 있나 — 실행 주기나 대조 주기가 있는 사용 중인 파이프라인. 없으면
    타이머가 멈춰도 아무 일도 빠지지 않으므로 알리지 않는다."""
    return any(
        bool(one.schedule) or services.reconcile_rule(one) is not None
        for one in (services.catalog(db) if catalog is None else catalog)
        if not one.draft and not one.problems
    )


# --- 타이머가 적는다 ---------------------------------------------------------------------


def beat(db: Session, skipped: list[str], now: datetime | None = None) -> None:
    """타이머의 한 바퀴가 끝났다 — 시각과 건너뛴 것을 적고, 이어지는 오류와 작업 워커를 본다.
    적을 수 없으면 알리기 전에 던진다(적지 못한 채 알리면 바퀴마다 되풀이된다).
    **부르는 쪽이 커밋한다.**"""
    if why := shared.unwritable():
        raise OSError(why)
    moment = now or datetime.now(UTC)
    _lock(db)
    body = _load()
    hosts = {
        name: one
        for name, one in body["hosts"].items()
        if (at := _at(one.get("at"))) and moment - at < FORGET
    }
    me = socket.gethostname()
    hosts[me] = {
        "at": moment.isoformat(),
        "skipped": _marked((hosts.get(me) or {}).get("skipped"), skipped, moment),
    }
    told = body["told"]
    told["errors"] = _errors(db, hosts, told.get("errors") or {}, moment)
    told["worker"] = _worker(db, told.get("worker") or {}, moment)
    shared.write(FILE, {"hosts": hosts, "told": told})


def _marked(before: Any, skipped: list[str], now: datetime) -> dict[str, dict[str, str]]:
    """건너뛴 것마다 **언제부터인가** — 첫 ':' 앞(`plm-model(지연 감시`)이 같으면 같은 것이다.
    뒤의 오류 글은 바퀴마다 다를 수 있다. 하나로 뭉쳐 재면, 오래된 문제 하나가 이어지는 동안
    새로 생긴 것(예: 모든 실행의 등록 실패)을 다시 말하지 않는다."""
    old = before if isinstance(before, dict) else {}
    found: dict[str, dict[str, str]] = {}
    for line in skipped:
        name = line.split(":", 1)[0]
        since = str((old.get(name) or {}).get("since") or now.isoformat())
        found.setdefault(name, {"line": line[:SKIPPED_LENGTH], "since": since})
    return found


def _beating(hosts: Mapping[str, dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """지금 도는 서버들 — 멎은 서버의 옛 줄은 세지 않는다."""
    return [one for one in hosts.values() if (at := _at(one.get("at"))) and now - at < STALE]


def _skipping(hosts: Mapping[str, dict[str, Any]], now: datetime) -> dict[str, str]:
    """`STALE` 넘게 이어서 건너뛰는 것 — 이름 → 적을 줄."""
    found: dict[str, str] = {}
    for one in _beating(hosts, now):
        for name, item in (one.get("skipped") or {}).items():
            since = _at(item.get("since"))
            if since and now - since >= STALE:
                found.setdefault(name, str(item.get("line") or name))
    return found


def _errors(
    db: Session, hosts: Mapping[str, dict[str, Any]], lane: dict[str, Any], now: datetime
) -> dict[str, Any]:
    """이어서 건너뛰는 것이 **새로 생길 때마다** 그것만 알리고, 알린 것이 모두 풀리면 한 번."""
    current = {name for one in _beating(hosts, now) for name in one.get("skipped") or {}}
    told = set(lane.get("items") or []) & current
    fresh = {name: line for name, line in _skipping(hosts, now).items() if name not in told}
    if fresh:
        rows = [f"- {one}" for one in list(fresh.values())[:LISTED]]
        if len(fresh) > LISTED:
            rows.append(f"외 {len(fresh) - LISTED}건")
        listed = "\n".join(rows)
        alerts.tell(
            db,
            kind=notifications.RELAY_SERVICE_DOWN,
            title="실행 주기 타이머 오류",
            body=(
                f"{int(STALE.total_seconds() // 60)}분 넘게 같은 문제로 아래 항목을 건너뛰고 "
                "있습니다. 건너뛴 파이프라인은 실행 주기에 따른 실행과 대조가 시작되지 "
                f"않습니다.\n{listed}"
            )[: alerts.BODY_MAX],
            link="/relay/pipelines",
        )
        since = lane.get("since") if told else None
        return {
            "state": "failing",
            "since": since or now.isoformat(),
            "items": sorted(told | set(fresh)),
        }
    if lane.get("state") != "failing":
        return {"state": "ok"}
    if not told:
        alerts.tell(
            db,
            kind=notifications.RELAY_SERVICE_RECOVERED,
            title="실행 주기 타이머 오류 해소",
            body="건너뛰던 항목이 모두 정상으로 확인되었습니다.",
            link="/relay/pipelines",
        )
        return {"state": "ok"}
    return {**lane, "items": sorted(told)}


def _last_worker(db: Session) -> datetime | None:
    return db.scalar(select(func.max(WorkerHeartbeat.last_seen)))


def _worker(db: Session, lane: dict[str, Any], now: datetime) -> dict[str, Any]:
    state = lane.get("state") or "ok"
    unit = f"{get_settings().app_slug}-worker"
    if job_services.alive_workers(db):
        if state == "stopped":
            alerts.tell(
                db,
                kind=notifications.RELAY_SERVICE_RECOVERED,
                title="작업 워커 재개",
                body="작업 워커가 다시 동작합니다. 대기하던 작업이 차례로 실행됩니다.",
                link="/jobs",
            )
        return {"state": "ok"}
    if state == "ok":
        return {"state": "missing", "since": now.isoformat()}
    since = _at(lane.get("since"))
    if state == "missing" and since and now - since >= CONFIRM and needed(db):
        alerts.tell(
            db,
            kind=notifications.RELAY_SERVICE_DOWN,
            title="작업 워커 중단",
            body=(
                f"작업 워커의 응답이 없습니다(마지막 응답 {_shown(_last_worker(db))}). 실행, "
                "적용, 대조가 시작되지 않고 대기합니다. 서버에서 작업 워커 서비스"
                f"({unit})의 상태를 확인하세요."
            ),
            link="/jobs",
        )
        return {"state": "stopped", "since": lane["since"]}
    return lane


# --- 워커가 본다 -------------------------------------------------------------------------


def watch_timer(db: Session) -> None:
    """작업 워커의 살림이 1분마다 부른다(`extensions.register_watch`) — 타이머가 멈췄으면
    알리고, 다시 돌면 그것도 알린다. **부르는 쪽이 커밋한다.**"""
    global _watching
    body = _load()
    last = str(_newest(body["hosts"]) or "")
    if _watching is None or _watching[0] != last:
        _watching = (last, time.monotonic())
    # 여기까지는 파일 하나를 읽은 것뿐이다 — 바뀐 것이 있을 때만 잠그고 다시 본다.
    lane = body["told"].get("timer") or {}
    if lane.get("state") == "stopped":
        if last != lane.get("last"):
            _tell_resumed(db)
    elif time.monotonic() - _watching[1] >= STALE.total_seconds() and needed(db):
        _tell_stopped(db, last)


def _tell_stopped(db: Session, last: str) -> None:
    global _watching
    # 알린 것을 적지 못했으면 1분마다 되풀이된다 — 적었든 못 적었든 처음부터 다시 기다린다.
    _watching = (last, time.monotonic())
    if alerts.watch_folder(db):
        return  # 타이머가 멈춘 것이 아니라 시각을 적지 못한다 — 그 알림이 대신한다
    _lock(db)
    body = _load()
    if (body["told"].get("timer") or {}).get("state") == "stopped":
        return  # 다른 서버의 워커가 먼저 알렸다
    if str(_newest(body["hosts"]) or "") != last:
        return  # 잠금을 기다리는 동안 한 바퀴가 끝났다
    alerts.tell(
        db,
        kind=notifications.RELAY_SERVICE_DOWN,
        title="실행 주기 타이머 중단",
        body=(
            f"실행 주기 타이머가 동작하지 않습니다(마지막 확인 {_shown(_at(last))}). 실행 "
            "주기에 따른 실행과 대조, 지연 알림, 일일 요약이 모두 멈춰 있습니다. 서버에서 "
            f"타이머({get_settings().app_slug}-sync.timer)의 상태를 확인하세요."
        ),
        link="/relay/pipelines",
    )
    body["told"]["timer"] = {"state": "stopped", "last": last}
    shared.write(FILE, body)


def _tell_resumed(db: Session) -> None:
    if shared.unwritable():
        return  # 적을 수 있게 된 뒤에 알린다
    _lock(db)
    body = _load()
    lane = body["told"].get("timer") or {}
    newest = _newest(body["hosts"])
    if lane.get("state") != "stopped" or str(newest or "") == lane.get("last"):
        return  # 다른 워커가 알렸거나, 아직 그대로다
    alerts.tell(
        db,
        kind=notifications.RELAY_SERVICE_RECOVERED,
        title="실행 주기 타이머 재개",
        body=(
            f"실행 주기 타이머가 다시 동작합니다(마지막 확인 {_shown(newest)}). 지나간 차례의 "
            "실행은 한 번만 추가됩니다."
        ),
        link="/relay/pipelines",
    )
    body["told"]["timer"] = {"state": "ok"}
    shared.write(FILE, body)


# --- 화면 · 바깥의 감시가 읽는다 -----------------------------------------------------------


@dataclass(frozen=True)
class Timer:
    at: datetime | None = None
    """어느 서버든 마지막으로 끝난 바퀴 — 기록이 없으면 None(방금 설치했다)."""
    alive: int = 0
    """최근(`STALE`)에 한 바퀴를 끝낸 서버 수."""
    stopped: bool = False
    skipping: list[str] = field(default_factory=list)
    """`STALE` 넘게 이어서 건너뛰는 것."""


def timer(now: datetime | None = None) -> Timer:
    """타이머의 지금 — 파일만 읽는다. **기록이 없는 것은 멈춘 것이 아니다**(설치 직후) — 워커가
    기다려 보고 알린 뒤에야 멈춘 것으로 본다."""
    moment = now or datetime.now(UTC)
    body = _load()
    hosts = body["hosts"]
    newest = _newest(hosts)
    lane = body["told"].get("timer") or {}
    told = lane.get("state") == "stopped" and str(newest or "") == lane.get("last")
    return Timer(
        at=newest,
        alive=sum(
            1 for one in hosts.values() if (at := _at(one.get("at"))) and moment - at < STALE
        ),
        stopped=told or (newest is not None and moment - newest >= STALE),
        skipping=list(_skipping(hosts, moment).values()),
    )


def problems(now: datetime | None = None) -> list[str]:
    """연결 지도 위에 적을 말 — 부르는 쪽이 `needed` 를 먼저 본다."""
    seen = timer(now)
    if seen.stopped and (why := shared.unwritable()):
        return [
            f"중계 작업 폴더에 쓸 수 없습니다({why}). 실행, 적용, 대조가 실패합니다. 서버의 "
            "디스크 용량과 폴더 권한을 확인하세요."
        ]
    if seen.stopped:
        return [
            f"실행 주기 타이머가 동작하지 않습니다(마지막 확인 {_shown(seen.at)}). 실행 "
            "주기에 따른 실행과 대조가 시작되지 않습니다."
        ]
    if seen.skipping:
        rest = len(seen.skipping) - LISTED
        listed = ", ".join(seen.skipping[:LISTED]) + (f" 외 {rest}건" if rest > 0 else "")
        return [f"실행 주기 타이머가 계속 건너뛰는 항목이 있습니다: {listed}"]
    return []


def health(db: Session, now: datetime | None = None) -> dict[str, Any]:
    """바깥의 감시가 읽는 상태(`GET /api/relay/health`) — 로그인 없이 부르므로 시각과 수만
    담는다(파이프라인 이름 · 오류 글은 없다)."""
    seen = timer(now)
    workers = job_services.alive_workers(db)
    down = [
        name for name, stopped in (("timer", seen.stopped), ("worker", not workers)) if stopped
    ]
    if down and not needed(db):
        down = []  # 실행 주기가 있는 파이프라인이 없다 — 멈춰도 빠지는 일이 없다
    last = _last_worker(db)
    return {
        "status": "stopped" if down else "ok",
        "stopped": down,
        "timer_checked_at": seen.at.isoformat() if seen.at else None,
        "worker_seen_at": last.isoformat() if last else None,
        "workers": workers,
    }
