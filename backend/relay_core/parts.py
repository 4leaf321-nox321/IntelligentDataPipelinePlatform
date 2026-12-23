"""나눠 보내기 — 보낼 묶음이 대상 SP 가 한 번에 받는 크기를 넘으면 **조각**으로.

대상 SP 는 묶음 하나를 작업 파일로 받아(`job_file_max_bytes`, 기본 100MB — 넘으면 413) **전부
아니면 무**로 넣는다. 첫 적재는 원천 30만 행쯤에서 그 상한을 넘었다(2026-11-06 대용량 시험).
그래서 묶음이 조각 상한(`target.part_mb`, 기본 8MB)을 넘거나 선이 5,000줄(`MAX_EDGES`)을
넘으면 `sends/<때>/parts/001` … 로 나눈다. 조각 하나하나가 그대로 SP 의 실행 폴더다.

    차례     객체(참조되는 타입이 먼저 — `objects_order`) → 선 → 무덤. 뒤 조각은 앞
             조각이 만든 객체를 가리킨다.
    미리 보기  **조각은 차례로만 미리 본다.** SP 는 적용할 때 미리 본 계획과 지문이
             같은지 본다 — 앞 조각이 들어가기 전에 뒤 조각을 미리 보면(가리킬 객체가
             아직 없다) 그 계획은 적용되지 않는다. 그래서 실행은 첫 조각만 미리 보고,
             「적용」 이 조각마다 미리 보기 → 적용을 잇는다(`runner.apply`).
    멈춤     뒤 조각의 미리 보기에 오류가 나면 거기서 멈춘다 — 앞 조각들은 들어가 있다.
             원인을 고친 뒤 「적용」 이 그 조각부터 다시 미리 본다.
    접기     일부만 들어간 채 원천이 바뀌면, 들어간 조각을 기준에 접어 넣고(`fold`)
             거기서 다시 견준다 — 안 그러면 들어간 것을 모른 채 견줘 무덤을 빠뜨린다.
    잇기     옛 선을 끊은 뒤에야 맺을 수 있는 선(「하나만」 맺는 관계의 상대가 바뀜)은 크기와
             상관없이 마지막 조각으로 옮긴다(`follow`, 까닭은 `relay_core.refused`).
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from relay_core import bundle, sp
from relay_core.diff import _edge_id, _rows_by_type, grave_edge, write_batches
from relay_core.refused import Refused
from relay_core.unread import carry, recall

#: 조각 상한의 기본(MB) — 대상 SP 의 상한(100MB)보다 넉넉히 작게. SP 는 받은 묶음을 메모리에
#: 다 올려 푼다. 객체는 개수에 비례해 들어간다(8MB · 모델 6.4만 개에 미리 보기 22초,
#: 2026-11-06 진짜 SP 실측).
DEFAULT_MB = 8
#: 조각마다 **선은 이만큼까지** — SP 가 선을 넣는 시간은 한 묶음 안의 선 수의 제곱으로 는다
#: (선 r 천 줄이면 약 0.4 * r^2 초 — 4.2만 줄 조각의 미리 보기가 692초, 2026-11-06 실측). 선
#: 줄은 작아 바이트로는 한 조각에 수만 줄이 들어가므로 따로 센다. SP 가 한 번에 받는 배치
#: (5,000줄)와 같다.
MAX_EDGES = 5000
PARTS = "parts"
_NUMBERED = re.compile(r" — 분할 번들 \d+/\d+$")
#: 그 실행의 전송 보류 보고(`relay_core.withheld`) — 접은 기준에도 남긴다.
WITHHELD = "withheld.json"
#: 조각마다 머리(정의 · 묶음 칸 · 배치의 이름)에 남겨 두는 몫.
_HEAD = 64 * 1024


def _size(body: Any) -> int:
    """`sp_pipeline._post_bundle` 이 보내는 모양(들여쓰기 없이)으로 잰 바이트."""
    return len(json.dumps(body, ensure_ascii=False).encode("utf-8"))


def _sent(row: dict[str, Any]) -> dict[str, Any]:
    """보낼 때 떼는 `_` 칸(출처 · 메모)을 뺀 모양 — `sp_pipeline.payload` 와 같이."""
    return {key: value for key, value in row.items() if not str(key).startswith("_")}


def on_disk(send: Path) -> tuple[int, int]:
    """파일로 잰 크기 · 선 파일 수 — 들여쓰기가 있어 보내는 본문보다 늘 크고, 선 파일은 5,000줄
    까지라 하나면 `MAX_EDGES` 를 넘지 않는다(둘 다 작으면 열어 볼 것도 없다)."""
    edges = list((send / sp.pipeline.RELATIONS_DIR).glob("*.json"))
    files = [send / sp.pipeline.TOMBSTONES, *edges]
    files += list((send / sp.pipeline.OBJECTS_DIR).glob("*.json"))
    return sum(one.stat().st_size for one in files if one.is_file()), len(edges)


@dataclass
class Split:
    parts: list[Path] = field(default_factory=list)
    """조각 폴더들 — 비면 나누지 않았다(`send` 하나로 간다)."""
    size: int = 0
    """보내는 본문 전체의 바이트(나누지 않았으면 파일로 잰 크기일 수 있다)."""
    digest: str = ""
    """전체 묶음의 지문 — 나눴을 때만(대기 계획과 같은 것인지 견준다)."""
    after: int = 0
    """옛 선을 끊은 뒤에 맺으려고 마지막 조각으로 옮긴 선의 수(`follow`)."""


@dataclass
class _Open:
    """조각 안에서 쓰는 중인 타입 하나 — 지금 파일 · 그 파일의 줄 수 · 연 파일 수."""

    handle: IO[str]
    rows: int = 0
    files: int = 1


class _Part:
    """조각 하나 — **줄은 오는 대로 디스크에 쓴다**(2026-12-18). 타입마다 파일을 열어 두고
    5,000줄(`MAX_ROWS`)마다 다음 파일로, 무덤은 임시 파일에 이어 쓰다가 닫을 때 한 파일로.
    메모리에는 줄 하나만 든다 — 예전에는 조각 전체(상한 `limit`)를 줄 객체로 들었다가 차면
    썼다. 파이썬 객체는 JSON 보다 몇 배 커서 조각 상한 64MB 면 그것만 400MB 를 넘었다(60만
    모델 첫 적재, 상한 8MB 는 93MB)."""

    def __init__(self, folder: Path, workspaces: dict[str, Any]) -> None:
        self.folder = folder
        self.workspaces = workspaces
        self.used = _HEAD
        self.edges = 0
        self.order: dict[str, list[str]] = {
            sp.pipeline.OBJECTS_DIR: [],
            sp.pipeline.RELATIONS_DIR: [],
        }
        self.open: dict[tuple[str, str], _Open] = {}
        self.graves: dict[str, _Open] = {}
        self.started = False

    @property
    def empty(self) -> bool:
        return not self.open and not self.graves

    def _start(self) -> None:
        if self.started:
            return
        if self.folder.exists():
            shutil.rmtree(self.folder)
        self.folder.mkdir(parents=True)
        self.started = True

    def _file(self, kind: str, slug: str, number: int) -> IO[str]:
        (self.folder / kind).mkdir(exist_ok=True)
        handle = (self.folder / kind / f"{slug}-{number:03d}.json").open("w", encoding="utf-8")
        head: dict[str, Any] = {"type_slug": slug}
        if kind == sp.pipeline.OBJECTS_DIR:
            head["workspace_slug"] = self.workspaces.get(slug)
        handle.write(json.dumps(head, ensure_ascii=False)[:-1] + ', "rows": [\n')
        return handle

    def row(self, kind: str, slug: str, row: dict[str, Any]) -> None:
        self._start()
        one = self.open.get((kind, slug))
        if one is None:
            self.order[kind].append(slug)
            one = self.open[(kind, slug)] = _Open(self._file(kind, slug, 1))
        elif one.rows == int(sp.pipeline.MAX_ROWS):
            one.handle.write("\n]}\n")
            one.handle.close()
            one.files += 1
            one.handle, one.rows = self._file(kind, slug, one.files), 0
        one.handle.write((",\n" if one.rows else "") + json.dumps(row, ensure_ascii=False))
        one.rows += 1

    def grave(self, kind: str, grave: dict[str, Any]) -> None:
        self._start()
        one = self.graves.get(kind)
        if one is None:
            handle = (self.folder / f".{kind}.graves").open("w", encoding="utf-8")
            one = self.graves[kind] = _Open(handle)
        one.handle.write((",\n" if one.rows else "") + json.dumps(grave, ensure_ascii=False))
        one.rows += 1

    def close(self, manifest: dict[str, Any], number: int) -> None:
        """파일을 닫고 머리 · 무덤을 쓴다. 한 파일뿐인 타입은 `<slug>.json` 으로
        (`write_batches` 와 같은 이름). 조각 수는 다 나눈 뒤에 적는다(`_number`)."""
        for (kind, slug), one in self.open.items():
            one.handle.write("\n]}\n")
            one.handle.close()
            if one.files == 1:
                base = self.folder / kind
                (base / f"{slug}-001.json").rename(base / f"{slug}.json")
        head = dict(manifest)
        for kind in (sp.pipeline.OBJECTS_DIR, sp.pipeline.RELATIONS_DIR):
            present = self.order[kind]
            head[f"{kind}_order"] = [
                slug for slug in manifest.get(f"{kind}_order") or [] if slug in present
            ] or present
        head["title"] = f"{manifest.get('title') or '번들'} — 분할 번들 {number}/0"
        head["part"] = {"number": number, "total": 0}
        (self.folder / sp.pipeline.MANIFEST).write_text(
            json.dumps(head, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if not self.graves:
            return
        with (self.folder / sp.pipeline.TOMBSTONES).open("w", encoding="utf-8") as out:
            out.write("{")
            for index, kind in enumerate(("objects", "relations")):
                out.write((", " if index else "") + json.dumps(kind) + ": [\n")
                stash = self.graves.get(kind)
                if stash is not None:
                    stash.handle.close()
                    temp = self.folder / f".{kind}.graves"
                    with temp.open(encoding="utf-8") as source:
                        shutil.copyfileobj(source, out)
                    temp.unlink()
                out.write("\n]")
            out.write("}\n")


def split(send: Path, limit: int, max_edges: int | None = None) -> Split:
    """`send` 의 본문이 `limit` 바이트를 넘거나 선이 `max_edges`(기본 `MAX_EDGES`) 줄을 넘으면
    `send/parts/` 에 조각을 만든다.

    **흘려서** 한다(2026-11-08) — 지문 · 크기는 묶음 파일을 하나씩 읽어 재고(`bundle.payload`,
    틀의 지문과 바이트까지 같다), 조각의 줄은 오는 대로 디스크에 쓴다(`_Part`). 메모리에는
    묶음 파일 하나(5,000줄)만 든다 — 예전에는 묶음 전체를(첫 적재 100만 행에 GB), 그다음에는
    조각 하나를 들었다."""
    max_edges = MAX_EDGES if max_edges is None else max_edges
    disk, edge_files = on_disk(send)
    if disk <= limit and edge_files <= 1 and max_edges >= sp.pipeline.MAX_ROWS:
        return Split(size=disk)
    whole = bundle.payload(send)
    if whole.size <= limit and whole.edges <= max_edges:
        return Split(size=whole.size, digest=whole.digest)

    manifest = _manifest(send)
    objects = bundle.batches(send, sp.pipeline.OBJECTS_DIR, manifest)
    relations = bundle.batches(send, sp.pipeline.RELATIONS_DIR, manifest)
    workspaces = {one.type_slug: one.workspace_slug for one in objects}
    folders: list[Path] = []

    def fresh() -> _Part:
        return _Part(send / PARTS / f"{len(folders) + 1:03d}", workspaces)

    current = fresh()

    def flush() -> None:
        nonlocal current
        if current.empty:
            return
        current.close(manifest, len(folders) + 1)
        for name in (sp.pipeline.ONTOLOGY, sp.pipeline.UNRESOLVED):
            if (send / name).exists():
                shutil.copyfile(send / name, current.folder / name)
        folders.append(current.folder)
        current = fresh()

    def put(cost: int, edge: bool = False) -> _Part:
        full = current.used + cost > limit or (edge and current.edges >= max_edges)
        if full and not current.empty:
            flush()
        current.used += cost
        current.edges += edge
        return current

    for batch in objects:  # 차례는 `objects_order` 그대로(틀의 load 와 같이)
        for row in batch.rows():
            if isinstance(row, dict):
                put(_size(_sent(row)) + 1).row(sp.pipeline.OBJECTS_DIR, batch.type_slug, row)
    for batch in relations:
        for row in batch.rows():
            if isinstance(row, dict):
                part = put(_size(_sent(row)) + 1, edge=True)
                part.row(sp.pipeline.RELATIONS_DIR, batch.type_slug, row)
    graves = _graves(send)
    for kind in ("objects", "relations"):
        for grave in graves.get(kind) or []:
            put(_size(grave) + 1).grave(kind, grave)
    del graves
    flush()
    for number, folder in enumerate(folders, start=1):
        _number(folder, manifest, number, len(folders))
    return Split(parts=folders, size=whole.size, digest=whole.digest)


def _manifest(run: Path) -> dict[str, Any]:
    file = run / sp.pipeline.MANIFEST
    body = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
    return body if isinstance(body, dict) else {}


def _graves(run: Path) -> dict[str, Any]:
    file = run / sp.pipeline.TOMBSTONES
    body = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
    if isinstance(body, dict) and (body.get("objects") or body.get("relations")):
        return body
    return {}


def _number(folder: Path, manifest: dict[str, Any], number: int, total: int) -> None:
    """조각의 이름 · 번호 — 다 나눈 뒤에야 조각 수를 안다. 이미 붙은 번호는 바꾼다."""
    file = folder / sp.pipeline.MANIFEST
    head = json.loads(file.read_text(encoding="utf-8"))
    title = _NUMBERED.sub("", str(manifest.get("title") or "번들"))
    head["title"] = f"{title} — 분할 번들 {number}/{total}"
    head["part"] = {"number": number, "total": total}
    file.write_text(json.dumps(head, ensure_ascii=False, indent=2), encoding="utf-8")


def follow(
    send: Path, folders: Sequence[Path], at: int, rows: Iterable[Refused]
) -> list[Path]:
    """조각 `folders[at]` 의 선 가운데 `rows` 를 **마지막 조각**으로 — 앞의 조각들이 옛 선을
    끊은 뒤에 미리 본다. 나누지 않은 묶음이면 `folders` 는 `[send]` 이고, 그것이 첫 조각이
    된다. 늘어난 조각 전부를 돌려준다. 한 조각에서 옮긴 것이라 조각의 상한은 그대로 지킨다.

    여기서는 옮겨 적기만 한다 — 원래 자리에서 빼는 것은 `refused.drop` 이다. 아직 넣지 않은
    조각에는 번호를 다시 단다: 대상 화면에서 첫 조각을 승인하는 사람이 뒤가 더 있는지 알게."""
    wanted = {(one.slug, one.ident) for one in rows}
    by_type: dict[str, list[dict[str, Any]]] = {}
    for batch in sp.pipeline.load(folders[at]).relations:
        for row in batch.rows:
            if isinstance(row, dict) and (batch.type_slug, _edge_id(row)) in wanted:
                by_type.setdefault(batch.type_slug, []).append(row)
    taken = len(list((send / PARTS).glob("*"))) if (send / PARTS).is_dir() else 0
    part = send / PARTS / f"{taken + 1:03d}"
    part.mkdir(parents=True)
    order = write_batches(part, sp.pipeline.RELATIONS_DIR, by_type, {})
    manifest = _manifest(send)
    head = {**manifest, "objects_order": [], "relations_order": order}
    (part / sp.pipeline.MANIFEST).write_text(
        json.dumps(head, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    out = [*folders, part]
    for number, folder in enumerate(out[at:], start=at + 1):
        _number(folder, manifest, number, len(out))
    return out


def fold(baseline: Path | None, full: Path, applied: list[Path], out: Path) -> None:
    """**들어간 조각을 기준에 접는다** — `baseline`(지난번 적용된 출력, 첫 적재면 없음) 위에
    조각들이 보낸 줄을 `full`(그 계획의 전체 출력)의 모양으로 얹고, 무덤은 뺀다. 결과는
    `out` 에 실행 폴더로(있으면 바꿔 끼운다) — 대상에 지금 들어가 있는 것과 같다."""
    before = sp.pipeline.load(baseline) if baseline is not None else None
    now = sp.pipeline.load(full)
    objects = {
        slug: {str(row.get("key")): row for row in rows}
        for slug, rows in _rows_by_type(before.objects if before else []).items()
    }
    edges = {
        slug: {_edge_id(row): row for row in rows}
        for slug, rows in _rows_by_type(before.relations if before else []).items()
    }
    fresh = {
        slug: {str(row.get("key")): row for row in rows}
        for slug, rows in _rows_by_type(now.objects).items()
    }
    fresh_edges = {
        slug: {_edge_id(row): row for row in rows}
        for slug, rows in _rows_by_type(now.relations).items()
    }
    went: set[tuple[str, str]] = set()
    for folder in applied:
        part = sp.pipeline.load(folder)
        for slug, rows in _rows_by_type(part.objects).items():
            for row in rows:
                key = str(row.get("key"))
                objects.setdefault(slug, {})[key] = fresh.get(slug, {}).get(key, row)
                went.add((slug, key))
        for slug, rows in _rows_by_type(part.relations).items():
            for row in rows:
                ident = _edge_id(row)
                edges.setdefault(slug, {})[ident] = fresh_edges.get(slug, {}).get(ident, row)
        graves = part.tombstones or {}
        for grave in graves.get("objects") or []:
            objects.get(str(grave.get("type_slug")), {}).pop(str(grave.get("key")), None)
        for grave in graves.get("relations") or []:
            edges.get(str(grave.get("type_slug")), {}).pop(grave_edge(grave), None)

    scratch = out.with_name(out.name + ".tmp")
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True)
    workspaces = {batch.type_slug: batch.workspace_slug for batch in now.objects}
    write_batches(
        scratch,
        sp.pipeline.OBJECTS_DIR,
        {slug: list(rows.values()) for slug, rows in objects.items()},
        workspaces,
    )
    write_batches(
        scratch,
        sp.pipeline.RELATIONS_DIR,
        {slug: list(rows.values()) for slug, rows in edges.items()},
        {},
    )
    manifest = dict(now.manifest)
    manifest["folded"] = {"from": baseline.name if baseline else None, "parts": len(applied)}
    (scratch / sp.pipeline.MANIFEST).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for name in (sp.pipeline.ONTOLOGY, sp.pipeline.UNRESOLVED, WITHHELD):
        if (full / name).exists():
            shutil.copyfile(full / name, scratch / name)
    # 들어가지 않은 조각의 객체는 지난 기준의 줄 그대로다 — 못 읽은 칸도 그때의 것이다.
    recall(full).remember(scratch)
    here = ((slug, key) for slug, rows in objects.items() for key in rows)
    carry(scratch, recall(baseline), (one for one in here if one not in went))
    if out.exists():
        shutil.rmtree(out)
    scratch.rename(out)
