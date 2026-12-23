"""변환하지 못한 값 — 원천에는 값이 있는데 레시피가 읽지 못해 **비워진** 칸을 찾는다.

틀의 변환기는 값 매핑(`map`)에 없는 글자 · 날짜나 숫자가 아닌 값 · 대상에 없는 참조를 비워
넣고 보고서(`table-report.txt`)에만 센다. 출력만 보면 **「원천이 비운 칸」 과 「못 읽은 칸」 이
같은 빈 칸**이라, 비교는 둘 다 「원천에서 비워졌다」 로 읽고 대상의 값을 지웠다(2026-12-22 —
원천이 새 코드를 쓰기 시작한 날을 흉내 내니 대상의 값 40건이 지워지고 자동 적용까지 됐다).

변환이 끝난 뒤, 못 읽은 것이 하나라도 있으면 원천 표를 한 번 더 흘려 읽어 **어느 객체의 어느
칸 · 어느 선의 어느 끝**을 못 읽었는지 적는다(`survey`). 비교(`diff.compare_rows`)는 이것을
보고 그 칸 · 그 선을 지우지 않고 대상의 값을 둔다(전송 보류).

**못 읽은 칸은 보낼 줄에서 칸째 뺀다**(`omit`). 대상 SP 는 안 온 칸만 그대로 두고, `null` 은
「비움」 으로 읽는다 — 빈 채로 실으면 이름만 바뀐 객체의 못 읽은 칸까지 지워진다(2026-12-23,
진짜 SP 로 돌려 보고 알았다). 기준에 없는 객체도 마찬가지다: 대상에는 이미 있을 수 있다(운영
허브에 처음 붙는 날 · 사용 중지된 것을 되살리는 날).

그 칸에 대상이 무엇을 들고 있는지 relay 는 모를 수 있다. 그래서 출력 옆에 못 읽은 칸을 적어
두고(`unread.json`, `remember`), 그 출력이 기준이 된 뒤 원천이 그 칸을 **정말 비우면** 비워
보낸다(`emptied`) — 기준에도 값이 없어 견주기만 하면 「변경 없음」 이고, 대상에 옛 값이 남는다.

- **판정은 틀의 것 그대로다** — `sp_table.Mapping` 을 이어받아, 틀이 문제 · 못 맞춘 참조를 적는
  그 자리에서 같이 적는다. 규칙을 여기서 다시 짜면 언젠가 변환과 다른 말을 한다.
- 변환의 결과 · 색인은 건드리지 않는다 — 읽기만 한다.
- **계산 칸**(정의의 `computed`)의 숫자 · 시각도 못 읽으면 빈 값을 낸다. 레시피에는 그냥 빈
  칸이라 틀은 문제로 세지 않는다 — 여기서 함께 본다(`compute.unread`).
- **값 충돌**(같은 식별자인데 행마다 값이 다름)도 같이 둔다 — 틀은 그 칸을 빼고 미해결
  (`unresolved.json`)에 올린다. 예전에는 그것 하나로 실행 전체가 멈춰, 정상 행 999건에 충돌
  1건이 섞이면 한 건도 보내지 않았다(`Unread.clash`).
- 식별자는 메모리에 든다 — 모두 합쳐 `MAX_KEYS` 까지. 넘으면 그 칸은 **「전부」** 로 본다: 그
  칸에서 사라지는 값은 모두 대상에 둔다. 원천의 표기가 통째로 바뀐 날이라 덜 지우는 쪽이 맞다.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from relay_core import compute, sp

#: 실행의 출력 옆에 적는 못 읽은 칸 — `{타입: {칸: [식별자 …]}}`.
FILE = "unread.json"
#: 드는 식별자의 상한 — 칸 · 관계의 것을 모두 합쳐.
MAX_KEYS = 200_000
#: 사유마다 세어 두는 서로 다른 원천 글자의 수 · 보여 주는 예의 수.
MAX_TEXTS = 2_000
EXAMPLES = 5
TEXT_MAX = 80

#: 레시피의 참조 대조가 대상에서 못 찾은 것 — 그 객체가 들어가면 풀린다(`withheld.awaiting`).
ABSENT = "대상에 없는 참조"
#: 틀이 적는 말 → 화면의 말(docs/용어.md). 단위는 틀이 뒤에 그 단위를 붙인다.
_WHY = {
    "대응 없는 값": "값 매핑에 없는 값",
    "날짜가 아닌 값": "날짜로 변환할 수 없는 값",
    "숫자가 아닌 값": "숫자로 변환할 수 없는 값",
    "없음": ABSENT,
    "여러 개": "대상에 여러 건 일치하는 참조",
}
_UNIT = "대응에 없는 단위"
PARSE = "해석기가 처리하지 못한 값"
COMPUTED = "계산 필드가 변환하지 못한 값"
CONFLICT = "값 충돌"
#: 틀의 해석기가 빈 칸에 적는 까닭 — 못 읽은 것이 아니다.
_PARSE_BLANK = "비어 있음"


def why_of(what: str) -> str:
    if what.startswith(_UNIT):
        return f"레시피에 없는 단위{what.removeprefix(_UNIT)}"
    return _WHY.get(what, what)


@dataclass
class Miss:
    """한 자리(타입의 칸 · 관계의 끝)에서 같은 까닭으로 못 읽은 것."""

    owner: str
    """타입 slug — 관계면 「관계 <종류>」."""
    name: str
    """칸 — `key` · `label` · 속성 · 관계의 `src` · `dst` · 관계 속성."""
    why: str
    rows: int = 0
    """원천 행의 수 — 같은 객체의 행이 여럿이면 여럿으로 센다."""
    texts: Counter[str] = field(default_factory=Counter)
    more: bool = False
    """서로 다른 글자가 `MAX_TEXTS` 를 넘어 다 세지 않았다."""

    def note(self, text: str) -> None:
        self.rows += 1
        text = text[:TEXT_MAX]
        if text in self.texts or len(self.texts) < MAX_TEXTS:
            self.texts[text] += 1
        else:
            self.more = True

    def to_json(self) -> dict[str, Any]:
        ranked = sorted(self.texts.items(), key=lambda one: (-one[1], one[0]))
        return {
            "owner": self.owner,
            "name": self.name,
            "why": self.why,
            "rows": self.rows,
            "kinds": len(self.texts),
            "more": self.more,
            "examples": [{"text": text, "rows": rows} for text, rows in ranked[:EXAMPLES]],
        }


@dataclass
class _Ends:
    """관계 하나에서 끝을 못 읽은 행들 — 사라진 선이 그 행의 것일 수 있나를 가린다."""

    src: set[str] = field(default_factory=set)
    """도착점을 못 읽은 행의 출발점."""
    dst: set[str] = field(default_factory=set)
    """출발점을 못 읽은 행의 도착점."""
    blind: bool = False
    """양 끝을 다 못 읽은 행이 있다(또는 너무 많다) — 어느 선인지 가릴 수 없다."""


def _blank(value: Any) -> bool:
    return value is None or value == "" or value == []


class Unread:
    """못 읽은 것 전부 — 비교가 묻는 것은 `keep` · `omit` · `emptied` · `keeps_object` ·
    `keeps_link` 다."""

    def __init__(self, aggregates: Mapping[tuple[str, str], tuple[str, str]]) -> None:
        self._aggregates = aggregates
        """모으는 칸 — (타입, 칸) → (모드, 잇는 글자)."""
        self.misses: dict[tuple[str, str, str], Miss] = {}
        self.clashes: dict[tuple[str, str], Miss] = {}
        """값 충돌 — (타입 또는 「관계 <종류>」, 칸)."""
        self._cells: dict[str, dict[str, set[str] | None]] = {}
        """타입 → 칸 → 그 칸을 믿지 않는 객체의 식별자(None 이면 전부)."""
        self._clashed: Counter[tuple[str, str]] = Counter()
        """그 칸에서 값 충돌만으로 든 객체의 수 — 변환하지 못한 값의 수에서 뺀다."""
        self._keyless: set[str] = set()
        """식별자를 못 읽은 행이 있는 타입."""
        self._ends: dict[tuple[str, str], _Ends] = {}
        self._held = 0

    def __bool__(self) -> bool:
        return bool(self._cells or self._keyless or self._ends or self.misses or self.clashes)

    # --- 적기 ----------------------------------------------------------------------

    def _miss(self, owner: str, name: str, why: str, text: str) -> None:
        one = self.misses.get((owner, name, why))
        if one is None:
            one = self.misses[(owner, name, why)] = Miss(owner, name, why)
        one.note(text)

    def _room(self) -> bool:
        self._held += 1
        return self._held <= MAX_KEYS

    def hold(self, slug: str, name: str, key: str) -> None:
        """그 객체의 그 칸은 이번 출력의 것을 믿지 않는다."""
        cells = self._cells.setdefault(slug, {})
        found = cells.setdefault(name, set())
        if found is None or key in found:
            return
        if self._room():
            found.add(key)
        else:
            self._held -= len(found)
            cells[name] = None

    def cell(self, slug: str, name: str, key: str, why: str, text: str) -> None:
        self._miss(slug, name, why, text)
        self.hold(slug, name, key)

    def keyless(self, slug: str, why: str, text: str) -> None:
        """식별자를 못 읽은 행 — 그 행이 어느 객체였는지 모른다."""
        self._miss(slug, "key", why, text)
        self._keyless.add(slug)

    def end(self, slug: str, relation: str, src: str | None, dst: str | None) -> None:
        """끝을 못 읽은 행 — 못 읽은 끝은 None 이다."""
        ends = self._ends.setdefault((slug, relation), _Ends())
        if ends.blind:
            return
        if (src is None) == (dst is None):
            ends.blind = True
            return
        into, value = (ends.dst, dst) if src is None else (ends.src, src)
        if value in into:
            return
        if self._room():
            into.add(str(value))
        else:
            self._held -= len(ends.src) + len(ends.dst)
            ends.src, ends.dst, ends.blind = set(), set(), True

    def note(self, owner: str, name: str, why: str, text: str) -> None:
        """세기만 한다 — 대상 SP 는 관계 속성을 **합쳐** 두므로(안 보낸 속성은 그대로다) 못
        읽어도 지워지지 않는다."""
        self._miss(owner, name, why, text)

    def clash(self, owner: str, name: str, key: str | None, text: str) -> None:
        """값 충돌 — `key` 는 객체의 식별자, 관계 속성이면 None(지워지지 않아 세기만 한다).
        못 읽은 값이 섞여 갈린 칸은 이미 센 것이라 다시 세지 않는다."""
        if key is not None:
            held = self._cells.get(owner, {}).get(name, ())
            if held is not None and key in held:
                return
            self.hold(owner, name, key)
            self._clashed[(owner, name)] += 1
        one = self.clashes.get((owner, name))
        if one is None:
            one = self.clashes[(owner, name)] = Miss(owner, name, CONFLICT)
        one.note(text)

    # --- 묻기 ----------------------------------------------------------------------

    def _has(self, slug: str, name: str, key: str) -> bool:
        cells = self._cells.get(slug)
        if cells is None or name not in cells:
            return False
        found = cells[name]
        return found is None or key in found

    def keep(
        self, slug: str, key: str, row: Mapping[str, Any], before: Mapping[str, Any]
    ) -> dict[str, Any]:
        """대상의 값을 그대로 둘 칸 → 그 값(기준의 것). `before` 는 기준의 줄(빈 칸을 뺀 모양 —
        `diff._clean`)이다. 기준에 값이 없던 칸은 둘 것이 없다.

        **모으는 칸**(`collect` · `join`)은 읽은 것만 모인다. 기준에 있던 것이 하나라도 빠졌을
        때만 둔다 — 못 읽은 것이 그것일 수 있다. 늘기만 했으면 그대로 보낸다: 늘 못 읽는 표기
        하나가 그 칸의 다른 변경을 끝없이 막지 않게."""
        out: dict[str, Any] = {}
        for name in self._cells.get(slug, ()):
            value = before.get(name)
            if value is None or not self._has(slug, name, key):
                continue
            now = row.get(name)
            if now == value:
                continue
            mode = self._aggregates.get((slug, name))
            if mode is not None and not _loses(value, now, mode):
                continue
            out[name] = value
        return out

    def omit(self, slug: str, key: str, row: Mapping[str, Any]) -> list[str]:
        """못 읽어서 **빈** 칸 — 보낼 줄에서 칸째 뺀다(대상은 `null` 을 「비움」 으로 읽는다).
        이름은 빼지 않는다: 이름의 `null` 은 「안 보냄」 이고, 틀의 검사가 그 자리를 본다."""
        return [
            name
            for name in self._cells.get(slug, ())
            if name != "label" and _blank(row.get(name)) and self._has(slug, name, key)
        ]

    def emptied(
        self,
        slug: str,
        key: str,
        row: Mapping[str, Any],
        before: Mapping[str, Any],
        now: Unread | None,
    ) -> list[str]:
        """기준을 만든 실행은 못 읽었는데(이 `Unread`) **지금은 원천이 비운** 칸 — 비워 보낸다.
        기준에 값이 있으면 여느 비교가 말하므로 없는 것만."""
        return [
            name
            for name in self._cells.get(slug, ())
            if name != "label"
            and name not in before
            and _blank(row.get(name))
            and self._has(slug, name, key)
            and not (now is not None and now._has(slug, name, key))
        ]

    def keeps_object(self, slug: str) -> bool:
        """사라진 객체를 두나 — 그 타입에 식별자를 못 읽은 행이 있으면 그 행의 것일 수 있다."""
        return slug in self._keyless

    def keeps_link(self, slug: str, ident: Iterable[Any]) -> bool:
        """사라진 선(`diff._edge_id` 의 차례)을 두나 — 출발점이 같고 도착점을 못 읽은 행, 또는
        도착점이 같고 출발점을 못 읽은 행이 있으면 그 행의 선일 수 있다."""
        src, relation, dst, *_period = ident
        ends = self._ends.get((slug, str(relation)))
        if ends is None:
            return False
        return ends.blind or str(src) in ends.src or str(dst) in ends.dst

    def why(self, slug: str, name: str) -> str:
        """그 칸을 보내지 않은 까닭 — 여럿이면 이어 적는다."""
        at = (slug, name)
        found = [one.why for one in self.misses.values() if (one.owner, one.name) == at]
        if at in self.clashes:
            found.append(CONFLICT)
        return " · ".join(dict.fromkeys(found))

    # --- 세기 ----------------------------------------------------------------------

    @property
    def count(self) -> int:
        """못 읽은 것의 수 — 객체의 칸은 객체마다 하나(행이 여럿이어도), 나머지는 행마다."""
        total = 0
        seen: set[tuple[str, str]] = set()
        for one in self.misses.values():
            at = (one.owner, one.name)
            held = self._cells.get(one.owner, {}).get(one.name)
            if held is None:
                total += one.rows
            elif at not in seen:
                seen.add(at)
                total += len(held) - self._clashed[at]
        return total

    @property
    def conflicts(self) -> int:
        """값 충돌의 수 — 객체의 칸 · 선의 속성마다 하나."""
        return sum(one.rows for one in self.clashes.values())

    def forget(self, slug: str, key: str) -> None:
        """그 객체의 칸을 모두 잊는다 — 그 줄을 다른 출력의 것으로 바꿨다."""
        for held in self._cells.get(slug, {}).values():
            if held is not None:
                held.discard(key)

    def remember(self, run: Path) -> None:
        """못 읽은 칸을 출력 옆에 적는다(`FILE`) — 없으면 있던 것을 지운다. 「전부」 로 본 칸은
        적지 않는다: 다음에 그 칸이 빈 객체를 모두 「비웠다」 로 읽게 된다."""
        cells = {
            slug: {name: sorted(keys) for name, keys in sorted(found.items()) if keys}
            for slug, found in sorted(self._cells.items())
        }
        body = {slug: one for slug, one in cells.items() if one}
        if body:
            (run / FILE).write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        else:
            (run / FILE).unlink(missing_ok=True)

    def to_json(self) -> list[dict[str, Any]]:
        """자리마다 한 줄 — 많은 차례."""
        found = [*self.misses.values(), *self.clashes.values()]
        ranked = sorted(found, key=lambda one: (-one.rows, one.owner, one.name))
        return [one.to_json() for one in ranked]


def recall(run: Path | None) -> Unread:
    """그 출력을 만든 실행이 못 읽은 칸(`remember`) — 적은 것이 없으면(옛 출력) 빈 것이다."""
    found = Unread({})
    file = run / FILE if run is not None else None
    if file is not None and file.is_file():
        for slug, cells in json.loads(file.read_text(encoding="utf-8")).items():
            found._cells[slug] = {name: set(keys) for name, keys in cells.items()}
            found._held += sum(len(keys) for keys in cells.values())
    return found


def carry(standing: Path, was: Unread, objects: Iterable[tuple[str, str]]) -> None:
    """기준이 될 출력(`standing`)에서 `objects`(타입, 식별자)의 줄은 **지난 기준의 것**이다 —
    그때 못 읽은 칸(`was`)이 그 줄을 따라온다. 다른 줄의 것은 옮기지 않는다: 이미 비워 보낸
    칸이 모르는 칸으로 되돌아가 실행마다 또 비워 보내게 된다."""
    now = recall(standing)
    if not was and not now:
        return
    for slug, key in objects:
        now.forget(slug, key)
        for name in was._cells.get(slug, ()):
            if was._has(slug, name, key):
                now.hold(slug, name, key)
    now.remember(standing)


def _loses(before: Any, now: Any, mode: tuple[str, str]) -> bool:
    """모은 값에서 기준에 있던 것이 빠졌나."""

    def parts(value: Any) -> set[str]:
        if value is None:
            return set()
        if isinstance(value, list):
            return {str(one) for one in value}
        return set(str(value).split(mode[1])) if mode[0] == "join" else {str(value)}

    return bool(parts(before) - parts(now))


# --------------------------------------------------------------------------
# 찾기
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Look:
    """더 볼 것 — 계산 칸의 규칙과, 원천 표를 쓰며 못 읽은 값이 나온 계산 칸."""

    rules: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    lost: frozenset[str] = frozenset()

    @classmethod
    def of(cls, source: Any) -> Look:
        """계산 칸을 얹은 미러(`compute.WithComputed`)에서 — 원천 표를 **쓴 뒤에** 부른다(어느
        칸을 못 읽었는지는 쓰면서 안다). 계산 칸이 없는 미러면 빈 것이다."""
        rules = getattr(source, "rules", None) or {}
        return cls(rules, frozenset(getattr(source, "lost", ())))


@dataclass(frozen=True)
class Noise:
    """변환의 통계가 「못 읽은 것이 있다」 고 말하는 자리 — 이 자리만 다시 본다."""

    places: frozenset[tuple[str, str]] = frozenset()
    parsers: frozenset[str] = frozenset()

    def __bool__(self) -> bool:
        return bool(self.places or self.parsers)


def noise_of(mapping: Any) -> Noise:
    """전체 변환이 끝난 `Mapping` 의 통계에서."""
    places = {at for at, one in mapping.stats.items() if one.problems}
    places |= {at for at, one in mapping.match_stats.items() if one.misses}
    parsers = {
        name
        for name, one in mapping.parsers.items()
        if any(reason != _PARSE_BLANK for reason in one.stats.failures)
    }
    return Noise(frozenset(places), frozenset(parsers))


def noise_in(totals: Mapping[str, Any]) -> Noise:
    """증분 변환의 통계(`incremental._combine`)에서 — 해석기를 쓰는 레시피는 증분이 아니다."""
    places = {at for at, found in totals["stats"].items() if found}
    places |= {at for at, one in totals["match"].items() if one["misses"]}
    return Noise(frozenset(places))


def _probe(spec: dict[str, Any], got: Any, matchers: Mapping[str, Any]) -> Any:
    class Probe(sp.table.Mapping):  # type: ignore[misc]
        """틀의 `Mapping` — 못 읽은 것을 `missed` 에 (까닭, 원천 글자)로 적는다."""

        def __init__(self) -> None:
            super().__init__(spec, got, keys=lambda _target: set())
            self.matchers = dict(matchers)
            self.missed: list[tuple[str, str]] = []
            self.lost: Mapping[str, str] = {}

        def _problem(self, at: tuple[str, str], what: str, text: str) -> None:
            self.missed.append((why_of(what), text))

        def _match(
            self, rule: dict[str, Any], text: str, number: int, *, at: tuple[str, str]
        ) -> Any:
            found = super()._match(rule, text, number, at=at)
            if found is None:
                matcher = self.matchers[str(rule["keys"]).strip()]
                _key, outcome = matcher.find(text, prefix=bool(rule.get("prefix")))
                self.missed.append((why_of(outcome), text))
            return found

        def value(
            self, one: dict[str, Any], number: int, row: dict[str, str], *, at: tuple[str, str]
        ) -> Any:
            found = super().value(one, number, row, at=at)
            if any(name in one for name in (*sp.table.AGGREGATES, "value", "key_of")):
                return found  # 안쪽의 `value` 가 이미 봤다
            if "parser" in one:
                parser = self.parsers[str(one["parser"])]
                parsed = parser.parse(number, row)
                if parsed.failure and parsed.failure != _PARSE_BLANK:
                    self.missed.append((PARSE, str(row.get(parser.column) or "").strip()))
            elif str(one.get("column")) in self.lost:
                self.missed.append((COMPUTED, self.lost[str(one["column"])]))
            return found

        def read(self, one: Any, number: int, row: dict[str, str]) -> tuple[Any, list[Any]]:
            """(값, 못 읽은 것들)."""
            self.missed = []
            value = self.value(one, number, row, at=("", ""))
            return value, self.missed

        def forget(self) -> None:
            self.stats.clear()
            self.match_stats.clear()
            self.match_unresolved.clear()
            for parser in self.parsers.values():
                getattr(parser, "_cache", {}).clear()
                parser.stats = sp.table.ParserStats()

    return Probe()


def _noisy(mapping: Any, one: Any, at: tuple[str, str], noise: Noise, look: Look) -> bool:
    """이 칸의 규칙이 이번 변환에서 무언가를 못 읽었나."""
    if not isinstance(one, dict):
        return False
    for mode in sp.table.AGGREGATES:
        if mode in one:
            return _noisy(mapping, one[mode], at, noise, look)
    if "value" in one:
        return False
    if "key_of" in one:
        slug = str(one["key_of"])
        return _noisy(mapping, mapping.by_slug[slug]["key"], (slug, "key"), noise, look)
    if "parser" in one:
        return str(one["parser"]) in noise.parsers
    if str(one.get("column")) in look.lost:
        return True
    if (one.get("match") or {}).get("on_missing") == "keep":
        return False  # 못 맞춰도 원천의 글자를 그대로 보낸다
    return at in noise.places


def aggregates_of(spec: Mapping[str, Any]) -> dict[tuple[str, str], tuple[str, str]]:
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for one in spec.get("types") or []:
        named = {"label": one.get("label"), **(one.get("fields") or {})}
        for name, rule in named.items():
            found = sp.table._aggregate_of(rule)
            if found is not None:
                out[(str(one["type_slug"]), str(name))] = found
    return out


def survey(
    spec: dict[str, Any],
    got: Any,
    matchers: Mapping[str, Any],
    noise: Noise,
    look: Look,
) -> Unread:
    """원천 표(`got`)를 한 번 흘려 읽어 못 읽은 칸 · 선의 끝을 적는다. `matchers` 는 변환이 쓴
    참조 대조 — 별칭 · 이름으로 푼 답까지 같아야 한다. 볼 것이 없으면 표를 읽지 않는다."""
    found = Unread(aggregates_of(spec))
    if not noise and not look.lost:
        return found
    probe = _probe(spec, got, matchers)

    def noisy(one: Any, owner: str, name: str) -> bool:
        return _noisy(probe, one, (owner, name), noise, look)

    types: list[tuple[str, Any, list[tuple[str, Any]]]] = []
    for one in probe.types:
        slug = str(one["type_slug"])
        named = {"label": one.get("label") or one["key"], **(one.get("fields") or {})}
        picked = [(str(name), rule) for name, rule in named.items() if noisy(rule, slug, name)]
        if picked or noisy(one["key"], slug, "key"):
            types.append((slug, one["key"], picked))
    edges: list[tuple[str, str, Any, Any, list[tuple[str, Any]]]] = []
    for one in probe.relations:
        relation = str(one["relation"])
        owner = f"관계 {relation}"
        named = dict(one.get("properties") or {})
        if "evidence_note" in one:
            named["evidence_note"] = one["evidence_note"]
        picked = [
            (str(name), rule) for name, rule in named.items() if noisy(rule, owner, name)
        ]
        if picked or noisy(one["src"], owner, "src") or noisy(one["dst"], owner, "dst"):
            edges.append((str(one["type_slug"]), relation, one["src"], one["dst"], picked))
    if not types and not edges:
        return found

    for count, (number, row) in enumerate(got.rows, start=1):
        probe.lost = compute.unread(row, look.rules) if look.lost else {}
        for slug, key_rule, picked in types:
            key, missed = probe.read(key_rule, number, row)
            if key in (None, ""):
                for why, text in missed:
                    found.keyless(slug, why, text)
                continue
            for name, rule in picked:
                _value, missed = probe.read(rule, number, row)
                for why, text in missed:
                    found.cell(slug, name, str(key), why, text)
        for slug, relation, src_rule, dst_rule, picked in edges:
            src, src_missed = probe.read(src_rule, number, row)
            dst, dst_missed = probe.read(dst_rule, number, row)
            ends = [("src", src, src_missed), ("dst", dst, dst_missed)]
            if any(value in (None, "") and not missed for _name, value, missed in ends):
                continue  # 원천이 비운 끝 — 이 행은 원래 선을 만들지 않는다
            unread = {name for name, value, missed in ends if missed and value in (None, "")}
            for name, _value, missed in ends:
                for why, text in missed if name in unread else []:
                    found.note(f"관계 {relation}", name, why, text)
            if unread:
                found.end(
                    slug,
                    relation,
                    None if "src" in unread else str(src),
                    None if "dst" in unread else str(dst),
                )
                continue
            for name, rule in picked:
                _value, missed = probe.read(rule, number, row)
                for why, text in missed:
                    found.note(f"관계 {relation}", name, why, text)
        if count % 1000 == 0:
            probe.forget()
    return found
