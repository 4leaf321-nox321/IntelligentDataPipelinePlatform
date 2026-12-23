"""자동 적용 — **사람이 켠 기준**을 넘은 계획만 사람 없이 적용한다(개발계획 ③).

정의의 `auto_apply` — 없거나 `false` 면 꺼짐(기본):

    "auto_apply": true
    "auto_apply": {"after_manual": 3, "max_changes": 500, "allow_gone": false,
                   "max_withheld": 100}
    "auto_apply": {"after_manual": 3, "max_changes": null}      ← 건수 제한 없음

- **타이머가 돌린 실행에만** 쓴다. 사람의 「지금 실행」 · MCP 의 실행은 계획만 올린다 — 적용은
  사람이라는 약속(ADR 0001 §2)은 그대로이고, 이것은 사람이 정의 판을 켜며 정한 예외다.
- 기준(모두 넘어야 한다): 대상의 미리보기에 오류가 없다 · 사람이 적용한 것이 `after_manual` 번
  이상이다(처음 몇 번은 사람이 계획을 읽는다) · 생성 + 고침이 `max_changes` 이하다(`null` 이면
  건수를 보지 않는다) · 지움(사용 중지 · 선 끊기)이 없다(`allow_gone` 이면 있어도 된다) ·
  전송 보류(`relay_core.withheld`)가 **마지막 적용 때보다** `max_withheld` 넘게 늘지 않았다.
  늘 못 읽는 값이 몇 건 있는 원천을 날마다 멈추지 않게 수가 아니라 는 만큼을 본다 — 사람이 그
  계획을 적용하면 그 수가 새 기준이 된다.
- **나눠 보내는 계획도 적용한다**(2026-12-09) — 사람의 [적용] 과 같은 길(`runner.apply`)로
  조각마다 미리 보기 → 적용을 잇고, 뒤 조각의 미리 보기에 오류가 나면 거기서 멈춘다(앞 조각은
  들어가 있다 — 실행이 「중단」 으로 끝나 알림이 가고, 사람의 [적용] 이 그 조각부터 잇는다).
  전에는 큰 계획이라 늘 사람에게 넘겨, `max_changes` 를 아무리 올려도 묶음이 조각 상한(8MB ·
  관계 5,000건)을 넘는 날은 자동 적용이 되지 않았다. 큰 변경을 사람이 볼지는 `max_changes` 가
  정한다.
- 못 넘으면 계획은 그대로 기다린다 — 이력에 까닭(`auto_skipped`)이 남고 홈 「남은 일」 이
  사람에게 말한다.
- **적용하다가 대상이 끊겨 작업이 실패하면 다음 실행(자동 재시도 포함)이 잇는다**
  (`State.auto`) — 원천이 그대로면 그 실행은 「같은 계획이 대기 중」 으로 끝나, 전에는 기준을
  넘은 계획이 사람을 기다린 채 남았다. 사람이 올려 둔 계획 · 기준을 못 넘은 계획 · 적용을
  취소한 계획은 잇지 않는다.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from relay_core import refused, withheld

if TYPE_CHECKING:
    from relay_core.definition import Pipeline
    from relay_core.runner import Outcome
    from relay_core.state import State, Workdir
    from relay_core.submit import Submitter


class AutoApplyError(ValueError):
    expected = True
    """원인을 문장으로 아는 실패 — 작업 틀이 예외 이름 · 스택 없이 그 문장만 보인다."""


@dataclass(frozen=True)
class Policy:
    after_manual: int = 3
    """사람이 적용한 것이 이만큼 된 뒤부터 — 처음 몇 번은 사람이 계획을 읽는다."""
    max_changes: int | None = 500
    """한 번에 생성 + 고침이 이것보다 많으면 사람에게 넘긴다(원천이 갑자기 크게 바뀐 날).
    None 이면 건수를 보지 않는다(정의에 `null` — 원천이 원래 크게 자주 바뀌는 파이프라인)."""
    allow_gone: bool = False
    """지움(사용 중지 · 선 끊기)이 있어도 적용하나 — 기본은 사람에게 넘긴다."""
    max_withheld: int | None = 100
    """전송 보류가 마지막 적용 때보다 이것 넘게 늘었으면 사람에게 넘긴다 — 원천의 표기가 바뀐
    날이다(보류한 칸은 대상의 값이 남으므로 지워지는 것은 없다). None 이면 보지 않는다."""


_KEYS = {"after_manual", "max_changes", "allow_gone", "max_withheld"}


def check(spec: Any) -> Policy | None:
    """정의의 `auto_apply` → 기준. 꺼짐이면 None. 틀리면 `AutoApplyError`."""
    if spec is None or spec is False:
        return None
    if spec is True:
        return Policy()
    if not isinstance(spec, dict):
        raise AutoApplyError("auto_apply는 true, false 또는 기준 객체여야 합니다.")
    unknown = sorted(set(spec) - _KEYS)
    if unknown:
        raise AutoApplyError(f"auto_apply: 지원하지 않는 항목입니다: {', '.join(unknown)}")
    after = spec.get("after_manual", Policy.after_manual)
    most = spec.get("max_changes", Policy.max_changes)
    gone = spec.get("allow_gone", Policy.allow_gone)
    if not isinstance(after, int) or isinstance(after, bool) or after < 1:
        raise AutoApplyError(
            "auto_apply.after_manual은 1 이상의 정수여야 합니다(첫 적재는 사람이 적용)."
        )
    if most is not None and (not isinstance(most, int) or isinstance(most, bool) or most < 0):
        raise AutoApplyError(
            "auto_apply.max_changes는 0 이상의 정수 또는 null(건수 제한 없음)이어야 합니다."
        )
    if not isinstance(gone, bool):
        raise AutoApplyError("auto_apply.allow_gone은 true 또는 false여야 합니다.")
    held = spec.get("max_withheld", Policy.max_withheld)
    if held is not None and (not isinstance(held, int) or isinstance(held, bool) or held < 0):
        raise AutoApplyError(
            "auto_apply.max_withheld는 0 이상의 정수 또는 null(전송 보류 건수를 확인하지 "
            "않음)이어야 합니다."
        )
    return Policy(after_manual=after, max_changes=most, allow_gone=gone, max_withheld=held)


def label(policy: Policy | None) -> str:
    if policy is None:
        return "미사용"
    gone = "삭제 포함" if policy.allow_gone else "삭제 없음"
    most = (
        "변경 건수 제한 없음"
        if policy.max_changes is None
        else f"변경 {policy.max_changes:,}건 이하"
    )
    held = (
        "전송 보류 제한 없음"
        if policy.max_withheld is None
        else f"전송 보류 증가 {policy.max_withheld:,}건 이하"
    )
    return f"타이머 실행 · 사람 적용 {policy.after_manual}회 이후 · {most} · {gone} · {held}"


def manual_applies(state: State) -> int:
    """사람이 적용한 수 — 대상을 바꿨으면 그 뒤부터 센다. 새 대상의 첫 적재를 옛 대상에서 쌓은
    수로 자동 적용하면 아무도 보지 않은 채 전부가 들어간다."""
    done = 0
    for one in state.history:
        if one.get("event") == "target_changed":
            done = 0
        elif one.get("event") == "applied" and one.get("by") != "auto":
            done += 1
    return done


def totals(counts: dict[str, Any]) -> tuple[int, int]:
    """(생성 + 고침, 지움) — 객체 · 선 모두."""
    changes = gone = 0
    for group in counts.values():
        for one in (group or {}).values():
            changes += int(one.get("created", 0)) + int(one.get("changed", 0))
            gone += int(one.get("gone", 0))
    return changes, gone


def unfinished(state: State) -> bool:
    """대기 계획이 **자동 적용이 시작했다가 끝내지 못한 것**인가."""
    pending = state.pending
    return pending is not None and pending.ok and state.auto == pending.send != ""


def decide(policy: Policy, state: State, outcome: Outcome) -> list[str]:
    """적용하지 **않을** 까닭 — 비면 적용한다."""
    reasons: list[str] = []
    ready = outcome.status == "planned" or unfinished(state)
    if not ready or state.pending is None or not state.pending.ok:
        reasons.append("대상의 미리 보기에 오류가 있습니다")
        return reasons
    done = manual_applies(state)
    if done < policy.after_manual:
        reasons.append(
            f"사람 적용이 {done}회입니다. {policy.after_manual}회 이후부터 자동 적용합니다"
        )
    changes, gone = totals(outcome.counts)
    if policy.max_changes is not None and changes > policy.max_changes:
        reasons.append(
            f"생성 + 변경 {changes:,}건이 기준 {policy.max_changes:,}건을 초과합니다"
        )
    if gone and not policy.allow_gone:
        reasons.append(f"삭제 {gone:,}건이 포함되어 있습니다")
    grown = withheld.growth(outcome.withheld)
    if policy.max_withheld is not None and grown > policy.max_withheld:
        reasons.append(
            f"전송 보류가 마지막 적용보다 {grown:,}건 늘어 기준 {policy.max_withheld:,}건을 "
            "초과합니다"
        )
    return reasons


def after_run(
    pipeline: Pipeline,
    work: Workdir,
    outcome: Outcome,
    policy: Policy | None,
    submit: Submitter | None = None,
    *,
    progress: Callable[[int, int], None] | None = None,
) -> Outcome:
    """타이머의 실행 뒤 — 기준을 넘으면 적용하고, 아니면 까닭을 이력에 남기고 그대로 둔다.
    `progress(조각, 전체)` — 나눠 보내는 계획을 어디까지 넣었나(작업 화면)."""
    from relay_core import runner

    if policy is None or outcome.status not in ("planned", "waiting"):
        return outcome
    state = work.load_state()
    if outcome.status == "waiting":
        if not unfinished(state):
            return outcome  # 사람을 기다리는 계획이다 — 올릴 때 이미 가렸다
        # 나눠 보내다 끊긴 계획을 잇는 실행은 비교까지 가지 않는다 — 전송 보류는 그 계획의
        # 보고에서 센다.
        found = outcome.withheld or work.read_json(withheld.FILE) or {}
        outcome = replace(outcome, withheld=found)
    reasons = decide(policy, state, outcome)
    if reasons:
        state.history.append(
            {
                "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "event": "auto_skipped",
                "job_id": state.pending.job_id if state.pending else None,
                "reasons": reasons,
            }
        )
        work.save_state(state)
        return replace(
            outcome, message=f"{outcome.message} · 자동 적용 보류: {'; '.join(reasons)}"
        )
    # 나눠 보내는 뒤 조각은 적용하면서 미리 본다 — 거기서 거부된 행도 같은 기준 안에서만 뺀다.
    most = refused.MAX_ROWS
    if policy.max_withheld is not None:
        most = min(most, max(0, policy.max_withheld - withheld.growth(outcome.withheld)))
    if state.pending is not None:
        state.auto = state.pending.send
        work.save_state(state)
    applied = runner.apply(pipeline, work, submit, by="auto", progress=progress, room=most)
    return replace(
        outcome,
        status=applied.status,
        message=f"{outcome.message} · 자동 적용: {applied.message}",
        withheld=applied.withheld or outcome.withheld,
    )
