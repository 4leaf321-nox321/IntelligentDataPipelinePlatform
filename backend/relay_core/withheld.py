"""전송 보류 — 이번 실행이 **보내지 않고 남긴 것**의 보고(`withheld.json`).

문제가 있는 것 하나 때문에 나머지를 멈추지 않고, 그렇다고 조용히 넘기지도 않는다: 보내지 않은
것은 사유 · 예 · 건수와 함께 여기 남아 화면 · 알림 · 자동 적용의 기준이 된다.

    변환하지 못한 값    원천에 값이 있는데 레시피가 읽지 못한 칸 · 관계의 끝(`unread`)
    값 충돌           같은 식별자인데 원천의 행마다 값이 다른 칸(`unread.clash`)
    거부된 행          대상 SP 가 받지 않는 행(`refused`)

보고는 두 곳에 쓴다 — 작업 폴더의 맨 위(지금의 것, 화면이 읽는다)와, 보류한 것이 있으면 그
실행의 출력 폴더(`runs/<때>/`). 출력이 기준이 되면 **마지막 적용 때의 보류 건수**가 거기 있다 —
자동 적용과 알림은 수가 아니라 그때보다 는 만큼을 본다(`growth`). 늘 못 읽는 값이 몇 건 있는
원천을 날마다 문제로 세지 않게.

**거부된 행은 물어봐야 안다.** 보낼 내용이 지난 실행과 같아 대상에 다시 묻지 않은 실행은 그때의
답을 이어 적는다(`Report.carry` — `asked` 의 지문으로 같은지 본다).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from relay_core.kept import Tally
from relay_core.refused import Refused
from relay_core.state import Workdir
from relay_core.unread import ABSENT, Unread

FILE = "withheld.json"
#: 한 줄 요약에 적는 자리의 수 · 거부된 행의 수 · 사유의 글자 수.
SHOWN = 3
SHOWN_ROWS = 2
WHY_MAX = 120
#: 거부된 행의 예 — 타입(관계 종류)마다.
EXAMPLES = 20
#: 대상이 **전부** 거부한 내용을 타이머 실행이 다시 묻기까지의 초 — 몇 분마다 도는
#: 파이프라인이 같은 답을 받으려고 대상에 오류 난 미리 보기를 쌓지 않게.
RECHECK_SECONDS = 3600


@dataclass
class Report:
    at: str
    run: str
    unread: int = 0
    """변환하지 못한 값."""
    conflicts: int = 0
    """값 충돌."""
    refused: int = 0
    """거부된 행."""
    kept: int = 0
    """앞의 둘 가운데 **기준에 있던** 값 · 객체 · 관계를 그대로 둔 수. 나머지는 대상에 값이
    없다는 뜻이 아니다 — 기준이 모를 뿐이고(처음 붙은 날), 그것도 보내지 않아 그대로다."""
    before: int = 0
    """마지막 적용 때의 전송 보류 건수."""
    places: list[dict[str, Any]] = field(default_factory=list)
    """자리(타입의 속성 · 관계의 끝)와 사유마다 한 줄 — 원천의 예시 값까지."""
    refusals: list[dict[str, Any]] = field(default_factory=list)
    """거부된 행 — 타입(관계 종류)마다 한 줄, 식별자와 대상의 말을 예로."""
    asked: dict[str, Any] = field(default_factory=dict)
    """대상에 물은 내용 — `{"digest", "at", "whole"}`. `whole` 이면 거부된 행을 빼니 남은 것이
    없었다."""

    @property
    def count(self) -> int:
        return self.unread + self.conflicts + self.refused

    def refuse(self, rows: Iterable[Refused], digest: str, *, at: str, whole: bool) -> None:
        """대상에 물은 결과 — 이어 적은 지난 답(`carry`)은 버리고 새로 적는다."""
        self.refused, self.refusals = 0, []
        for one in rows:
            self.refused += 1
            _tally(self.refusals, one)
        self.asked = {"digest": digest, "at": at, "whole": whole}

    def carry(self, last: Any, digest: str) -> None:
        """지난 보고 `last` 가 **같은 내용**을 물은 것이면 그때 거부된 행을 이어 적는다."""
        asked = last.get("asked") if isinstance(last, dict) else None
        if not isinstance(asked, dict) or asked.get("digest") != digest:
            return
        self.refused = int(last.get("refused") or 0)
        self.refusals = list(last.get("refusals") or [])
        self.asked = asked

    def refused_lately(self) -> bool:
        """같은 내용을 방금(`RECHECK_SECONDS`) 물었고, 대상이 전부 거부했나."""
        if not self.asked.get("whole"):
            return False
        try:
            then = datetime.strptime(str(self.asked.get("at")), "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return False
        age = (datetime.now(UTC) - then.replace(tzinfo=UTC)).total_seconds()
        return 0 <= age < RECHECK_SECONDS

    def to_json(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "run": self.run,
            "count": self.count,
            "before": self.before,
            "unread": self.unread,
            "conflicts": self.conflicts,
            "refused": self.refused,
            "kept": self.kept,
            "places": self.places,
            "refusals": self.refusals,
            "asked": self.asked,
        }


def _tally(refusals: list[dict[str, Any]], one: Refused) -> None:
    for found in refusals:
        if found["owner"] == one.owner and found["gone"] == one.gone:
            break
    else:
        found = {"owner": one.owner, "gone": one.gone, "rows": 0, "examples": []}
        refusals.append(found)
    found["rows"] += 1
    if one.absent:
        found["absent"] = int(found.get("absent") or 0) + 1
    if len(found["examples"]) < EXAMPLES:
        found["examples"].append({"key": one.text, "why": one.message})


def build(at: str, run: str, unread: Unread | None, kept: Tally, *, before: int = 0) -> Report:
    out = Report(at=at, run=run, before=before)
    if not unread:
        return out
    out.unread, out.conflicts, out.kept = unread.count, unread.conflicts, kept.total
    for one in unread.to_json():
        owner, name = str(one["owner"]), str(one["name"])
        if name == "key":
            stay = kept.objects.get(owner, 0)
        elif owner.startswith("관계 "):
            stay = kept.links.get(owner.removeprefix("관계 "), 0) if name in _ENDS else 0
        else:
            stay = kept.fields.get((owner, name), 0)
        out.places.append({**one, "kept": stay})
    return out


_ENDS = ("src", "dst")


def write(work: Workdir, report: Report, standing: Path | None = None) -> None:
    """`standing` 은 적용되면 기준이 될 출력(`runs/<때>-kept`) — 이번 출력과 따로 있으면 거기도
    적는다."""
    body = report.to_json()
    if report.count:
        for folder in (work.path(report.run), standing):
            if folder is not None:
                _put(folder, body)
    work.write_json(FILE, body)


def _put(folder: Path, body: dict[str, Any]) -> None:
    text = json.dumps(body, ensure_ascii=False, indent=2)
    (folder / FILE).write_text(text, encoding="utf-8")


def add(work: Workdir, standing: Path, rows: Iterable[Refused]) -> dict[str, Any]:
    """적용하다가(나눠 보내는 뒤 조각) 거부된 행을 더 적는다 — 기준이 될 출력의 보고와 지금의
    보고에. 지금의 보고를 돌려준다."""
    rows = list(rows)

    def more(body: Any) -> dict[str, Any]:
        out: dict[str, Any] = body if isinstance(body, dict) else {}
        out = out or Report(at="", run=f"runs/{standing.name}").to_json()
        for one in rows:
            _tally(out.setdefault("refusals", []), one)
        for name in ("refused", "count"):
            out[name] = int(out.get(name) or 0) + len(rows)
        return out

    _put(standing, more(_in(standing)))
    now = more(work.read_json(FILE))
    work.write_json(FILE, now)
    return now


def _in(folder: Path) -> dict[str, Any] | None:
    file = folder / FILE
    if not file.is_file():
        return None
    try:
        body = json.loads(file.read_text(encoding="utf-8"))
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def count_in(folder: Path | None) -> int:
    """그 출력을 만든 실행의 전송 보류 건수 — 없으면(옛 출력) 0."""
    body = _in(folder) if folder is not None else None
    try:
        return int((body or {}).get("count") or 0)
    except (ValueError, TypeError):
        return 0


def growth(found: dict[str, Any] | None) -> int:
    """마지막 적용 때보다 는 건수."""
    one = found or {}
    return max(0, int(one.get("count") or 0) - int(one.get("before") or 0))


def awaiting(found: dict[str, Any] | None) -> int:
    """**대상에 없는 객체를 가리켜** 보내지 못한 건수 — 다른 파이프라인이 그 객체를 넣으면
    풀린다. 나머지(못 읽은 값 · 빈 이름)는 다시 돌려도 그대로다."""
    one = found or {}
    places = sum(
        int(row.get("rows") or 0)
        for row in one.get("places") or []
        if row.get("why") == ABSENT
    )
    return places + sum(int(row.get("absent") or 0) for row in one.get("refusals") or [])


def _place(one: dict[str, Any]) -> str:
    return f"{one['owner']}.{one['name']}: {one['why']} {int(one['rows']):,}건"


def sentence(found: dict[str, Any]) -> str:
    """보고(`Report.to_json` · `withheld.json`)의 한 줄 — 실행 결과와 알림이 같이 쓴다. 보류한
    것이 없으면 빈 글."""
    refused, refusals = int(found.get("refused") or 0), found.get("refusals") or []
    named = [
        f"{name} {number:,}건"
        for name, number in (
            ("변환하지 못한 값", int(found.get("unread") or 0)),
            ("값 충돌", int(found.get("conflicts") or 0)),
        )
        if number
    ]
    if not named:
        return refused_sentence(refused, refusals)
    places = found.get("places") or []
    shown = ", ".join(_place(one) for one in places[:SHOWN])
    more = len(places) - SHOWN
    shown += f" 외 {more}개 항목" if more > 0 else ""
    kept = int(found.get("kept") or 0)
    stay = f" 대상의 기존 값 {kept:,}건은 유지합니다." if kept else ""
    text = f"{' · '.join(named)}을 전송하지 않았습니다({shown}).{stay} "
    return text + refused_sentence(refused, refusals)


def refused_sentence(count: int, refusals: Iterable[dict[str, Any]]) -> str:
    if not count:
        return ""
    rows = [
        f"{one['owner']} {row['key']}: {str(row['why'])[:WHY_MAX].rstrip('. ')}"
        for one in refusals
        for row in one["examples"][:SHOWN_ROWS]
    ][:SHOWN_ROWS]
    more = f" 외 {count - len(rows):,}건" if count > len(rows) else ""
    return (
        f"대상이 거부한 행 {count:,}건을 제외했습니다({' / '.join(rows)}{more}). 원인이 "
        "해결되면 다음 실행에서 다시 전송합니다. "
    )


def refused_text(rows: Iterable[Refused]) -> str:
    """보고 없이 한 줄만 — 보정 계획처럼 전송 보류로 세지 않는 것."""
    refusals: list[dict[str, Any]] = []
    rows = list(rows)
    for one in rows:
        _tally(refusals, one)
    return refused_sentence(len(rows), refusals)
