"""일정 — 정의의 `schedule` 로 「지금 돌 차례인가」 를 가른다(타이머가 5분마다 묻는다).

    {"daily_at": "01:00"}                매일 그 시각(서버의 현지 시각) 뒤 첫 차례에 한 번
    {"daily_at": ["06:00", "18:00"]}     매일 그 시각마다 한 번씩
    {"every_minutes": 60}                마지막 실행에서 그만큼 지나면

어느 쪽이든 `"weekdays": ["mon", "fri"]` 를 더하면 **그 요일에만 차례가 온다.** 일정이 없으면
화면 · 명령으로만 돈다. SP 연동 지침서의 확정(§12-A 1)은 「야간 1회 + 수동 실행」
이다.

**놓친 시각은 한 번으로 갚는다** — 타이머가 멈췄다 돌아오면 지난 시각이 몇 개든 바로 한 번만
돈다(다른 요일이어도 — 한 주를 통째로 거르지 않게). 한 번도 돌지 않은 파이프라인은 바로 첫
차례다. 다만 요일을 골랐으면 그 요일의 첫 시각까지 기다린다: 놓친 것이 아니라 안 온 것이다.

**늦음**(`late`) — 일정대로라면 끝났어야 할 실행이 끝나지 않았다. 실패 · 멈춤은 실행이 끝나며
알리지만, 실행이 아예 안 끝나면(작업 워커가 멈춤 · 실행이 걸림 · 타이머가 안 돎) 끝날 때 알리는
길로는 아무 말도 없다.

**대조의 일정**(`reconcile`) — 대상과의 대조(`relay_core.reconcile`)를 언제 하나. 정의마다
둔다:

    {"weekdays": ["sun"], "at": "03:00"}     매주 그 요일(여럿이면 그 요일마다)
    {"every_days": 3}                        마지막 대조에서 사흘마다
    {"weekdays": ["sun"], "every_days": 14}  그 요일에만, 마지막 대조에서 14일이 지났으면(격주)
    false                                    타이머가 대조하지 않는다(화면 · MCP 에서만)

`at` 을 안 적으면 서버의 `RELAY_RECONCILE_AT`, `reconcile` 을 안 적으면 서버의
`RELAY_RECONCILE_DAYS` · `RELAY_RECONCILE_AT` 그대로다. 차례가 와도 **그 파이프라인의 실행 ·
적용이 끝난 뒤에** 넣는다(`app/modules/relay/services.reconcile_turn`) — 적용 중인 대상을
읽으면 반쯤 들어간 것을 어긋남으로 센다.

**자동 재시도**(`retry`) — 타이머가 넣은 실행 · 대조가 **실패하면**(원천 · 대상이 안 닿음 …)
서버의 `RELAY_RETRY_MINUTES`(기본 10 · 30 · 60분)만큼 기다려 다시 넣는다. 하루 한 번 도는
파이프라인은 새벽의 몇 분 장애로 하루를 통째로 거르고, 대조는 한 주를 걸렀다(2026-12-22 점검).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class ScheduleError(ValueError):
    expected = True
    """원인을 문장으로 아는 실패 — 작업 틀이 예외 이름 · 스택 없이 그 문장만 보인다."""


#: 요일 — 정의에는 영어 세 글자(`sun`)나 한 글자(`일`)로. 차례는 `datetime.weekday()`.
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_KO_DAYS = "월화수목금토일"


def check(schedule: Any) -> dict[str, Any] | None:
    """모양을 본다 — 모르는 칸 · 틀린 시각은 거절한다(조용히 안 도는 일정이 가장 나쁘다). 같은
    뜻은 한 모양으로 돌려준다: 시각이 하나면 글자 하나, 여럿이면 차례대로, 요일은 월요일부터
    (일곱이 다면 적지 않는다)."""
    if schedule in (None, {}):
        return None
    given = set(schedule) if isinstance(schedule, dict) else set()
    how = given & {"daily_at", "every_minutes"}
    if len(how) != 1 or not isinstance(schedule, dict):
        raise ScheduleError(
            'schedule은 {"daily_at": "HH:MM"}, {"daily_at": ["HH:MM", …]}, '
            '{"every_minutes": N} 중 하나여야 합니다. "weekdays"로 요일을 더할 수 있습니다.'
        )
    unknown = sorted(given - how - {"weekdays"})
    if unknown:
        raise ScheduleError(
            f"schedule: 지원하지 않는 항목입니다: {', '.join(unknown)} "
            "(허용 항목: daily_at, every_minutes, weekdays)"
        )
    out: dict[str, Any]
    if "daily_at" in schedule:
        times = schedule["daily_at"]
        names = times if isinstance(times, list) else [times]
        wrong = [one for one in names if not _HHMM.fullmatch(str(one))]
        if wrong or not names:
            raise ScheduleError(
                f"daily_at은 HH:MM(24시간) 형식이어야 합니다: {wrong[0] if wrong else times!r}"
            )
        clocks = sorted({str(one) for one in names})
        out = {"daily_at": clocks if len(clocks) > 1 else clocks[0]}
    else:
        minutes = schedule["every_minutes"]
        if not isinstance(minutes, int) or isinstance(minutes, bool) or minutes < 5:
            raise ScheduleError(
                "every_minutes는 5 이상의 정수여야 합니다(타이머가 5분마다 확인합니다)."
            )
        out = {"every_minutes": minutes}
    days = _weekdays(schedule.get("weekdays"), "schedule") if "weekdays" in given else ()
    if days and len(days) < len(WEEKDAYS):
        out["weekdays"] = [WEEKDAYS[one] for one in days]
    return out


def _times(schedule: dict[str, Any]) -> list[tuple[int, int]]:
    given = schedule["daily_at"]
    clocks = given if isinstance(given, list) else [given]
    return sorted((int(one[:2]), int(one[3:])) for one in map(str, clocks))


def _days(schedule: dict[str, Any]) -> set[int]:
    """도는 요일(`datetime.weekday()`) — 안 골랐으면 모두."""
    names = schedule.get("weekdays")
    return {WEEKDAYS.index(one) for one in names} if names else set(range(len(WEEKDAYS)))


def on_day(schedule: dict[str, Any], now: datetime) -> bool:
    """오늘 돌아도 되나 — 요일을 골랐으면 그 요일인가."""
    return now.weekday() in _days(schedule)


def label(schedule: dict[str, Any] | None) -> str:
    """「매일 01:00」 · 「매일 06:00, 18:00」 · 「매주 월·금 01:00」 · 「60분마다」 ·
    「60분마다(월·금)」 · 「수동」."""
    if not schedule:
        return "수동"
    chosen = sorted(_days(schedule)) if schedule.get("weekdays") else []
    days = "·".join(_KO_DAYS[one] for one in chosen) + ("요일" if len(chosen) == 1 else "")
    if "daily_at" in schedule:
        clocks = ", ".join(f"{hour:02d}:{minute:02d}" for hour, minute in _times(schedule))
        return f"매주 {days} {clocks}" if days else f"매일 {clocks}"
    return f"{schedule['every_minutes']}분마다{f'({days})' if days else ''}"


def _slot(schedule: dict[str, Any], day: datetime, clock: tuple[int, int]) -> datetime:
    return day.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)


def due(schedule: dict[str, Any] | None, last: datetime | None, now: datetime) -> bool:
    """`last`(마지막 실행을 넣은 때) · `now` 는 같은 시간대여야 한다."""
    if not schedule:
        return False
    if "every_minutes" in schedule:
        if not on_day(schedule, now):
            return False
        return last is None or now - last >= timedelta(minutes=int(schedule["every_minutes"]))
    if last is None and schedule.get("weekdays"):
        # 처음이면 그 요일의 첫 시각까지 기다린다 — 지난주의 차례를 갚으러 오늘 돌지 않는다.
        return on_day(schedule, now) and _slot(schedule, now, _times(schedule)[0]) <= now
    return last is None or last < _last_slot(schedule, now)


def _last_slot(schedule: dict[str, Any], now: datetime) -> datetime:
    """`now` 와 같거나 앞선 마지막 차례."""
    days, clocks = _days(schedule), _times(schedule)
    for back in range(len(WEEKDAYS) + 1):
        day = now - timedelta(days=back)
        if day.weekday() not in days:
            continue
        for clock in reversed(clocks):
            slot = _slot(schedule, day, clock)
            if slot <= now:
                return slot
    raise AssertionError("요일이 하나는 있다")  # pragma: no cover


def next_slot(schedule: dict[str, Any], last: datetime) -> datetime:
    """`last`(마지막 실행을 넣은 때) 다음 차례 — `due` 가 참이 되는 첫 때."""
    days = _days(schedule)
    if "every_minutes" in schedule:
        slot = last + timedelta(minutes=int(schedule["every_minutes"]))
        while slot.weekday() not in days:  # 쉬는 날이면 다음 도는 날의 0시
            slot = _slot(schedule, slot + timedelta(days=1), (0, 0))
        return slot
    for ahead in range(len(WEEKDAYS) + 1):
        day = last + timedelta(days=ahead)
        if day.weekday() not in days:
            continue
        for clock in _times(schedule):
            slot = _slot(schedule, day, clock)
            if slot > last:
                return slot
    raise AssertionError("요일이 하나는 있다")  # pragma: no cover


@dataclass(frozen=True)
class Retry:
    """실패한 타이머 작업을 다시 넣을 차례."""

    number: int
    """몇 번째 재시도인가(1부터)."""
    of: int
    """모두 몇 번까지 하나."""
    at: datetime
    """이때 뒤 타이머의 첫 차례에 넣는다."""


def retry(
    delays: Sequence[int], *, number: int, ended: datetime, next_at: datetime | None
) -> Retry | None:
    """`number` 번째 재시도(0 이면 일정대로 돈 것)가 `ended` 에 실패했다 — 다음 재시도, 더 할
    것이 없으면 None. `delays` 는 재시도마다 기다릴 분이다.

    일정의 다음 차례(`next_at`)가 먼저면 재시도하지 않는다 — 그 실행이 곧 재시도다(몇 분마다
    도는 파이프라인)."""
    if number >= len(delays):
        return None
    at = ended + timedelta(minutes=delays[number])
    if next_at is not None and at >= next_at:
        return None
    return Retry(number + 1, len(delays), at)


def _span(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes >= 48 * 60:
        return f"{minutes // (24 * 60)}일"
    if minutes >= 60:
        return f"{minutes // 60}시간"
    return f"{minutes}분"


def late(
    schedule: dict[str, Any] | None,
    *,
    last: datetime | None,
    waiting: datetime | None,
    now: datetime,
    grace: timedelta,
) -> str:
    """늦었나 — 까닭 한 줄, 아니면 빈 글. `last` 는 끝난(성공이든 실패든) 마지막 실행을 넣은
    때, `waiting` 은 아직 안 끝난 가장 오래된 실행을 넣은 때. 셋 다 같은 시간대.

    - 안 끝난 실행이 `grace` 넘게 대기 · 실행 중이다 — 작업 워커가 멈췄거나 걸렸다.
    - 안 끝난 실행이 없는데 다음 차례가 `grace` 넘게 지났다 — 넣는 쪽(일정 타이머)이 멈췄다.

    한 번도 끝난 적이 없고 기다리는 것도 없으면 늦음이 아니다(「실행 전」)."""
    if not schedule or grace <= timedelta(0):
        return ""
    if waiting is not None:
        if now - waiting > grace:
            return (
                f"실행 작업이 {_span(now - waiting)}째 완료되지 않았습니다. 작업 워커가 "
                "중단되었거나 원천 또는 대상이 응답하지 않습니다."
            )
        return ""
    if last is None:
        return ""
    expected = next_slot(schedule, last)
    if now - expected > grace:
        return (
            f"{expected:%m-%d %H:%M} 예정 실행이 {_span(now - expected)} 지나도록 시작되지 "
            "않았습니다. 실행 주기 타이머가 중단되었는지 확인하세요."
        )
    return ""


# --- 대조의 일정 ------------------------------------------------------------------------

#: 대조 간격의 상한(일).
EVERY_DAYS_MAX = 365
_RECONCILE_KEYS = ("weekdays", "every_days", "at")


@dataclass(frozen=True)
class Reconcile:
    """파이프라인의 대조 일정 — 정의의 `reconcile`(`check_reconcile`)."""

    weekdays: tuple[int, ...] = ()
    """이 요일에만(`datetime.weekday()` — 월 0 … 일 6). 비면 요일을 가리지 않는다."""
    every_days: int = 0
    """마지막 대조에서 적어도 이만큼(일). 0 이면 그 요일마다."""
    at: str = ""
    """그날 이 시각(HH:MM, 서버의 현지 시각) 뒤 첫 차례에. 비면 서버의 `RELAY_RECONCILE_AT`."""
    off: bool = False
    """`"reconcile": false` — 타이머가 대조하지 않는다."""

    def to_json(self) -> dict[str, Any] | bool:
        if self.off:
            return False
        out: dict[str, Any] = {}
        if self.weekdays:
            out["weekdays"] = [WEEKDAYS[one] for one in self.weekdays]
        if self.every_days:
            out["every_days"] = self.every_days
        if self.at:
            out["at"] = self.at
        return out


def _weekday(value: Any, where: str) -> int:
    text = str(value).strip().lower()
    if text in WEEKDAYS:
        return WEEKDAYS.index(text)
    if len(text) == 1 and text in _KO_DAYS:
        return _KO_DAYS.index(text)
    raise ScheduleError(
        f"{where}.weekdays의 요일은 {', '.join(WEEKDAYS)} 또는 {', '.join(_KO_DAYS)} 중 "
        f"하나여야 합니다: {value!r}"
    )


def _weekdays(given: Any, where: str) -> tuple[int, ...]:
    """요일 목록(하나면 글자 하나도 된다) → `datetime.weekday()` 의 차례로, 겹치지 않게."""
    names = [given] if isinstance(given, str) else given
    if not isinstance(names, list) or not names:
        raise ScheduleError(f'{where}.weekdays는 요일 목록이어야 합니다(예: ["sun"]).')
    return tuple(sorted({_weekday(one, where) for one in names}))


def check_reconcile(spec: Any) -> Reconcile | None:
    """정의의 `reconcile` → 일정. 안 적었으면(`true` 도) None — 서버의 기본을 따른다. 모르는
    칸 · 틀린 요일 · 시각은 거절한다(조용히 안 도는 대조가 가장 나쁘다)."""
    if spec is None or spec is True or spec == {}:
        return None
    if spec is False:
        return Reconcile(off=True)
    if not isinstance(spec, dict):
        raise ScheduleError(
            'reconcile은 false 또는 {"weekdays": ["sun"], "every_days": N, "at": "HH:MM"} '
            "모양이어야 합니다."
        )
    unknown = sorted(set(spec) - set(_RECONCILE_KEYS))
    if unknown:
        raise ScheduleError(
            f"reconcile: 지원하지 않는 항목입니다: {', '.join(unknown)} "
            f"(허용 항목: {', '.join(_RECONCILE_KEYS)})"
        )
    given = spec.get("weekdays")
    weekdays = _weekdays(given, "reconcile") if given is not None else ()
    every = spec.get("every_days", 0)
    whole = isinstance(every, int) and not isinstance(every, bool)
    if "every_days" in spec and not (whole and 1 <= every <= EVERY_DAYS_MAX):
        raise ScheduleError(
            f"reconcile.every_days는 1 이상 {EVERY_DAYS_MAX} 이하의 정수여야 합니다: {every!r}"
        )
    if not weekdays and not every:
        raise ScheduleError(
            "reconcile에는 weekdays(요일) 또는 every_days(며칠마다) 중 하나가 필요합니다. "
            "서버의 기본 주기를 따르려면 reconcile을 적지 않습니다."
        )
    at = str(spec.get("at") or "")
    if "at" in spec and not _HHMM.fullmatch(at):
        raise ScheduleError(f"reconcile.at은 HH:MM(24시간) 형식이어야 합니다: {spec['at']!r}")
    return Reconcile(weekdays=weekdays, every_days=int(every), at=at)


def reconcile_rule(rule: Reconcile | None, *, days: int, at: str) -> Reconcile | None:
    """정의의 일정에 서버의 기본(`RELAY_RECONCILE_DAYS` · `_AT`)을 채운다. 대조하지 않으면
    None — 정의가 `false` 거나, 정의에 없고 서버가 0 일 때."""
    if rule is None:
        return Reconcile(every_days=days, at=at) if days > 0 else None
    if rule.off:
        return None
    return rule if rule.at else Reconcile(rule.weekdays, rule.every_days, at)


def reconcile_label(rule: Reconcile | None) -> str:
    """「매주 일요일 03:00」 · 「매주 월·목 03:00」 · 「7일마다 03:00」 · 「14일마다 · 일요일
    03:00」 · 「수동」."""
    if rule is None:
        return "수동"
    days = "·".join(_KO_DAYS[one] for one in rule.weekdays)
    if len(rule.weekdays) == 1:
        days += "요일"
    elif len(rule.weekdays) == len(WEEKDAYS):
        days = ""
    if rule.every_days > 1:
        return f"{rule.every_days}일마다{f' · {days}' if days else ''} {rule.at}"
    return f"매주 {days} {rule.at}" if days else f"매일 {rule.at}"


def reconcile_slot(rule: Reconcile, now: datetime) -> datetime:
    """`now` 와 같거나 앞선 마지막 차례 — 그 요일(있으면)의 `at`."""
    hour, minute = (int(part) for part in rule.at.split(":"))
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(days=1)
    while rule.weekdays and slot.weekday() not in rule.weekdays:
        slot -= timedelta(days=1)
    return slot


def reconcile_due(
    rule: Reconcile | None, *, last: datetime | None, first: datetime | None, now: datetime
) -> bool:
    """대조할 차례인가 — `last` 는 마지막으로 **한**(미루지 않은) 대조를 넣은 때, `first` 는 첫
    적용. 처음이면 첫 적용 뒤 처음 맞는 차례에(적용하고 5분 만에 견주지 않게). 셋 다 같은
    시간대여야 한다. 실행 · 적용이 도는지는 부르는 쪽이 본다."""
    if rule is None or not rule.at or first is None:
        return False
    slot = reconcile_slot(rule, now)
    if last is None:
        return first < slot
    return last < slot - timedelta(days=max(rule.every_days, 1) - 1)
