"""출력 비교 — 이번 실행 폴더를 **지난번 적용된** 실행 폴더와 견줘 바뀐 것만 남긴다.

    지난번 적용된 출력 ──┐
                         ├─▶ 바뀐 객체 · 새 객체 · 바뀐 선 · 새 선  → objects/ · relations/
    이번 출력 ───────────┘   지난번엔 있고 이번엔 없는 것           → tombstones.json

기준이 「제출한 것」 이 아니라 **「적용된 것」** 이다. 계획이 아직 적용되지 않은 채 다음 실행이
돌면, 새 실행은 적용된 기준과 다시 견줘 대기 중인 계획을 대신한다 — 파이프라인마다 대기 계획은
하나다.

무덤은 `source` 가 붙은 묶음에만 있다(SP 연동 지침서 §6.4) — 그래서 `source` 를 꼭 받는다.
받는 쪽은 지우지 않고 사용 중지 · 끊기로 받는다.

**「원천이 비운 칸」 과 「변환이 못 읽은 칸」 은 출력에서 같은 빈 칸이다.** 변환이 못 읽은 것을
적어 주면(`unread.Unread`) 그 칸 · 그 탓에 사라져 보이는 객체 · 선은 지우지 않고 대상의 것을
둔다(전송 보류). 둔 것이 있으면 적용한 뒤의 기준은 그것을 얹은 출력이다(`relay_core.kept`).

**객체의 빈 칸을 SP 가 읽는 법**(v0.4.17 부터 같다): 줄에 **칸이 없거나** 빈 글자(`""`)면
「안 보냄」 — 대상의 값이 남는다. `null` 과 `\\null` 은 「비움」 이다. 변환의 출력은 빈 칸을
`null` 로 적으므로 그대로 실으면 비운다 — 원천이 비운 칸이면 맞고, 못 읽은 칸은 칸째 빼야 한다.
이름(`label`)과 관계의 속성은 다르다: `null` 도 「안 보냄」 이다.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from relay_core import sp, spill
from relay_core.kept import Kept, Tally
from relay_core.kept import write as write_kept
from relay_core.unread import Unread, recall

#: 선의 정체 — 세 끝과 유효 기간(SP ADR 0039: 기간까지가 선의 정체다).
_EDGE_KEYS = ("src", "relation", "dst", "valid_from", "valid_to")


@dataclass
class Counts:
    created: int = 0
    changed: int = 0
    unchanged: int = 0
    gone: int = 0

    @property
    def sends(self) -> int:
        return self.created + self.changed + self.gone


@dataclass
class Delta:
    run: Path
    objects: dict[str, Counts] = field(default_factory=dict)
    relations: dict[str, Counts] = field(default_factory=dict)
    kept: Tally = field(default_factory=Tally)
    """변환하지 못해 대상의 것을 그대로 둔 수(전송 보류)."""
    baseline: Path | None = None
    """적용되면 기준이 될 출력 — 보낼 것과 그대로 둔 것이 함께 있을 때만(`kept.write`). 없으면
    이번 출력이 그대로 기준이 된다."""

    @property
    def empty(self) -> bool:
        """보낼 것이 없나 — 그러면 대상에 미리보기도 안 올린다(검토함에 빈 계획이 쌓이지
        않게)."""
        return not any(one.sends for one in (*self.objects.values(), *self.relations.values()))


#: SP 의 「비움」 표기 — 기준에 값이 있던 칸을 원천이 비웠다고 **분명히** 적는다.
CLEAR = "\\null"

#: 기준에 없는 객체의 줄에 싣는 상태. 대상에는 같은 식별자의 객체가 **사용 중지로** 남아
#: 있을 수 있다 — 원천에서 지웠다 되살린 행(지난 삭제 반영의 무덤), 기준을 잃은 뒤의 첫 적재.
#: 상태를 안 실으면 대상은 같은 칸의 줄을 「그대로」 로 보고 사용 중지를 풀지 않는다(SP 0.4.121
#: 로 확인, 2026-12-18). 원천이 정본이다 — 원천에 있는 행의 객체는 쓰는 것이다(대조의 「안
#: 씀」 보정과 같은 칸). 이미 쓰는 객체에는 바뀌는 것이 없다(「그대로」).
REVIVE = {"status": "active"}


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == []


def _clean(row: dict[str, Any]) -> dict[str, Any]:
    """견줄 모양 — `_` 칸(출처 · 메모)과 **빈 값**은 뺀다. 레시피에 칸을 새로 더한 날 그 칸이
    비어 있는 것은 바뀐 것이 아니다."""
    return {
        key: value
        for key, value in row.items()
        if not str(key).startswith("_") and not _empty(value)
    }


def _without(row: dict[str, Any], names: Iterable[str]) -> dict[str, Any]:
    left = set(names)
    return {name: value for name, value in row.items() if name not in left} if left else row


def _with_clears(
    row: dict[str, Any], before: Iterable[str], stay: Mapping[str, Any]
) -> dict[str, Any]:
    """**원천에서 비워진 칸은 `\\null` 로** — `before` 는 값이 있던 칸들이다. 변환하지 못한
    칸(`stay`)은 칸째 뺀다(「안 보냄」 — 대상의 값이 남는다). 이름(`label`)만은 기준의 값을
    싣는다: 이름이 빈 행은 새 객체로 넣을 수 없는 행이라, 틀의 검사가 식별자마다 대상에
    묻는다."""
    out = _without(row, (name for name in stay if name != "label"))
    if "label" in stay:
        out = {**out, "label": stay["label"]}
    for key in before:
        if key in ("key", "label") or key in stay:
            continue
        if _empty(out.get(key)):
            out[key] = CLEAR
    return out


def _rows_by_type(batches: Iterable[Any]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for batch in batches:
        out.setdefault(batch.type_slug, []).extend(
            row for row in batch.rows if isinstance(row, dict)
        )
    return out


def _workspace_of(batches: Iterable[Any]) -> dict[str, str | None]:
    return {batch.type_slug: batch.workspace_slug for batch in batches}


def _edge_id(row: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(row.get(key) for key in _EDGE_KEYS)


def grave_edge(grave: Mapping[str, Any]) -> tuple[Any, ...]:
    """관계 무덤의 정체 — `_edge_id` 와 같은 차례(기간이 없으면 None)."""
    return tuple(grave.get(key) for key in _EDGE_KEYS)


def write_batches(
    folder: Path, kind: str, rows: dict[str, list[dict[str, Any]]], workspaces: dict[str, Any]
) -> list[str]:
    """타입마다 파일 — 5,000줄이 넘으면 `<slug>-001.json` … 으로 나눈다(SP 도구의 상한)."""
    names: list[str] = []
    (folder / kind).mkdir(parents=True, exist_ok=True)
    cap = int(sp.pipeline.MAX_ROWS)
    for slug, items in rows.items():
        if not items:
            continue
        chunks = [items[at : at + cap] for at in range(0, len(items), cap)]
        for index, chunk in enumerate(chunks, start=1):
            name = slug if len(chunks) == 1 else f"{slug}-{index:03d}"
            body: dict[str, Any] = {"type_slug": slug, "rows": chunk}
            if kind == sp.pipeline.OBJECTS_DIR:
                body["workspace_slug"] = workspaces.get(slug)
            (folder / kind / f"{name}.json").write_text(
                json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        names.append(slug)
    return names


def head(path: Path) -> tuple[dict[str, Any], list[str]]:
    """`sp_pipeline.load` 의 머리 쪽 검사 그대로 — 객체 · 선 파일은 따로 흘려 읽는다
    (`_batches`)."""
    pipeline = sp.pipeline
    problems: list[str] = []
    manifest = pipeline._read_json(path / pipeline.MANIFEST, problems)
    if manifest is None and not (path / pipeline.MANIFEST).exists():
        problems.append(f"{pipeline.MANIFEST} 파일이 없습니다. 먼저 init을 실행하세요")
    for name in (pipeline.ONTOLOGY, pipeline.TOMBSTONES):
        body = pipeline._read_json(path / name, problems)
        if body is not None and not isinstance(body, dict):
            problems.append(f"{name}: 객체({{...}})여야 합니다")
    pipeline._read_json(path / pipeline.UNRESOLVED, problems)
    return (manifest if isinstance(manifest, dict) else {}), problems


def _batches(
    path: Path, folder: str, problems: list[str]
) -> Iterator[tuple[str, Any, list[Any]]]:
    """`sp_pipeline._batches` 의 파일 하나씩 — (타입, workspace_slug, 줄). 파일 이름 차례다.
    틀은 그 뒤 타입 차례(`<folder>_order`)로 다시 세우지만 **같은 타입 안의 차례는 그대로**라
    견주기에는 필요 없다."""
    base = path / folder
    if not base.is_dir():
        return
    for file in sorted(base.glob("*.json")):
        body = sp.pipeline._read_json(file, problems)
        if body is None:
            continue
        if not isinstance(body, dict) or not isinstance(body.get("rows"), list):
            problems.append(f'{folder}/{file.name}: {{"rows": [...]}} 형식이어야 합니다')
            continue
        yield str(body.get("type_slug") or file.stem), body.get("workspace_slug"), body["rows"]


def _files(path: Path | None) -> int:
    if path is None:
        return 0
    return sum(
        len(list((path / folder).glob("*.json")))
        for folder in (sp.pipeline.OBJECTS_DIR, sp.pipeline.RELATIONS_DIR)
    )


def _ident_of(kind: str) -> Callable[[dict[str, Any]], Any]:
    if kind == sp.pipeline.OBJECTS_DIR:
        return lambda row: str(row.get("key"))
    return _edge_id


@dataclass
class Compared:
    counts: dict[str, Counts]
    sent: spill.Spill
    graves: list[tuple[str, Any]]
    workspaces: dict[str, Any]
    kept: Kept | None = None
    """대상에 그대로 둔 것 — 변환이 못 읽은 것이 있을 때만."""

    def drop(self) -> None:
        self.sent.drop()
        if self.kept is not None:
            self.kept.drop()


def _compare(
    kind: str,
    previous: Path | None,
    current: Path,
    folder: Path,
    count: int,
    problems: list[str],
    unread: Unread | None,
    was: Unread | None,
) -> Compared:
    """한 갈래(객체 · 선)의 두 출력을 처음부터 끝까지 읽어 견준다(`compare_rows`)."""
    slugs: set[str] = set()
    workspaces: dict[str, Any] = {}

    def old_rows() -> Iterator[tuple[str, dict[str, Any]]]:
        if previous is None:
            return
        ignored: list[str] = []  # 기준의 문제는 틀도 보지 않는다(읽힌 것만 견준다)
        for slug, _workspace, rows in _batches(previous, kind, ignored):
            slugs.add(slug)
            for row in rows:
                if isinstance(row, dict):
                    yield slug, row

    def new_rows() -> Iterator[tuple[str, int, dict[str, Any]]]:
        index = 0
        for slug, workspace, rows in _batches(current, kind, problems):
            slugs.add(slug)
            workspaces[slug] = workspace
            for row in rows:
                if isinstance(row, dict):
                    yield slug, index, row
                    index += 1

    return compare_rows(
        kind, old_rows(), new_rows(), folder, count, slugs, workspaces, unread, was
    )


def compare_rows(
    kind: str,
    old_rows: Iterable[tuple[str, dict[str, Any]]],
    new_rows: Iterable[tuple[str, Any, dict[str, Any]]],
    folder: Path,
    count: int,
    slugs: set[str],
    workspaces: dict[str, Any],
    unread: Unread | None = None,
    was: Unread | None = None,
) -> Compared:
    """옛 줄 `(타입, 줄)` 과 새 줄 `(타입, 이번 출력의 차례, 줄)` 을 바구니마다 견준다 — 같은
    정체(타입 · 식별자 · 선의 세 끝)는 늘 한 바구니다. 보낼 줄은 바구니 안에서 (타입, 차례)로
    세워 둔다(`spill.merged` 가 잇는다). 출력 전체를 견줄 때도, 증분 계획이 건드린 것만 견줄
    때도 이것이다. `slugs` 는 줄을 다 읽은 뒤에 쓴다(읽으며 채워도 된다). `unread` 는 변환이 못
    읽은 것 — 그 칸 · 그 탓에 사라져 보이는 줄은 바뀐 것으로 치지 않고 따로 적는다(`kept`).
    `was` 는 **기준을 만든 실행**이 못 읽은 것이다(`Unread.emptied`)."""
    ident = _ident_of(kind)
    objects = kind == sp.pipeline.OBJECTS_DIR
    olds = spill.Spill(folder / f"{kind}-old", count)
    news = spill.Spill(folder / f"{kind}-new", count)
    for slug, row in old_rows:
        one = ident(row)
        text = one if objects else json.dumps(one, ensure_ascii=False)
        olds.put(spill.bucket_of(text, count), [slug, one, _clean(row)])
    for slug, at, row in new_rows:
        one = ident(row)
        text = one if objects else json.dumps(one, ensure_ascii=False)
        news.put(spill.bucket_of(text, count), [slug, at, row])
    olds.close()
    news.close()

    counts = {slug: Counts() for slug in sorted(slugs)}
    sent = spill.Spill(folder / f"{kind}-sent", count)
    kept = Kept.open(folder, kind, count) if unread else None
    graves: list[tuple[str, Any]] = []
    for bucket in range(count):
        old: dict[tuple[str, Any], dict[str, Any]] = {}
        for slug, one, cleaned in olds.read(bucket):
            old[(slug, one if objects else tuple(one))] = cleaned
        fresh: dict[tuple[str, Any], list[Any]] = {}
        for slug, at, row in news.read(bucket):
            key = (slug, ident(row))
            hit = fresh.get(key)
            if hit is None:
                fresh[key] = [at, row]
            else:
                hit[1] = row  # 같은 정체가 두 번이면 뒤의 줄 · 앞의 자리(틀의 딕셔너리와 같다)
        out: list[list[Any]] = []
        stays: list[list[Any]] = []
        for key, (at, row) in fresh.items():
            tally = counts[key[0]]
            before = old.get(key)
            stay: dict[str, Any] = {}
            omit: list[str] = []
            emptied: list[str] = []
            if objects and unread and kept is not None:
                omit = unread.omit(key[0], key[1], row)
                stay = unread.keep(key[0], key[1], row, before) if before is not None else {}
                if stay:
                    stays.append([key[0], at, key[1], stay])
                    kept.fields.update((key[0], name) for name in stay)
            if objects and was and before is not None:
                emptied = was.emptied(key[0], key[1], row, before, unread)
            if before is None:
                tally.created += 1
                row = _without(row, omit)
                if objects and "status" not in row:
                    row = {**row, **REVIVE}
            elif emptied or {**_clean(row), **stay} != before:
                tally.changed += 1
                if objects:
                    row = _with_clears(_without(row, omit), [*before, *emptied], stay)
            else:
                tally.unchanged += 1
                continue
            out.append([key[0], at, row])
        out.sort(key=lambda item: (item[0], item[1]))
        for item in out:
            sent.put(bucket, item)
        stays.sort(key=lambda item: (item[0], item[1]))
        absent: list[list[Any]] = []
        for key in old:
            if key in fresh:
                continue
            if kept is None or not _stays(unread, key, objects):
                graves.append(key)
                continue
            rank = key[1] if objects else json.dumps(key[1], ensure_ascii=False)
            absent.append([key[0], rank, old[key]])
            kept.gone[key[0] if objects else str(key[1][1])] += 1
        absent.sort(key=lambda item: (item[0], item[1]))
        if kept is not None:
            for item in stays:
                kept.cells.put(bucket, item)
            for item in absent:
                kept.rows.put(bucket, item)
        del old, fresh, out, stays, absent
    sent.close()
    if kept is not None:
        kept.close()
    olds.drop()
    news.drop()
    for slug, _one in graves:
        counts[slug].gone += 1
    if objects:
        graves.sort()
    else:
        graves.sort(key=lambda key: (key[0], repr(key[1])))
    return Compared(counts, sent, graves, workspaces, kept)


def _stays(unread: Unread | None, key: tuple[str, Any], objects: bool) -> bool:
    """이번 출력에 없는 객체 · 선을 대상에 두나 — 못 읽은 행의 것일 수 있다."""
    if not unread:
        return False
    return unread.keeps_object(key[0]) if objects else unread.keeps_link(key[0], key[1])


def settle(
    current: Path,
    objects: Compared,
    edges: Compared,
    unread: Unread | None,
    was: Unread | None,
    into: Path | None,
) -> tuple[Tally, Path | None]:
    """그대로 둔 것의 수와, 적용되면 기준이 될 출력(보낼 것과 둔 것이 함께 있을 때만 `into` 에
    짓는다). 전체 비교와 증분 비교가 같이 쓴다."""
    cells, links = objects.kept, edges.kept
    if unread is None or cells is None or links is None or not (cells or links):
        return Tally(), None
    tally = Tally(dict(cells.fields), dict(cells.gone), dict(links.gone))
    sends = any(one.sends for one in (*objects.counts.values(), *edges.counts.values()))
    if into is None or not sends:
        return tally, None
    write_kept(
        current,
        into,
        cells,
        links,
        workspaces=objects.workspaces,
        unread=unread,
        was=was or Unread({}),
    )
    return tally, into


def write_sorted(
    folder: Path, kind: str, rows: Iterator[list[Any]], workspaces: dict[str, Any]
) -> list[str]:
    """`write_batches` 와 같은 파일을 **흘려서** — 줄이 (타입, 차례)로 온다. 한 타입의 줄이
    `MAX_ROWS` 를 넘는지는 다음 조각의 첫 줄이 와야 안다 — 찬 조각 하나를 들고 기다린다."""
    names: list[str] = []
    (folder / kind).mkdir(parents=True, exist_ok=True)
    cap = int(sp.pipeline.MAX_ROWS)
    slug: str | None = None
    chunk: list[dict[str, Any]] = []
    written = 0

    def write(name: str, part: list[dict[str, Any]]) -> None:
        body: dict[str, Any] = {"type_slug": slug, "rows": part}
        if kind == sp.pipeline.OBJECTS_DIR:
            body["workspace_slug"] = workspaces.get(str(slug))
        (folder / kind / f"{name}.json").write_text(
            json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def finish() -> None:
        if slug is None or not chunk:
            return
        write(f"{slug}-{written + 1:03d}" if written else str(slug), chunk)
        names.append(str(slug))

    for item_slug, _at, row in rows:
        if item_slug != slug:
            finish()
            slug, chunk, written = item_slug, [], 0
        elif len(chunk) == cap:
            written += 1
            write(f"{slug}-{written:03d}", chunk)
            chunk = []
        chunk.append(row)
    finish()
    return names


def delta(
    previous: Path | None,
    current: Path,
    out: Path,
    *,
    source: str,
    options: dict[str, str] | None = None,
    bucket_rows: int = spill.BUCKET_ROWS,
    scratch: Path | None = None,
    unread: Unread | None = None,
    baseline: Path | None = None,
) -> Delta:
    """`out`(없어야 한다)에 바뀐 것만 담은 실행 폴더를 만든다. `previous` 가 없으면 첫 적재 —
    전부 보낸다(무덤 없음).

    `options` 는 묶음 칸(`bundle.json`) — 예: `{"human_edits": "overwrite"}`. 기본(`keep`)이면
    대상 SP 가 **사람이 화면에서 고친 칸**을 덮지 않고 계획의 줄에 적는다. 운영 Datahub 에
    처음 붙을 때 그 목록을 읽고, PLM 값으로 덮기로 정했으면 그 한 번만 `overwrite` 로 다시
    미리 본다.

    `unread` 는 변환이 못 읽은 것 — 그 칸은 지우지 않고 대상의 값을 둔다. 둔 것이 있으면
    적용한 뒤의 기준을 `baseline` 에 짓는다(`Delta.baseline`). 기준을 만든 실행이 못 읽은
    것은 기준 폴더에서 읽는다(`unread.recall`).

    **두 출력을 메모리에 들지 않는다** — 정체(타입 · 식별자 · 선의 세 끝)의 해시로 바구니에
    나눠 바구니마다 견주고(`bucket_rows` 줄씩), 보낼 줄은 이번 출력의 차례로 다시 잇는다.
    바구니는 `scratch`(없으면 `out` 옆)에 두고 끝나면 지운다. 결과는 한꺼번에 견준 것과 같다
    (`tests/unit/test_relay_core.py`)."""
    if not source.strip():
        raise ValueError(
            "source(원천 이름, 예: plm, mes)가 필요합니다. 삭제 표시는 source가 있는 번들에만 "
            "포함됩니다."
        )
    if out.exists():
        raise FileExistsError(f"실행 폴더가 이미 있습니다: {out}")
    manifest_now, problems = head(current)
    if problems:
        raise ValueError(f"이번 실행의 출력을 읽을 수 없습니다: {problems}")
    # 지금 무엇을 못 읽었는지 모르면(`None`) 「이제 비웠다」 도 말할 수 없다.
    was = recall(previous) if unread is not None else None
    count = spill.count_for(
        max(_files(previous), _files(current)) * int(sp.pipeline.MAX_ROWS), bucket_rows
    )
    folder = scratch or out.with_name(f"{out.name}.spill")
    compared: list[Compared] = []
    try:
        for kind in (sp.pipeline.OBJECTS_DIR, sp.pipeline.RELATIONS_DIR):
            compared.append(
                _compare(kind, previous, current, folder, count, problems, unread, was)
            )
            if problems:
                raise ValueError(f"이번 실행의 출력을 읽을 수 없습니다: {problems}")
        objects, edges = compared
        out.mkdir(parents=True)
        objects_order = write_sorted(
            out,
            sp.pipeline.OBJECTS_DIR,
            spill.merged(objects.sent, key=lambda item: (item[0], item[1])),
            objects.workspaces,
        )
        relations_order = write_sorted(
            out,
            sp.pipeline.RELATIONS_DIR,
            spill.merged(edges.sent, key=lambda item: (item[0], item[1])),
            {},
        )
        kept, standing = settle(current, objects, edges, unread, was, baseline)
    finally:
        for one in compared:
            one.drop()
        shutil.rmtree(folder, ignore_errors=True)

    finish(
        out,
        current,
        manifest_now,
        source=source,
        options=options,
        objects_order=objects_order,
        relations_order=relations_order,
        graves_objects=objects.graves,
        graves_edges=edges.graves,
    )
    return Delta(out, objects.counts, edges.counts, kept, standing)


def finish(
    out: Path,
    current: Path,
    manifest_now: dict[str, Any],
    *,
    source: str,
    options: dict[str, str] | None,
    objects_order: list[str],
    relations_order: list[str],
    graves_objects: list[tuple[str, Any]],
    graves_edges: list[tuple[str, Any]],
) -> None:
    """보낼 폴더의 머리 · 무덤 · 온톨로지 — 객체 · 선 파일은 이미 썼다. 전체 비교(`delta`)와
    증분 비교(`incremental.delta`)가 같이 쓴다. 무덤은 (타입, 정체) 차례로 온다."""
    tombs_objects = [
        {"type_slug": slug, "key": key, "merged_into": None} for slug, key in graves_objects
    ]
    tombs_edges: list[dict[str, Any]] = []
    for slug, ident in graves_edges:
        src, relation, dst, valid_from, valid_to = ident
        grave: dict[str, Any] = {
            "type_slug": slug,
            "src": src,
            "relation": relation,
            "dst": dst,
        }
        if valid_from is not None or valid_to is not None:
            grave.update(valid_from=valid_from, valid_to=valid_to, period=True)
        tombs_edges.append(grave)

    manifest = dict(manifest_now)
    # 차례는 이번 출력의 것을 따른다 — 참조되는 타입이 먼저다(레시피의 `types` 차례).
    manifest["objects_order"] = [
        slug for slug in manifest_now.get("objects_order", []) if slug in objects_order
    ] or objects_order
    manifest["relations_order"] = [
        slug for slug in manifest_now.get("relations_order", []) if slug in relations_order
    ] or relations_order
    manifest["source"] = source
    manifest.update(options or {})
    (out / sp.pipeline.MANIFEST).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if tombs_objects or tombs_edges:
        (out / sp.pipeline.TOMBSTONES).write_text(
            json.dumps(
                {"objects": tombs_objects, "relations": tombs_edges},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    for name in (sp.pipeline.ONTOLOGY, sp.pipeline.UNRESOLVED):
        if (current / name).exists():
            shutil.copyfile(current / name, out / name)
