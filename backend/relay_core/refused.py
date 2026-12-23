"""대상이 거부한 행 — 그 행만 빼고 나머지를 보낸다.

대상 SP 의 묶음은 **전부 아니면 무**다: 오류인 행이 하나라도 있으면 아무것도 넣지 않는다.
예전에는 그대로 멈춰, 아직 없는 객체를 가리키는 행 하나가 나머지 999건을 막았다(2026-12-22).
ADR 0001 의 약속은 「대상에 아직 없는 참조는 그 줄만 보류했다가 다음 실행에서 다시 푼다」 다.

    읽기     미리 보기의 답에서 거부된 행을 찾는다(`refused_in`). 이름이 빈 새 객체처럼
             보내기 전에 아는 것도 같다(`unfit`).
    빼기     보낼 폴더에서 그 행만 빼고 다시 미리 본다(`ask`) — 오류가 없을 때까지.
    되돌리기  적용한 뒤의 기준에서도 그 행을 옛 것으로 돌린다(`put_back`). 대상에는 옛 것이
             그대로 있다. 기준과 원천이 다르므로 **다음 실행이 스스로 다시 보낸다** — 그때
             대상에 참조가 생겼으면 들어간다. 따로 적어 두는 대기열이 없다.

**행의 문제가 아닌 오류는 빼지 않는다** — 권한 · 없는 타입 · 모르는 속성은 어느 행을 빼도 낫지
않는다. 그때와 거부된 행이 너무 많을 때(`MAX_ROWS`)는 예전처럼 멈추고 사람이 본다.

**차례만 문제인 관계는 거부된 행이 아니다.** 「하나만」 맺는 관계 종류(원 모델)의 상대가 바뀌면
한 묶음에 새 선과 옛 선의 무덤이 함께 간다. 그런데 SP 는 새 선을 먼저 보므로 옛 선이 있는 한
「있는 것을 먼저 끊으세요」 로 거부한다(v0.4.17 ~ v0.4.122 확인, 2026-12-23) — 원 모델 하나가
바뀌면 늘 막혔다. 그런 선(`in_the_way`)은 뺀 뒤 **무덤 다음의 조각**으로 잇는다
(`parts.follow`) — 그냥 빼면 옛 선만 끊긴 채 다음 실행까지 대상에 원 모델이 없다.
"""

from __future__ import annotations

import json
import re
import shutil
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from relay_core import sp
from relay_core.diff import _ident_of, grave_edge
from relay_core.kept import MARK, SUFFIX, _replace
from relay_core.unread import carry, recall

if TYPE_CHECKING:
    from relay_core.submit import Plan, Submitter

#: 한 계획에서 빼는 행의 상한 — 넘으면 행 몇 개가 아니라 정의 · 권한 · 레시피의 문제다.
MAX_ROWS = 5000
#: 다시 묻는 횟수 — 객체 배치마다 한 번이면 되고, 관계와 사라진 것에 여유를 둔다.
SPARE_ROUNDS = 6

UNNAMED = "이름이 비어 있어 새 객체로 만들 수 없습니다"
LIFECYCLE = "상태(status)는 active 또는 deprecated여야 합니다"
YEARS = "유효 기간(valid_from_year, valid_to_year)은 연도(숫자)여야 합니다"
#: 기준에 남긴 줄에 적는 까닭의 앞머리.
WHY = "대상이 거부한 행"
#: 대상에 있는 **다른 선**이 길을 막았다는 SP 의 말 — 개수 제약 · 순환 금지. 말이 바뀌면 그냥
#: 거부된 행으로 세고, 옛 선이 끊긴 다음 실행에 들어간다.
_IN_THE_WAY = ("먼저 끊", "순환")
#: 가리킨 객체가 대상에 없다는 SP 의 말(v0.4.17 ~ v0.4.122 — 참조 속성도 관계의 끝도 같다). 그
#: 객체를 다른 파이프라인이 넣으면 풀린다(`withheld.awaiting`). 말이 바뀌면 다음 차례에 풀린다.
_ABSENT = "찾을 수 없습니다"

_OBJECTS = str(sp.pipeline.OBJECTS_DIR)
_RELATIONS = str(sp.pipeline.RELATIONS_DIR)
_TAIL = re.compile(r"(?:-kept)?(?:-\d{3,})?$")


@dataclass(frozen=True)
class Refused:
    """대상이 받지 않는 행 하나."""

    kind: str
    """`objects` · `relations`."""
    slug: str
    """타입 — 관계면 출발 타입."""
    ident: Any
    """객체의 식별자 — 관계면 세 끝과 기간(`diff._edge_id` 의 차례)."""
    message: str
    """대상이 말한 까닭."""
    gone: bool = False
    """사라진 것(무덤)의 줄 — 사용 중지 · 관계 해제를 대상이 받지 않았다."""

    @property
    def owner(self) -> str:
        """타입 — 관계면 「관계 <종류>」(`unread.Miss` 와 같은 이름)."""
        return self.slug if self.kind == _OBJECTS else f"관계 {self.ident[1]}"

    @property
    def absent(self) -> bool:
        """대상에 아직 없는 객체를 가리켜 거부됐다."""
        return not self.gone and _ABSENT in self.message

    @property
    def text(self) -> str:
        if self.kind == _OBJECTS:
            return str(self.ident)
        return f"{self.ident[0]} → {self.ident[2]}"


# --------------------------------------------------------------------------
# 읽기 — 어느 행이 거부됐나
# --------------------------------------------------------------------------


def refused_in(run: Any, result: Mapping[str, Any]) -> tuple[Refused, ...]:
    """미리 보기의 답에서 거부된 행 — `run` 은 보낸 묶음(`sp_pipeline.load`)이다.

    번들 · 정의 · 타입에 걸린 오류(권한 · 없는 타입 · 모르는 속성)가 하나라도 있으면 빈
    것이다: 행을 빼도 낫지 않는다.

    **객체는 처음 막힌 배치의 것만** 준다. SP 는 오류가 있는 배치를 반영하지 않고 다음 배치를
    보므로, 그 배치가 만들 객체를 가리키는 뒤의 행까지 「찾을 수 없습니다」 가 된다 — 그 행은
    먼저 막힌 행을 빼면 대개 들어간다. 객체가 다 되면 관계와 사라진 것은 한꺼번에 준다."""
    objects, relations = result.get("objects") or [], result.get("relations") or []
    whole = result.get("errors") or (result.get("ontology") or {}).get("errors")
    if whole or len(objects) != len(run.objects) or len(relations) != len(run.relations):
        return ()
    groups = [(_OBJECTS, *one) for one in zip(run.objects, objects, strict=True)]
    groups += [(_RELATIONS, *one) for one in zip(run.relations, relations, strict=True)]
    first: list[Refused] | None = None
    links: list[Refused] = []
    for kind, batch, found in groups:
        plan = found.get("plan")
        if found.get("error") or not isinstance(plan, dict) or plan.get("errors"):
            return ()
        rows = [row for row in batch.rows if isinstance(row, dict)]
        wrong = _errors(plan, len(rows))
        if wrong is None:
            return ()
        ident = _ident_of(kind)
        here = [
            Refused(kind, batch.type_slug, ident(rows[number - 1]), message)
            for number, message in wrong
        ]
        if kind == _RELATIONS:
            links += here
        elif here and first is None:
            first = here
    if first is not None:
        return tuple(first)
    buried = _buried(run.tombstones or {}, result.get("tombstones") or {})
    return () if buried is None else (*links, *buried)


def _buried(graves: Mapping[str, Any], found: Mapping[str, Any]) -> list[Refused] | None:
    """거부된 무덤 — 답의 번호는 객체의 무덤 다음에 관계의 무덤을 이어 센 것이다."""
    sent = [
        *((_OBJECTS, one) for one in graves.get("objects") or []),
        *((_RELATIONS, one) for one in graves.get("relations") or []),
    ]
    wrong = _errors(found, len(sent))
    if wrong is None or found.get("errors"):
        return None
    out: list[Refused] = []
    for number, message in wrong:
        kind, grave = sent[number - 1]
        ident = str(grave.get("key")) if kind == _OBJECTS else grave_edge(grave)
        out.append(Refused(kind, str(grave.get("type_slug")), ident, message, gone=True))
    return out


def cut_ends(folders: Iterable[Path]) -> set[tuple[str, str]]:
    """이 묶음(나눴으면 남은 조각들)이 **끊을** 선의 양 끝 — (관계 종류, 식별자)."""
    out: set[tuple[str, str]] = set()
    for folder in folders:
        file = folder / sp.pipeline.TOMBSTONES
        body = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
        for one in body.get(_RELATIONS) or []:
            out |= {(str(one.get("relation")), str(one.get(end))) for end in ("src", "dst")}
    return out


def in_the_way(one: Refused, ends: set[tuple[str, str]]) -> bool:
    """새 선을 막은 옛 선을 **이 계획이 끊나** — 끊은 뒤에 다시 보내면 된다. 끊을 선과 같은
    종류이고 한 끝이라도 같으면 그렇게 본다: 막은 것이 다른 선이면 이어 보낼 때 또 거부된다."""
    if one.kind != _RELATIONS or one.gone:
        return False
    if not any(text in one.message for text in _IN_THE_WAY):
        return False
    src, relation, dst, *_period = one.ident
    return (str(relation), str(src)) in ends or (str(relation), str(dst)) in ends


def _errors(plan: Mapping[str, Any], count: int) -> list[tuple[int, str]] | None:
    """오류인 행의 (번호, 까닭) — 번호는 보낸 배치 안에서 1부터다. 보낸 적이 없는 번호가
    있으면 None: 어느 행인지 모르고 빼면 멀쩡한 행이 빠진다."""
    out: list[tuple[int, str]] = []
    for row in plan.get("rows") or []:
        if row.get("action") != "error":
            continue
        number = int(row.get("row") or 0)
        if not 1 <= number <= count:
            return None
        out.append((number, str(row.get("message") or "사유 없음")))
    return out


def unfit(run: Any, known: Callable[[str, list[str]], set[str]]) -> tuple[Refused, ...]:
    """보내기 전에 아는 것 — 틀의 검사(`sp_pipeline.validate`)가 행 하나로 묶음 전체를 막는
    세 가지: 이름이 빈 새 객체 · 수명이 아닌 상태 · 숫자가 아닌 연도. 이름이 비어도 대상에
    **이미 있는** 식별자면 그 객체를 고치는 행이라 된다(`known`)."""
    out: list[Refused] = []
    for batch in run.objects:
        rows = [row for row in batch.rows if isinstance(row, dict)]
        nameless = [
            str(row["key"]).strip()
            for row in rows
            if not str(row.get("label") or "").strip() and str(row.get("key") or "").strip()
        ]
        there = known(batch.type_slug, nameless) if nameless else set()
        missing = set(nameless) - there
        for row in rows:
            key = str(row.get("key") or "").strip()
            why = UNNAMED if key in missing else _wrong(row)
            if key and why:
                ident = str(row.get("key"))
                out.append(Refused(_OBJECTS, batch.type_slug, ident, why))
    return tuple(out)


def _wrong(row: Mapping[str, Any]) -> str:
    status = row.get("status")
    if status not in (None, "") and str(status).strip() not in sp.pipeline.LIFECYCLE:
        return f"{LIFECYCLE}: {status}"
    for name in ("valid_from_year", "valid_to_year"):
        raw = row.get(name)
        if raw not in (None, "") and not str(raw).strip().lstrip("-").isdigit():
            return f"{YEARS}: {raw}"
    return ""


# --------------------------------------------------------------------------
# 빼고 다시 묻기
# --------------------------------------------------------------------------


@dataclass
class Asked:
    plan: Plan
    digest: str
    """빼기 **전의** 지문 — 원천이 그대로면 다음 실행도 같은 것을 지으므로 이것으로 견준다."""
    refused: list[Refused] = field(default_factory=list)
    empty: bool = False
    """빼니 남은 것이 없다 — 올린 계획이 없다."""


def ask(
    submit: Submitter,
    folder: Path,
    *,
    before_drop: Callable[[Sequence[Refused], Sequence[Refused]], None],
    rest: Sequence[Path] = (),
    origin: dict[str, str] | None = None,
    room: int = MAX_ROWS,
) -> Asked:
    """`folder` 를 미리 보고, 거부된 행이 있으면 그 행을 `folder` 에서 빼며 다시 본다. 뺀 것이
    `room` 을 넘으면 더 빼지 않는다 — 오류가 있는 계획(`plan.ok` 가 거짓)이 그대로 돌아온다.

    `before_drop(거부된 행, 이어 보낼 관계)` 은 빼기 **전에** 부른다 — 이미 상태에 적힌 계획의
    조각이면 기준부터 되돌려야 한다(뺀 다음에 죽으면 대상에 없는 행이 기준에 남는다). 이어 보낼
    관계는 이 묶음이나 뒤 조각(`rest`)이 끊을 선에 막힌 것이다(`in_the_way`) — 거부된 행으로
    세지 않고, 부른 쪽이 마지막 조각으로 옮긴다."""
    plan = submit.preview(folder, origin=origin)
    out = Asked(plan, plan.digest)
    rounds = len(list((folder / _OBJECTS).glob("*.json"))) + SPARE_ROUNDS
    ends: set[tuple[str, str]] | None = None
    while not out.plan.ok and out.plan.refused and rounds:
        if ends is None:
            ends = cut_ends((folder, *rest))
        later = [one for one in out.plan.refused if in_the_way(one, ends)]
        found = [one for one in out.plan.refused if not in_the_way(one, ends)]
        if len(out.refused) + len(found) > room:
            break
        before_drop(found, later)
        drop(folder, (*found, *later))
        out.refused += found
        if not has_rows(folder):
            out.empty = True
            break
        out.plan = submit.preview(folder, origin=origin)
        rounds -= 1
    return out


def has_rows(folder: Path) -> bool:
    """보낼 것이 남았나 — 줄이 다 빠진 파일은 지웠으므로 파일이 있으면 줄이 있다."""
    if (folder / sp.pipeline.TOMBSTONES).is_file():
        return True
    return any(any((folder / kind).glob("*.json")) for kind in (_OBJECTS, _RELATIONS))


def drop(folder: Path, refused: Iterable[Refused]) -> None:
    """보낼 폴더에서 그 행만 뺀다 — 비는 파일은 지운다(빈 배치를 보내지 않게)."""
    rows: dict[str, set[tuple[str, Any]]] = {_OBJECTS: set(), _RELATIONS: set()}
    graves: dict[str, set[tuple[str, Any]]] = {_OBJECTS: set(), _RELATIONS: set()}
    for one in refused:
        (graves if one.gone else rows)[one.kind].add((one.slug, one.ident))
    for kind, wanted in rows.items():
        ident = _ident_of(kind)
        for path in sorted((folder / kind).glob("*.json")) if wanted else []:
            body = json.loads(path.read_text(encoding="utf-8"))
            slug = str(body.get("type_slug") or path.stem)
            left = [
                row
                for row in body["rows"]
                if not (isinstance(row, dict) and (slug, ident(row)) in wanted)
            ]
            if not left:
                path.unlink()
            elif len(left) != len(body["rows"]):
                _replace(path, {**body, "rows": left})
    if any(graves.values()):
        _drop_graves(folder / sp.pipeline.TOMBSTONES, graves)


def _drop_graves(path: Path, wanted: Mapping[str, set[tuple[str, Any]]]) -> None:
    body = json.loads(path.read_text(encoding="utf-8"))
    for kind, idents in wanted.items():
        body[kind] = [
            one
            for one in body.get(kind) or []
            if (
                str(one.get("type_slug")),
                str(one.get("key")) if kind == _OBJECTS else grave_edge(one),
            )
            not in idents
        ]
    if body[_OBJECTS] or body[_RELATIONS]:
        _replace(path, body)
    else:
        path.unlink()


# --------------------------------------------------------------------------
# 기준에서 되돌리기
# --------------------------------------------------------------------------


def _files(folder: Path | None, kind: str, slug: str) -> list[Path]:
    """그 타입의 줄이 있을 수 있는 파일 — 객체는 파일 이름이 타입이다(`<타입>` · `<타입>-001` ·
    `<타입>-kept-001`). 관계는 종류나 타입으로 지어져 열어 봐야 안다."""
    found = sorted((folder / kind).glob("*.json")) if folder is not None else []
    return [one for one in found if kind != _OBJECTS or _TAIL.sub("", one.stem) == slug]


def _read(path: Path, slug: str) -> dict[str, Any] | None:
    body: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return body if str(body.get("type_slug") or path.stem) == slug else None


def _old_rows(
    before: Path | None, kind: str, slug: str, wanted: Mapping[Any, Refused]
) -> dict[Any, dict[str, Any]]:
    """기준에 있던 그 줄 — 출처 · 메모(`_` 칸)는 뺀다."""
    out: dict[Any, dict[str, Any]] = {}
    ident = _ident_of(kind)
    for path in _files(before, kind, slug):
        body = _read(path, slug)
        for row in body["rows"] if body else []:
            if isinstance(row, dict) and ident(row) in wanted:
                out[ident(row)] = {
                    name: value for name, value in row.items() if not name.startswith("_")
                }
    return out


def put_back(
    run: Path, standing: Path, before: Path | None, refused: Iterable[Refused]
) -> dict[tuple[str, str], Counter[str]]:
    """적용한 뒤의 기준(`standing`, 없으면 이번 출력 `run` 의 사본으로 짓는다)에서 거부된 행을
    **지난 기준(`before`)의 것으로** 되돌린다 — 새 객체 · 새 관계면 뺀다. 여러 번 불러도 같다.

    돌려주는 것은 계획의 건수에서 뺄 수다 — (갈래, 타입) → `created` · `changed` · `gone`."""
    if not standing.exists():
        shutil.copytree(run, standing)
    groups: dict[tuple[str, str], dict[Any, Refused]] = {}
    for one in refused:
        groups.setdefault((one.kind, one.slug), {})[one.ident] = one
    old_objects = [
        (slug, str(key))
        for (kind, slug), wanted in groups.items()
        if kind == _OBJECTS
        for key in wanted
    ]
    carry(standing, recall(before), old_objects)
    less: dict[tuple[str, str], Counter[str]] = {}
    for (kind, slug), wanted in groups.items():
        old = _old_rows(before, kind, slug, wanted)
        tally = less.setdefault((kind, slug), Counter())
        for name, one in wanted.items():
            tally["gone" if one.gone else "changed" if name in old else "created"] += 1
        there, workspace = _swap(standing, kind, slug, wanted, old)
        absent = [
            _marked(kind, old[name], wanted[name])
            for name in wanted
            if name in old and name not in there
        ]
        _append(standing, kind, slug, absent, workspace)
    return less


def _marked(kind: str, row: dict[str, Any], one: Refused) -> dict[str, Any]:
    """기준에 남기는 옛 줄 — 객체에는 까닭을 적는다(거꾸로 보기가 읽는다)."""
    return {**row, MARK: {"key": f"{WHY}: {one.message}"}} if kind == _OBJECTS else dict(row)


def _swap(
    standing: Path,
    kind: str,
    slug: str,
    wanted: Mapping[Any, Refused],
    old: Mapping[Any, dict[str, Any]],
) -> tuple[set[Any], Any]:
    """이번 출력의 그 줄을 옛 줄로 바꾼다(옛 줄이 없으면 뺀다) — (찾은 것, 작업공간)."""
    ident = _ident_of(kind)
    there: set[Any] = set()
    workspace: Any = None
    for path in _files(standing, kind, slug):
        body = _read(path, slug)
        if body is None:
            continue
        workspace = body.get("workspace_slug") or workspace
        rows: list[Any] = []
        moved = False
        for row in body["rows"]:
            name = ident(row)
            if name not in wanted:
                rows.append(row)
                continue
            there.add(name)
            moved = True
            if name in old:
                # 원천의 어느 행이었나는 지금 표의 것이다 — 그 행은 지금도 원천에 있다.
                source = {"_source": row["_source"]} if "_source" in row else {}
                rows.append({**_marked(kind, old[name], wanted[name]), **source})
        if moved and rows:
            _replace(path, {**body, "rows": rows})
        elif moved:
            path.unlink()
    return there, workspace


def _append(
    standing: Path, kind: str, slug: str, rows: list[dict[str, Any]], workspace: Any
) -> None:
    """이번 출력에 없는 줄(거부된 무덤)을 제 파일에 — `kept` 가 쓴 파일 뒤에 이어 센다."""
    if not rows:
        return
    folder = standing / kind
    folder.mkdir(exist_ok=True)
    stem = f"{slug}{SUFFIX}" if kind == _OBJECTS else f"kept-{slug}"
    number = len(list(folder.glob(f"{stem}-*.json")))
    cap = int(sp.pipeline.MAX_ROWS)
    for at in range(0, len(rows), cap):
        number += 1
        body: dict[str, Any] = {"type_slug": slug, "rows": rows[at : at + cap]}
        if kind == _OBJECTS:
            body["workspace_slug"] = workspace
        _replace(folder / f"{stem}-{number:03d}.json", body)


def lessen(counts: dict[str, Any], less: Mapping[tuple[str, str], Counter[str]]) -> None:
    """계획의 건수(`runner.counts_of`)에서 보내지 않은 것을 뺀다."""
    for (kind, slug), tally in less.items():
        one = (counts.get(kind) or {}).get(slug)
        if not one:
            continue
        for name, number in tally.items():
            one[name] = max(0, int(one.get(name) or 0) - number)
