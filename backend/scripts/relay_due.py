"""타이머가 부른다(`<slug>-sync.timer`, 5분마다) — 대상 SP 상태를 조회해 두고(`targets.py`),
차례가 된 파이프라인을 작업으로 넣고,
일정대로라면 끝났어야 할 실행이 끝나지 않은 파이프라인(늦음)을 알린다.

넣기만 한다. 도는 것은 작업 워커다 — 화면의 「지금 실행」 과 같은 길(`relay_run`)이다. 늦음은
**워커가 아니라 여기서** 본다 — 워커가 멈추면 끝나는 작업이 없어 끝날 때 알리는 길은 말이 없다.

**이 타이머가 멈추는 것은 워커가 본다** — 한 바퀴가 끝날 때마다 시각을 남기고(`pulse.beat`),
그것이 멎으면 워커가 알린다.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.all_models  # noqa: F401 — DB 를 만지는 스크립트는 반드시 이것을 읽는다
from app.database import SessionLocal
from app.modules.relay import alerts, digest, expiry, pulse, services, targets
from app.modules.relay import jobs as _jobs  # noqa: F401 — 작업 종류 등록

log = logging.getLogger("relay_due")
T = TypeVar("T")


def main() -> int:
    """**단계마다 따로** — 한 단계(대상 조회가 막힘 · 요약 전송 실패)가 뒤 단계(실행 등록 ·
    지연 감시)를 멈추지 않는다. 단계 안에서도 파이프라인 하나의 문제는 그 파이프라인만
    건너뛴다(`services.skipped`). 건너뛴 것이 있으면 종료 코드 1 — 타이머 유닛이 실패로
    남는다."""
    failed: list[str] = []
    with SessionLocal() as db:

        def step(name: str, fn: Callable[[], T], empty: T) -> T:
            try:
                out = fn()
                db.commit()
                return out
            except Exception as caught:  # 단계 하나가 나머지를 멈추지 않게
                db.rollback()
                log.error("타이머 단계 실패: %s", name, exc_info=caught)
                failed.append(f"{name}: {str(caught)[:200] or type(caught).__name__}")
                return empty

        nothing: list[str] = []
        # 작업 폴더에 쓸 수 없으면(디스크 가득) 아래 단계들이 저마다 실패한다 — 까닭 하나로
        # 알린다.
        if why := step("작업 폴더 확인", lambda: alerts.watch_folder(db), ""):
            failed.append(f"작업 폴더: {why}")
        # 대상 SP 상태를 조회해 둔다 — 지도 · 목록 · 요약은 이 저장값을 읽는다(`targets.py`).
        # 조회는 트랜잭션 밖의 HTTP 라 먼저, 따로 한다.
        unknown: dict[str, dict[str, Any]] = {}
        checked = step(
            "대상 조회",
            lambda: targets.refresh(targets.known(db), services.probe_http),
            unknown,
        )
        # SP 화면에서 적용한 계획을 알아챈다 — 지도 · 홈은 묻지 않고 이 결과를 읽는다.
        settled = step("적용 확인", lambda: services.settle_all(db, failed), nothing)
        queued = step("실행 등록", lambda: services.enqueue_due(db, failed=failed), nothing)
        late = step("지연 감시", lambda: alerts.watch_late(db, failed=failed), nothing)
        step("묶음 알림 확인", lambda: alerts.watch_groups(db), nothing)
        summary = step("일일 요약", lambda: digest.send_if_due(db), None)
        expiring = step("만료 확인", lambda: expiry.check(db), nothing)
        # **맨 뒤에** — 여기까지 와야 한 바퀴가 끝난 것이다. 앞 단계에서 걸리면 이 시각이 멎고,
        # 그것을 작업 워커가 본다.
        step("확인 기록", lambda: pulse.beat(db, list(failed)), None)
    down = [server for server, one in checked.items() if not one.get("reachable")]
    print(f"대상 조회: {len(checked)}개" + (f"(연결 불가: {', '.join(down)})" if down else ""))
    if settled:
        print("적용 확인: " + ", ".join(settled))
    print("작업 추가: " + (", ".join(queued) if queued else "없음"))
    if late:
        print("지연 상태 변경: " + ", ".join(late))
    if expiring:
        print("인증 정보 만료 알림: " + ", ".join(expiring))
    if summary is not None:
        print(f"일일 요약: 확인 필요 {summary}건" + ("" if summary else "(전송하지 않음)"))
    if failed:
        print("건너뜀(다음 확인에서 다시 시도): " + "; ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
