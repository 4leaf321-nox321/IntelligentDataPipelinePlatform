"""대상에 그대로 둔 것 — 보내지 않되 **기준에는 남긴다**(`runs/<때>-kept`).

변환하지 못한 칸 · 그 탓에 사라져 보이는 객체 · 선은 보내지 않고 대상의 것을 둔다(전송 보류,
`relay_core.unread`). 그런데 적용한 뒤의 기준이 이번 변환의 출력(`runs/<때>`) 그대로면 그 칸은
기준에서 **빈 칸**이다 — 나중에 원천이 정말 비우거나 지웠을 때 견줄 것이 없어, 대상에 옛 값과
옛 선이 영영 남는다(대조도 기준이 빈 칸은 보지 않는다).

그래서 둔 것이 있는 계획은 그 출력에 둔 것을 얹은 사본을 기준으로 삼는다 — **적용한 뒤 대상에
있을 것**이다. 대조 · 거꾸로 보기 · 걷어내기 · 나눠 보내기(접기)는 이 폴더를 여느 기준처럼
읽는다.

    objects/<타입>.json         이번 출력의 줄 — 둔 칸은 기준의 값(`_kept` 에 그 칸과 까닭)
    objects/<타입>-kept-001.json    사라진 것으로 보지 않은 객체 — 기준의 값. 출처(`_source`)는
                                없다: 지금 원천 표에는 그 식별자의 행이 없다
    relations/kept-<타입>-001.json  사라진 것으로 보지 않은 선 — 기준의 값

이번 변환의 출력(`runs/<때>`)은 건드리지 않는다 — 다음 증분 변환이 그것에 이어 붙인다.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import Any

from relay_core import sp, spill
from relay_core.unread import Unread, carry

SUFFIX = "-kept"
#: 둔 칸 · 줄에 다는 표시 — 칸 → 까닭. `_` 로 시작해 보내지도 견주지도 않는다.
MARK = "_kept"
_NUMBERED = re.compile(r"-\d{3,}$")


@dataclass
class Kept:
    """비교 한 갈래(객체 · 선)에서 그대로 둔 것 — 디스크에 있다."""

    cells: spill.Spill
    """`[타입, 이번 출력의 차례, 식별자, {칸: 기준의 값}]` — 바구니 안에서 (타입, 차례)로."""
    rows: spill.Spill
    """`[타입, 정체, 기준의 줄]` — 이번 출력에 없는 객체 · 선. 바구니 안에서 (타입, 정체)로."""
    fields: Counter[tuple[str, str]] = field(default_factory=Counter)
    """(타입, 칸) → 그 칸을 둔 객체의 수."""
    gone: Counter[str] = field(default_factory=Counter)
    """타입(선이면 관계 종류) → 사라진 것으로 보지 않은 수."""

    @classmethod
    def open(cls, folder: Path, kind: str, count: int) -> Kept:
        return cls(
            spill.Spill(folder / f"{kind}-kept-cells", count),
            spill.Spill(folder / f"{kind}-kept-rows", count),
        )

    def __bool__(self) -> bool:
        return bool(self.fields or self.gone)

    def close(self) -> None:
        self.cells.close()
        self.rows.close()

    def drop(self) -> None:
        self.cells.drop()
        self.rows.drop()


@dataclass
class Tally:
    """그대로 둔 것의 수 — 화면 · 보고."""

    fields: dict[tuple[str, str], int] = field(default_factory=dict)
    objects: dict[str, int] = field(default_factory=dict)
    links: dict[str, int] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.fields or self.objects or self.links)

    @property
    def total(self) -> int:
        return sum(sum(one.values()) for one in (self.fields, self.objects, self.links))


def _slug_of(path: Path) -> str:
    """변환이 쓴 파일의 타입 — `<slug>.json` · `<slug>-001.json`(slug 에는 `-` 가 없다)."""
    return _NUMBERED.sub("", path.stem)


def _replace(path: Path, body: Any) -> None:
    temp = path.with_name(f"{path.name}.tmp")
    temp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def _patch(
    out: Path, slug: str, cells: Iterator[list[Any]], why: Callable[[str, str], str]
) -> None:
    """한 타입의 파일들에 둔 칸을 얹는다 — 둔 칸도 파일의 줄도 같은 차례로 온다."""
    folder = out / sp.pipeline.OBJECTS_DIR
    waiting = next(cells, None)
    for path in sorted(one for one in folder.glob("*.json") if _slug_of(one) == slug):
        if waiting is None:
            break
        body = json.loads(path.read_text(encoding="utf-8"))
        moved = False
        for row in body["rows"]:
            if waiting is None:
                break
            if str(row.get("key")) != waiting[2]:
                continue
            row.update(waiting[3])
            row[MARK] = {name: why(slug, name) for name in waiting[3]}
            moved = True
            waiting = next(cells, None)
        if moved:
            _replace(path, body)
    if waiting is not None:
        raise ValueError(f"기준 출력에 유지할 객체를 찾지 못했습니다: {slug} {waiting[2]}")


def _append(
    out: Path,
    kind: str,
    name: Callable[[str], str],
    rows: spill.Spill,
    workspaces: Mapping[str, Any],
    why: Callable[[str, str], str],
) -> None:
    """이번 출력에 없는 줄을 제 파일에 — 5,000줄마다 하나."""
    folder = out / kind
    folder.mkdir(exist_ok=True)
    cap = int(sp.pipeline.MAX_ROWS)
    held: dict[str, list[Any]] = {}
    files: Counter[str] = Counter()

    def flush(slug: str) -> None:
        files[slug] += 1
        body: dict[str, Any] = {"type_slug": slug, "rows": held.pop(slug)}
        if kind == sp.pipeline.OBJECTS_DIR:
            body["workspace_slug"] = workspaces.get(slug)
        _replace(folder / f"{name(slug)}-{files[slug]:03d}.json", body)

    for slug, _ident, row in spill.merged(rows, key=lambda one: (one[0], one[1])):
        if kind == sp.pipeline.OBJECTS_DIR:
            row[MARK] = {"key": why(slug, "key")}
        held.setdefault(slug, []).append(row)
        if len(held[slug]) == cap:
            flush(slug)
    for slug in sorted(held):
        flush(slug)


def write(
    run: Path,
    out: Path,
    objects: Kept | None,
    edges: Kept | None,
    *,
    workspaces: Mapping[str, Any],
    unread: Unread,
    was: Unread,
) -> None:
    """이번 출력 `run` 에 둔 것을 얹어 `out` 에 — 있으면 바꾼다. `unread` 는 이번 실행이 못
    읽은 것(둔 까닭을 적는다), `was` 는 지난 기준의 실행이 못 읽은 것이다(얹은 객체의 줄을
    따라온다)."""
    why = unread.why
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(run, out)
    if objects is not None:
        ordered = spill.merged(objects.cells, key=lambda one: (one[0], one[1]))
        for slug, cells in groupby(ordered, key=lambda one: str(one[0])):
            _patch(out, slug, cells, why)
        if objects.gone:
            kind = sp.pipeline.OBJECTS_DIR
            _append(out, kind, lambda slug: f"{slug}{SUFFIX}", objects.rows, workspaces, why)
            carry(out, was, ((slug, key) for slug, key, _row in objects.rows.every()))
    if edges is not None and edges.gone:
        kind = sp.pipeline.RELATIONS_DIR
        _append(out, kind, lambda slug: f"kept-{slug}", edges.rows, {}, why)
