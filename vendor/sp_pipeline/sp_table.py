#!/usr/bin/env python3
"""표(CSV · 엑셀 .xlsx) → 실행 폴더 — **규칙으로** 옮기는 정제.

    python sp_table.py <대응.json> <원천.csv> runs/2026-09-13-plm-models

한 행에 여러 타입이 섞인 표(프로젝트 · 과제 · 모델이 한 줄에)를 **대응 파일**대로 타입마다
나눠 실행 폴더를 만든다. 그 뒤는 여느 실행과 같다 — `sp_pipeline.py validate · preview ·
apply`.

- 행마다 AI 가 판단하지 않는다. 같은 원천과 같은 대응이면 **늘 같은 결과**가 나온다.
- 같은 식별자가 여러 행에 나오면 한 객체로 모은다. **행마다 값이 다르면 짐작하지 않고**
  `unresolved.json` 에 올린다 — 그 칸이 사실은 윗단계가 아니라 행의 속성이라는 신호다.
- 이름 안에 뜻이 박힌 코드(`모델_지역_버전_사업자`)는 **해석기**로 조각을 칸에 나눈다.
  못 나눈 행은 넣되 조각 칸을 비우고 보고서에 올린다.
- 보고서(`table-report.txt`)는 값을 **가린 패턴**(영문 A · 숫자 9 · 한글 가)으로만 적는다 —
  사내 데이터를 들고 나오지 않고도 결과를 옮겨 규칙을 고칠 수 있다.

대응 파일의 모양은 같은 폴더의 `AGENTS.md` 가 정본이다. 표준 라이브러리만 쓴다.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Any
from xml.etree import ElementTree

import sp_pipeline as pipeline
import sp_work

FORMAT = "sp-table/1"
REPORT = "table-report.txt"
ENCODINGS = ("utf-8-sig", "cp949")
"""엑셀이 저장한 CSV 는 대개 둘 중 하나다 — BOM 붙은 UTF-8, 또는 한글 윈도의 CP949."""
# 날짜 — 플랫폼의 값 변환(`backend/app/modules/ontology/conversion.py`)과 **같은 모양**만
# 받는다. 갈리면 키트가 「날짜 아님」 이라 보고한 값을 플랫폼은 받고(그 보고를 믿은 AI 가
# 칸을 숫자 · 글로 정의한다), 거꾸로도 된다. 키트는 플랫폼 코드를 못 가져가므로 따로 두고,
# 값 → ISO · 표기 표(`tests/date_cases.json`)를 양쪽 시험이 함께 읽는다.
_DATE_SEP = re.compile(r"^(\d{4})([-./])\s*(\d{1,2})\2\s*(\d{1,2})\.?$")
_DATE_KO = re.compile(r"^(\d{4})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일$")
_DATE_COMPACT = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
#: 연월만 — 그 달 1일(월 집계 표의 「2026-09」 · 「202609」 · 「2026년 9월」).
_MONTH_SEP = re.compile(r"^(\d{4})([-./])\s*(\d{1,2})\.?$")
_MONTH_KO = re.compile(r"^(\d{4})\s*년\s*(\d{1,2})\s*월$")
_MONTH_COMPACT = re.compile(r"^(\d{4})(\d{2})$")
_MONTH_YEARS = range(1900, 2200)
PLAUSIBLE_YEARS = range(1900, 2100)
"""날짜로 **알아볼** 해(조사 · 정의 초안) — 옮길 때(`date`)는 이 밖도 받는다(플랫폼과 같다)."""
BLANK = "<blank>"
DATE = "<date>"
TOP = 10
BOUNDARIES = "_-/. "
"""참조 대조에서 「앞부분」 을 가르는 자리 — 코드가 끊기는 글자."""
MATCH_OUTCOMES = (
    "그대로",
    "대소문자만 다름",
    "앞부분이 하나",
    "별칭·이름으로",
    "여러 개",
    "없음",
)
ON_MISSING = ("blank", "unresolved", "keep")
AGGREGATES = ("collect", "join")
"""**여러 행의 값을 하나로 모으는 칸.** 같은 식별자가 여러 행에 나올 때, 값이 갈리는 것이
오류가 아니라 **그것이 답인** 칸이 있다 — 별칭 여럿, 담당자 여럿, 줄마다 다른 메모.
`collect` 는 목록으로, `join` 은 한 글로 잇는다."""

Stop = pipeline.Stop


def mask(value: str) -> str:
    """값을 모양만 남긴다 — `SM-F907N_KOR` → `AA-A999A_AAA`."""
    out: list[str] = []
    for char in value:
        if "가" <= char <= "힣" or "ㄱ" <= char <= "ㆎ":
            out.append("가")
        elif char.isdigit():
            out.append("9")
        elif char.isalpha():
            out.append("A")
        else:
            out.append(char)
    return "".join(out)


#: 대응이 원천의 열을 가리키는 자리 — 값 뽑기(`column`) · 해석기의 검증(`suffix_of` ·
#: `when_column`).
_COLUMN_KEYS = ("column", "suffix_of", "when_column")


def used_columns(spec: dict[str, Any]) -> set[str]:
    """대응 파일이 읽는 원천의 열 — 타입 · 관계 · 해석기 어디서든."""
    out: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _COLUMN_KEYS and isinstance(value, str):
                    out.add(value.strip())
                else:
                    walk(value)
        elif isinstance(node, list):
            for one in node:
                walk(one)

    walk([spec.get("types"), spec.get("relations"), spec.get("parsers")])
    return out


def unused_columns(
    table: Table, spec: dict[str, Any], decided: str = ""
) -> list[dict[str, Any]]:
    """대응에 안 쓴 열마다 찬 행 수 · 가린 모양 · 결정기록에 이름이 있나(ADR 0115).

    대응에 안 쓴 열은 실행 폴더에 아무 흔적도 없이 버려졌다 — 원천에 새 열이 생겨도, 쓸 열을
    빠뜨려도 아무도 몰랐다. 결정기록(`decided` — `결정기록.md` 의 글)에 그 열 이름이 있으면
    사람이 이미 정한 것으로 본다."""
    used = used_columns(spec)
    out: list[dict[str, Any]] = []
    for name in table.header:
        if name in used:
            continue
        values = [str(row.get(name) or "").strip() for _number, row in table.rows]
        filled = [one for one in values if one]
        out.append(
            {
                "column": name,
                "filled": len(filled),
                "rows": len(values),
                "shape": _top(Counter(mask(one) for one in filled), 3) if filled else "",
                "decided": bool(decided) and name in decided,
            }
        )
    return out


def _top(counter: Counter[str], limit: int = TOP) -> str:
    shown = " · ".join(f"{name} {count}" for name, count in counter.most_common(limit))
    rest = len(counter) - limit
    return shown + (f" · 외 {rest}종" if rest > 0 else "")


# --------------------------------------------------------------------------
# 원천 읽기
# --------------------------------------------------------------------------


@dataclass
class Table:
    name: str
    encoding: str
    header: list[str]
    rows: list[tuple[int, dict[str, str]]]
    """(시트의 행 번호 — 머리글이 1, 값) — 출처(`_source.row`)에 그대로 쓴다."""
    blank_rows: int
    sha256: str
    sheet: str = ""
    """엑셀이면 읽은 시트의 이름."""
    layout: dict[str, Any] = field(default_factory=dict)
    """표 모양에서 먼저 볼 것(`layout_of`) — 두 줄 머리글 · 이름 없는 열 · 합친 칸 · 숨긴 행 ·
    소계 행 · 표시 형식의 단위. 없으면 빈 dict."""


def read_table(
    path: Path, *, encoding: str = "auto", delimiter: str = ",", sheet: str = ""
) -> Table:
    """원천 표 하나. `.xlsx` · `.xlsm` 은 시트 하나(`sheet` — 비면 첫 보이는 시트)를, 그 밖은
    CSV 로 읽는다."""
    suffix = path.suffix.lower()
    if suffix in XLSX_SUFFIXES:
        return read_xlsx(path, sheet=sheet)
    if suffix == ".xls":
        raise Stop(
            f"{path.name}: 옛 엑셀(.xls)은 읽지 못합니다 — 엑셀에서 .xlsx 나 CSV UTF-8 로 "
            "저장하세요"
        )
    try:
        raw = path.read_bytes()
    except OSError as failure:
        raise Stop(f"원천을 읽을 수 없습니다: {path} ({failure})") from failure
    tried = ENCODINGS if encoding == "auto" else (encoding,)
    for name in tried:
        try:
            text = raw.decode(name)
        except UnicodeDecodeError:
            continue
        break
    else:
        raise Stop(
            f"{path.name}: 글자를 읽을 수 없습니다({', '.join(tried)}) — "
            "대응 파일의 source.encoding 에 인코딩을 적으세요"
        )
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    header, rows, blank, nameless, _columns = _records(path.name, enumerate(reader, start=1))
    return Table(
        name=path.name,
        encoding=name,
        header=header,
        rows=rows,
        blank_rows=blank,
        sha256=hashlib.sha256(raw).hexdigest(),
        layout=layout_of(header, rows, nameless=nameless),
    )


def _letters(index: int) -> str:
    """0 부터 센 열 번호 → 엑셀의 열 이름(0 → A, 26 → AA)."""
    out = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        out = chr(65 + rest) + out
    return out


_NAMELESS = re.compile(r"^\(([A-Z]+)열\)$")


def _records(
    name: str, numbered: Iterator[tuple[int, list[str]]]
) -> tuple[list[str], list[tuple[int, dict[str, str]]], int, list[str], list[str]]:
    """(행 번호, 칸들) → (머리글, 값이 있는 행, 빈 행 수, 이름 없는 열, 열 번호 차례의 머리글).
    첫 행이 머리글이다 — CSV 는 첫 줄, 엑셀은 값이 있는 첫 행. 마지막 것은 뺀 열까지 든
    원래 차례다(엑셀 셀의 열 번호를 이름으로 바꿀 때).

    **머리글이 빈 열은 `(C열)` 로 부른다.** 예전에는 빈 이름끼리 한 칸(「」)에 겹쳐 값이 말없이
    사라졌다 — 두 줄 머리글(「치수」 아래 「가로 · 세로」)의 둘째 열이 그랬다. 값이 하나도
    없는 빈 머리글 열은 뺀다(끝에 붙은 쉼표)."""
    header = [one.strip() for one in next((record for _, record in numbered), [])]
    if not any(header):
        raise Stop(f"{name}: 첫 줄(머리글)이 비어 있습니다")
    nameless = [f"({_letters(i)}열)" for i, one in enumerate(header) if not one]
    header = [one or f"({_letters(i)}열)" for i, one in enumerate(header)]
    doubled = sorted(one for one, count in Counter(header).items() if count > 1 and one)
    if doubled:
        raise Stop(f"{name}: 머리글에 같은 이름이 둘 이상입니다 — {', '.join(doubled)}")
    rows: list[tuple[int, dict[str, str]]] = []
    blank = 0
    for number, record in numbered:
        if not any(cell.strip() for cell in record):
            blank += 1
            continue
        if len(record) > len(header) and any(cell.strip() for cell in record[len(header) :]):
            raise Stop(f"{name} {number}행: 머리글보다 칸이 많습니다({len(record)}칸)")
        rows.append(
            (
                number,
                {one: (record[i] if i < len(record) else "") for i, one in enumerate(header)},
            )
        )
    columns = list(header)
    empty = {one for one in nameless if not any(row[one].strip() for _, row in rows)}
    if empty:
        header = [one for one in header if one not in empty]
        for _, row in rows:
            for one in empty:
                del row[one]
    return header, rows, blank, [one for one in nameless if one not in empty], columns


# --------------------------------------------------------------------------
# 표 모양 — 사람이 보는 표와 기계가 읽는 표가 갈리는 자리(ADR 0117)
# --------------------------------------------------------------------------
#
# 사람이 만든 엑셀은 보기 좋게 꾸며져 있다 — 머리글이 두 줄이고(「치수」 아래 「가로 ·
# 세로」), 같은 값을 칸을 합쳐 한 번만 적고, 지난 것은 행을 숨기고, 묶음마다 소계 행을 끼운다.
# 키트는 첫 줄만 머리글로 읽고 나머지는 모두 데이터로 넣었다 — 소계 행은 객체가 되고, 둘째
# 머리글 줄은 값이 되었다. **고치지는 않는다**(어느 쪽이 맞는지는 사람이 안다). 알린다.

#: 소계 · 합계 행에 적히는 말 — 띄어쓰기를 지우고 소문자로 견준다.
TOTAL_WORDS = frozenset(
    {"소계", "합계", "총계", "총합계", "계", "누계", "중계", "subtotal", "total", "grandtotal"}
)
#: 소계 행의 수식 — 한 열을 위아래로 더한다(`SUBTOTAL(9,C2:C24)` · `SUM(C2:C24)`). 행마다
#: 옆으로 더하는 합계 열(`SUM(B2:D2)`)은 소계 행이 아니다.
_VERTICAL_SUM = re.compile(
    r"\b(?:SUBTOTAL|SUM)\(\s*(?:\d+\s*,\s*)?\$?([A-Z]+)\$?(\d+)\s*:\s*\$?([A-Z]+)\$?(\d+)",
    re.IGNORECASE,
)
_PLAIN_NUMBER = re.compile(r"^[-+]?\d[\d,]*(?:\.\d+)?$")
#: 보고에 행 번호를 몇 개까지 적나.
SHOWN_ROWS = 10


@dataclass
class SheetFacts:
    """엑셀 시트를 읽으며 모은 것 — CSV 에는 없다."""

    first_row: int = 0
    hidden_rows: set[int] = field(default_factory=set)
    hidden_columns: set[int] = field(default_factory=set)
    merged: list[str] = field(default_factory=list)
    total_rows: dict[int, str] = field(default_factory=dict)
    numbers: Counter[int] = field(default_factory=Counter)
    """열마다 숫자 셀 수 — 표시 형식의 단위 몫을 잴 밑."""
    units: dict[int, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    percent: Counter[int] = field(default_factory=Counter)


def _numberish(value: str) -> bool:
    text = value.strip()
    return bool(_PLAIN_NUMBER.match(text)) or date_notation(text) is not None


def _second_header(header: list[str], rows: list[tuple[int, dict[str, str]]]) -> list[str]:
    """첫 값 행이 머리글의 둘째 줄로 보이는 열들 — 아래 행은 거의 숫자 · 날짜인데 첫 행만 글
    (「가로 · 세로」, 단위 줄 「mm · kg」)."""
    if len(rows) < 4:
        return []
    first, rest = rows[0][1], [row for _, row in rows[1:]]
    out = []
    for name in header:
        head = first.get(name, "").strip()
        if not head or _numberish(head):
            continue
        filled = [row[name] for row in rest if row[name].strip()]
        if len(filled) >= 3 and sum(map(_numberish, filled)) >= 0.9 * len(filled):
            out.append(name)
    return out


def _span(ref: str) -> tuple[int, int, int, int] | None:
    """`B1:C2` → (열 시작, 행 시작, 열 끝, 행 끝) — 열은 0 부터."""
    left, _sep, right = ref.partition(":")
    start, end = _CELL_REF.match(left), _CELL_REF.match(right or left)
    a, b = _column_index(left), _column_index(right or left)
    if not start or not end or a is None or b is None:
        return None
    return a, int(start.group(2)), b, int(end.group(2))


def layout_of(
    header: list[str],
    rows: list[tuple[int, dict[str, str]]],
    *,
    nameless: list[str] | None = None,
    facts: SheetFacts | None = None,
    columns: list[str] | None = None,
) -> dict[str, Any]:
    """표 모양에서 먼저 볼 것 — 값은 싣지 않는다(열 이름 · 행 번호 · 수만). `columns` 는
    셀의 열 번호 차례의 머리글(엑셀 — 비면 `header`)."""
    out: dict[str, Any] = {}
    by_index = columns or header

    def column(index: int) -> str:
        return by_index[index] if index < len(by_index) else f"({_letters(index)}열)"

    numbers = [number for number, _ in rows]
    present = set(numbers)
    head_row = (
        facts.first_row if facts and facts.first_row else (numbers[0] - 1 if rows else 1)
    )

    why: list[str] = []
    merged_header: list[str] = []
    merged_body: Counter[str] = Counter()
    body_ranges: list[str] = []
    for ref in facts.merged if facts else []:
        found = _span(ref)
        if found is None:
            continue
        left, top, _right, bottom = found
        if top <= head_row <= bottom:
            merged_header.append(ref)
        elif top > head_row:
            merged_body[column(left)] += 1
            if len(body_ranges) < 5:
                body_ranges.append(ref)
    if merged_header:
        out["merged_header"] = merged_header
        why.append("머리글에 합친 칸 " + " · ".join(merged_header[:5]))
    if merged_body:
        out["merged_body"] = {
            "count": sum(merged_body.values()),
            "columns": dict(merged_body.most_common()),
            "ranges": body_ranges,
        }
    if nameless:
        out["nameless"] = list(nameless)
        why.append("머리글이 빈 열 " + " · ".join(nameless[:5]))
    second = _second_header(header, rows)
    if second and (len(second) >= 2 or why):
        why.append(
            f"{numbers[0]}행(첫 값 행)이 아래 행과 모양이 다른 열 " + " · ".join(second[:5])
        )
    if why:
        out["two_line_header"] = {
            "rows": [head_row, numbers[0]] if rows else [head_row],
            "why": why,
        }

    if facts and facts.hidden_rows & present:
        hidden = sorted(facts.hidden_rows & present)
        out["hidden_rows"] = {"count": len(hidden), "rows": hidden[:SHOWN_ROWS]}
    if facts and facts.hidden_columns:
        names = [by_index[i] for i in sorted(facts.hidden_columns) if i < len(by_index)]
        if names:
            out["hidden_columns"] = names

    totals: dict[int, str] = {}
    for number, row in rows:
        for name in header[:3]:
            word = re.sub(r"\s+", "", row.get(name, "")).casefold()
            if word in TOTAL_WORDS:
                totals[number] = f"「{row[name].strip()}」"
                break
    for number, reason in (facts.total_rows if facts else {}).items():
        if number in present:
            totals.setdefault(number, reason)
    if totals:
        shown = sorted(totals)
        out["totals"] = {
            "count": len(totals),
            "rows": shown[:SHOWN_ROWS],
            "why": dict(Counter(totals.values()).most_common()),
        }

    if facts:
        units = {}
        percent = []
        for index, count in sorted(facts.numbers.items()):
            if index >= len(by_index) or count == 0:
                continue
            common = facts.units[index].most_common(1)
            if common and common[0][1] >= 0.9 * count:
                units[by_index[index]] = common[0][0]
            if facts.percent[index] >= 0.9 * count:
                percent.append(by_index[index])
        if units:
            out["format_units"] = units
        if percent:
            out["percent"] = percent
    return out


def layout_lines(layout: dict[str, Any]) -> list[str]:
    """표 모양을 사람의 말로 — 조사 보고서와 옮기기 보고서가 같이 쓴다."""
    lines = []
    two = layout.get("two_line_header")
    if two:
        lines.append(
            f"- 머리글이 두 줄로 보인다({' · '.join(map(str, two['rows']))}행) — "
            + "; ".join(two["why"])
            + ". 엑셀에서 머리글을 한 줄로 고쳐 다시 받거나, 둘째 줄을 어떻게 볼지 사람에게"
            " 묻는다"
        )
    elif layout.get("nameless"):
        lines.append(
            "- 머리글이 빈 열: "
            + " · ".join(layout["nameless"])
            + " — 값이 있어 그 이름으로 읽었다"
        )
    body = layout.get("merged_body")
    if body:
        columns = " · ".join(f"{name} {count}" for name, count in body["columns"].items())
        lines.append(
            f"- 합친 칸 {body['count']}곳({columns}) — 합친 칸은 왼쪽 위에만 값이 있어 그 아래"
            " 행은 빈칸으로 읽힌다. 위 값을 이어 받을지 사람에게 묻는다"
        )
    hidden = layout.get("hidden_rows")
    if hidden:
        rows = " · ".join(map(str, hidden["rows"])) + (
            " …" if hidden["count"] > len(hidden["rows"]) else ""
        )
        lines.append(
            f"- 숨긴 행 {hidden['count']}개({rows}행) — 엑셀 화면에는 안 보이지만 읽었다. "
            "지난 것이라 숨겼는지 사람에게 묻는다"
        )
    if layout.get("hidden_columns"):
        lines.append("- 숨긴 열: " + " · ".join(layout["hidden_columns"]))
    totals = layout.get("totals")
    if totals:
        rows = " · ".join(map(str, totals["rows"])) + (
            " …" if totals["count"] > len(totals["rows"]) else ""
        )
        why = " · ".join(f"{reason} {count}" for reason, count in totals["why"].items())
        lines.append(
            f"- 소계 · 합계로 보이는 행 {totals['count']}개({rows}행 — {why}) — 데이터로"
            " 넣으면 수가 두 번 세진다. 식별자 칸의 blank 에 그 글을 적으면 그 행을 건너뛴다"
        )
    if layout.get("format_units"):
        lines.append(
            "- 엑셀 표시 형식의 단위: "
            + " · ".join(f"{name} {unit}" for name, unit in layout["format_units"].items())
            + " — 셀에는 숫자만 있고 단위는 형식에만 있다"
        )
    if layout.get("percent"):
        lines.append(
            "- 표시 형식이 %: "
            + " · ".join(layout["percent"])
            + " — 셀에는 비율(0.035 = 3.5%)이 있다"
        )
    return lines


# --------------------------------------------------------------------------
# 엑셀(.xlsx) — 표준 라이브러리로 시트 하나를 읽는다
# --------------------------------------------------------------------------
#
# 엑셀을 시트마다 CSV 로 저장하게 하면 사람이 시트를 빠뜨리고, 날짜가 지역 설정 모양
# (「25. 11. 3.」)으로 바뀌고, 앞자리 0 이 사라진다. 파일을 그대로 읽는다 — 값은 셀에
# 저장된 것(수식은 마지막 계산 값), 날짜 서식의 셀은 `YYYY-MM-DD`(시각이 있으면
# `YYYY-MM-DD HH:MM:SS`), 숫자는 저장된 값의 15자리. 합친 셀은 왼쪽 위 칸에만 값이 있다
# (엑셀과 같다).

XLSX_SUFFIXES = (".xlsx", ".xlsm")
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG = "{http://schemas.openxmlformats.org/package/2006/relationships}"
#: 엑셀이 정해 둔 날짜 서식 번호 — 14~22 · 45~47, 한국어 · 동아시아 판의 27~36 · 50~58.
_DATE_FORMATS = frozenset([*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)])
_CELL_REF = re.compile(r"^([A-Z]+)(\d+)$")


def _xml(archive: zipfile.ZipFile, member: str) -> ElementTree.Element | None:
    try:
        return ElementTree.fromstring(archive.read(member))
    except KeyError:
        return None


def _date_style(code: str) -> bool:
    """사용자 서식이 날짜인가 — 따옴표 · 대괄호 안을 빼고 연 · 일이 있으면."""
    bare = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", code.lower())
    return "y" in bare or "d" in bare


@dataclass(frozen=True)
class Style:
    """셀 서식 하나 — 날짜인가 · 표시 형식에 붙은 단위(`0.0" kg"`) · 백분율인가."""

    date: bool = False
    unit: str = ""
    percent: bool = False


#: 엑셀이 정해 둔 백분율 서식 번호(`0%` · `0.00%`).
_PERCENT_FORMATS = frozenset({9, 10})


def _style_of(code: str) -> Style:
    """사용자 서식 → `Style`. 단위는 첫 칸(양수)의 따옴표 · `\\` 글자 — 숫자가 섞이거나
    여덟 자를 넘으면 단위가 아니라 꾸밈으로 본다."""
    if _date_style(code):
        return Style(date=True)
    first = re.split(r';(?=(?:[^"]*"[^"]*")*[^"]*$)', code)[0]
    literal = "".join(re.findall(r'"([^"]*)"', first)) + "".join(re.findall(r"\\(.)", first))
    literal = literal.strip()
    bare = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.|[_*].', "", first)
    unit = literal if 0 < len(literal) <= 8 and not any(c.isdigit() for c in literal) else ""
    return Style(unit=unit, percent="%" in bare)


def _styles(archive: zipfile.ZipFile) -> list[Style]:
    """셀 서식(`s`) 번호마다 `Style`."""
    root = _xml(archive, "xl/styles.xml")
    if root is None:
        return []
    custom = {
        int(one.get("numFmtId", "0")): _style_of(one.get("formatCode", ""))
        for one in root.iter(f"{_MAIN}numFmt")
    }
    found = root.find(f"{_MAIN}cellXfs")
    out: list[Style] = []
    for xf in found if found is not None else []:
        number = int(xf.get("numFmtId", "0"))
        out.append(
            custom.get(
                number,
                Style(date=number in _DATE_FORMATS, percent=number in _PERCENT_FORMATS),
            )
        )
    return out


def _shared(archive: zipfile.ZipFile) -> list[str]:
    root = _xml(archive, "xl/sharedStrings.xml")
    if root is None:
        return []
    return [_text(one) for one in root.iter(f"{_MAIN}si")]


def _text(node: ElementTree.Element) -> str:
    """문자열 셀의 글 — 서식 조각(`r`)을 잇고, 일본어 읽기(`rPh`)는 뺀다."""
    parts: list[str] = []
    for child in node:
        if child.tag == f"{_MAIN}t":
            parts.append(child.text or "")
        elif child.tag == f"{_MAIN}r":
            parts.extend(t.text or "" for t in child.iter(f"{_MAIN}t"))
    return "".join(parts)


def _serial(value: float, base: date) -> str:
    moment = datetime(base.year, base.month, base.day) + timedelta(days=value)
    if moment.hour or moment.minute or moment.second:
        return moment.strftime("%Y-%m-%d %H:%M:%S")
    return moment.strftime("%Y-%m-%d")


def _number(raw: str) -> str:
    try:
        value = float(raw)
    except ValueError:
        return raw
    if value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return format(value, ".15g")


def _column_index(ref: str) -> int | None:
    found = _CELL_REF.match(ref)
    if not found:
        return None
    index = 0
    for letter in found.group(1):
        index = index * 26 + ord(letter) - 64
    return index - 1


def _sheet_member(archive: zipfile.ZipFile, path: Path, wanted: str) -> tuple[str, str, date]:
    """(시트 파일, 시트 이름, 날짜 기준일). 비면 첫 보이는 시트."""
    book = _xml(archive, "xl/workbook.xml")
    rels = _xml(archive, "xl/_rels/workbook.xml.rels")
    if book is None or rels is None:
        raise Stop(f"{path.name}: 엑셀 통합 문서가 아닙니다(xl/workbook.xml 없음)")
    pr = book.find(f"{_MAIN}workbookPr")
    base = (
        date(1904, 1, 1)
        if pr is not None and pr.get("date1904") in ("1", "true")
        else date(1899, 12, 30)
    )
    targets = {
        one.get("Id"): one.get("Target", "") for one in rels.iter(f"{_PKG}Relationship")
    }
    sheets = [
        (one.get("name", ""), one.get(f"{_REL}id"), one.get("state", "visible"))
        for one in book.iter(f"{_MAIN}sheet")
    ]
    names = [name for name, _rid, _state in sheets]
    if wanted:
        chosen = next((one for one in sheets if one[0] == wanted), None)
        if chosen is None:
            raise Stop(
                f"{path.name}: 시트 「{wanted}」 가 없습니다 — 있는 시트: {', '.join(names)}"
            )
    else:
        chosen = next((one for one in sheets if one[2] == "visible"), None)
        if chosen is None:
            raise Stop(f"{path.name}: 보이는 시트가 없습니다")
    target = targets.get(chosen[1], "")
    member = (
        target.lstrip("/") if target.startswith("/") else str(PurePosixPath("xl") / target)
    )
    return member, chosen[0], base


def _sheet_rows(
    archive: zipfile.ZipFile,
    member: str,
    shared: list[str],
    styles: list[Style],
    base: date,
    facts: SheetFacts | None = None,
) -> Iterator[tuple[int, list[str]]]:
    """시트의 행을 차례로 — 처음 값이 있는 행부터(그 위의 빈 행은 머리글 앞이다). `facts` 에
    숨긴 행 · 열, 합친 칸, 소계 수식, 숫자 셀의 표시 형식을 모은다(끝까지 읽어야 다 찬다 —
    합친 칸은 시트 끝에 적힌다)."""
    facts = facts if facts is not None else SheetFacts()
    started = False
    with archive.open(member) as stream:
        for _event, node in ElementTree.iterparse(stream):
            if node.tag == f"{_MAIN}mergeCell":
                facts.merged.append(node.get("ref", ""))
                continue
            if node.tag == f"{_MAIN}col":
                if node.get("hidden") in ("1", "true"):
                    low, high = int(node.get("min", "0")), int(node.get("max", "0"))
                    # 끝 열까지 숨긴 꾸밈(max=16384)은 머리글 안 열만 쓰인다.
                    facts.hidden_columns.update(range(low - 1, min(high, low + 200)))
                continue
            if node.tag != f"{_MAIN}row":
                continue
            number = int(node.get("r", "0") or 0)
            if node.get("hidden") in ("1", "true"):
                facts.hidden_rows.add(number)
            cells: dict[int, str] = {}
            for cell in node.iter(f"{_MAIN}c"):
                index = _column_index(cell.get("r", ""))
                if index is None:
                    index = max(cells, default=-1) + 1
                kind = cell.get("t", "n")
                value = cell.find(f"{_MAIN}v")
                raw = (value.text or "") if value is not None else ""
                if kind == "s":
                    text = shared[int(raw)] if raw.isdigit() and int(raw) < len(shared) else ""
                elif kind == "inlineStr":
                    inline = cell.find(f"{_MAIN}is")
                    text = _text(inline) if inline is not None else ""
                elif kind == "b":
                    text = "TRUE" if raw == "1" else "FALSE" if raw == "0" else raw
                elif kind in ("str", "e", "d"):
                    text = raw
                elif raw:
                    index_style = int(cell.get("s", "0"))
                    style = styles[index_style] if index_style < len(styles) else Style()
                    if style.date:
                        try:
                            text = _serial(float(raw), base)
                        except (ValueError, OverflowError):
                            text = raw
                    else:
                        text = _number(raw)
                        facts.numbers[index] += 1
                        if style.unit:
                            facts.units[index][style.unit] += 1
                        if style.percent:
                            facts.percent[index] += 1
                else:
                    text = ""
                formula = cell.find(f"{_MAIN}f")
                if formula is not None and formula.text:
                    for found in _VERTICAL_SUM.finditer(formula.text):
                        if found.group(1).upper() == found.group(3).upper() and found.group(
                            2
                        ) != found.group(4):
                            facts.total_rows[number] = "위아래를 더하는 수식"
                cells[index] = text
            node.clear()
            record = [cells.get(i, "") for i in range(max(cells, default=-1) + 1)]
            if not started:
                if not any(one.strip() for one in record):
                    continue
                started = True
                facts.first_row = number
            yield number, record


def visible_sheets(path: Path) -> list[str]:
    """엑셀의 보이는 시트 이름들(차례대로) — 원천 사이 키(`sp_links`)가 시트마다 본다. 엑셀이
    아니면 빈 목록."""
    if path.suffix.lower() not in XLSX_SUFFIXES:
        return []
    try:
        with zipfile.ZipFile(path) as archive:
            book = _xml(archive, "xl/workbook.xml")
    except (OSError, zipfile.BadZipFile) as failure:
        raise Stop(f"엑셀 파일을 읽을 수 없습니다: {path} ({failure})") from failure
    if book is None:
        raise Stop(f"{path.name}: 엑셀 통합 문서가 아닙니다(xl/workbook.xml 없음)")
    return [
        one.get("name", "")
        for one in book.iter(f"{_MAIN}sheet")
        if one.get("state", "visible") == "visible"
    ]


def read_xlsx(path: Path, *, sheet: str = "") -> Table:
    try:
        raw = path.read_bytes()
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except (OSError, zipfile.BadZipFile) as failure:
        raise Stop(f"엑셀 파일을 읽을 수 없습니다: {path} ({failure})") from failure
    with archive:
        member, name, base = _sheet_member(archive, path, sheet)
        shared = _shared(archive)
        styles = _styles(archive)
        facts = SheetFacts()
        try:
            header, rows, blank, nameless, columns = _records(
                f"{path.name} 「{name}」",
                _sheet_rows(archive, member, shared, styles, base, facts),
            )
        except (KeyError, ElementTree.ParseError) as failure:
            raise Stop(
                f"{path.name}: 시트 「{name}」 를 읽을 수 없습니다 ({failure})"
            ) from failure
    return Table(
        name=path.name,
        encoding="xlsx",
        header=header,
        rows=rows,
        blank_rows=blank,
        sha256=hashlib.sha256(raw).hexdigest(),
        sheet=name,
        layout=layout_of(header, rows, nameless=nameless, facts=facts, columns=columns),
    )


# --------------------------------------------------------------------------
# 해석기 — 이름 안에 박힌 조각을 칸으로
# --------------------------------------------------------------------------


@dataclass
class Slot:
    name: str
    optional: bool = False
    values: set[str] | None = None
    pattern: re.Pattern[str] | None = None
    kinds: list[tuple[str, re.Pattern[str]]] = field(default_factory=list)
    rare_below: int | None = None
    """해석기의 `rare_below` 를 이 조각만 바꾼다 — 기본 모델코드처럼 원래 종류가 많은
    조각은 0."""

    def match(self, token: str) -> tuple[bool, str | None]:
        if self.values is not None and token not in self.values:
            return False, None
        if self.pattern is not None and not self.pattern.search(token):
            return False, None
        if not self.kinds:
            return True, None
        # 종류는 **적은 차례대로** 본다 — 먼저 맞는 것이 그 조각의 종류다.
        for kind, pattern in self.kinds:
            if pattern.search(token):
                return True, kind
        return False, None


@dataclass
class Parsed:
    slots: dict[str, tuple[str, str | None]]
    """조각 이름 → (값, 종류)."""
    failure: str = ""
    """비어 있으면 읽힌 것. `못 나눔` · `두 갈래` 는 해석 실패, `검증:` 은 규칙 위반."""


@dataclass
class ParserStats:
    total: int = 0
    ok: int = 0
    failures: dict[str, Counter[str]] = field(default_factory=dict)
    kinds: dict[str, Counter[str]] = field(default_factory=dict)
    values: dict[str, Counter[str]] = field(default_factory=dict)
    present: Counter[str] = field(default_factory=Counter)


class Parser:
    def __init__(
        self,
        name: str,
        spec: dict[str, Any],
        dictionaries: dict[str, set[str]],
        header: list[str],
    ) -> None:
        self.name = name
        self.column = _column(spec, header, where=f"parsers.{name}")
        self.separator = str(spec.get("separator") or "_")
        self.rare_below = int(spec.get("rare_below") or 0)
        self.slots: list[Slot] = []
        for index, one in enumerate(spec.get("slots") or [], start=1):
            where = f"parsers.{name}.slots[{index}]"
            if not isinstance(one, dict) or not one.get("name"):
                raise Stop(f"대응 파일: {where} 에 name 이 없습니다")
            values: set[str] | None = None
            if "values" in one:
                values = {str(value) for value in one["values"]}
            if "dictionary" in one:
                wanted = str(one["dictionary"])
                if wanted not in dictionaries:
                    raise Stop(
                        f"대응 파일: {where} 의 사전 {wanted!r} 가 dictionaries 에 없습니다"
                    )
                values = (values or set()) | dictionaries[wanted]
            self.slots.append(
                Slot(
                    name=str(one["name"]),
                    optional=bool(one.get("optional")),
                    rare_below=int(one["rare_below"]) if "rare_below" in one else None,
                    values=values,
                    pattern=_regex(one.get("pattern"), where),
                    kinds=[
                        (str(kind), _compiled(pattern, where))
                        for kind, pattern in (one.get("kinds") or {}).items()
                    ],
                )
            )
        if not self.slots:
            raise Stop(f"대응 파일: parsers.{name} 에 slots 가 없습니다")
        self.slot_names = {slot.name for slot in self.slots}
        self.checks: list[dict[str, Any]] = []
        for index, check in enumerate(spec.get("checks") or [], start=1):
            where = f"parsers.{name}.checks[{index}]"
            slot = str(check.get("slot") or check.get("require") or "")
            if slot not in self.slot_names:
                raise Stop(f"대응 파일: {where} 의 조각 {slot!r} 가 slots 에 없습니다")
            if "suffix_of" in check:
                _column({"column": check["suffix_of"]}, header, where=where)
            elif "require" in check:
                _column({"column": check.get("when_column")}, header, where=where)
            else:
                raise Stop(f"대응 파일: {where} 는 suffix_of 나 require 중 하나여야 합니다")
            self.checks.append(check)
        self.stats = ParserStats()
        self._cache: dict[int, Parsed] = {}

    def _assign(self, tokens: list[str], at: int, slot: int) -> list[dict[str, Any]]:
        if slot == len(self.slots):
            return [{}] if at == len(tokens) else []
        current = self.slots[slot]
        found: list[dict[str, Any]] = []
        if current.optional:
            found.extend(self._assign(tokens, at, slot + 1))
        if at < len(tokens):
            ok, kind = current.match(tokens[at])
            if ok:
                for rest in self._assign(tokens, at + 1, slot + 1):
                    found.append({current.name: (tokens[at], kind), **rest})
        return found

    def parse(self, number: int, row: dict[str, str]) -> Parsed:
        if number in self._cache:
            return self._cache[number]
        text = row[self.column].strip()
        parsed = self._parse(text, row)
        self._cache[number] = parsed
        self._count(text, parsed)
        return parsed

    def _parse(self, text: str, row: dict[str, str]) -> Parsed:
        if not text:
            return Parsed({}, "비어 있음")
        tokens = text.split(self.separator)
        ways = self._assign(tokens, 0, 0)
        if not ways:
            return Parsed({}, f"못 나눔(조각 {len(tokens)}개)")
        if len(ways) > 1:
            return Parsed({}, "두 갈래로 읽힘")
        slots = ways[0]
        for check in self.checks:
            if "suffix_of" in check:
                name = str(check["slot"])
                if name not in slots:
                    continue
                joiner = str(check.get("joiner", self.separator))
                other = row[str(check["suffix_of"])].strip()
                if not other.endswith(f"{joiner}{slots[name][0]}"):
                    return Parsed({}, f"검증: {name} 이(가) {check['suffix_of']} 의 끝과 다름")
            else:
                name = str(check["require"])
                when = row[str(check["when_column"])].strip()
                if when in {str(one) for one in check.get("in") or []} and name not in slots:
                    return Parsed(
                        {}, f"검증: {check['when_column']} 이(가) {when} 인데 {name} 없음"
                    )
        return Parsed(slots)

    def _count(self, text: str, parsed: Parsed) -> None:
        stats = self.stats
        stats.total += 1
        if parsed.failure:
            stats.failures.setdefault(parsed.failure, Counter())[mask(text)] += 1
            return
        stats.ok += 1
        for name, (value, kind) in parsed.slots.items():
            stats.present[name] += 1
            stats.values.setdefault(name, Counter())[value] += 1
            if kind is not None:
                stats.kinds.setdefault(name, Counter())[kind] += 1

    def report(self) -> list[str]:
        stats = self.stats
        failed = sum(sum(one.values()) for one in stats.failures.values())
        lines = [
            f"[해석 {self.name}] {self.column} {stats.total}행"
            f" · 읽음 {stats.ok} · 못 읽음 {failed}"
        ]
        for reason, patterns in sorted(stats.failures.items()):
            lines.append(f"  {reason} {sum(patterns.values())}: {_top(patterns)}")
        for slot in self.slots:
            values = stats.values.get(slot.name, Counter())
            head = f"  조각 {slot.name}: 있음 {stats.present[slot.name]}"
            if slot.optional:
                head += f" · 없음 {stats.ok - stats.present[slot.name]}"
            head += f" · 값 {len(values)}종"
            if slot.name in stats.kinds:
                head += f" — {_top(stats.kinds[slot.name])}"
            lines.append(head)
            below = self.rare_below if slot.rare_below is None else slot.rare_below
            if below:
                rare = Counter(
                    {value: count for value, count in values.items() if count < below}
                )
                if rare:
                    shapes: Counter[str] = Counter()
                    for value, count in rare.items():
                        shapes[mask(value)] += count
                    lines.append(
                        f"    {below}행 미만인 값 {len(rare)}종"
                        f"({sum(rare.values())}행): {_top(shapes)}"
                    )
        return lines


def _compiled(pattern: Any, where: str) -> re.Pattern[str]:
    try:
        return re.compile(str(pattern))
    except re.error as failure:
        raise Stop(
            f"대응 파일: {where} 의 정규식 {pattern!r} 가 틀렸습니다 ({failure})"
        ) from None


def _regex(pattern: Any, where: str) -> re.Pattern[str] | None:
    return None if pattern in (None, "") else _compiled(pattern, where)


# --------------------------------------------------------------------------
# 대응 — 칸 하나를 행에서 어떻게 얻나
# --------------------------------------------------------------------------


def _column(spec: dict[str, Any], header: list[str], *, where: str) -> str:
    name = str(spec.get("column") or "").strip()
    if not name:
        raise Stop(f"대응 파일: {where} 에 column 이 없습니다")
    if name not in header:
        raise Stop(
            f"대응 파일: {where} 의 열 {name!r} 가 원천에 없습니다"
            f" — 원천의 열: {', '.join(header)}"
        )
    return name


@dataclass
class FieldStats:
    problems: dict[str, Counter[str]] = field(default_factory=dict)
    converted: Counter[str] = field(default_factory=Counter)
    """단위를 바꿔 넣은 수 — `g → kg` 처럼."""


# --------------------------------------------------------------------------
# 단위 — 값에 붙은 단위를 떼고, 같은 갈래면 바꿔 넣는다(ADR 0117)
# --------------------------------------------------------------------------
#
# 「12.5kg」 은 플랫폼이 숫자로 받지 않는다(「숫자여야 합니다」) — 묶음 전체가 막혔다. 단위를
# 떼는 것은 **사람이 확정한 대응에서만** 한다(`number`): 대응에 적은 단위 · 바꿀 단위가 아닌
# 것은 비우고 보고서에 — 짐작해서 바꾸면 g 가 kg 칸에 천 배로 들어간다.

#: 같게 볼 단위 글자 — 엑셀 · 한글 글꼴이 쓰는 한 글자 단위를 풀어 쓴다.
UNIT_SPELLINGS = {
    "㎏": "kg", "㎎": "mg", "㎜": "mm", "㎝": "cm", "㎞": "km", "㎖": "ml", "\u2113": "l",
    "㎛": "um", "μm": "um", "µm": "um", "㎡": "m2", "㎥": "m3", "℃": "°c",
}  # fmt: skip
#: 갈래마다 밑 단위로 몇 배인가 — 같은 갈래끼리만 바꾼다.
UNIT_FAMILIES: dict[str, dict[str, str]] = {
    "무게": {"mg": "0.001", "g": "1", "kg": "1000",
             "t": "1000000", "ton": "1000000", "톤": "1000000"},
    "길이": {"um": "0.001", "mm": "1", "cm": "10", "m": "1000", "km": "1000000"},
    "부피": {"ml": "1", "cc": "1", "l": "1000"},
    "시간": {"ms": "0.001", "s": "1", "sec": "1", "초": "1",
             "min": "60", "분": "60", "h": "3600", "hr": "3600", "시간": "3600"},
}  # fmt: skip
#: 한글 단위 — 값 뒤에 붙으면 숫자 + 단위로 본다. 「1차」 · 「2호기」 같은 차례 이름은 넣지
#: 않는다(숫자 칸이 아니다).
KO_UNITS = (
    "개",
    "원",
    "건",
    "명",
    "분",
    "초",
    "시간",
    "일",
    "대",
    "회",
    "장",
    "매",
    "점",
    "톤",
)
_NUMBER_UNIT = re.compile(
    "^([-+]?\\d+(?:\\.\\d+)?)\\s*([A-Za-z%°℃㎏㎎㎜㎝㎞㎖\u2113㎛μµ㎡㎥]+[23]?|"
    + "|".join(sorted(KO_UNITS, key=len, reverse=True))
    + r")?$"
)


def unit_name(unit: str) -> str:
    """견줄 단위 이름 — 한 글자 단위를 풀고 소문자로(`㎏` · `KG` → `kg`)."""
    text = unit.strip()
    for one, spelled in UNIT_SPELLINGS.items():
        text = text.replace(one, spelled)
    return text.casefold()


def number_unit(value: str) -> tuple[str, str] | None:
    """「1,250 g」 → ("1250", "g") — 숫자가 아니면 None. 단위가 없으면 빈 글."""
    found = _NUMBER_UNIT.match(value.replace(",", "").strip())
    return (found.group(1), found.group(2) or "") if found else None


def unit_factor(source: str, target: str) -> Decimal | None:
    """`source` 를 `target` 으로 몇 배 — 같은 갈래가 아니면 None."""
    a, b = unit_name(source), unit_name(target)
    if a == b:
        return Decimal(1)
    for family in UNIT_FAMILIES.values():
        if a in family and b in family:
            return Decimal(family[a]) / Decimal(family[b])
    return None


def _plain(number: Decimal) -> int | float:
    """플랫폼 `conversion.parse_number` 와 같은 모양 — 정수면 int."""
    if number == number.to_integral_value():
        return int(number)
    return float(number)


class KeyMatch:
    """원천이 적은 코드를 플랫폼(코어)의 식별자와 맞춘다 — 그대로, 대소문자만 다른 것, 그리고
    허락하면 **앞부분이 하나뿐인** 것(`SM-A1` → `SM-A1_KOR_SKT`). 둘 이상이면 고르지 않는다."""

    def __init__(self, keys: set[str]) -> None:
        self.exact = set(keys)
        self.upper: dict[str, set[str]] = defaultdict(set)
        self.fronts: dict[str, set[str]] = defaultdict(set)
        self.resolved: dict[str, str | None] = {}
        """플랫폼이 풀어 준 것 — 글자 → 식별자(못 풀었으면 None).

        ⚠️ 식별자만 보면 「앤시스」 라고 적힌 원천이 통째로 안 맞는다. 별칭과 이름으로도
           찾아야 하는데, **그 판정은 플랫폼의 것**이다(식별자 → 별칭 → 이름 차례와 겹침
           규칙). 도구가 따로 맞추면 「도구는 된다는데 넣으면 안 되는」 상태가 생긴다."""

        for key in keys:
            self.upper[key.upper()].add(key)
            for index, char in enumerate(key):
                if index and char in BOUNDARIES:
                    self.fronts[key[:index].upper()].add(key)

    def find(self, text: str, *, prefix: bool) -> tuple[str | None, str]:
        if text in self.exact:
            return text, "그대로"
        found = self.upper.get(text.upper(), set())
        if len(found) == 1:
            return next(iter(found)), "대소문자만 다름"
        if len(found) > 1:
            return None, "여러 개"
        if prefix:
            found = self.fronts.get(text.upper(), set())
            if len(found) == 1:
                return next(iter(found)), "앞부분이 하나"
            if len(found) > 1:
                return None, "여러 개"
        picked = self.resolved.get(text)
        if picked:
            return picked, "별칭·이름으로"
        return None, "없음"


@dataclass
class MatchStats:
    target: str
    outcomes: Counter[str] = field(default_factory=Counter)
    misses: dict[str, Counter[str]] = field(default_factory=dict)
    """못 맞춘 까닭(여러 개 · 없음) → 가린 패턴."""


class Mapping:
    def __init__(
        self,
        spec: dict[str, Any],
        table: Table,
        keys: Callable[[str], set[str]] | None = None,
    ) -> None:
        if spec.get("format") != FORMAT:
            raise Stop(f"대응 파일: format 이 {FORMAT} 가 아닙니다 ({spec.get('format')!r})")
        self.spec = spec
        self.table = table
        dictionaries = {
            str(name): {str(value) for value in values}
            for name, values in (spec.get("dictionaries") or {}).items()
        }
        self.parsers = {
            str(name): Parser(str(name), one, dictionaries, table.header)
            for name, one in (spec.get("parsers") or {}).items()
        }
        self.keys = keys
        self.matchers: dict[str, KeyMatch] = {}
        self.match_stats: dict[tuple[str, str], MatchStats] = {}
        self.match_unresolved: dict[tuple[str, str, str], list[int]] = {}
        self.types: list[dict[str, Any]] = list(spec.get("types") or [])
        self.relations: list[dict[str, Any]] = list(spec.get("relations") or [])
        if not self.types and not self.relations:
            # **선만 담은 대응 파일도 있다** — 객체는 이미 들어가 있고 이 표는 그것들을 잇기만
            # 할 때. 그때 끝점은 `column`(식별자 · 이름)으로 적는다(`key_of` 는 타입이 있어야
            # 한다).
            raise Stop("대응 파일: types 나 relations 중 하나는 있어야 합니다")
        self.by_slug: dict[str, dict[str, Any]] = {}
        for index, one in enumerate(self.types, start=1):
            slug = str(one.get("type_slug") or "")
            if not slug or "key" not in one:
                raise Stop(f"대응 파일: types[{index}] 에 type_slug · key 가 있어야 합니다")
            # slug 가 실행 폴더의 **파일 이름**이 된다(`objects/<slug>.json`) — 꼴을 본다.
            pipeline.require_slug(
                one.get("type_slug"), f"대응 파일: types[{index}] 의 type_slug"
            )
            if slug in self.by_slug:
                raise Stop(f"대응 파일: 타입 {slug} 이(가) 두 번 나옵니다")
            self.by_slug[slug] = one
        for one in self.types:
            slug = one["type_slug"]
            specs = {"key": one["key"], "label": one.get("label") or one["key"]}
            specs.update(one.get("fields") or {})
            for name, value in specs.items():
                if name in ("key", "label") and isinstance(value, dict) and "match" in value:
                    raise Stop(
                        f"대응 파일: {slug}.{name} 에는 match 를 쓰지 않습니다"
                        " — 참조 칸에 쓴다"
                    )
                self._check(value, where=f"{slug}.{name}")
        for index, one in enumerate(self.relations, start=1):
            where = f"relations[{index}]"
            for name in ("relation", "type_slug", "src", "dst"):
                if name not in one:
                    raise Stop(f"대응 파일: {where} 에 {name} 이(가) 있어야 합니다")
            if self.types and str(one["type_slug"]) not in self.by_slug:
                raise Stop(
                    f"대응 파일: {where} 의 type_slug {one['type_slug']!r} 가 "
                    "types 에 없습니다"
                )
            pipeline.require_slug(one["type_slug"], f"대응 파일: {where} 의 type_slug")
            # 관계 종류의 slug 도 파일 이름이 된다(`relations/<relation>.json`).
            slug = pipeline.require_slug(one["relation"], f"대응 파일: {where} 의 relation")
            for name in ("src", "dst"):
                self._check(one[name], where=f"{where}.{name}")
            if "evidence_note" in one:
                self._check(one["evidence_note"], where=f"{where}.evidence_note")
            for key, value in (one.get("properties") or {}).items():
                self._check(value, where=f"{where}.properties.{key}")
        self.stats: dict[tuple[str, str], FieldStats] = {}

    def _check(self, spec: Any, *, where: str) -> None:
        if not isinstance(spec, dict):
            raise Stop(f"대응 파일: {where} 는 {{...}} 여야 합니다")
        for mode in AGGREGATES:
            if mode in spec:
                if len(spec) > (2 if mode == "join" else 1) or (
                    mode == "join" and set(spec) - {"join", "separator"}
                ):
                    raise Stop(
                        f"대응 파일: {where} 의 {mode} 안에 값 뽑기를 적습니다 — "
                        f'{{"{mode}": {{"column": "열"}}}}'
                    )
                self._check(spec[mode], where=f"{where}.{mode}")
                return
        if "column" in spec:
            _column(spec, self.table.header, where=where)
            if "match" in spec:
                self._check_match(spec["match"], where=where)
            if "number" in spec:
                self._check_number(spec, where=where)
        elif "key_of" in spec:
            if spec["key_of"] not in self.by_slug:
                raise Stop(
                    f"대응 파일: {where} 의 key_of {spec['key_of']!r} 가 types 에 없습니다"
                )
        elif "parser" in spec:
            parser = self.parsers.get(str(spec["parser"]))
            if parser is None:
                raise Stop(
                    f"대응 파일: {where} 의 해석기 {spec['parser']!r} 가 parsers 에 없습니다"
                )
            if spec.get("slot") not in parser.slot_names:
                raise Stop(
                    f"대응 파일: {where} 의 조각 {spec.get('slot')!r} 가 해석기에 없습니다"
                )
        elif "value" not in spec:
            raise Stop(
                f"대응 파일: {where} 는 column · key_of · parser · value 중"
                " 하나가 있어야 합니다"
            )

    def _check_number(self, spec: dict[str, Any], *, where: str) -> None:
        rule = spec["number"]
        if not isinstance(rule, dict):
            raise Stop(
                f'대응 파일: {where} 의 number 는 {{"unit": "kg", "accept": {{"g": 0.001}}}} '
                "꼴이어야 합니다(비워도 {})"
            )
        clash = [one for one in ("date", "map", "match") if one in spec]
        if clash:
            raise Stop(
                f"대응 파일: {where} 에 number 와 {' · '.join(clash)} 를 함께 쓰지 않습니다"
            )
        unknown = set(rule) - {"unit", "accept", "scale"}
        if unknown:
            raise Stop(
                f"대응 파일: {where} 의 number 에 모르는 칸 {', '.join(sorted(unknown))}"
                " — unit · accept · scale 만 씁니다"
            )
        accept = rule.get("accept") or {}
        if not isinstance(accept, dict):
            raise Stop(f"대응 파일: {where} 의 number.accept 는 {{단위: 배수}} 여야 합니다")
        for unit, factor in [
            *accept.items(),
            *([("scale", rule["scale"])] if "scale" in rule else []),
        ]:
            try:
                ok = not isinstance(factor, bool) and Decimal(str(factor)) > 0
            except InvalidOperation:
                ok = False
            if not ok:
                raise Stop(
                    f"대응 파일: {where} 의 number 의 {unit} 배수는 0 보다 큰 수여야 합니다"
                )

    def _number_value(self, rule: dict[str, Any], text: str, *, at: tuple[str, str]) -> Any:
        """「12.5 kg」 · 「1,250g」 → 숫자. 단위가 없거나 `unit` 이면 그대로, `accept` 의
        단위면 그 배수를 곱한다. 그 밖의 단위 · 숫자가 아닌 값은 비우고 보고서에."""
        found = number_unit(text)
        if found is None:
            self._problem(at, "숫자가 아닌 값", text)
            return None
        digits, unit = found
        factor = Decimal(1)
        target = str(rule.get("unit") or "")
        if unit and unit_name(unit) != unit_name(target):
            accept = {unit_name(str(k)): v for k, v in (rule.get("accept") or {}).items()}
            if unit_name(unit) not in accept:
                self._problem(at, f"대응에 없는 단위 {unit}", text)
                return None
            factor = Decimal(str(accept[unit_name(unit)]))
            stats = self.stats.setdefault(at, FieldStats())
            stats.converted[f"{unit} → {target or '(단위 없음)'}"] += 1
        number = Decimal(digits) * factor * Decimal(str(rule.get("scale", 1)))
        return _plain(number.normalize())

    def _check_match(self, rule: Any, *, where: str) -> None:
        if not isinstance(rule, dict) or not str(rule.get("keys") or "").strip():
            raise Stop(
                f"대응 파일: {where} 의 match 에는 keys(타입 slug 또는 @파일)가 있어야 합니다"
            )
        if rule.get("on_missing", "blank") not in ON_MISSING:
            raise Stop(f"대응 파일: {where} 의 on_missing 은 {' · '.join(ON_MISSING)} 중 하나")
        if self.keys is None:
            raise Stop(
                f"대응 파일: {where} 가 참조 대조(match)를 씁니다 — "
                "SP_SERVER · SP_TOKEN 을 두거나 keys 를 @파일로 적으세요"
            )
        target = str(rule["keys"]).strip()
        if target not in self.matchers:
            self.matchers[target] = KeyMatch(self.keys(target))

    def _match(
        self, rule: dict[str, Any], text: str, number: int, *, at: tuple[str, str]
    ) -> Any:
        target = str(rule["keys"]).strip()
        key, outcome = self.matchers[target].find(text, prefix=bool(rule.get("prefix")))
        stats = self.match_stats.setdefault(at, MatchStats(target))
        stats.outcomes[outcome] += 1
        if key is not None:
            return key
        stats.misses.setdefault(outcome, Counter())[mask(text)] += 1
        on_missing = rule.get("on_missing", "blank")
        if on_missing == "keep":
            return text
        if on_missing == "unresolved":
            self.match_unresolved.setdefault((at[0], at[1], text), []).append(number)
        # **못 맞춘 참조는 비워 넣는다** — 그대로 보내면 묶음 전체가 막히고, 짐작하면 엉뚱한
        # 것에 붙는다. 보고서가 몇 행 · 어떤 모양인지 말한다.
        return None

    def value(
        self, spec: dict[str, Any], number: int, row: dict[str, str], *, at: tuple[str, str]
    ) -> Any:
        for mode in AGGREGATES:
            if mode in spec:
                # 한 행의 값만 읽는다 — 행들을 하나로 만드는 것은 `gather` 의 몫이다.
                return self.value(spec[mode], number, row, at=at)
        if "value" in spec:
            return spec["value"]
        if "key_of" in spec:
            target = self.by_slug[spec["key_of"]]
            return self.value(target["key"], number, row, at=(target["type_slug"], "key"))
        if "parser" in spec:
            parsed = self.parsers[str(spec["parser"])].parse(number, row)
            got = parsed.slots.get(str(spec["slot"]))
            if got is None:
                return None
            return got[1] if spec.get("part") == "kind" else got[0]

        raw = row[str(spec["column"])]
        text = raw.strip()
        if spec.get("upper"):
            text = text.upper()
        blanks = {str(one) for one in spec.get("blank") or []}
        if not text or text in blanks:
            mapping = spec.get("map") or {}
            return mapping.get(BLANK) if BLANK in mapping else None
        if "map" in spec:
            mapping = spec["map"]
            if text in mapping:
                return mapping[text]
            if DATE in mapping and _as_date(text) is not None:
                return mapping[DATE]
            self._problem(at, "대응 없는 값", text)
            return None
        if spec.get("date"):
            iso = _as_date(text)
            if iso is None:
                self._problem(at, "날짜가 아닌 값", text)
            return iso
        if "number" in spec:
            return self._number_value(spec["number"], text, at=at)
        if "match" in spec:
            return self._match(spec["match"], text, number, at=at)
        return text

    def _problem(self, at: tuple[str, str], what: str, text: str) -> None:
        stats = self.stats.setdefault(at, FieldStats())
        stats.problems.setdefault(what, Counter())[mask(text)] += 1


def date_notation(text: str) -> tuple[str, str] | None:
    """날짜 하나만 적힌 값 → (ISO 날짜, 표기 이름) — 플랫폼 `conversion.date_notation` 과 같다.
    시각이 붙었거나 없는 날(2024-02-30)이면 None."""
    value = text.strip()
    parts: tuple[str, ...]
    found = _DATE_SEP.match(value)
    if found:
        name, parts = f"YYYY{found.group(2)}MM{found.group(2)}DD", found.group(1, 3, 4)
    elif found := _DATE_KO.match(value):
        name, parts = "YYYY년 M월 D일", found.group(1, 2, 3)
    elif found := _DATE_COMPACT.match(value):
        name, parts = "YYYYMMDD", found.group(1, 2, 3)
    elif found := _MONTH_SEP.match(value):
        name, parts = f"YYYY{found.group(2)}MM(연월)", (found.group(1), found.group(3), "1")
    elif found := _MONTH_KO.match(value):
        name, parts = "YYYY년 M월(연월)", (found.group(1), found.group(2), "1")
    elif found := _MONTH_COMPACT.match(value):
        if int(found.group(1)) not in _MONTH_YEARS:  # 연월일 여섯 자리(240305)를 2403년으로
            return None
        name, parts = "YYYYMM(연월)", (found.group(1), found.group(2), "1")
    else:
        return None
    try:
        return date(*(int(part) for part in parts)).isoformat(), name
    except ValueError:
        return None


def _as_date(text: str) -> str | None:
    found = date_notation(text)
    return found[0] if found else None


# --------------------------------------------------------------------------
# 모으기 — 같은 식별자는 한 객체로, 값이 갈리면 미해결로
# --------------------------------------------------------------------------


@dataclass
class Gathered:
    key: str
    first_row: int
    rows: int = 0
    values: dict[str, dict[str, tuple[Any, list[int]]]] = field(default_factory=dict)
    """칸 → (값의 지문 → (값, 그 값이 나온 행들))."""


@dataclass
class TypeResult:
    slug: str
    workspace_slug: str | None
    objects: list[dict[str, Any]]
    blank_keys: int
    conflicts: Counter[str]
    unresolved: list[dict[str, Any]]


def _aggregate_of(spec: Any) -> tuple[str, str] | None:
    """모으는 칸인가 — `(모드, 잇는 글자)`. 아니면 None."""
    if not isinstance(spec, dict):
        return None
    for mode in AGGREGATES:
        if mode in spec:
            return mode, str(spec.get("separator") or "; ")
    return None


def gather(mapping: Mapping, one: dict[str, Any]) -> TypeResult:
    slug = str(one["type_slug"])
    specs: dict[str, Any] = {"label": one.get("label") or one["key"]}
    specs.update(one.get("fields") or {})
    aggregates = {
        name: found for name, spec in specs.items() if (found := _aggregate_of(spec))
    }
    found: dict[str, Gathered] = {}
    blank_keys = 0
    for number, row in mapping.table.rows:
        key = mapping.value(one["key"], number, row, at=(slug, "key"))
        if key in (None, ""):
            blank_keys += 1
            continue
        key = str(key)
        entry = found.get(key)
        if entry is None:
            entry = found[key] = Gathered(key=key, first_row=number)
        entry.rows += 1
        for name, spec in specs.items():
            value = mapping.value(spec, number, row, at=(slug, name))
            fingerprint = json.dumps(value, ensure_ascii=False, sort_keys=True)
            seen = entry.values.setdefault(name, {})
            if fingerprint in seen:
                seen[fingerprint][1].append(number)
            else:
                seen[fingerprint] = (value, [number])

    objects: list[dict[str, Any]] = []
    conflicts: Counter[str] = Counter()
    unresolved: list[dict[str, Any]] = []
    for entry in found.values():
        out: dict[str, Any] = {"key": entry.key}
        for name, seen in entry.values.items():
            if name in aggregates:
                # **갈리는 것이 답인 칸이다** — 별칭 여럿, 담당 여럿. 순서는 나온 차례,
                # 같은 값은 한 번만.
                mode, separator = aggregates[name]
                values = [value for value, _ in seen.values() if value not in (None, "")]
                if not values:
                    out[name] = None
                elif mode == "collect":
                    out[name] = values
                else:
                    out[name] = separator.join(str(value) for value in values)
                continue
            if len(seen) == 1:
                out[name] = next(iter(seen.values()))[0]
                continue
            # **짐작하지 않는다.** 칸을 비워 두면(안 보냄) 플랫폼 값이 그대로 남고, 사람이
            # 답하기 전에는 미해결이 넣기를 막는다.
            conflicts[name] += 1
            unresolved.append(
                {
                    "what": f"{slug} {entry.key!r} 의 칸 {name}",
                    "question": "같은 식별자인데 행마다 값이 다릅니다 — 어느 값이 맞나요?"
                    " (늘 갈린다면 이 칸은 이 타입이 아니라 행 쪽 타입의 칸입니다)",
                    "options": [value for value, _ in seen.values()],
                    "_source": {
                        "file": mapping.table.name,
                        "rows": [rows[:10] for _, rows in seen.values()],
                    },
                }
            )
        out["_source"] = {"file": mapping.table.name, "row": entry.first_row}
        if entry.rows > 1:
            out["_note"] = f"{entry.rows}행에서 모음"
        objects.append(out)
    return TypeResult(
        slug=slug,
        workspace_slug=one.get("workspace_slug") or mapping.spec.get("workspace_slug"),
        objects=objects,
        blank_keys=blank_keys,
        conflicts=conflicts,
        unresolved=unresolved,
    )


# --------------------------------------------------------------------------
# 명령
# --------------------------------------------------------------------------


@dataclass
class EdgeResult:
    """관계 종류 하나의 결과 — 출발 타입마다 한 파일로 나간다."""

    relation: str
    type_slug: str
    rows: list[dict[str, Any]]
    blank_ends: int
    """출발점이나 도착점이 빈 행 — 그 행은 선을 만들지 않는다."""
    conflicts: int
    unresolved: list[dict[str, Any]]


def gather_edges(mapping: Mapping, one: dict[str, Any]) -> EdgeResult:
    """표 한 장에서 선을 모은다 — **같은 세 끝은 한 줄로.**

    한 행에 여러 타입이 섞인 표에서는 같은 선이 수십 행에 되풀이된다(모델이 여러 줄이면
    그 과제로 가는 선도 여러 줄). 세 끝(출발 · 종류 · 도착)이 같으면 한 줄로 모으고,
    **붙는 값이 행마다 다르면 짐작하지 않고** 미해결에 올린다 — 객체 칸과 같은 규칙이다.
    """
    slug = str(one["relation"])
    type_slug = str(one["type_slug"])
    at = (f"관계 {slug}", "")
    note_spec = one.get("evidence_note")
    props: dict[str, Any] = one.get("properties") or {}
    found: dict[tuple[str, str], dict[str, dict[str, tuple[Any, list[int]]]]] = {}
    order: list[tuple[str, str]] = []
    blank_ends = 0
    for number, row in mapping.table.rows:
        src = mapping.value(one["src"], number, row, at=(f"관계 {slug}", "src"))
        dst = mapping.value(one["dst"], number, row, at=(f"관계 {slug}", "dst"))
        if src in (None, "") or dst in (None, ""):
            blank_ends += 1
            continue
        ends = (str(src), str(dst))
        values = found.get(ends)
        if values is None:
            values = found[ends] = {}
            order.append(ends)
        specs = dict(props)
        if note_spec is not None:
            specs["evidence_note"] = note_spec
        for name, spec in specs.items():
            value = mapping.value(spec, number, row, at=(f"관계 {slug}", name))
            fingerprint = json.dumps(value, ensure_ascii=False, sort_keys=True)
            seen = values.setdefault(name, {})
            if fingerprint in seen:
                seen[fingerprint][1].append(number)
            else:
                seen[fingerprint] = (value, [number])

    rows: list[dict[str, Any]] = []
    conflicts = 0
    unresolved: list[dict[str, Any]] = []
    for ends in order:
        src, dst = ends
        out: dict[str, Any] = {"src": src, "relation": slug, "dst": dst}
        properties: dict[str, Any] = {}
        for name, seen in found[ends].items():
            if len(seen) > 1:
                conflicts += 1
                unresolved.append(
                    {
                        "what": f"관계 {src} -{slug}-> {dst} 의 칸 {name}",
                        "question": "같은 선인데 행마다 값이 다릅니다 — 어느 값이 맞나요?",
                        "options": [
                            {"value": value, "rows": numbers[:10]}
                            for value, numbers in seen.values()
                        ],
                        "_source": {
                            "file": mapping.table.name,
                            "rows": sorted(
                                number for _, numbers in seen.values() for number in numbers
                            )[:20],
                        },
                    }
                )
                continue
            value = next(iter(seen.values()))[0]
            if value in (None, ""):
                continue
            if name == "evidence_note":
                out["evidence_note"] = str(value)
            else:
                properties[name] = value
        if properties:
            out["properties"] = properties
        rows.append(out)
    assert at
    return EdgeResult(
        relation=slug,
        type_slug=type_slug,
        rows=rows,
        blank_ends=blank_ends,
        conflicts=conflicts,
        unresolved=unresolved,
    )


def _load_mapping(path: Path) -> dict[str, Any]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except OSError as failure:
        raise Stop(f"대응 파일을 읽을 수 없습니다: {path} ({failure})") from failure
    except ValueError as failure:
        raise Stop(f"대응 파일이 JSON 이 아닙니다: {path} ({failure})") from failure
    if not isinstance(body, dict):
        raise Stop(f"대응 파일은 {{...}} 여야 합니다: {path}")
    return body


def _mapping_notes(mapping: Mapping, mapping_path: Path, digest: str) -> str:
    lines = [f"sp_table 로 옮김 — 대응 {mapping_path.name}(sha256 {digest[:12]})"]
    for one in mapping.types:
        specs: dict[str, Any] = {"key": one["key"], "label": one.get("label") or one["key"]}
        specs.update(one.get("fields") or {})
        parts = []
        for name, spec in specs.items():
            if "column" in spec:
                source = spec["column"]
            elif "key_of" in spec:
                source = f"{spec['key_of']} 의 식별자"
            elif "parser" in spec:
                part = " 종류" if spec.get("part") == "kind" else ""
                source = f"{spec['parser']}.{spec['slot']}{part}"
            else:
                source = "고정값"
            parts.append(f"{name} ← {source}")
        lines.append(f"{one['type_slug']}: " + " · ".join(parts))
    return "\n".join(lines)


def _work_folder(path: Path) -> Path | None:
    """그 파일이 든 작업 폴더(`work.json` 이 있는 곳) — 없으면 None."""
    for parent in path.resolve().parents:
        if (parent / sp_work.WORK).is_file():
            return parent
    return None


def convert(
    mapping_path: Path,
    source_path: Path,
    run: Path,
    *,
    server: str = "",
    token: str = "",
    root: Path | None = None,
) -> tuple[bool, str]:
    """실행 폴더를 만든다. (미해결이 없나, 보고서). 참조 대조(`match`)가 있으면 식별자를
    플랫폼(`server` · `token`)이나 `@파일`에서 받는다.

    대응 파일이 가리키는 정의(`ontology`) · 식별자 파일(`@파일`)은 **작업 폴더 안의 것만**
    읽는다(`root` — 비우면 대응 파일이 든 작업 폴더, 작업 폴더가 아니면 보지 않는다). 대응
    파일은 AI 가 쓰는 자리라, 거기 `../../` 를 적으면 작업 폴더 밖의 파일을 읽어 실행 폴더에
    옮겨 적었다(0.4.107 점검)."""
    base = root if root is not None else _work_folder(mapping_path)

    def within(relative: str) -> Path:
        if base is None:
            return (mapping_path.parent / relative).resolve()
        folder = base.resolve()
        target = (mapping_path.parent / relative).resolve()
        if folder not in target.parents:
            raise Stop(f"대응 파일이 작업 폴더 밖의 파일을 가리킵니다: {relative}")
        return sp_work.inside(folder, target.relative_to(folder).as_posix())

    spec = _load_mapping(mapping_path)
    source = spec.get("source") or {}
    table = read_table(
        source_path,
        encoding=str(source.get("encoding") or "auto"),
        delimiter=str(source.get("delimiter") or ","),
        sheet=str(source.get("sheet") or ""),
    )
    if not table.rows:
        raise Stop(f"{table.name}: 값이 있는 행이 없습니다")
    cache: dict[str, set[str]] = {}

    def keys(target: str) -> set[str]:
        if target not in cache:
            if target.startswith("@"):
                cache[target] = pipeline.read_keys_file(within(target[1:]))
            elif not server or not token:
                raise Stop(
                    f"참조 대조({target})에 플랫폼 식별자가 필요합니다 — SP_SERVER · SP_TOKEN"
                )
            else:
                cache[target] = pipeline.fetch_keys(server, token, target)
        return cache[target]

    mapping = Mapping(spec, table, keys=keys)
    _ask_platform(mapping, server, token)
    decisions = base / sp_work.DECISIONS if base is not None else None
    unused = unused_columns(
        table,
        spec,
        decisions.read_text(encoding="utf-8") if decisions and decisions.exists() else "",
    )
    ontology: dict[str, Any] | None = None
    if spec.get("ontology"):
        ontology_path = within(str(spec["ontology"]))
        loaded = _load_mapping(ontology_path)
        ontology = loaded

    results = [gather(mapping, one) for one in mapping.types]
    edges = [gather_edges(mapping, one) for one in mapping.relations]

    pipeline.cmd_init(run, title=str(spec.get("title") or table.name))
    manifest_path = run / pipeline.MANIFEST
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    mapping_digest = hashlib.sha256(mapping_path.read_bytes()).hexdigest()
    manifest["sources"] = [
        {
            "name": table.name,
            "sha256": table.sha256,
            "rows": len(table.rows),
            "encoding": table.encoding,
            **({"sheet": table.sheet} if table.sheet else {}),
        }
    ]
    manifest["objects_order"] = [result.slug for result in results]
    if edges:
        manifest["relations_order"] = [one.relation for one in edges]
    manifest["notes"] = _mapping_notes(mapping, mapping_path, mapping_digest)
    if unused:
        # 작업 상태가 읽는다 — 결정기록에 없는 열을 사람에게 묻는 할 일로(플랫폼에는 안 간다).
        manifest["unused_columns"] = [
            {key: one[key] for key in ("column", "filled", "rows")} for one in unused
        ]
    pipeline._write(manifest_path, manifest)
    if ontology is not None:
        pipeline._write(run / pipeline.ONTOLOGY, ontology)

    unresolved: list[dict[str, Any]] = []
    for result in results:
        chunks = [
            result.objects[at : at + pipeline.MAX_ROWS]
            for at in range(0, len(result.objects), pipeline.MAX_ROWS)
        ]
        for index, chunk in enumerate(chunks, start=1):
            name = result.slug if len(chunks) == 1 else f"{result.slug}-{index:03d}"
            pipeline._write(
                sp_work.inside(run, f"{pipeline.OBJECTS_DIR}/{name}.json"),
                {
                    "type_slug": result.slug,
                    "workspace_slug": result.workspace_slug,
                    "rows": chunk,
                },
            )
        unresolved.extend(result.unresolved)
    for result_edges, names, chunks in _edge_files(edges):
        for name, chunk in zip(names, chunks, strict=True):
            pipeline._write(
                sp_work.inside(run, f"{pipeline.RELATIONS_DIR}/{name}.json"),
                {"type_slug": result_edges.type_slug, "rows": chunk},
            )
        unresolved.extend(result_edges.unresolved)
    for (slug, name, text), numbers in mapping.match_unresolved.items():
        unresolved.append(
            {
                "what": f"{slug} 의 칸 {name} 값 {text!r}",
                "question": "코어에 없는(또는 여럿과 맞는) 식별자입니다 — "
                "어느 것을 가리키나요? 맞는 것이 없으면 비워 넣습니다",
                "options": [],
                "_source": {"file": table.name, "rows": numbers[:20]},
            }
        )
    pipeline._write(run / pipeline.UNRESOLVED, unresolved)

    found = _draft_for(mapping_path, source_path, table.sheet)
    gaps = (
        draft_gaps(found, ontology, mapping.types)
        if found is not None and ontology is not None
        else []
    )
    text = _report(
        mapping, mapping_path, results, run, len(unresolved), edges, gaps=gaps, unused=unused
    )
    (run / REPORT).write_text(text + "\n", encoding="utf-8")
    return not unresolved, text


def _edge_files(
    edges: list[EdgeResult],
) -> list[tuple[EdgeResult, list[str], list[list[dict[str, Any]]]]]:
    """관계 절마다 (결과, 파일 이름들, 나눈 행들) — **이름이 겹치지 않게.**

    파일 이름은 `relations/<관계 종류>.json`(크면 `-001` …)이다. 같은 관계 종류를 출발 타입만
    달리 두 번 적으면(과제 → 시험장 · 모델 → 시험장) 두 절이 같은 파일에 써서 **나중 것이 앞의
    것을 말없이 덮었다** — 선이 통째로 사라지고 보고서는 두 절의 선 수를 다 셌다. 한 파일은
    출발 타입 하나(묶음의 `type_slug`)라 합칠 수 없으므로, 그 관계 종류가 둘 이상이면 이름에
    출발 타입을 붙인다(`tested_at--plm_task.json`). 하나뿐이면 예전 이름 그대로다. 출발
    타입까지 같은 절이 또 있으면 `-2` 를 붙인다(slug 에는 `-` 가 없어 다른 이름과 안 겹친다).
    """
    shared = Counter(one.relation for one in edges)
    taken: set[str] = set()
    out: list[tuple[EdgeResult, list[str], list[list[dict[str, Any]]]]] = []
    for one in edges:
        chunks = [
            one.rows[at : at + pipeline.MAX_ROWS]
            for at in range(0, len(one.rows), pipeline.MAX_ROWS)
        ]
        base = (
            one.relation if shared[one.relation] == 1 else f"{one.relation}--{one.type_slug}"
        )
        stem, again = base, 1
        while True:
            names = (
                [stem]
                if len(chunks) == 1
                else [f"{stem}-{index:03d}" for index in range(1, len(chunks) + 1)]
            )
            if taken.isdisjoint(names):
                break
            again += 1
            stem = f"{base}-{again}"
        taken.update(names)
        out.append((one, names, chunks))
    return out


def _ask_platform(mapping: Mapping, server: str, token: str) -> None:
    """식별자로 못 맞춘 값을 **플랫폼에 한 번에 물어** 별칭 · 이름으로도 푼다.

    ⚠️ 판정은 플랫폼의 것을 쓴다(`resolve-many`) — 식별자 → 별칭 → 이름 차례와 겹침 규칙이
       거기 있고, 도구가 따로 맞추면 「도구는 된다는데 넣으면 안 되는」 상태가 생긴다.
       주소 · 토큰이 없으면(그리고 `@파일` 로 맞출 때는) 예전처럼 식별자만 본다.
    """
    if not server or not token or not mapping.matchers:
        return
    for spec in _match_columns(mapping) + _match_ends(mapping):
        target = str(spec["keys"]).strip()
        matcher = mapping.matchers.get(target)
        if matcher is None or target.startswith("@"):
            continue
        left: list[str] = []
        for _number, row in mapping.table.rows:
            text = str(row.get(str(spec["column"])) or "").strip()
            if spec.get("upper"):
                text = text.upper()
            if not text or text in matcher.exact or text in matcher.resolved:
                continue
            found, _outcome = matcher.find(text, prefix=bool(spec.get("prefix")))
            if found is None:
                left.append(text)
        if not left:
            continue
        answered = pipeline.resolve_names(server, token, target, sorted(set(left)))
        if answered is None:
            continue
        for text, verdict in answered.items():
            picked = (verdict or {}).get("object") if verdict.get("match") == "exact" else None
            matcher.resolved[text] = (
                str(picked["key"]) if picked and picked.get("key") else None
            )


def _match_ends(mapping: Mapping) -> list[dict[str, Any]]:
    """**관계 끝점**의 참조 대조 — `relations[].src` · `dst` 에 적은 것.

    ⚠️ 예전에는 별칭 · 이름 풀이가 객체 칸에만 걸렸다. 그래서 끝점에 그룹 표기(「앤시스」)가
       적혀 있으면 「없음」 으로 비워졌고, **선이 조용히 빠졌다** — 객체는 들어가 있어서
       사람은 다 들어간 줄 안다.
    """
    out: list[dict[str, Any]] = []
    for one in mapping.relations:
        for name in ("src", "dst"):
            spec = one.get(name)
            if isinstance(spec, dict) and "match" in spec and "column" in spec:
                out.append(
                    {**spec["match"], "column": spec["column"], "upper": spec.get("upper")}
                )
    return out


def _match_columns(mapping: Mapping) -> list[dict[str, Any]]:
    """참조 대조(`match`)를 쓰는 칸들 — 대조 규칙에 그 칸(`column` · `upper`)을 붙여서."""
    out: list[dict[str, Any]] = []
    for one in mapping.types:
        for spec in (one.get("fields") or {}).values():
            inner = spec
            for mode in AGGREGATES:
                if isinstance(inner, dict) and mode in inner:
                    inner = inner[mode]
            if isinstance(inner, dict) and "match" in inner:
                out.append(
                    {**inner["match"], "column": inner["column"], "upper": inner.get("upper")}
                )
    return out


def brief(report: str) -> str:
    """보고서를 **말로 옮길 수 있는 몇 줄**로 — 파일을 들고 나올 수 없는 자리에서 사람이 읽어
    전하거나 받아 적는다. 수만 있고 값은 없다(가린 패턴도 상위 2개까지)."""
    lines: list[str] = []
    for line in report.splitlines():
        if line.startswith("[") and "]" in line:
            head = line.split("]", 1)[0].lstrip("[")
            body = line.split("]", 1)[1].strip()
            lines.append(f"{head}: {body}")
        elif line.startswith("  ") and (
            any(word in line for word in ("못 나눔", "검증:", "두 갈래"))
            or line.strip().startswith(("여러 개 ", "없음 "))
        ):
            what, _, rest = line.strip().partition(":")
            top = " · ".join(rest.strip().split(" · ")[:2])
            lines.append(f"  {what}: {top}")
        elif line.startswith("  칸 ") or line.strip().startswith("미해결"):
            lines.append("  " + line.strip())
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 정의 초안과 견주기 — 조사가 센 종류를 정의가 다르게 적었나(ADR 0095)
# --------------------------------------------------------------------------

#: 조사가 값을 세어 정한 종류 — 정의가 다르면 알린다. 글 · 긴 글 · 고를 값은 사람이 정한다.
COUNTED_KINDS = frozenset({"number", "date", "bool", "url", "object_ref"})
KIND_WORDS = {
    "text": "글",
    "text_long": "긴 글",
    "number": "숫자",
    "date": "날짜",
    "datetime": "날짜와 시각",
    "bool": "참 · 거짓",
    "enum": "고를 값",
    "url": "주소",
    "object_ref": "참조",
    "file": "파일",
    "document": "문서",
}
#: 값을 바꿔 넣는 칸 — 원천 열의 모양과 정의가 다른 것이 정상이다.
_REWRITTEN = frozenset({"map", "parser", "key_of", "value", "collect", "join"})


def survey_stem(source: Path, sheet: str) -> str:
    """조사 결과(`01-조사/<이것>.profile.json` · `.draft.json`)의 이름 — 원천 이름, 시트를
    골랐으면 `<원천 이름>-<시트>`. 시트 이름은 바깥 값이라 경로 글자를 지운다
    (`sp_work.name_part`) — `sheet="/../../../X"` 가 `01-조사/` 밖에 썼다(Windows)."""
    return f"{source.stem}-{sp_work.name_part(sheet, '시트')}" if sheet else source.stem


def _draft_for(mapping_path: Path, source_path: Path, sheet: str) -> dict[str, Any] | None:
    """그 원천의 정의 초안(`01-조사/<이름>.draft.json`) — 작업 폴더의 차례(대응은 `03-대응/`)
    대로 찾는다. 없으면 None."""
    stems = (
        [survey_stem(source_path, sheet), source_path.stem] if sheet else [source_path.stem]
    )
    for folder in (mapping_path.parent.parent / sp_work.SURVEY, mapping_path.parent):
        for stem in stems:
            path = folder / f"{stem}.draft.json"
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    return None
                return loaded if isinstance(loaded, dict) else None
    return None


def draft_gaps(
    draft: dict[str, Any], ontology: dict[str, Any], types: list[dict[str, Any]]
) -> list[str]:
    """초안이 센 종류 · 단위 · 가리키는 타입을 정의가 다르게 적은 칸 — 막지 않고 보고서에.
    정의 파일에 없는 타입(이미 플랫폼에 있는 것)은 견주지 않는다."""
    columns = {
        one.get("_column"): one
        for kind in draft.get("types") or []
        for one in kind.get("properties") or []
    }
    defined = {
        kind.get("slug"): {one.get("key"): one for one in kind.get("properties") or []}
        for kind in ontology.get("types") or []
    }
    out: list[str] = []
    for kind in types:
        props = defined.get(kind.get("type_slug"))
        if not props:
            continue
        for key, spec in (kind.get("fields") or {}).items():
            if not isinstance(spec, dict) or set(spec) & _REWRITTEN:
                continue
            column = spec.get("column")
            guess, have = columns.get(column), props.get(key)
            if guess is None or have is None:
                continue
            want, got = guess.get("data_type"), have.get("data_type")
            where = f"- 「{column}」 → {kind['type_slug']}.{key}"
            widened = want == "date" and got == "datetime"
            if want in COUNTED_KINDS and got != want and not widened:
                out.append(
                    f"{where}: 초안은 {KIND_WORDS.get(want, want)}({guess.get('_why', '')}) · "
                    f"정의는 {KIND_WORDS.get(got, got)}"
                )
            elif (
                want == got == "number"
                and guess.get("unit")
                and ((have.get("unit") or "") != guess["unit"])
            ):
                out.append(
                    f"{where}: 초안의 단위 {guess['unit']} · 정의의 단위 "
                    f"{have.get('unit') or '(없음)'}"
                )
            elif want == got == "object_ref" and guess.get("ref_type_slug") != have.get(
                "ref_type_slug"
            ):
                out.append(
                    f"{where}: 초안은 {guess.get('ref_type_slug')} 를 가리킴 · 정의는 "
                    f"{have.get('ref_type_slug')}"
                )
    return out


def _report(
    mapping: Mapping,
    mapping_path: Path,
    results: list[TypeResult],
    run: Path,
    unresolved: int,
    edges: list[EdgeResult] | None = None,
    *,
    gaps: list[str] | None = None,
    unused: list[dict[str, Any]] | None = None,
) -> str:
    table = mapping.table
    lines = [
        f"원천: {len(table.rows)}행(빈 행 {table.blank_rows})"
        + (f" · 시트 「{table.sheet}」" if table.sheet else "")
        + f" · {table.encoding} · 열 {len(table.header)}",
        f"대응: {mapping_path.name}",
        "",
    ]
    # 표 모양 가운데 옮긴 결과를 흔드는 것 — 소계 행은 객체가 되고, 둘째 머리글 줄은 값이 된다.
    shape = {
        key: table.layout[key]
        for key in ("two_line_header", "merged_body", "hidden_rows", "totals")
        if key in table.layout
    }
    if shape:
        lines += ["표 모양(먼저 볼 것):", *(f"  {one[2:]}" for one in layout_lines(shape)), ""]
    for result in results:
        head = (
            f"[{result.slug}] 객체 {len(result.objects)} · 식별자가 빈 행 {result.blank_keys}"
            f" · 값이 갈린 칸 {sum(result.conflicts.values())}"
        )
        if result.conflicts:
            head += (
                " (" + " · ".join(f"{k} {v}" for k, v in result.conflicts.most_common()) + ")"
            )
        lines.append(head)
        for (slug, name), stats in sorted(mapping.stats.items()):
            if slug != result.slug:
                continue
            for what, patterns in sorted(stats.problems.items()):
                lines.append(
                    f"  칸 {name} — {what} {sum(patterns.values())}: {_top(patterns)}"
                )
            if stats.converted:
                lines.append(f"  칸 {name} — 단위를 바꿔 넣음: {_top(stats.converted)}")
    if mapping.match_stats:
        lines.append("")
    for one in edges or []:
        lines.append(
            f"[관계 {one.relation}] 선 {len(one.rows)} · 끝이 빈 행 {one.blank_ends}"
            f" · 값이 갈린 선 {one.conflicts} → {one.type_slug}"
        )
        for (where, field_name), field_stats in sorted(mapping.stats.items()):
            if where != f"관계 {one.relation}":
                continue
            for what, patterns in sorted(field_stats.problems.items()):
                lines.append(
                    f"  칸 {field_name} — {what} {sum(patterns.values())}: {_top(patterns)}"
                )
            if field_stats.converted:
                lines.append(
                    f"  칸 {field_name} — 단위를 바꿔 넣음: {_top(field_stats.converted)}"
                )
    if edges:
        lines.append("")
    for (slug, name), stats in sorted(mapping.match_stats.items()):
        total = sum(stats.outcomes.values())
        parts = " · ".join(
            f"{label} {stats.outcomes[label]}"
            for label in MATCH_OUTCOMES
            if stats.outcomes[label]
        )
        lines.append(f"[참조 대조] {slug}.{name} → {stats.target} {total}행 — {parts}")
        for outcome, patterns in stats.misses.items():
            lines.append(f"  {outcome} {sum(patterns.values())}: {_top(patterns)}")
    for parser in mapping.parsers.values():
        lines.append("")
        lines.extend(parser.report())
    lines.append("")
    if unused:
        open_ = [one for one in unused if not one["decided"]]
        lines.append(
            f"대응에 안 쓴 열 {len(unused)}개"
            + (
                f" — 결정기록에 없는 {len(open_)}개는 버릴지 · 대응에 넣을지 사람에게 묻고 "
                "decision_record 에 남긴다:"
                if open_
                else " — 모두 결정기록에 있습니다:"
            )
        )
        for one in unused:
            lines.append(
                f"  - {one['column']} — 찬 행 {one['filled']}/{one['rows']}"
                + (f" · 모양 {one['shape']}" if one["shape"] else "")
                + (" (결정기록에 있음)" if one["decided"] else "")
            )
        lines.append("")
    if unresolved:
        lines.append(f"미해결 {unresolved}건 → {pipeline.UNRESOLVED} — 답을 정한 뒤 비우세요")
    if gaps:
        lines.append(
            f"정의 초안과 다른 칸 {len(gaps)}개 — 조사가 센 것과 정의가 다릅니다(막지 않음). "
            "정의가 맞으면 판단표에 까닭을 적고, 아니면 정의를 고쳐 다시 돌리세요:"
        )
        lines.extend(gaps)
    lines.append(f"다음: python sp_pipeline.py validate {run}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sp_table", description=__doc__.split("\n")[0])
    parser.add_argument("mapping", type=Path, help="대응 파일(JSON)")
    parser.add_argument("source", type=Path, help="원천 표(CSV)")
    parser.add_argument("run", type=Path, help="만들 실행 폴더 — 없는 폴더여야 한다")
    args = parser.parse_args(argv)
    try:
        ok, text = convert(
            args.mapping,
            args.source,
            args.run,
            server=os.environ.get("SP_SERVER", ""),
            token=os.environ.get("SP_TOKEN", ""),
        )
    except Stop as stop:
        print(str(stop), file=sys.stderr)
        return 2
    print(text)
    print("\n== 말로 전할 요약 ==\n" + brief(text))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
