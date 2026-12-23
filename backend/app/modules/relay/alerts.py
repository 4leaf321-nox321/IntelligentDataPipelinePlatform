"""파이프라인이 **나빠질 때 · 다시 될 때** 담당자(`owners.py`)에게, 없으면 시스템 관리자에게
알린다.

타이머가 밤에 돌린 실행 · 대조는 시킨 사람이 없어 작업 알림(`jobs.announce`)이 아무에게도 가지
않는다 — 실패해도 누가 홈 화면의 「남은 일」 을 열기 전까지 모른다(2026-11-05).

다섯 갈래를 따로 본다.

    실행   실행 · 적용 작업 — `failed`(작업 실패) · `blocked`(멈춤) · `ok`
    늦음   일정대로라면 끝났어야 할 실행이 끝나지 않았나 — `late` · `ok`. 작업이 끝날 때 보는
           셋과 달리 **일정 타이머가 5분마다 본다**(`watch_late`) — 작업 워커가 멈추면 끝나는
           작업이 없어 다른 갈래는 아무 말도 못 한다. 타이머는 워커와 다른 프로세스다.
    대조   대조 작업, 보정 계획을 적용한 뒤의 다시 대조 — `same` · `drift` · `problem`
    계획   적용할 수 있는 대기 계획이 있나 — `waiting` · `none`. 자동 적용은 기본이 꺼져 있어
           밤의 실행이 올린 계획은 사람을 기다린다 — 알리지 않으면 대상이 옛 값인 채로 남는다.
           생길 때만 알린다(적용돼 없어지는 것은 사람이 한 일이다). 오류가 있는 계획은
           적용할 수 없으므로 「실행 멈춤」 이 대신 말한다.
    보류   실행이 보내지 않고 남긴 것(전송 보류, `relay_core.withheld`) — 자리(속성 · 사유)마다
           알린 수. **새 자리가 생기거나 크게 늘 때만** 알린다(`_grew`). 줄거나 풀린 것은
           알리지 않는다 — 다음 실행이 스스로 보낸다.

**아직 끝나지 않은 실패는 알리지 않는다** — 타이머의 실행 · 대조가 실패해도 자동 재시도가 남아
있으면(`services.next_retry`) 결과는 다음 재시도가 말한다. 새벽의 몇 분 장애마다 「실행 실패」
와 「실행 복구」 두 알림이 쌓이지 않게. 재시도까지 모두 실패하면 그때 알린다.

**갈래의 상태가 바뀔 때만** 알린다. 지난번 상태는 작업 폴더의 `alerts.json` 에 둔다(이중화면
공용 폴더). 매일 밤 같은 실패를 알리면 그 종은 곧 안 읽힌다. 어긋난 건수만 바뀐 것(3 → 5)도 새
알림이 아니다. 다시 되면 그것도 알린다 — 안 알리면 사람은 실패 알림 하나를 들고 「아직인가」 를
보러 간다.

**시킨 사람에게는 보내지 않는다** — 그 사람은 화면에서 결과를 봤다(오래 걸렸으면 작업 알림이
따로 간다). 타이머의 작업은 시킨 사람이 없어 받을 사람 모두에게 간다. 받을 사람이 시킨 사람
하나뿐이었으면 아무에게도 안 간 것이라(`unheard`), 다음 작업에서 그대로면 그때 알린다.

**작업 폴더에 쓸 수 없으면**(디스크 가득 · 권한) 실행이 모두 실패하고, 무엇을 알렸는지도 적을
수 없어 같은 알림이 되풀이된다. 그때는 그 사실 하나만 하루 한 번 알린다(`watch_folder`).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.modules.jobs.models import Job
from app.modules.notifications import services as notifications
from app.modules.notifications.models import Notification
from app.modules.relay import owners, services, shared, webhook
from relay_core import refused, withheld
from relay_core.describe import Described
from relay_core.state import Workdir

log = logging.getLogger(__name__)

FILE = "alerts.json"
LOCK = "datarelay:relay_alert"
#: 알린 적이 없으면 좋은 상태로 본다 — 첫 실행이 실패하면 그것부터 알린다. `withheld` 는
#: 상태가 아니라 자리마다 알린 수이고, `unheard` 는 아무도 받지 못한 갈래들이다.
GOOD: dict[str, Any] = {
    "run": "ok",
    "reconcile": "same",
    "plan": "none",
    "late": "ok",
    "withheld": {},
    "unheard": [],
}
#: 전송 보류를 **다시** 알리는 만큼 — 같은 자리에서 이만큼, 그리고 알린 수의 이 몫(%)만큼
#: 늘었을 때.
GREW_BY = 10
GREW_PERCENT = 10
BODY_MAX = 500
#: **묶음 알림** — 같은 원천 시스템에서 실행 실패가 이만큼 이어지면(원천 시스템 장애) 알림
#: 1건으로 묶는다. 그 뒤 그 시스템의 실패 · 복구는 개별로 알리지 않고, 모두 복구되면 한 번
#: 알린다. 실행 지연도 타이머의 한 번 확인에서 이만큼 나오면(작업 워커 중단) 1건으로 묶는다.
#: 파이프라인이 많은 설치에서 원천 하나가 내려가면 알림 수십 건이 한꺼번에 쌓이고, 그러면
#: 원인은 그 속에 묻힌다.
GROUP_AT = 3
#: 묶음 알림의 상태 — 원천 시스템마다 묶인 파이프라인. 공용 폴더(`relay_work_dir` 의 부모)에
#: 둔다.
GROUPS_FILE = "alerts-systems.json"
UNWRITABLE = "중계 작업 폴더 쓰기 실패"
#: 알린 것을 적을 수 없을 때 같은 제목을 다시 보내지 않는 동안.
REPEAT_AFTER = timedelta(days=1)


def tell(
    db: Session,
    *,
    kind: str,
    title: str,
    body: str | None,
    link: str,
    skip: Any = None,
    slugs: Iterable[str] = (),
    once: bool = False,
) -> list[uuid.UUID]:
    """그 파이프라인들(`slugs`)의 담당자에게 — 없거나 파이프라인의 일이 아니면 시스템
    관리자에게(`owners.recipients`). 설정했으면 사내 메신저 웹훅(`webhook.py`)으로도. 받은
    사람을 돌려준다. `once` 면 하루 안에 같은 제목을 보냈을 때 보내지 않는다 — 알린 것을 적어
    둘 수 없을 때만 쓴다."""
    if once:
        same = select(Notification.id).where(
            Notification.kind == kind,
            Notification.title == title,
            Notification.created_at > datetime.now(UTC) - REPEAT_AFTER,
        )
        if db.scalar(same.limit(1)) is not None:
            return []
    told = [one for one in owners.recipients(db, slugs) if one != skip]
    for user_id in told:
        notifications.notify(db, user_id=user_id, kind=kind, title=title, body=body, link=link)
    webhook.send(kind=kind, title=title, body=body, link=link)
    return told


def watch_folder(db: Session) -> str:
    """작업 폴더에 쓸 수 없는 까닭 — 쓸 수 있으면 빈 글. 못 쓰면 하루 한 번 알린다. 타이머가
    바퀴마다 먼저 부르고, 알린 것을 적지 못한 자리들이 부른다. **부르는 쪽이 커밋한다.**"""
    why = shared.unwritable()
    if why:
        # 타이머와 워커가 함께 알아챈다 — 하나씩 보면 뒤의 것은 앞의 알림을 본다.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"{LOCK}:folder"})
        tell(
            db,
            kind=notifications.RELAY_SERVICE_DOWN,
            title=UNWRITABLE,
            body=(
                f"중계 작업 폴더에 파일을 쓸 수 없습니다({why}). 실행, 적용, 대조가 모두 "
                "실패합니다. 해결될 때까지 파이프라인별 알림은 보내지 않습니다. 서버의 디스크 "
                "용량과 폴더 권한을 확인하세요."
            )[:BODY_MAX],
            link="/admin/server",
            once=True,
        )
    return why


def _run_state(job: Job) -> str:
    if job.status == "failed":
        return "failed"
    return "blocked" if (job.result or {}).get("status") == "blocked" else "ok"


def _reconcile_state(job: Job, slug: str) -> str | None:
    """이 작업이 대조를 했으면 그 결과 — 안 했으면 None(그 갈래를 건드리지 않는다).

    결과는 보고서(`reconcile.json`)에서 읽는다 — 대조 작업도, 보정 계획을 적용한 뒤의 다시
    대조도 같은 보고서를 쓴다. 대조 작업이 실패로 끝났으면 보고서는 그대로라 `problem`."""
    if job.kind == services.RECONCILE_KIND:
        if job.status == "failed":
            return "problem"
        if (job.result or {}).get("status") == services.DEFERRED:
            return None  # 미룬 대조 — 보고서는 지난 대조 그대로다
    elif not (job.status == "done" and (job.result or {}).get("reconciled")):
        return None
    return services.reconcile_status(services.read_report(slug))


def _tally(group: dict[str, Any] | None) -> tuple[int, int, int]:
    rows = [one for one in (group or {}).values() if isinstance(one, dict)]

    def total(key: str) -> int:
        return sum(int(one.get(key) or 0) for one in rows)

    return total("created"), total("changed"), total("gone")


def counts_line(counts: dict[str, Any] | None) -> str:
    """「생성 3 · 변경 1 · 삭제 0」 — 화면(`countsLine`)과 같은 말. 관계가 움직였으면 뒤에
    붙인다."""
    if not counts:
        return ""
    made, changed, gone = _tally(counts.get("objects"))
    line = f"생성 {made} · 변경 {changed} · 삭제 {gone}"
    r_made, r_changed, r_gone = _tally(counts.get("relations"))
    if r_made + r_changed + r_gone:
        line += f" (관계 생성 {r_made} · 변경 {r_changed} · 삭제 {r_gone})"
    return line


def _plan_state(slug: str) -> str:
    pending = (services.read_state(slug) or {}).get("pending") or {}
    return "waiting" if pending and pending.get("ok") else "none"


def _withheld_now(report: dict[str, Any] | None) -> dict[str, int]:
    """전송 보류의 자리 → 건수 — 속성 · 사유마다, 거부된 행은 타입마다."""
    now: dict[str, int] = {}
    for one in (report or {}).get("places") or []:
        now[f"{one['owner']}.{one['name']}: {one['why']}"] = int(one["rows"])
    for one in (report or {}).get("refusals") or []:
        place = f"{one['owner']}: {refused.WHY}"
        now[place] = now.get(place, 0) + int(one["rows"])
    return now


def _grew(now: dict[str, int], told: dict[str, int]) -> bool:
    """알릴 만큼 늘었나 — 새 자리가 있거나, 있던 자리가 크게 늘었다."""
    return any(
        place not in told
        or rows - told[place] >= max(GREW_BY, told[place] * GREW_PERCENT // 100)
        for place, rows in now.items()
    )


def _tell_withheld(
    db: Session, slug: str, report: dict[str, Any], *, skip: Any, once: bool
) -> list[uuid.UUID]:
    body = (
        f"{withheld.sentence(report)}파이프라인 상세의 [전송 보류]에서 원천의 값과 사유를 "
        "확인하고 레시피나 원천을 수정하세요."
    )
    return tell(
        db,
        kind=notifications.RELAY_WITHHELD,
        title=f"{slug} 전송 보류 {int(report['count']):,}건",
        body=body[:BODY_MAX],
        link=f"/relay/pipelines/{slug}",
        skip=skip,
        slugs=[slug],
        once=once,
    )


def _message(lane: str, state: str, slug: str, job: Job) -> tuple[str, str, str] | None:
    """(알림 종류, 제목, 본문) — 알리지 않는 바뀜이면 None."""
    summary = str((job.result or {}).get("summary") or "")
    if lane == "plan":
        if state != "waiting":
            return None
        saved = services.read_state(slug) or {}
        pending = saved.get("pending") or {}
        what = "보정 계획" if pending.get("origin") == "reconcile" else "계획"
        # 건수는 그 계획을 만든 이력에 있다 — 대상의 미리 보기 요약(「결과: 괜찮음」)은 무엇이
        # 바뀌는지 말하지 않는다.
        made = [one for one in saved.get("history") or [] if one.get("event") == "planned"]
        line = counts_line(made[-1].get("counts")) if made else ""
        said = line or str(pending.get("summary") or summary)
        return notifications.RELAY_PLAN_WAITING, f"{slug} 적용 대기", f"{what}: {said}"
    if lane == "run":
        if state == "failed":
            tried = int((job.params or {}).get("retry") or 0)
            again = f"자동 재시도 {tried}회도 실패했습니다. " if tried else ""
            return (
                notifications.RELAY_RUN_FAILED,
                f"{slug} 실행 실패",
                again + (job.error or ""),
            )
        if state == "blocked":
            return notifications.RELAY_RUN_FAILED, f"{slug} 실행 중단", summary
        return notifications.RELAY_RUN_RECOVERED, f"{slug} 실행 복구", summary
    report = services.read_report(slug) or {}
    said = str(report.get("summary") or summary)
    if state == "drift":
        count = int(report.get("drift") or 0)
        return notifications.RELAY_DRIFT, f"{slug} 대상 불일치 {count}건", said
    if state == "problem":
        why = job.error if job.status == "failed" else " / ".join(report.get("problems") or [])
        return notifications.RELAY_DRIFT, f"{slug} 대조 실패", why or said
    return notifications.RELAY_DRIFT_RESOLVED, f"{slug} 대상 일치", said


def _remember(slug: str, body: dict[str, Any]) -> bool:
    """알린 상태를 적는다 — 못 적었으면 거짓. **던지지 않는다**: 같은 트랜잭션에 있는 알림까지
    되돌아가고, 이미 나간 웹훅은 작업마다 되풀이된다."""
    try:
        Workdir(get_settings().relay_work_dir, slug).write_json(FILE, body)
    except OSError as failure:
        log.warning("%s 파이프라인의 알림 상태를 적지 못했습니다: %s", slug, failure)
        return False
    return True


def _seen(db: Session, slug: str) -> dict[str, Any]:
    """지난번 알린 상태 — 이중화의 두 워커 · 두 타이머가 같은 파이프라인을 함께 봐도 상태
    파일은 하나씩(트랜잭션의 자문 잠금 — 커밋에서 풀린다). 폴더를 미리 만들지 않는다 — 정의가
    지워진 파이프라인의 작업이 빈 폴더를 되살리지 않게."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"{LOCK}:{slug}"})
    return {**GOOD, **(services.read_file(slug, FILE) or {})}


def watch_late(
    db: Session, now: datetime | None = None, failed: list[str] | None = None
) -> list[str]:
    """일정 타이머(`scripts/relay_due.py`)가 부른다 — 지연 갈래가 바뀐 파이프라인에 알린다.
    알린 slug 를 돌려준다. **부르는 쪽이 커밋한다.**

    한 번의 확인에서 `GROUP_AT` 개 이상이 함께 지연(또는 재개)되면 알림 1건으로 묶는다 — 작업
    워커가 멈추면 실행 주기가 있는 파이프라인이 한꺼번에 지연된다."""
    changed: list[tuple[str, str, str]] = []
    for found in services.catalog(db):
        try:
            with db.begin_nested():  # 하나의 실패한 질의가 세션을 막지 않게
                reason = services.lateness(db, found, now)
                state = "late" if reason else "ok"
                seen = _seen(db, found.slug)
                if seen.get("late") == state:
                    continue
                Workdir(get_settings().relay_work_dir, found.slug).write_json(
                    FILE, {**seen, "late": state}
                )
                if not reason and (services.resting(found) or not found.schedule):
                    continue  # 늦던 실행이 끝난 것이 아니라 돌 차례가 없어졌다 — 말하지 않는다
        except Exception as caught:  # 하나의 문제로 나머지를 멈추지 않는다
            services.skipped(failed, found.slug, "지연 감시", caught)
            continue
        changed.append((found.slug, state, reason))
    for state in ("late", "ok"):
        slugs = [slug for slug, one, _reason in changed if one == state]
        if len(slugs) >= GROUP_AT:
            _tell_late_group(db, state, slugs)
            continue
        for slug, one, reason in changed:
            if one == state:
                _tell_late(db, slug, state, reason)
    return [slug for slug, _state, _reason in changed]


def _tell_late(db: Session, slug: str, state: str, reason: str) -> None:
    if state == "late":
        kind, title, body = notifications.RELAY_RUN_LATE, f"{slug} 실행 지연", reason
    else:
        kind, title = notifications.RELAY_RUN_RECOVERED, f"{slug} 실행 재개"
        body = (
            "지연되던 실행이 완료되었습니다. 결과는 파이프라인 상세의 실행 이력에서 "
            "확인하세요."
        )
    tell(
        db,
        kind=kind,
        title=title,
        body=body[:BODY_MAX],
        link=f"/relay/pipelines/{slug}",
        slugs=[slug],
    )


def _tell_late_group(db: Session, state: str, slugs: list[str]) -> None:
    listed = f"대상: {', '.join(slugs)}"
    if state == "late":
        kind, title = notifications.RELAY_RUN_LATE, f"실행 지연 — 파이프라인 {len(slugs)}개"
        body = (
            "실행 주기상 완료되었어야 할 실행이 여러 파이프라인에서 끝나지 않았습니다. "
            f"작업 워커와 실행 주기 타이머의 동작을 먼저 확인하세요.\n{listed}"
        )
        link = "/relay/pipelines?status=late"
    else:
        kind, title = (
            notifications.RELAY_RUN_RECOVERED,
            f"실행 재개 — 파이프라인 {len(slugs)}개",
        )
        body = f"지연되던 실행이 완료되었습니다.\n{listed}"
        link = "/relay/pipelines"
    tell(db, kind=kind, title=title, body=body[:BODY_MAX], link=link, slugs=slugs)


def _load_groups() -> dict[str, dict[str, Any]]:
    return {key: one for key, one in shared.read(GROUPS_FILE).items() if isinstance(one, dict)}


def _save_groups(groups: dict[str, dict[str, Any]]) -> None:
    try:
        shared.write(GROUPS_FILE, groups)
    except OSError as failure:  # `_remember` 와 같다 — 알림을 되돌리지 않는다
        log.warning("묶음 알림의 상태를 적지 못했습니다: %s", failure)


def _lock_groups(db: Session) -> None:
    """묶음은 한 파일에 있다 — 원천 시스템마다 따로 잠그면 두 워커가 서로의 묶음을 지운다."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"{LOCK}:systems"})


def _system(found: Described) -> str:
    return found.system or found.source


def _failing(catalog: list[Described], system: str, but: str = "") -> list[str]:
    """그 원천 시스템에서 지금 실행이 실패인 파이프라인. 돌지 않는 것은 세지 않는다 — 실패한 채
    사용을 종료하거나 회수한 파이프라인은 다시 성공할 일이 없어, 세면 묶음이 영영 풀리지
    않는다."""
    return [
        one.slug
        for one in catalog
        if _system(one) == system
        and one.slug != but
        and not services.resting(one)
        and _run_failed(one.slug)
    ]


def _run_failed(slug: str) -> bool:
    """그 파이프라인의 실행 갈래가 지금 실패인가 — 지난번 알린 상태(잠금 없이 읽기만)."""
    return (services.read_file(slug, FILE) or {}).get("run") == "failed"


def _grouped_run(db: Session, slug: str, state: str, job: Job) -> bool:
    """실행 갈래의 바뀜을 원천 시스템 묶음이 맡았으면 참 — 그때는 개별 알림을 보내지 않는다.
    묶음 알림은 묶인 파이프라인의 담당자를 모두 합친 사람들에게 간다.

    실패(`failed`)와 복구(`ok`)만 묶는다. 중단(`blocked`)은 파이프라인마다 사유가 달라 개별로
    알린다."""
    if state not in ("failed", "ok"):
        return False
    catalog = services.catalog(db)
    mine = next((one for one in catalog if one.slug == slug), None)
    if mine is None:
        return False
    system = _system(mine)
    _lock_groups(db)
    groups = _load_groups()
    failing = _failing(catalog, system, but=slug)
    if state == "failed" and not failing:
        # 묶음에 실패 중인 것이 남지 않았는데 풀리지 않았다(`watch_groups` 가 아직 안 봤다) —
        # 그대로 두면 새로 난 이 실패를 묶음이 삼킨다.
        groups.pop(system, None)
    group = groups.get(system)
    link = "/relay/pipelines?" + urlencode({"status": "failed", "q": system})
    if state == "failed":
        members = sorted({slug, *(group.get("slugs", []) if group else failing)})
        if len(members) < GROUP_AT:
            return False
        error = f"\n최근 오류({slug}): {job.error[:150]}" if job.error else ""
        kind = notifications.RELAY_RUN_FAILED
        title = f"{system} 실행 실패 — 파이프라인 {len(members)}개"
        body = (
            f"같은 원천 시스템의 파이프라인 {len(members)}개가 실행에 실패했습니다. 원천 "
            "시스템의 연결 상태를 먼저 확인하세요. 이후 이 시스템의 실패와 복구는 개별로 "
            "알리지 않고, 모두 복구되면 한 번 알립니다."
            f"\n대상: {', '.join(members)}{error}"
        )[:BODY_MAX]
        if group:
            # 나중에 묶인 파이프라인의 담당자는 묶음 알림을 받은 적이 없을 수 있다 — 그
            # 사람에게만 한 번 보낸다. 안 그러면 자기 파이프라인의 실패를 아무도 말해 주지
            # 않는다. 받은 사람을 적기 전에 만든 묶음은 시스템 관리자 전원이 받았다.
            heard = {str(one) for one in group.get("told") or notifications.system_admins(db)}
            told = [one for one in owners.recipients(db, [slug]) if str(one) not in heard]
            for user_id in told:
                notifications.notify(
                    db, user_id=user_id, kind=kind, title=title, body=body, link=link
                )
        else:
            heard = set()
            told = tell(db, kind=kind, title=title, body=body, link=link, slugs=members)
            group = groups[system] = {"at": datetime.now(UTC).isoformat()}
        group["slugs"] = members
        group["told"] = sorted(heard | {str(one) for one in told})
        _save_groups(groups)
        return True
    if not group:
        return False
    if not failing:  # 있으면 묶음을 유지한다 — 같은 시스템에 아직 실패 중인 파이프라인이 있다
        _tell_recovered(db, system, group, slug)
        del groups[system]
        _save_groups(groups)
    return True


def _tell_recovered(db: Session, system: str, group: dict[str, Any], *more: str) -> None:
    tell(
        db,
        kind=notifications.RELAY_RUN_RECOVERED,
        title=f"{system} 실행 복구 — 파이프라인 {len(group.get('slugs', []))}개",
        body="같은 원천 시스템에서 실패하던 파이프라인의 실행이 모두 복구되었습니다.",
        link="/relay/pipelines?" + urlencode({"q": system}),
        slugs=[*group.get("slugs", []), *more],
    )


def watch_groups(db: Session) -> list[str]:
    """일정 타이머가 부른다 — 마지막으로 실패하던 파이프라인을 **사용 종료하거나 회수해** 남은
    묶음을 푼다. 끝나는 작업이 없어 `_grouped_run` 은 알아채지 못하고, 「모두 복구되면 알린다」
    던 말이 지켜지지 않는다. 푼 원천 시스템을 돌려준다. **부르는 쪽이 커밋한다.**"""
    if not _load_groups():
        return []
    catalog = services.catalog(db)
    _lock_groups(db)
    groups = _load_groups()
    over = [system for system in groups if not _failing(catalog, system)]
    for system in over:
        _tell_recovered(db, system, groups.pop(system))
    if over:
        _save_groups(groups)
    return over


def _will_retry(db: Session, slug: str, job: Job) -> bool:
    """이 작업의 실패가 아직 결과가 아닌가 — 자동 재시도가 남아 있다."""
    if job.status != "failed":
        return False
    found = next((one for one in services.catalog(db) if one.slug == slug), None)
    return found is not None and services.next_retry(found, job) is not None


def after_job(db: Session, job: Job) -> None:
    """중계 작업이 끝난 뒤(`jobs.Kind.after`) — 갈래의 상태가 바뀌었으면 알린다."""
    slug = str((job.params or {}).get("slug") or "")
    if not slug or job.status not in ("done", "failed") or _will_retry(db, slug, job):
        return
    now: dict[str, str] = {}
    # 적용할 계획이 없어 아무 일도 안 한 적용은 실행 갈래를 바꾸지 않는다 — 실패한 실행 뒤에
    # 누른 「적용」 이 「실행 복구」 로 읽히면 안 된다(된 실행은 없다, 2026-11-06 개발 서버).
    result = job.result or {}
    idle = job.kind == services.APPLY_KIND and result.get("status") == "nothing"
    run_like = job.kind in (services.RUN_KIND, services.APPLY_KIND)
    if run_like and not (job.status == "done" and idle):
        now["run"] = _run_state(job)
    reconciled = _reconcile_state(job, slug)
    if reconciled:
        now["reconcile"] = reconciled
    now["plan"] = _plan_state(slug)
    seen = _seen(db, slug)
    missed = set(seen["unheard"])
    changed = {
        lane: state for lane, state in now.items() if seen.get(lane) != state or lane in missed
    }
    report = services.read_withheld(slug)
    held, told = _withheld_now(report), dict(seen["withheld"])
    grew = report is not None and _grew(held, told)
    if not grew:
        # 줄었으면 그 수부터 다시 센다. 조금 는 것은 알린 수를 그대로 두어 쌓이면 알린다.
        held = {place: min(rows, told[place]) for place, rows in held.items()}
    if not changed and held == told:
        return
    # 알리기 전에 지난 상태를 그대로 다시 적어 본다 — 못 적으면 작업마다 같은 알림이 간다.
    once = not _remember(slug, seen)
    if once and watch_folder(db):
        return  # 이 파이프라인만의 일이 아니다 — 그 알림 하나가 대신한다
    unheard = {lane for lane in missed if lane not in now}
    for lane, state in changed.items():
        said = _message(lane, state, slug, job)
        if said is None:
            continue
        kind, title, body = said
        if lane == "run" and _grouped_run(db, slug, state, job):
            continue  # 원천 시스템 묶음이 대신 알렸다
        heard = tell(
            db,
            kind=kind,
            title=title,
            body=body[:BODY_MAX] or None,
            link=f"/relay/pipelines/{slug}",
            skip=job.requested_by_id,
            slugs=[slug],
            once=once,
        )
        if state != GOOD[lane] and not heard and not webhook.configured():
            unheard.add(lane)
    # 이 작업이 「실행 중단」 을 알렸으면 그 본문에 같은 문장이 들어 있다.
    if grew and report is not None and changed.get("run") != "blocked":
        heard = _tell_withheld(db, slug, report, skip=job.requested_by_id, once=once)
        if not heard and not webhook.configured():
            held = told
    _remember(slug, {**seen, **now, "withheld": held, "unheard": sorted(unheard)})
