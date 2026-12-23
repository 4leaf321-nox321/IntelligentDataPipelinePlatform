"""계산 칸 — 어댑터가 낸 열로 **새 열**을 만든다(정의의 `computed`). 레시피(`sp-table/1`)는
틀의 것이라 고칠 수 없고, 그 형식에는 여러 열 잇기 · 숫자 · 단위 · 시각대 바꾸기가 없다.

    "computed": {
      "FULL_NAME": {"template": "{LAST} {FIRST}"},
      "WEIGHT_KG": {"number": "WEIGHT_G", "multiply": 0.001, "round": 3},
      "MEASURED_AT": {"datetime": "MEAS_TS", "format": "%Y%m%d%H%M%S",
                      "timezone": "Asia/Seoul"},
      "PART_NO": {"replace": "RAW_PART", "pattern": "^P-", "with": ""},
      "OWNER": {"first": ["OWNER_ID", "CREATOR_ID"]}
    }

- **변환할 때 미러 전체에** 건다(`convert.write_source`) — 받을 때 걸면 규칙을 바꾼 날 옛 행은
  옛 값으로 남아 비교가 섞인다. 미러에는 원천 그대로가 남는다.
- 차례대로 계산한다 — 뒤의 칸이 앞의 계산 칸을 읽어도 된다. 어댑터의 열 이름과 겹치면 안 된다.
- 못 바꾸는 값(숫자가 아님 · 날짜 모양이 아님)은 **빈 값**이 된다 — 짐작해서 채우지 않는다.
  레시피에는 원천이 비운 칸과 같아 보이므로, 못 바꾼 칸은 따로 말한다(`unread` — 비교가 대상의
  값을 지우지 않게, `relay_core.unread`).
- 시각(`datetime`)은 UTC 의 ISO(`2026-11-07T01:00:00Z`)로 낸다. 시각대가 없는 값은 `timezone`
  의 현지 시각으로 읽는다. `"output": "date"` 면 그 시각대의 날짜(`2026-11-07`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from relay_core.records import SourceRecord

OPS = ("template", "number", "datetime", "replace", "first")
_KEYS = {
    "template": {"template"},
    "number": {"number", "multiply", "add", "round"},
    "datetime": {"datetime", "format", "timezone", "output"},
    "replace": {"replace", "pattern", "with"},
    "first": {"first"},
}
_SLOT = re.compile(r"\{([^{}]+)\}")
#: 바꾸기 정규식의 상한 · 바꿀 값의 상한(글자).
PATTERN_MAX = 200
VALUE_MAX = 4000
#: 반복 안의 반복 — 괄호 안에 `*` · `+` · `}` 가 있고 그 괄호 뒤에 다시 반복이 붙은 것.
_NESTED = re.compile(r"\((?:[^()\\]|\\.)*[*+}](?:[^()\\]|\\.)*\)\s*[*+{]")


class ComputeError(ValueError):
    expected = True
    """원인을 문장으로 아는 실패 — 작업 틀이 예외 이름 · 스택 없이 그 문장만 보인다."""


def check(spec: Any, columns: Iterable[str] = ()) -> dict[str, dict[str, Any]]:
    """정의의 `computed` — 모르는 계산 · 칸 · 틀린 정규식 · 시각대는 거절한다. 어댑터의 열과
    겹치는 이름도."""
    if spec is None:
        return {}
    if not isinstance(spec, dict):
        raise ComputeError("computed는 {새 열: 계산} 형식이어야 합니다.")
    taken = set(columns)
    out: dict[str, dict[str, Any]] = {}
    for name, rule in spec.items():
        where = f"computed.{name}"
        if not str(name).strip():
            raise ComputeError("computed의 새 열 이름이 비어 있습니다.")
        if name in taken:
            raise ComputeError(
                f"{where}: 어댑터가 이미 제공하는 열입니다. 다른 이름을 사용하세요."
            )
        if not isinstance(rule, dict):
            raise ComputeError(f"{where}는 {{계산: …}} 객체여야 합니다.")
        ops = [one for one in OPS if one in rule]
        if len(ops) != 1:
            raise ComputeError(f"{where}: 계산은 {' · '.join(OPS)} 중 하나만 지정합니다.")
        op = ops[0]
        unknown = sorted(set(rule) - _KEYS[op])
        if unknown:
            raise ComputeError(f"{where}: 지원하지 않는 항목입니다: {', '.join(unknown)}")
        if op == "first":
            if not isinstance(rule["first"], list) or not rule["first"]:
                raise ComputeError(f"{where}.first는 열 이름의 목록이어야 합니다.")
        elif not isinstance(rule[op], str) or not rule[op].strip():
            raise ComputeError(f"{where}.{op} 값이 비어 있습니다.")
        if op == "replace":
            pattern = str(rule.get("pattern") or "")
            try:
                re.compile(pattern)
            except re.error as failure:
                raise ComputeError(
                    f"{where}.pattern이 올바른 정규식이 아닙니다: {failure}"
                ) from None
            if len(pattern) > PATTERN_MAX or _NESTED.search(pattern):
                # 파이썬의 re 에는 시간 제한이 없다 — `(a+)+` 는 25글자에 0.5초, 한 글자마다
                # 두 배다. 행마다 도는 계산이라 워커가 멈춘다(2026-11-08 보안 점검).
                raise ComputeError(
                    f"{where}.pattern은 {PATTERN_MAX}자 이내여야 하며, 중첩 반복(`(a+)+` "
                    "등)은 사용할 수 없습니다. 값에 따라 처리 시간이 급격히 늘어날 수 "
                    "있습니다."
                )
        if op == "datetime":
            zone = str(rule.get("timezone") or "")
            if zone:
                try:
                    ZoneInfo(zone)
                except (ZoneInfoNotFoundError, ValueError):
                    raise ComputeError(
                        f"{where}.timezone을 인식할 수 없습니다: {zone!r}"
                    ) from None
            if rule.get("output", "utc") not in ("utc", "date"):
                raise ComputeError(f"{where}.output은 utc 또는 date여야 합니다.")
        if op == "number":
            for one in ("multiply", "add"):
                if one in rule and (
                    isinstance(rule[one], bool) or not isinstance(rule[one], int | float)
                ):
                    raise ComputeError(f"{where}.{one} 값은 숫자여야 합니다.")
            places = rule.get("round")
            if places is not None and (
                isinstance(places, bool)
                or not isinstance(places, int)
                or not 0 <= places <= 12
            ):
                raise ComputeError(f"{where}.round는 0~12의 정수여야 합니다.")
        taken.add(str(name))
        out[str(name)] = dict(rule)
    return out


def inputs(rule: Mapping[str, Any]) -> list[str]:
    """그 계산이 읽는 열 — 칸 대응 표가 원천의 자리까지 잇는 데 쓴다."""
    if "template" in rule:
        return _SLOT.findall(str(rule["template"]))
    if "first" in rule:
        return [str(one) for one in rule["first"]]
    for op in ("number", "datetime", "replace"):
        if op in rule:
            return [str(rule[op])]
    return []


def describe(rule: Mapping[str, Any]) -> str:
    """칸 대응 표의 「변환」 한 줄."""
    if "template" in rule:
        return f"결합 {rule['template']}"
    if "number" in rule:
        return f"숫자 * {rule.get('multiply', 1)} + {rule.get('add', 0)}"
    if "datetime" in rule:
        zone = rule.get("timezone") or "UTC"
        return f"시각({zone} → {'날짜' if rule.get('output') == 'date' else 'UTC'})"
    if "replace" in rule:
        return f"치환 /{rule.get('pattern', '')}/"
    return "첫 번째 비어 있지 않은 값"


def _number(text: str, rule: Mapping[str, Any]) -> str:
    cleaned = text.replace(",", "").strip()
    try:
        value = float(cleaned)
    except ValueError:
        return ""
    value = value * float(rule.get("multiply", 1)) + float(rule.get("add", 0))
    places = rule.get("round")
    if places is not None:
        value = round(value, int(places))
    return str(int(value)) if value.is_integer() else repr(value)


def _datetime(text: str, rule: Mapping[str, Any]) -> str:
    raw = text.strip()
    if not raw:
        return ""
    try:
        if rule.get("format"):
            moment = datetime.strptime(raw, str(rule["format"]))
        else:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return ""
    zone = ZoneInfo(str(rule["timezone"])) if rule.get("timezone") else UTC
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    if rule.get("output") == "date":
        return moment.astimezone(zone).date().isoformat()
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def unread(row: Mapping[str, str], rules: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """이 행(계산 칸을 이미 더한 것)에서 **값이 있는데 못 바꾼** 계산 칸 → 원천의 글자.

    숫자 · 시각이 못 바꾼 것이고, 그것을 읽는 뒤의 계산도 못 바꾼 것이다 — 결합(`template`)은
    그 자리가 빠진 채 값이 나온다. 첫 번째 값(`first`)은 다른 칸에서 값을 얻었으면 됐다."""
    out: dict[str, str] = {}
    for name, rule in rules.items():
        text = ""
        if "number" in rule or "datetime" in rule:
            source = str(rule["number"] if "number" in rule else rule["datetime"])
            raw = str(row.get(source) or "").strip()
            text = out.get(source) or ("" if row.get(name) else raw)
        elif "template" in rule:
            used = _SLOT.findall(str(rule["template"]))
            text = next((out[one] for one in used if one in out), "")
        elif "replace" in rule:
            text = out.get(str(rule["replace"]), "")
        elif "first" in rule and not row.get(name):
            text = next((out[str(one)] for one in rule["first"] if str(one) in out), "")
        if text:
            out[name] = text
    return out


def values_with(
    values: Mapping[str, str], rules: Mapping[str, Mapping[str, Any]]
) -> dict[str, str]:
    """행 하나에 계산 칸을 더한 값 — 차례대로(뒤의 계산이 앞의 것을 읽는다)."""
    out = dict(values)
    for name, rule in rules.items():
        if "template" in rule:
            used = _SLOT.findall(str(rule["template"]))
            filled = _SLOT.sub(
                lambda found: out.get(found.group(1), ""), str(rule["template"])
            )
            out[name] = filled.strip() if any(out.get(one) for one in used) else ""
        elif "number" in rule:
            out[name] = _number(out.get(str(rule["number"]), ""), rule)
        elif "datetime" in rule:
            out[name] = _datetime(out.get(str(rule["datetime"]), ""), rule)
        elif "replace" in rule:
            text = out.get(str(rule["replace"]), "")[:VALUE_MAX]
            out[name] = re.sub(
                str(rule.get("pattern") or ""), str(rule.get("with") or ""), text
            )
        elif "first" in rule:
            out[name] = next((out[one] for one in rule["first"] if out.get(one)), "")
    return out


class Rows(Protocol):
    def __len__(self) -> int: ...

    def rows(self) -> Iterator[SourceRecord]: ...


@dataclass
class WithComputed:
    """미러(메모리 · 파일)에 계산 칸을 얹어 원천 표를 쓴다 — `convert.Source` 의 모양."""

    source: Rows
    rules: Mapping[str, Mapping[str, Any]]
    lost: set[str] = field(default_factory=set)
    """원천 표를 쓰며 못 바꾼 값이 나온 계산 칸 — 있으면 어느 행인지 찾는다(`unread`)."""

    def __len__(self) -> int:
        return len(self.source)

    def _rows(self) -> Iterator[SourceRecord]:
        # 못 바꿀 수 있는 계산(숫자 · 시각)이 없으면 볼 것도 없다.
        fallible = any("number" in one or "datetime" in one for one in self.rules.values())
        for one in self.source.rows():
            values = values_with(one.values, self.rules)
            if fallible:
                self.lost.update(unread(values, self.rules))
            yield SourceRecord(
                key=one.key,
                values=values,
                updated_at=one.updated_at,
                deleted=one.deleted,
            )

    def write_csv(self, path: Path) -> Path:
        from relay_core.mirror import write_csv

        return write_csv(self._rows, path)


def wrap(source: Any, rules: Mapping[str, Mapping[str, Any]] | None) -> Any:
    """계산 칸이 있으면 얹고, 없으면 그대로."""
    return WithComputed(source, rules) if rules else source
