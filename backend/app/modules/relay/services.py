"""연결 지도 · 파이프라인 상세 — **정의에서 매번 계산한다. 손으로 그린 그림을 두지 않는다.**

재료는 셋이다: 정의 파일(`relay_core.describe` — 비밀 없이), 작업 폴더의 상태(`state.json`),
그리고 대상 SP 가 지금 하는 말(`/api/health` · 정의 · 코어 현황). 대상에 못 닿으면 그렇다고
그리고 나머지는 그대로 그린다 — 대상 하나가 꺼졌다고 지도 전체가 안 뜨면 원인을 볼 자리가
없어진다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import BACKEND_DIR, get_settings
from app.modules.accounts.models import User
from app.modules.jobs.models import Job
from app.modules.relay import consumers as consumer_names
from app.modules.relay import guard
from app.modules.relay import targets as target_status
from app.modules.relay.schemas import (
    LineageStep,
    MapEdge,
    MapNode,
    PipelineDetail,
    RelayJob,
    RelayMap,
    RetryOut,
    TrendOut,
    TrendRow,
    WithheldOut,
)
from app.shared import extensions
from app.shared.errors import AppError, NotFound, code
from relay_core import baseline, reconcile, schedule, withheld
from relay_core.describe import Described, describe, find
from relay_core.schedule import Reconcile
from relay_core.state import TREND, Workdir
from relay_core.submit import LANDED, apply_status

log = logging.getLogger(__name__)


def skipped(failed: list[str] | None, slug: str, step: str, caught: BaseException) -> None:
    """타이머의 한 바퀴에서 **파이프라인 하나의 문제로 나머지를 멈추지 않는다** — 그
    파이프라인만 건너뛰고 로그 · `failed` 에 남긴다(2026-12-13 점검: 상태 파일 하나가 깨지면
    모든 파이프라인의 실행 등록 · 지연 감시가 함께 멈췄다). 다음 틱에 다시 본다."""
    log.error("타이머 %s: %s 건너뜀", step, slug, exc_info=caught)
    if failed is not None:
        failed.append(f"{slug}({step}: {str(caught)[:200] or type(caught).__name__})")


#: 작업 종류 — `relay/jobs.py` 가 등록한다.
RUN_KIND = "relay_run"
APPLY_KIND = "relay_apply"
RECONCILE_KIND = "relay_reconcile"
RETRACT_KIND = "relay_retract"
#: 타이머의 자문 잠금 이름 — 이중화에서 한 대만 넣는다(`enqueue_due`).
DUE_LOCK = "datarelay:relay_due"

#: 대상에 묻는 시간 — 지도 한 장을 그리는 데 대상마다 이만큼까지.
PROBE_SECONDS = 3.0

STATUS_LABEL = {
    "ok": "정상",
    "pending": "적용 대기",
    "blocked": "중단",
    "late": "지연",
    "failed": "실패",
    "broken": "정의 오류",
    "never": "미실행",
    "draft": "초안(미사용)",
    "stopped": "회수 후 중지",
    "ended": "사용 종료",
}


def server_secrets() -> dict[str, str]:
    """운영자가 서버에 둔 비밀 — `backend/.env` 와 `RELAY_SECRETS_FILE`(뒤가 이긴다)."""
    merged: dict[str, str] = {}
    settings = get_settings()
    for path in (BACKEND_DIR / ".env", settings.relay_secrets_file):
        if path is not None and Path(path).is_file():
            merged.update({k: v for k, v in dotenv_values(path).items() if v is not None})
    return merged


def secrets_env() -> Mapping[str, str]:
    """`token_env` 를 풀 자리 — 프로세스 환경 변수 › **화면에서 넣은 비밀**(`secrets.py`) ›
    `RELAY_SECRETS_FILE` › `backend/.env`."""
    from app.modules.relay import secrets

    merged = server_secrets()
    merged.update(secrets.stored())
    merged.update(os.environ)
    return merged


def catalog(db: Session | None = None) -> list[Described]:
    """정의 전부 — 정의 파일과 **DB 의 정의 판**(`definitions`). 같은 slug 면 켜진 판이 파일을
    이긴다. 켜진 판이 없는 새 slug 는 초안으로 선다(돌지 않는다). 사용을 종료한 것도 파일을
    이긴다 — 사람이 멈춘 파이프라인을 서버에 남은 옛 정의 파일이 되살리면 안 된다. `db` 를
    주면 **켜진 레시피 판**으로 계보 · 타입을 다시 센다(실제로 도는 판)."""
    settings = get_settings()
    root = settings.relay_pipelines_dir
    files = [describe(path) for path in find(root)] if root.is_dir() else []
    found = list(files)
    if db is not None:
        from app.modules.relay import definitions, recipes

        by_file = {one.slug: one for one in files}
        for slug, row in definitions.current(db).items():
            file = by_file.get(slug)
            if row.status == "draft" and file is not None:
                continue  # 파일로 도는 파이프라인의 초안 — 켜기 전까지 파일이 돈다
            one = definitions.describe_row(row, file)
            found = [other for other in found if other.slug != slug] + [one]
        for one in found:
            recipe = recipes.active(db, one.slug)
            if recipe is not None:
                recipes.with_recipe(one, recipe.body, f"버전 {recipe.version}")
            elif one.recipe is None and one.origin != "파일" and not one.draft:
                one.problems.append("레시피가 없습니다. 레시피 버전을 작성하고 사용하세요.")
    roots = settings.relay_file_root_paths
    for one in found:
        if one.adapter_kind == "file" and not one.endpoint.startswith(guard.REMOTE):
            head = Path(re.split(r"[*?\[]", one.endpoint, maxsplit=1)[0] or ".").resolve()
            if not any(head == r or head.is_relative_to(r) for r in roots):
                one.problems.append(
                    f"파일 경로가 허용 폴더(RELAY_FILE_ROOTS) 밖에 있습니다: {one.endpoint}"
                )
        broken = state_problem(one.slug)
        if broken:
            one.problems.append(broken)
    return sorted(found, key=lambda one: one.slug)


def by_slug(slug: str, db: Session | None = None) -> Described:
    for one in catalog(db):
        if one.slug == slug:
            return one
    raise NotFound(code("RELAY", 1), f"파이프라인이 없습니다: {slug}")


def _read(file: Path) -> tuple[dict[str, Any] | None, str]:
    """작업 폴더의 JSON 하나 — (내용, 읽지 못한 까닭). 없으면 둘 다 비어 있다.

    깨진 파일에 예외를 내지 않는다 — 지도 · 일일 요약 · 원천 묶음 알림은 파이프라인을 모두
    훑는다. 한 파이프라인의 파일 때문에 나머지까지 안 보이면 안 된다."""
    if not file.is_file():
        return None, ""
    try:
        body = json.loads(file.read_text(encoding="utf-8"))
        if not isinstance(body, dict):
            raise ValueError("JSON 객체가 아닙니다")
    except (OSError, ValueError) as failure:
        log.warning("작업 폴더의 파일을 읽지 못했습니다: %s (%s)", file, failure)
        return None, str(failure)
    return body, ""


def read_state(slug: str) -> dict[str, Any] | None:
    """작업 폴더의 상태 — 읽기만 한다(폴더를 만들지 않는다). 깨졌으면 None 이고, 그 까닭은
    `catalog` 가 정의 오류로 적는다."""
    return _read(get_settings().relay_work_dir / slug / "state.json")[0]


def state_of(found: Described) -> dict[str, Any] | None:
    """화면 · 타이머가 볼 상태 — **정의의 대상을 바꿨으면 기준 출력과 대기 계획은 없는
    것이다.** 옛 대상의 것이고, 다음 실행이 버린다(`baseline.rebase`). 그대로 보이면 [적용]이
    새 대상에 없는 계획을 가리킨다."""
    state = read_state(found.slug)
    if not baseline.moved(state, found.target_server):
        return state
    return {**(state or {}), "applied_run": None, "applied_at": None, "pending": None}


def state_problem(slug: str) -> str:
    """상태 파일이 깨졌으면 할 일까지 — 워터마크 · 기준 출력 · 대기 계획이 여기 있어, 없는
    셈 치고 돌면 대상의 것을 처음 보내는 것처럼 다시 보낸다."""
    file = get_settings().relay_work_dir / slug / "state.json"
    broken = _read(file)[1]
    if not broken:
        return ""
    return (
        f"작업 폴더의 상태 파일을 읽을 수 없습니다({file}): {broken}. 백업에서 이 파일을 "
        "복구하세요."
    )


#: 화면을 열 때 대상에 「적용됐나」 를 묻는 사이 — 같은 파이프라인은 이만큼(초)에 한 번.
SETTLE_EVERY = 30.0
_asked: dict[str, float] = {}
_down: dict[str, float] = {}


def job_status(server: str, token: str, plan: dict[str, Any]) -> str | None:
    """계획 작업의 응답으로 적용 상태를 읽는다(`relay_core.submit.apply_status`) — 옛 SP 는
    적용 작업을 한 번 더 묻는다."""

    def child(job_id: str) -> dict[str, Any] | None:
        status, answer = probe_http(server, token, f"/api/jobs/{job_id}")
        return answer if status == 200 and isinstance(answer, dict) else None

    return apply_status(plan, child)


class _Applied:
    """`runner.settle_pending` 에 넘길 답 — 이미 대상에 물어 적용된 것을 안다."""

    def landed(self, job_id: str) -> bool:
        return True


def settle_seen(db: Session, found: Described, env: Mapping[str, str] | None = None) -> str:
    """**SP 화면에서 적용한 계획을 화면을 열 때 알아챈다** — 지도 · 상세 · 추적이 부른다.

    대기 계획이 있으면 대상의 작업(`/api/jobs/<id>`)에 그 계획의 적용이 **끝나 들어갔나** 묻고
    (`job_status` — 대기 · 실행 중인 적용은 아직이다), 그러면 실행 · 대조가 하는 것과 같이
    기준으로 올린다(`runner.settle_pending`). 그렇지 않으면
    다음 실행 · 대조까지 지도가 「적용 대기」 · 추적이 「아직 적용한 것이 없습니다」 로 남았다
    (2026-11-18). 묻는 것은 짧게(`PROBE_SECONDS`) · 같은 파이프라인은 `SETTLE_EVERY` 초에
    한 번 · 닿지 않은 대상은 그만큼 건너뛴다. 실행 · 적용 · 대조가 대기 중이거나 도는 중이면
    그쪽이 스스로 본다 — 상태 파일을 둘이 쓰지 않게."""
    import time

    from relay_core import runner

    state = state_of(found) or {}
    pending = state.get("pending") or {}
    job_id = str(pending.get("job_id") or "")
    # 사용을 종료한 것도 본다 — 남겨 둔 계획을 SP 화면에서 적용했을 수 있다. 그러면 그 타입을
    # 이어받은 파이프라인의 기준이 대상과 다르다(`overlap.elsewhere`).
    if (found.draft and not found.ended) or not job_id or not found.target_server:
        return ""
    now = time.monotonic()
    if now - _asked.get(found.slug, -SETTLE_EVERY) < SETTLE_EVERY:
        return ""
    if now - _down.get(found.target_server, -SETTLE_EVERY) < SETTLE_EVERY:
        return ""
    _asked[found.slug] = now
    if any(
        one.status in ("queued", "running") for one in recent_jobs(db, found.slug, limit=3)
    ):
        return ""
    token = (env or secrets_env()).get(found.target_token_env, "")
    if not token:
        return ""
    status, answer = probe_http(found.target_server, token, f"/api/jobs/{job_id}")
    if status == 0:
        _down[found.target_server] = now
        return ""
    if status != 200 or not isinstance(answer, dict):
        return ""
    if job_status(found.target_server, token, answer) != LANDED:
        return ""  # 적용 전 · 적용 중(실패할 수 있다) · 모름 — 다음에 다시 묻는다
    work = Workdir(get_settings().relay_work_dir, found.slug)
    fresh = work.load_state()
    if fresh.pending is None or fresh.pending.job_id != job_id:
        return ""  # 그 사이 실행이 바꿨다
    baseline.rebase(work, fresh, found.target_server)  # 어느 대상의 것인지 적는다
    note = runner.settle_pending(work, fresh, _Applied())  # type: ignore[arg-type]
    if note:
        fresh.history.append({"at": datetime.now(UTC).isoformat(), "event": "seen_applied"})
        work.save_state(fresh)
    return note


def settle_all(db: Session, failed: list[str] | None = None) -> list[str]:
    """**적용 대기 계획을 대상에서 적용했나 확인한다** — 5분 타이머(`scripts/relay_due.py`)가
    부른다. 적용된 계획의 slug 를 돌려준다.

    지도 · 홈은 파이프라인이 많아지면 적용 대기 계획마다 대상에 묻는 일만으로 느려진다
    (2026-11-24). 그래서 목록을 그리는 화면은 묻지 않고 이 타이머의 결과를 읽는다. 파이프라인
    하나를 보는 상세 · 출처 조회는 지금처럼 그 자리에서 묻는다."""
    env = secrets_env()
    settled: list[str] = []
    for found in catalog(db):
        if found.draft and not found.ended:
            continue
        try:
            if settle_seen(db, found, env):
                settled.append(found.slug)
        except Exception as caught:  # 하나의 문제로 나머지를 멈추지 않는다
            db.rollback()  # 읽기만 했다 — 실패한 질의가 세션을 막지 않게
            skipped(failed, found.slug, "적용 확인", caught)
    return settled


def target_version(server: str) -> str:
    """대상 SP 의 판(`/api/health` 의 `version` — `v0.4.101`). 못 닿으면 빈 글."""
    if not server:
        return ""
    status_code, health = probe_http(server, "", "/api/health")
    if status_code != 200 or not isinstance(health, dict):
        return ""
    return str(health.get("version") or "")


def retracted_count(slug: str) -> int:
    """거둔 적이 있는 식별자의 수(`relay_core.retract.LEDGER`) — 화면이 「앞서 걷어낸 것」 을
    낼지 정한다. 읽기만 한다."""
    from relay_core import retract

    file = get_settings().relay_work_dir / slug / retract.LEDGER
    if not file.is_file():
        return 0
    body = json.loads(file.read_text(encoding="utf-8"))
    return sum(len(keys) for keys in body.values() if isinstance(keys, list))


def read_file(slug: str, name: str) -> dict[str, Any] | None:
    """작업 폴더의 파일 하나 — 없거나 깨졌으면 None. 읽기만 한다."""
    return _read(get_settings().relay_work_dir / slug / name)[0]


def read_report(slug: str) -> dict[str, Any] | None:
    """마지막 대조의 보고서(`reconcile.json`) — 없으면 None. 읽기만 한다."""
    return read_file(slug, reconcile.REPORT)


def read_withheld(slug: str) -> dict[str, Any] | None:
    """전송 보류의 보고(`withheld.json`) — 마지막 실행이 보내지 않은 것이 없으면 None. 읽기만
    한다.

    「마지막 적용 때의 건수」 는 **지금의 기준 출력**에서 읽는다 — 보고에 적힌 것은 실행한
    때의 것이라, 그 계획을 적용한 뒤에도 다음 실행까지 「늘었다」 고 말한다."""
    folder = get_settings().relay_work_dir / slug
    body = _read(folder / withheld.FILE)[0]
    if not body or not body.get("count"):
        return None
    applied = (read_state(slug) or {}).get("applied_run")
    return {**body, "before": withheld.count_in(folder / str(applied) if applied else None)}


def trend(slug: str, limit: int) -> TrendOut:
    """실행 추이(`trend.json`) — 끝의 `limit` 줄. 읽기만 한다(폴더를 만들지 않는다)."""
    file = get_settings().relay_work_dir / slug / TREND
    raw = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else []
    rows = [one for one in raw if isinstance(one, dict)] if isinstance(raw, list) else []
    return TrendOut(
        rows=[TrendRow.model_validate(one) for one in rows[-limit:]], total=len(rows)
    )


def reconcile_status(report: dict[str, Any] | None) -> str | None:
    """마지막 대조 — `same`(대상과 같음) · `drift`(어긋남) · `problem`(대조 못 함), 안 했으면
    None."""
    if not report:
        return None
    if report.get("problems"):
        return "problem"
    return "drift" if int(report.get("drift") or 0) else "same"


def recent_jobs(
    db: Session,
    slug: str,
    limit: int = 10,
    kinds: tuple[str, ...] = (RUN_KIND, APPLY_KIND, RECONCILE_KIND, RETRACT_KIND),
) -> list[Job]:
    rows = db.scalars(
        select(Job)
        .where(Job.kind.in_(kinds), Job.params["slug"].as_string() == slug)
        .order_by(Job.created_at.desc())
        .limit(limit)
    ).all()
    return list(rows)


def unused(found: Described) -> str:
    """사용 중인 정의가 없는 파이프라인(`Described.draft`)에 무엇을 시켰을 때의 말."""
    if found.ended:
        return (
            f"{found.slug}은 사용을 종료한 파이프라인입니다. 정의 버전을 다시 사용해야 "
            "실행됩니다."
        )
    return f"{found.slug}의 정의가 아직 초안입니다. 정의 버전을 사용해야 실행됩니다."


def resting(found: Described) -> bool:
    """돌 차례가 없다 — 초안 · 사용 종료 · 정의 오류 · 회수 후 중지. 실행이 없는 것이 이상이
    아니고, 앞의 실패가 이어지는 것도 아니다."""
    return (
        found.draft
        or bool(found.problems)
        or bool((read_state(found.slug) or {}).get("stopped"))
    )


def status_of(
    found: Described, state: dict[str, Any] | None, last_job: Job | None, late: str = ""
) -> str:
    """`late` 는 `lateness` 의 까닭 — 있으면 정상 · 적용 대기 · 실행 전 대신 「늦음」 이다(실패
    · 멈춤은 그대로 — 그쪽이 할 일을 말한다)."""
    if found.ended:
        return "ended"
    if found.draft:
        return "draft"
    if found.problems:
        return "broken"
    # 대조는 실행 상태가 아니다 — 멈춘 실행 뒤에 대조가 돌아도 「멈춤」 은 그대로다.
    history = [
        one for one in (state or {}).get("history") or [] if one.get("event") != "reconciled"
    ]
    last_event = history[-1] if history else {}
    if last_job is not None and last_job.status == "failed":
        finished = (last_job.finished_at or last_job.created_at).isoformat()
        if not last_event or str(last_event.get("at", "")) < finished:
            return "failed"
    if state is None:
        return "late" if late else "never"
    # 보낸 것을 걷어내고 멈췄다(`relay_core.retract`) — 걷어내기 계획이 대기 중이면
    # 「적용 대기」.
    if state.get("stopped") and not state.get("pending"):
        return "stopped"
    # 받기 점검이 멈췄다 — 대기 계획이 있어도(앞 실행의 것) 새 원천은 사람을 기다린다.
    if state.get("held"):
        return "blocked"
    pending = state.get("pending")
    if pending and not pending.get("ok"):
        return "blocked"
    if not pending and last_event.get("event") == "blocked":
        return "blocked"
    if late:
        return "late"
    return "pending" if pending else "ok"


def lateness(db: Session, found: Described, now: datetime | None = None) -> str:
    """일정대로라면 끝났어야 할 실행이 끝나지 않았나 — 까닭 한 줄, 아니면 빈 글
    (`relay_core.schedule.late`, `RELAY_LATE_MINUTES`). 일정이 없거나 초안 · 정의 오류면 빈
    글이다(돌 차례가 없다)."""
    from relay_core.schedule import late

    minutes = get_settings().relay_late_minutes
    if not found.schedule or not minutes or resting(found):
        return ""
    moment = now or datetime.now().astimezone()
    jobs = recent_jobs(db, found.slug, limit=20, kinds=(RUN_KIND,))
    finished = next(
        (one for one in jobs if one.status in ("done", "failed", "cancelled")), None
    )
    waiting = [one.created_at for one in jobs if one.status in ("queued", "running")]
    return late(
        found.schedule,
        last=finished.created_at.astimezone(moment.tzinfo) if finished else None,
        waiting=min(waiting).astimezone(moment.tzinfo) if waiting else None,
        now=moment,
        grace=timedelta(minutes=minutes),
    )


def next_retry(
    found: Described, last: Job | None, tz: tzinfo | None = None
) -> schedule.Retry | None:
    """`last`(그 파이프라인의 마지막 실행, 또는 마지막 대조)가 실패했으면 다음 **자동
    재시도**(`RELAY_RETRY_MINUTES`) — 더 할 것이 없으면 None.

    타이머가 넣은 것만 — 사람 · MCP 가 시킨 작업은 그 사람이 결과를 봤다. 중단(`blocked`)과
    취소는 실패가 아니다: 다시 돌려 풀리지 않고 사람이 볼 일이다."""
    params = (last.params if last is not None else None) or {}
    if last is None or last.status != "failed" or params.get("by") != "timer":
        return None
    if resting(found):
        return None
    next_at = None
    if last.kind == RUN_KIND:
        if not found.schedule:
            return None
        next_at = schedule.next_slot(found.schedule, last.created_at.astimezone(tz))
    elif last.kind != RECONCILE_KIND or reconcile_rule(found) is None:
        return None
    return schedule.retry(
        get_settings().relay_retry_delays,
        number=int(params.get("retry") or 0),
        ended=(last.finished_at or last.created_at).astimezone(tz),
        next_at=next_at,
    )


def follows(found: Described) -> bool:
    """타이머가 후속 실행(`follow_turn`)을 넣는 파이프라인인가 — 일정이 있는 것만. 사람만
    돌리는 파이프라인을 타이머가 스스로 돌리지 않는다."""
    return bool(found.schedule) and get_settings().relay_follow_max > 0


def follow_turn(
    found: Described, last: Job | None, listed: list[Described], moment: datetime
) -> int | None:
    """**후속 실행**을 넣을 차례면 몇 번째인지, 아니면 None — `listed` 는 정의 전부(`catalog`).

    마지막 실행이 대상에 없는 객체를 가리켜 보내지 못한 것이 있고(`withheld.awaiting`), 그
    실행이 시작한 뒤에 같은 대상의 다른 파이프라인이 계획을 적용했을 때다. 과제와 모델을 따로
    보내면 늘 있는 일이다: 새 과제의 계획을 사람이 아침에 적용하면, 새벽에 돈 모델의 그 행은
    다음 날 새벽까지 기다렸다(2026-12-23 분석).

    **파이프라인의 순서를 적어 두게 하지 않는다.** 무엇을 기다리는지는 대상의 답이 말한다.
    순서를 적으면 앞의 계획이 사람의 적용을 기다리는 동안 뒤의 파이프라인이 통째로 멈춘다 —
    문제가 있는 행만 빼고 나머지는 보낸다는 규칙과 반대다.

    서로를 가리키는 둘이 번갈아 도는 것은 `RELAY_FOLLOW_MAX` 가 막는다 — 일정대로 돈 실행
    하나마다 그만큼까지다."""
    if last is None or last.status != "done" or not follows(found):
        return None
    if not found.schedule or not schedule.on_day(found.schedule, moment):
        return None  # 고른 요일이 아니면 원천을 부르지 않는다
    number = int((last.params or {}).get("follow") or 0)
    if number >= get_settings().relay_follow_max:
        return None
    if (read_state(found.slug) or {}).get("held"):
        return None  # 수신 검증이 멈췄다 — 보류 보고는 그 앞의 실행 것이다
    if not withheld.awaiting(read_withheld(found.slug)):
        return None
    # 상태에는 초까지만 적힌다.
    since = (last.started_at or last.created_at).replace(microsecond=0)
    for one in listed:
        if one.slug == found.slug or one.target_key != found.target_key:
            continue
        applied = (state_of(one) or {}).get("applied_at")
        if applied and datetime.fromisoformat(str(applied)) >= since:
            return number + 1
    return None


def retry_of(found: Described, last: Job | None) -> dict[str, Any] | None:
    """화면 · 요약에 싣는 자동 재시도 — `{"number", "of", "at"}`. 없으면 None."""
    again = next_retry(found, last)
    if again is None:
        return None
    return {"number": again.number, "of": again.of, "at": again.at.isoformat()}


def _last_counts(state: dict[str, Any] | None) -> dict[str, Any]:
    for one in reversed((state or {}).get("history") or []):
        if one.get("counts"):
            return dict(one["counts"])
    return {}


def _sends(counts: dict[str, Any], type_slug: str | None = None) -> int:
    total = 0
    for group in counts.values():
        for slug, one in group.items():
            if type_slug is None or slug == type_slug:
                total += int(one.get("created", 0)) + int(one.get("changed", 0))
                total += int(one.get("gone", 0))
    return total


def probe_http(server: str, token: str, path: str) -> tuple[int, Any]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        answer = httpx.get(f"{server}{path}", headers=headers, timeout=PROBE_SECONDS)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        # 주소의 모양이 틀렸거나 토큰에 헤더로 보낼 수 없는 글자가 있다(붙여 넣다 섞인 보이지
        # 않는 공백) — 그 대상에 연결되지 않는 것이지, 대상을 모두 묻는 타이머가 멈출 일이
        # 아니다.
        return 0, None
    try:
        return answer.status_code, answer.json()
    except ValueError:
        return answer.status_code, None


def _node_id(kind: str, *parts: str) -> str:
    return f"{kind}:" + hashlib.sha1("|".join(parts).encode()).hexdigest()[:10]


def build_map(db: Session, *, probe: bool = False) -> RelayMap:
    """연결 지도 — `probe` 면 대상 상태를 저장값 대신 지금 조회한다([대상 다시 조회])."""
    env = secrets_env()
    nodes: dict[str, MapNode] = {}
    edges: list[MapEdge] = []
    problems: list[str] = []
    targets: dict[str, tuple[str, str]] = {}
    drafted: set[str] = set()

    from app.modules.relay import owners

    listed = catalog(db)
    owned = owners.names(db)
    for found in listed:
        # SP 화면에서 적용한 계획의 확인은 5분 타이머가 한다(`settle_all`) — 지도를 열 때마다
        # 적용 대기 계획마다 대상에 묻지 않는다. [대상 다시 조회](`probe`)는 지금 묻는다.
        if probe:
            settle_seen(db, found, env)
        state = state_of(found)
        jobs = recent_jobs(db, found.slug, limit=1, kinds=(RUN_KIND, APPLY_KIND))
        late = lateness(db, found)
        status = status_of(found, state, jobs[0] if jobs else None, late)
        counts = _last_counts(state)
        report = read_report(found.slug) or {}
        held_back = read_withheld(found.slug) or {}
        system = _node_id("system", found.system or found.source)
        nodes.setdefault(
            system, MapNode(id=system, kind="system", label=found.system, sub=found.source)
        )
        endpoint = _node_id("endpoint", found.endpoint)
        nodes.setdefault(
            endpoint,
            MapNode(
                id=endpoint, kind="endpoint", label=found.endpoint_label, sub=found.endpoint
            ),
        )
        pending = (state or {}).get("pending") or {}
        last = jobs[0] if jobs else None
        pipeline = f"pipeline:{found.slug}"
        nodes[pipeline] = MapNode(
            id=pipeline,
            kind="pipeline",
            label=found.slug,
            sub=f"source {found.source} · {found.adapter_kind} · {found.schedule_label}",
            status=status,
            status_label=STATUS_LABEL[status],
            link=f"/relay/pipelines/{found.slug}",
            detail={
                "applied_at": (state or {}).get("applied_at"),
                "watermark": (state or {}).get("watermark"),
                "pending_job": pending.get("job_id"),
                "pending_link": (
                    f"{found.target_server}/jobs?job={pending['job_id']}"
                    if pending.get("job_id")
                    else ""
                ),
                "problems": found.problems,
                "counts": counts,
                "schedule": found.schedule_label,
                "drift": int(report.get("drift") or 0),
                "reconcile_status": reconcile_status(report),
                "reconciled_at": report.get("at"),
                # 전송 보류 건수 · 그 가운데 마지막 적용 이후 늘어난 것(확인 필요의 기준).
                "withheld": int(held_back.get("count") or 0),
                "withheld_new": withheld.growth(held_back),
                "late": late,
                "held": list(((state or {}).get("held") or {}).get("reasons") or []),
                # 마지막 실행 · 적용 작업 — 목록의 '마지막 실행' 열과 요약의 실패 사유.
                "last_job_at": (
                    (last.finished_at or last.created_at).isoformat() if last else None
                ),
                "last_error": (
                    (last.error or "")[:200] if last and last.status == "failed" else ""
                ),
                # 실패한 실행의 자동 재시도 — 예정된 것과, 마지막 작업이 몇 번째 재시도였나.
                "retry": retry_of(found, last),
                "retried": int(((last.params if last else None) or {}).get("retry") or 0),
                "owners": owned.get(found.slug, []),
            },
        )
        edges.append(MapEdge(source=system, target=endpoint))
        edges.append(MapEdge(source=endpoint, target=pipeline, status=status))
        if not found.target_server:
            continue
        target = _node_id("target", found.target_key)
        if not found.draft:  # 초안의 대상 · 토큰은 묻지 않는다 — 사람이 아직 안 본 주소다
            token = env.get(found.target_token_env, "")
            targets.setdefault(target, (found.target_server, token))
        elif not found.ended:
            drafted.add(target)
        nodes.setdefault(
            target,
            MapNode(
                id=target,
                kind="target",
                label=found.target_name or found.target_server,
                sub=found.target_server,
            ),
        )
        edges.append(
            MapEdge(source=pipeline, target=target, weight=_sends(counts), status=status)
        )
        for type_slug in found.types:
            type_node = _node_id("type", found.target_key, type_slug)
            nodes.setdefault(
                type_node,
                MapNode(id=type_node, kind="type", label=type_slug, sub=found.target_name),
            )
            edges.append(
                MapEdge(source=target, target=type_node, weight=_sends(counts, type_slug))
            )

    for one in nodes.values():
        if one.kind == "target" and one.id not in targets:
            one.status, one.status_label = (
                ("draft", "미확인(초안)")
                if one.id in drafted
                else ("ended", "미확인(사용 종료)")
            )
    # 대상이 지금 하는 말 — 판 · slug(엉뚱한 곳에 붙지 않았나) · 그 너머(코어 현황의 수신자).
    # 대상의 상태는 타이머가 조회해 둔 값을 읽는다(`targets.py`) — 없거나 오래된 대상만 지금
    # 조회한다.
    checked = target_status.current(dict(targets.values()), probe_http, force=probe)
    # 후속 수신처의 표시 이름 — 화면에서 붙인 것(`consumers.py`). 대상 SP 의 토큰
    # 이름은 그대로다.
    renamed = consumer_names.stored()
    for target_id, (server, _token) in targets.items():
        node = nodes[target_id]
        entry = checked.get(server) or {}
        node.detail = {"server": server, "checked_at": entry.get("checked_at")}
        if not entry.get("reachable"):
            node.status, node.status_label = "unreachable", "연결 불가"
            problems.append(f"{node.label}({server})에 연결할 수 없습니다.")
            continue
        node.status, node.status_label = "ok", "연결됨"
        node.sub = f"{entry.get('slug') or ''} · {entry.get('version') or ''}"
        node.detail.update(
            slug=entry.get("slug"), version=entry.get("version"), app=entry.get("app")
        )
        for consumer in entry.get("consumers") or []:
            name = str(consumer.get("name") or "")
            if not name or name.startswith("datarelay"):
                continue  # 자기 자신(relay 의 토큰)은 「그 너머」 가 아니다
            # 토큰마다 한 칸 — 이름이 같은 두 토큰도 따로 선다(id 를 모르는 옛 저장값은
            # 이름으로).
            token_id = str(consumer.get("id") or "")
            shown = (renamed.get(server) or {}).get(token_id, "") if token_id else ""
            pulled = f"마지막 수신 {str(consumer.get('last_used_at') or '-')[:16]}"
            downstream = _node_id("downstream", server, token_id or name)
            nodes.setdefault(
                downstream,
                MapNode(
                    id=downstream,
                    kind="downstream",
                    label=shown or name,
                    sub=f"토큰 '{name}' · {pulled}" if shown else pulled,
                    detail={
                        "owner": consumer.get("owner"),
                        "server": server,
                        "token_id": token_id,
                        "token_name": name,
                    },
                ),
            )
            edges.append(MapEdge(source=target_id, target=downstream))

    from app.modules.relay import overlap, pulse

    stuck = pulse.problems()
    return RelayMap(
        generated_at=datetime.now(UTC).isoformat(),
        nodes=list(nodes.values()),
        edges=edges,
        # 타이머가 멈췄으면 그것부터 — 지도의 상태가 모두 그때 그대로다.
        problems=[
            *(stuck if stuck and pulse.needed(db, listed) else []),
            *problems,
            *overlap.standing(listed),
        ],
    )


def target_schema(
    found: Described, env: Mapping[str, str], db: Session | None = None
) -> tuple[dict[str, dict[str, Any]], str]:
    """대상 SP 의 정의 — `{타입: {칸: 정의}}`. 못 읽으면 빈 것과 까닭."""
    model, note = target_model(found, env, db)
    return {slug: one["properties"] for slug, one in model["types"].items()}, note


def target_model(
    found: Described, env: Mapping[str, str], db: Session | None = None
) -> tuple[dict[str, Any], str]:
    """대상 SP 의 정의 전부 — `{"types": {slug: {"label", "managed_by", "nav_group_slug",
    "properties"}}, "relations": [관계 종류], "groups": [사이드바 묶음]}`. 못 읽으면 빈 것과
    까닭. 초안이면 울타리(`guard.check_target`)를 먼저 지난다 — 사람이 아직 안 본 주소 ·
    토큰이다."""
    empty: dict[str, Any] = {"types": {}, "relations": [], "groups": []}
    if found.draft:
        try:
            guard.check_target(
                {"server": found.target_server, "token_env": found.target_token_env},
                guard.fence(catalog(db)),
            )
        except AppError as failure:
            return empty, f"초안의 대상은 조회하지 않았습니다. {failure.message}"
    token = env.get(found.target_token_env, "")
    if not token:
        return (
            empty,
            f"대상 토큰({found.target_token_env})을 읽을 수 없어 대상의 정의와 비교하지 "
            "않았습니다.",
        )
    status_code, schema = probe_http(found.target_server, token, "/api/ontology/schema")
    if status_code != 200 or not isinstance(schema, dict):
        return empty, f"대상의 정의를 조회할 수 없습니다({status_code or '연결 불가'})."
    types: dict[str, Any] = {}
    for one in schema.get("types") or []:
        types[str(one.get("slug"))] = {
            "label": str(one.get("label") or ""),
            "managed_by": str(one.get("managed_by") or ""),
            "nav_group_slug": str(one.get("nav_group_slug") or ""),
            "properties": {str(p.get("key")): p for p in one.get("properties") or []},
        }
    relations = [one for one in schema.get("relation_types") or [] if isinstance(one, dict)]
    # 사이드바 묶음 — 새 타입을 어느 묶음에 둘지 고르는 재료(`typedraft.suggest_group`).
    groups = [
        {
            k: one.get(k)
            for k in ("slug", "label", "icon", "audience", "parent_slug", "sort_order")
            if k in one
        }
        for one in schema.get("groups") or []
        if isinstance(one, dict) and one.get("slug") and one.get("is_active", True)
    ]
    return {"types": types, "relations": relations, "groups": groups}, ""


def detail(db: Session, slug: str) -> PipelineDetail:
    found = by_slug(slug, db)
    settle_seen(db, found)
    state = state_of(found)
    jobs = recent_jobs(db, slug)
    runs = [one for one in jobs if one.kind in (RUN_KIND, APPLY_KIND)]
    late = lateness(db, found)
    status = status_of(found, state, runs[0] if runs else None, late)
    schema, note = target_schema(found, secrets_env(), db) if found.target_server else ({}, "")
    steps: list[LineageStep] = []
    for one in found.lineage:
        props = schema.get(one.target_type)
        prop = (props or {}).get(one.target_field)
        fixed = one.target_field in ("key", "label") or one.target_field.startswith("→")
        steps.append(
            LineageStep(
                target_type=one.target_type,
                target_field=one.target_field,
                target_label=str((prop or {}).get("label") or ""),
                target_data_type=str((prop or {}).get("data_type") or ""),
                target_missing=bool(schema) and not fixed and prop is None,
                columns=one.columns,
                source_paths=one.source_paths,
                transform=one.transform,
            )
        )
    safe_state = {
        key: value
        for key, value in (state or {}).items()
        if key
        in (
            "watermark",
            "applied_run",
            "applied_at",
            "pending",
            "incrementals",
            "held",
            "stopped",
        )
    }
    report = read_report(slug)
    if report is not None:
        report = reconcile.Report.from_json(report).to_json(sample=reconcile.SAMPLE)
    version = target_version(found.target_server) if not found.draft else ""
    held_back = read_withheld(slug)
    again = retry_of(found, runs[0] if runs else None)
    from app.modules.relay import overlap, owners
    from relay_core import retract

    shared = (
        overlap.others(slug, found.target_server, found.types, catalog(db), settled=False)
        if not found.draft
        else []
    )

    return PipelineDetail(
        slug=found.slug,
        system=found.system,
        source=found.source,
        adapter_kind=found.adapter_kind,
        endpoint=found.endpoint,
        endpoint_label=found.endpoint_label,
        target_name=found.target_name,
        target_server=found.target_server,
        target_token_env=found.target_token_env,
        definition_path=str(found.path),
        recipe_path=str(found.recipe or ""),
        types=found.types,
        relations=found.relations,
        status=status,
        status_label=STATUS_LABEL[status],
        problems=found.problems,
        lineage=steps,
        state=safe_state,
        history=list(reversed((state or {}).get("history") or []))[:50],
        jobs=[
            RelayJob(
                id=str(job.id),
                kind=job.kind,
                status=job.status,
                created_at=job.created_at.isoformat(),
                finished_at=job.finished_at.isoformat() if job.finished_at else None,
                summary=str((job.result or {}).get("summary") or ""),
                error=job.error,
                retry=int((job.params or {}).get("retry") or 0),
                follow=int((job.params or {}).get("follow") or 0),
            )
            for job in jobs
        ],
        target_schema_note=note,
        recipe_label=found.recipe_label,
        schedule_label=found.schedule_label,
        definition_label=found.origin,
        auto_apply_label=found.auto_apply_label,
        intake_label=found.intake_label,
        late=late,
        retry=RetryOut.model_validate(again) if again else None,
        draft=found.draft and not found.ended,
        ended=found.ended,
        owners=owners.listing(db, slug),
        overlaps=[one.sentence() for one in shared],
        withheld=(
            WithheldOut.model_validate(
                {
                    **held_back,
                    "awaiting": withheld.awaiting(held_back),
                    "follows": follows(found),
                }
            )
            if held_back
            else None
        ),
        reconcile=report,
        reconcile_label=reconcile_label(found),
        target_version=version,
        target_deletes=retract.supports_delete(version),
        retracted=retracted_count(slug),
    )


def trace_value(db: Session, slug: str, type_slug: str, key: str) -> dict[str, Any]:
    """거꾸로 보기 — `relay_core.trace`. 기준 실행의 레시피 사본이 없을 때만 지금 레시피(사용
    중인 판, 없으면 정의 파일의 것)로 읽는다. **읽기만 한다** — 작업 폴더를 새로 만들지
    않는다."""
    from app.modules.relay import recipes
    from relay_core.trace import TraceError, trace

    found = by_slug(slug, db)
    if not (get_settings().relay_work_dir / slug).is_dir():
        raise NotFound(
            code("RELAY", 19),
            f"{slug}은 아직 원천 데이터를 수신하지 않았습니다. 먼저 실행하세요.",
        )
    settle_seen(db, found)
    active = recipes.active(db, slug)
    now: dict[str, Any] | Path | None = active.body if active is not None else found.recipe
    try:
        work = Workdir(get_settings().relay_work_dir, slug)
        got = trace(work, now, type_slug, key, server=found.target_server)
    except TraceError as failure:
        raise NotFound(code("RELAY", 19), str(failure)) from failure
    return got.to_json()


def reconcile_rule(found: Described) -> Reconcile | None:
    """그 파이프라인의 대조 일정 — 정의의 `reconcile` 에 서버의 기본(`RELAY_RECONCILE_DAYS` ·
    `RELAY_RECONCILE_AT`)을 채운다. 타이머가 대조하지 않으면 None."""
    settings = get_settings()
    return schedule.reconcile_rule(
        found.reconcile, days=settings.relay_reconcile_days, at=settings.relay_reconcile_at
    )


def reconcile_label(found: Described) -> str:
    return schedule.reconcile_label(reconcile_rule(found))


def maintenance(db: Session, viewer: User) -> list[extensions.MaintenanceItem]:
    """**적용을 기다리는 계획 · 멈춘 · 실패한 파이프라인**을 홈이 말한다 — 지도를 안 열어도."""
    if not viewer.is_system_admin:
        return []
    counts = {
        "pending": 0,
        "blocked": 0,
        "late": 0,
        "failed": 0,
        "broken": 0,
        "drift": 0,
        "withheld": 0,
        "stopped": 0,
    }
    # 적용 확인은 타이머가 한다(`settle_all`) — 홈을 열 때마다 대상에 묻지 않는다.
    listed = catalog(db)
    for found in listed:
        jobs = recent_jobs(db, found.slug, limit=1, kinds=(RUN_KIND, APPLY_KIND))
        late = lateness(db, found)
        status = status_of(found, state_of(found), jobs[0] if jobs else None, late)
        if status in counts:
            counts[status] += 1
        if not found.draft and reconcile_status(read_report(found.slug)) in (
            "drift",
            "problem",
        ):
            counts["drift"] += 1
        if not found.draft and withheld.growth(read_withheld(found.slug)):
            counts["withheld"] += 1
    items = [
        extensions.MaintenanceItem(
            key="relay_pending",
            label="적용 대기 중계 계획",
            count=counts["pending"],
            link="/relay/map",
        ),
        extensions.MaintenanceItem(
            key="relay_trouble",
            label="중단 · 실패 · 지연 파이프라인",
            count=counts["blocked"] + counts["late"] + counts["failed"] + counts["broken"],
            link="/relay/map",
            severity="warning",
        ),
        extensions.MaintenanceItem(
            key="relay_drift",
            label="대상 불일치 · 대조 실패 파이프라인",
            count=counts["drift"],
            link="/relay/map",
            severity="warning",
        ),
        extensions.MaintenanceItem(
            key="relay_withheld",
            label="전송 보류가 증가한 파이프라인",
            count=counts["withheld"],
            link="/relay/pipelines?view=attention",
            severity="warning",
        ),
        # 걷어내고 멈춘 것은 사고가 아니다 — 다시 켜는 것을 잊지 않게만.
        extensions.MaintenanceItem(
            key="relay_stopped",
            label="회수 후 중지 파이프라인",
            count=counts["stopped"],
            link="/relay/map",
        ),
    ]
    from app.modules.relay import expiry, pulse, webhook

    # 타이머가 멈췄으면 위의 수는 모두 그때 그대로다 — 그것부터 봐야 한다.
    timer = pulse.timer()
    if (timer.stopped or timer.skipping) and pulse.needed(db, listed):
        items.insert(
            0,
            extensions.MaintenanceItem(
                key="relay_timer",
                label="실행 주기 타이머 중단" if timer.stopped else "실행 주기 타이머 오류",
                count=1,
                link="/relay/map",
                severity="warning",
            ),
        )
    items.append(
        extensions.MaintenanceItem(
            key="relay_expiry",
            label="만료 예정 · 만료된 인증 정보",
            count=len(expiry.due(db, listed)),
            link="/relay/secrets",
            severity="warning",
        )
    )
    # 알림 웹훅의 마지막 전송이 실패했다 — 주소가 틀려도 로그에만 남으면 아무도 모른다.
    sent = webhook.last() if webhook.configured() else None
    if sent and not sent.get("ok"):
        items.append(
            extensions.MaintenanceItem(
                key="relay_webhook_failed",
                label="알림 웹훅 전송 실패",
                count=1,
                link="/relay/pipelines",
                severity="warning",
            )
        )
    return [one for one in items if one.count]


def stats(db: Session) -> list[extensions.StatItem]:
    """서버 화면의 「데이터 현황」 — 작업 워커(동작 중) 옆에 타이머도."""
    from app.modules.relay import pulse

    return [extensions.StatItem(label="실행 주기 타이머(동작 중)", count=pulse.timer().alive)]


def enqueue_due(
    db: Session, now: datetime | None = None, failed: list[str] | None = None
) -> list[str]:
    """**차례가 된 파이프라인을 작업으로 넣는다** — 타이머(`scripts/relay_due.py`, 5분마다)가
    부른다.

    이미 대기 · 도는 실행이 있으면 넣지 않는다(새벽에 원천이 느려 한 바퀴가 5분을 넘어도 겹치지
    않게). 타이머가 넣은 실행 · 대조가 실패했으면 다음 차례를 기다리지 않고 다시
    넣는다(`next_retry`). 다른 파이프라인의 적용을 기다리던 행이 있으면 그 적용 뒤에 한 번 더
    넣는다(`follow_turn`).
    시킨 사람 없이 넣는다 — 감사 기록의 actor 가 「타이머」 가 된다."""
    from app.modules.jobs import services as job_services
    from relay_core.schedule import due

    moment = now or datetime.now().astimezone()
    queued: list[str] = []
    # **이중화의 두 타이머가 같은 순간에 돌아도 한 대만 넣는다** — 트랜잭션의 자문
    # 잠금(커밋에서 풀린다). 「이미 대기 중」 검사만으로는 두 서버가 동시에 「없다」 를
    # 보고 둘 다 넣는다.
    if not db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"), {"k": DUE_LOCK}):
        return queued
    listed = catalog(db)
    for found in listed:
        broken = "" if found.draft else state_problem(found.slug)
        if broken:
            # 정의 오류처럼 조용히 건너뛰지 않는다 — 서버에서 고칠 일이라 이 바퀴의 실패로
            # 남겨 알린다(`pulse`).
            skipped(failed, found.slug, "실행 등록", ValueError(broken))
            continue
        if found.draft or found.problems:
            continue
        added: list[str] = []
        try:
            # 파이프라인마다 저장점 — 하나가 실패해도 앞에서 넣은 작업 · 자문 잠금은 그대로다.
            with db.begin_nested():
                added = _enqueue_one(db, found, listed, moment, job_services.enqueue, due)
        except Exception as caught:  # 하나의 문제로 나머지를 멈추지 않는다
            skipped(failed, found.slug, "실행 등록", caught)
            continue
        queued += added
    db.commit()
    return queued


def _enqueue_one(
    db: Session,
    found: Described,
    listed: list[Described],
    moment: datetime,
    enqueue: Any,
    due: Any,
) -> list[str]:
    """파이프라인 하나 — 실행 차례(실패한 실행을 다시 넣을 차례 · 후속 실행의 차례)면 실행을,
    아니면 대조 차례면 대조를 넣는다."""

    def put(kind: str, **more: int) -> None:
        params: dict[str, Any] = {"slug": found.slug, "by": "timer"}
        params |= {name: number for name, number in more.items() if number}
        enqueue(db, kind=kind, params=params, user=None, workspace_id=None)

    queued: list[str] = []
    if found.schedule and not (read_state(found.slug) or {}).get("stopped"):
        jobs = recent_jobs(db, found.slug, limit=5, kinds=(RUN_KIND,))
        latest = jobs[0] if jobs else None
        last = latest.created_at.astimezone(moment.tzinfo) if latest else None
        if not any(one.status in ("queued", "running") for one in jobs):
            again = next_retry(found, latest, moment.tzinfo)
            turn = due(found.schedule, last, moment)
            if again is not None and (turn or moment >= again.at):
                # **일정의 차례가 먼저 와도 약속한 재시도다.** 실패를 알리지 않은 것은 재시도가
                # 남았기 때문이다 — 처음부터 다시 세면 15분마다 도는 파이프라인은 실패할
                # 때마다 재시도를 새로 약속해, 며칠을 실패해도 알리지 않는다.
                #
                # 실패한 것이 후속 실행이었으면 재시도도 그것이다 — 거부된 행을 다시 물어야
                # 하고(`runner.run` 의 `recheck`), 센 수도 이어진다.
                nth = int((latest.params or {}).get("follow") or 0) if latest else 0
                put(RUN_KIND, retry=again.number, follow=nth)
                queued.append(f"{found.slug}(재시도 {again.number}/{again.of})")
            elif turn:
                put(RUN_KIND)
                queued.append(found.slug)
            elif (follow := follow_turn(found, latest, listed, moment)) is not None:
                put(RUN_KIND, follow=follow)
                queued.append(f"{found.slug}(후속 실행 {follow})")
    # **적용보다 뒤에** — 이 틱에 실행을 넣었으면 대조는 그 실행(과 자동 적용)이 끝난 뒤의
    # 틱으로 미룬다.
    turn = reconcile_turn(db, found, moment) if not queued else None
    if turn is not None:
        put(RECONCILE_KIND, retry=turn)
        queued.append(
            f"{found.slug}(대조)" if not turn else f"{found.slug}(대조 재시도 {turn})"
        )
    return queued


#: 대조를 미룬 작업의 결과 상태 — 대상에서 적용하는 중이었다(`relay_core.reconcile`).
DEFERRED = "deferred"


def busy(db: Session, slug: str, *, but: uuid.UUID | None = None) -> list[Job]:
    """그 파이프라인의 대기 · 실행 중인 작업(실행 · 적용 · 대조 · 회수) — `but` 은 빼고."""
    rows = db.scalars(
        select(Job).where(
            Job.kind.in_((RUN_KIND, APPLY_KIND, RECONCILE_KIND, RETRACT_KIND)),
            Job.params["slug"].as_string() == slug,
            Job.status.in_(("queued", "running")),
            *([Job.id != but] if but is not None else []),
        )
    ).all()
    return list(rows)


def last_reconciled(db: Session, slug: str) -> Job | None:
    """마지막으로 **한** 대조 작업 — 미룬 것(`DEFERRED`)은 세지 않는다(다음 틱에 다시 넣게)."""
    return db.scalar(
        select(Job)
        .where(
            Job.kind == RECONCILE_KIND,
            Job.params["slug"].as_string() == slug,
            func.coalesce(Job.result["status"].as_string(), "") != DEFERRED,
        )
        .order_by(Job.created_at.desc())
        .limit(1)
    )


def reconcile_turn(db: Session, found: Described, moment: datetime) -> int | None:
    """대조할 차례인가 — 일정대로면 0, 실패한 대조를 다시 할 차례면 몇 번째 재시도인지, 아니면
    None. 적용한 것이 있고 그 파이프라인의 대조 일정(`reconcile_rule`)이 됐을 때다.

    **적용보다 뒤에 짚는다** — 그 파이프라인의 실행 · 적용 · 회수 · 대조가 대기 · 실행 중이면
    아니다(다음 틱에 다시 본다). 일정은 「마지막 차례 뒤에 한 대조가 있나」 로 가르므로, 미뤄도
    차례를 놓치지 않는다 — 실행이 끝난 뒤의 첫 틱에 넣는다."""
    rule = reconcile_rule(found)
    state = state_of(found) or {}
    applied_at = state.get("applied_at")
    # 견줄 기준이 있어야 한다 — 적용한 적이 있어도 다른 파이프라인이 그 타입을 모두
    # 이어받았으면 없다(`baseline.release`).
    if rule is None or not applied_at or not state.get("applied_run") or busy(db, found.slug):
        return None
    last = last_reconciled(db, found.slug)
    # 처음이면 첫 적용 뒤 처음 맞는 차례에(적용하고 5분 만에 견주지 않게).
    first = datetime.fromisoformat(str(applied_at)).astimezone(moment.tzinfo)
    turn = schedule.reconcile_due(
        rule,
        last=last.created_at.astimezone(moment.tzinfo) if last is not None else None,
        first=first,
        now=moment,
    )
    # 일정의 차례가 먼저 와도 약속한 재시도다(`_enqueue_one` 과 같다).
    again = next_retry(found, last, moment.tzinfo)
    if again is not None and (turn or moment >= again.at):
        return again.number
    return 0 if turn else None
