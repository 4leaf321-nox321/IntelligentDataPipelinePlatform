"""대조 — 대상 SP 에 **지금 실제로 있는 것**을 지난번 적용된 출력(기준)과 견준다(개발계획 4c).

relay 는 평소 자기 출력끼리만 견준다(`diff`) — 원천이 안 바뀐 줄은 다시 안 보낸다. 그래서
허브에서 누가 객체를 지우거나 사용 중지하거나, 허브를 백업에서 되돌리면 relay 는 모른 채
어긋나서 돈다. 대조가 그것을 찾는다(타입마다):

    빠짐       기준엔 있는데 대상에 없다
    안 씀      기준엔 살아 있는데 대상에선 사용 중지다
    다름       칸 값이 기준과 다르다(기준이 빈 칸은 견주지 않고, 보정할 때도 건드리지 않는다)
    대상에만   대상엔 살아 있는데 기준엔 없다

**읽기만 한다.** 대상은 이 차례로 고른 한 길로 읽는다(`best_reader`):

1. 견주는 타입이 다 **코어로 열렸으면 코어 API**(커서로 2,000개씩 — 27만 객체 36초).
2. 대상 SP 가 **목록을 커서로 넘기면**(SP v0.4.89, ADR 0079) **목록 API 를 커서로** 2,000개씩
   — 뒤쪽 쪽도 같은 비용이고, 흘려 받아 바구니에 넣는다(대상 객체를 다 쥐지 않는다).
3. 옛 SP 면 **묶음 내보내기**(작업 하나, 시스템 관리자 토큰 — 봉투를 통째로 받는다).
4. 그것도 안 되면 **목록 API 를 offset 으로**(200개씩 처음부터 세어 넘겨 대상이 클수록
   가파르게 느려진다 — 27만 객체 236초, 2026-11-06 실측).

느린 길로 읽었으면 보고서에 까닭을 적는다. **적용보다 뒤에 읽는다** — 대상 SP 가 계획을
적용하는 중이면(적용 작업이 대기 · 실행 중) 대조를 미루고(`Report.deferred`), 읽는 사이에
적용이 시작됐으면 결과를 버리고 미룬다. 반쯤 들어간 대상을 읽으면 거짓 어긋남이 난다.

고치는 일은 **보정 계획**(`resync`)이다 — 어긋난 줄을 기준 그대로 다시 보내는 미리보기라,
평소 계획처럼 대상의 검토함에 뜨고 적용은 사람이 한다. 다시 보내는 객체에 닿는 기준의 선도
함께 싣는다(객체가 지워졌으면 선도 사라졌다). **대상에만 있는 것은 그 타입을 이 원천이
잠갔을 때만**(`managed_by == source`) 무덤으로 싣는다 — 안 잠긴 타입이면 사람이 만든 것일 수
있다.

**관계(선)도 견준다**(2026-12-18, `_compare_edges`) — 대상의 코어 API(`/api/core/{타입}/
relations`, `shape=sp` — 쌍마다 기간 전부, SP v0.4.78 부터)로 출발 타입마다 읽는다. 양 끝
타입이 코어로 열린 관계 종류만 견주고(못 견준 종류는 알린다), 빠짐 · 다름(근거 · 관계 속성) ·
대상에만을 센다. 보정 계획은 빠짐 · 다름을 기준 그대로 다시 보내고, 대상에만 있는 선은 이
원천이 잠근 관계 종류에서만 그 기간의 선을 끊는다.

참조 칸은 코어 · 내보내기가 상대의 **식별자**로 준다 — 그러면 대상 객체를 타입마다 흘려
견준다. 목록 API 는 상대의 id 로 준다 — 받은 객체(견주는 타입과 그 참조가 가리키는 타입)의 id →
식별자를 **디스크의 표**(`_DiskRefs`)에 적어 두고 바구니마다 그 바구니의 id 만 꺼내 푼다. 못
풀면 상대의 이름(`ref_labels`)으로 견주고, 둘 다 아니면 **확인 못 함**으로 센다(어긋남으로 세지
않는다).
"""

from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import urllib.parse
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from relay_core import baseline, sp, spill
from relay_core.definition import Pipeline, Target
from relay_core.diff import _batches as diff_batches
from relay_core.diff import head as diff_head
from relay_core.diff import write_batches
from relay_core.refused import Refused, lessen
from relay_core.runner import Outcome, origin_for, pending_of, propose, settle_pending
from relay_core.state import State, Workdir, stamp
from relay_core.submit import SubmitError, Submitter
from relay_core.withheld import refused_text

#: 대상 목록 한 쪽 — SP 의 API 토큰 상한(`MACHINE_MAX_LIMIT`, ADR 0079). 옛 SP 는 200 으로
#: 줄여 준다(`limit` 을 말없이 깎는다 — 응답의 `limit` 이 실제 쪽).
PAGE = 2000
#: 목록이 커서로 넘긴다는 표 — 응답에 이 칸이 있다(마지막 쪽이면 null). 옛 SP 는 `cursor` 를
#: 모르는 인자로 버리고 이 칸 없이 첫 쪽을 준다.
NEXT_CURSOR = "next_cursor"
#: 옛 SP 라 목록을 offset 으로 넘겼을 때의 `via`.
OFFSET_VIA = "목록(offset)"
#: 화면 · 이력에 싣는 본보기 — 타입 · 갈래마다 이만큼(파일에는 전부 남는다).
SAMPLE = 20
#: 마지막 보고서 — 작업 폴더의 이 파일.
REPORT = "reconcile.json"

#: 견주는 고정 칸. 나머지 고정 칸(id · aliases · status · renamed_from · previous_keys)은
#: relay 가 보내지 않거나 사람이 붙이는 것이다.
_FIXED = ("label", "description", "valid_from_year", "valid_to_year")
_NOT_COMPARED = {"key", "id", "aliases", "status", "renamed_from", "previous_keys"}
#: SP 묶음의 여러 값 구분자(`bulk.MULTI_SEP`).
_MULTI = ";"


class ReconcileError(RuntimeError):
    expected = True
    """원인을 문장으로 아는 실패 — 작업 틀이 예외 이름 · 스택 없이 그 문장만 보인다."""


class Reader(Protocol):
    """대상 읽기. 더 알 수 있으면 함께 준다(없으면 목록 API 처럼 다룬다): `via`(읽은 길) ·
    `fallback`(느린 길로 읽은 까닭) · `notice`(그 밖에 보고서에 알릴 것) · `keyed`(참조
    칸이 상대의 식별자로 온다 — 그러면 id 를 풀 표가 필요 없다) · `blind`(그 길이 주지 않는
    고정 칸 — 확인 못 함으로 센다) · `referenced(slugs)`(참조가 가리키는 다른 타입 — id 를
    풀려고 함께 읽는다) · `slow`(다 읽은 뒤 — offset 으로 넘긴 까닭)."""

    def objects(self, type_slug: str) -> Iterable[dict[str, Any]] | None:
        """그 타입의 객체 전부(사용 중지 포함) — 대상에 타입이 없으면 None."""

    def managed_by(self) -> dict[str, str | None]:
        """타입마다 잠근 원천(`ObjectType.managed_by`)."""


def _short(failure: object) -> str:
    """SP 의 오류 글은 SQL 까지 싣는다 — 보고서에는 첫 줄 앞부분만."""
    text = str(failure).strip().splitlines()[0] if str(failure).strip() else ""
    return text if len(text) <= 200 else text[:200] + "…"


class TargetReader:
    """대상 SP 를 목록 API 로 읽는다 — **커서로**(`cursor=start` → `next_cursor`, SP v0.4.89)
    2,000개씩. 쪽마다 같은 비용이라 대상이 커도 곧게 늘고, 객체는 쪽마다 흘려 준다(다 쥐지
    않는다). 옛 SP 는 `cursor` 를 모르고 첫 쪽을 주므로 그 뒤는 offset 으로 넘긴다 — 처음부터
    세어 넘겨 대상이 클수록 가파르게 느려진다(그때 `slow` 에 까닭, `via` 는
    「목록(offset)」)."""

    keyed = False
    blind: frozenset[str] = frozenset()

    def __init__(self, target: Target) -> None:
        self.target = target
        self.fallback = ""
        self.notice = ""
        self.slow = ""
        self._schema: dict[str, dict[str, Any]] | None = None
        self._relation_types: dict[str, dict[str, Any]] = {}
        self._core: dict[str, Any] | None = None

    @property
    def via(self) -> str:
        return OFFSET_VIA if self.slow else "목록"

    def _get(self, path: str) -> tuple[int, Any]:
        headers = {"Authorization": f"Bearer {self.target.token}", "X-Client": "datarelay"}
        url = f"{self.target.server.rstrip('/')}{path}"
        try:
            status, body = sp.pipeline._send(
                self.target.server, "GET", url, headers, None, who="대상"
            )
        except sp.pipeline.Stop as stop:
            raise ReconcileError(str(stop)) from None
        return int(status), body

    def _page(self, type_slug: str, path: str) -> dict[str, Any]:
        status, body = self._get(path)
        if status != 200 or not isinstance(body, dict):
            raise ReconcileError(f"대상의 {type_slug} 목록을 조회하지 못했습니다({status}).")
        return body

    def objects(self, type_slug: str) -> Iterator[dict[str, Any]] | None:
        """그 타입의 객체를 쪽마다 흘려 — 대상에 타입이 없으면 None(첫 쪽은 여기서 받는다)."""
        base = f"/api/objects/{urllib.parse.quote(type_slug)}?limit={PAGE}"
        status, body = self._get(f"{base}&cursor=start")
        if status == 404:
            return None
        projected = status == 422
        if projected:
            # 다른 표를 비추는 타입(`OBJECTS-0156`)은 커서를 안 받는다 — offset 으로(SP 는
            # 커서를 안다 — 까닭을 적지 않는다).
            body = self._page(type_slug, f"{base}&offset=0")
        elif status != 200 or not isinstance(body, dict):
            raise ReconcileError(f"대상의 {type_slug} 목록을 조회하지 못했습니다({status}).")
        return self._rest(type_slug, base, body, old_sp=not projected)

    def _rest(
        self, type_slug: str, base: str, body: dict[str, Any], *, old_sp: bool = True
    ) -> Iterator[dict[str, Any]]:
        by_cursor = NEXT_CURSOR in body
        if not by_cursor and old_sp and not self.slow:
            self.slow = (
                "대상 SP가 목록의 커서 페이지 처리를 지원하지 않아 offset으로 조회했습니다"
                f"({type_slug} 등). 대상이 클수록 느려지며, 커서 페이지 처리는 SP v0.4.89부터 "
                "지원합니다"
            )
        seen = 0
        while True:
            items = [one for one in body.get("items") or [] if isinstance(one, dict)]
            yield from items
            seen += len(items)
            if by_cursor:
                after = str(body.get(NEXT_CURSOR) or "")
                if not after:
                    return
                path = f"{base}&cursor={urllib.parse.quote(after)}"
            else:
                if not items or seen >= int(body.get("total") or 0):
                    return
                path = f"{base}&offset={seen}"
            body = self._page(type_slug, path)

    def cursors(self, slugs: Iterable[str]) -> bool:
        """대상 SP 가 목록을 커서로 넘기나 — 있는 타입 하나에 한 줄만 물어 본다."""
        for slug in slugs:
            quoted = urllib.parse.quote(slug)
            status, body = self._get(f"/api/objects/{quoted}?limit=1&cursor=start")
            if status == 404:
                continue
            return status == 200 and isinstance(body, dict) and NEXT_CURSOR in body
        return False

    def schema(self) -> dict[str, dict[str, Any]]:
        """타입마다 정의(`/api/ontology/schema` 의 types) — 못 읽으면 빈 것. 한 번만 묻는다."""
        if self._schema is None:
            status, body = self._get("/api/ontology/schema")
            found = body if status == 200 and isinstance(body, dict) else {}

            def by_slug(items: Any) -> dict[str, dict[str, Any]]:
                return {
                    str(one.get("slug")): one
                    for one in items or []
                    if isinstance(one, dict) and one.get("slug")
                }

            self._schema = by_slug(found.get("types"))
            self._relation_types = by_slug(found.get("relation_types"))
        return self._schema

    def relation_types(self) -> dict[str, dict[str, Any]]:
        """관계 종류마다 정의(`/api/ontology/schema` 의 relation_types — `managed_by` ·
        `src_type_slugs`) — 못 읽으면 빈 것."""
        self.schema()
        return self._relation_types

    def _catalog(self) -> dict[str, Any]:
        """코어 카탈로그(`GET /api/core`) — 옛 SP 거나 못 읽으면 빈 것. 한 번만 묻는다."""
        if self._core is None:
            status, body = self._get("/api/core")
            self._core = body if status == 200 and isinstance(body, dict) else {}
        return self._core

    def edge_kinds(self) -> dict[str, set[str]] | None:
        """출발 타입마다 **코어 API 로 견줄 수 있는 관계 종류**(카탈로그 `types[].relations`
        — 양 끝 타입이 다 코어로 열린 것). 기간 전부를 주는 모양(`shape=sp`)이 없는 옛
        SP(카탈로그에 `shapes` 가 없다 — 0.4.77 까지)거나 카탈로그를 못 읽으면 None — 오늘
        유효한 선만으로는 기간을 둔 선을 「빠짐」 으로 잘못 센다."""
        catalog = self._catalog()
        if "sp" not in (catalog.get("shapes") or []):
            return None
        return {
            str(one.get("slug")): {str(kind) for kind in one.get("relations") or []}
            for one in catalog.get("types") or []
            if isinstance(one, dict) and one.get("slug")
        }

    def edges(self, type_slug: str) -> Iterator[dict[str, Any]]:
        """그 타입에서 출발하는 선 — 코어 API(`/api/core/{타입}/relations`, `shape=sp`)를
        커서로 2,000개씩. 줄은 (출발, 관계, 도착) 쌍마다 그 쌍의 **기간 전부**(`periods`)다."""
        quoted = urllib.parse.quote(type_slug)
        cursor = ""
        while True:
            path = f"/api/core/{quoted}/relations?limit={CORE_PAGE}&shape=sp"
            if cursor:
                path += f"&cursor={urllib.parse.quote(cursor)}"
            status, body = self._get(path)
            if status != 200 or not isinstance(body, dict):
                raise ReconcileError(
                    f"대상의 {type_slug} 관계를 코어 API로 조회하지 못했습니다({status})."
                )
            yield from (one for one in body.get("items") or [] if isinstance(one, dict))
            cursor = str(body.get("next") or "")
            if not cursor:
                return

    def referenced(self, slugs: Iterable[str]) -> list[str]:
        """견주는 타입의 참조 칸이 가리키는 **다른** 타입 — id 를 식별자로 풀려고 함께 읽는다
        (내보내기가 그 타입의 묶음까지 내보내는 것과 같다). 대상에 있는 것만."""
        return referenced(self.schema(), slugs)

    def managed_by(self) -> dict[str, str | None]:
        return {slug: one.get("managed_by") for slug, one in self.schema().items()}

    def core_types(self) -> set[str]:
        """코어 API 로 열린 타입(`GET /api/core`) — 옛 SP 거나 못 읽으면 빈 것."""
        return {
            str(one.get("slug"))
            for one in self._catalog().get("types") or []
            if isinstance(one, dict) and one.get("slug")
        }


#: 코어 API 한 쪽 — SP 의 상한(`coreapi.services.MAX_LIMIT`).
CORE_PAGE = 2000


def _core_item(row: dict[str, Any]) -> dict[str, Any]:
    """코어 줄 → 목록 API 의 객체 모양. 별칭은 견주지 않는다(`properties` 에 섞여 온다)."""
    props = {k: v for k, v in (row.get("properties") or {}).items() if k != "aliases"}
    return {
        "key": row.get("key"),
        "label": row.get("label"),
        "status": row.get("status"),
        "properties": props,
        "ref_labels": {},
    }


class CoreReader:
    """**코어 API**(`/api/core/{타입}`)로 읽는다 — (변경 시각, id) 커서로 2,000개씩. 쪽마다
    같은 시간이 들어 대상이 커도 곧게 는다(27만 객체 32초 — 목록은 236초, 2026-11-06 실측).
    참조는 상대의 **식별자**로 온다. 코어로 **열린 타입**만 된다(타입의 「코어 공개」). 코어
    줄에는 설명 · 유효 연도가 없다 — 그 칸은 확인 못 함으로 센다."""

    via = "코어"
    keyed = True
    blind = frozenset({"description", "valid_from_year", "valid_to_year"})

    def __init__(self, lister: TargetReader, schema: dict[str, dict[str, Any]]) -> None:
        self.lister = lister
        self._schema = schema
        self.fallback = ""

    def objects(self, type_slug: str) -> Iterable[dict[str, Any]] | None:
        if type_slug not in self._schema:
            return None
        return self._pages(type_slug)

    def _pages(self, type_slug: str) -> Iterator[dict[str, Any]]:
        quoted = urllib.parse.quote(type_slug)
        cursor = ""
        while True:
            path = f"/api/core/{quoted}?limit={CORE_PAGE}"
            if cursor:
                path += f"&cursor={urllib.parse.quote(cursor)}"
            status, body = self.lister._get(path)
            if status != 200 or not isinstance(body, dict):
                raise ReconcileError(
                    f"대상의 {type_slug} 타입을 코어 API로 조회하지 못했습니다({status})."
                )
            for row in body.get("items") or []:
                if isinstance(row, dict) and not row.get("deleted") and not row.get("hidden"):
                    yield _core_item(row)
            cursor = str(body.get("next") or "")
            if not cursor:
                return

    def managed_by(self) -> dict[str, str | None]:
        return {slug: one.get("managed_by") for slug, one in self._schema.items()}


#: 내보내기 줄에서 객체의 고정 칸 — 나머지는 그 타입의 속성이다(`bundles/export._row`).
_EXPORT_FIXED = (
    "key",
    "label",
    "status",
    "description",
    "valid_from_year",
    "valid_to_year",
    "aliases",
    "renamed_from",
    "previous_keys",
)


def _export_item(row: dict[str, Any]) -> dict[str, Any]:
    """내보내기 줄 → 목록 API 의 객체 모양(고정 칸 + `properties`). 참조는 이미 식별자다."""
    item: dict[str, Any] = {name: row[name] for name in _EXPORT_FIXED if name in row}
    item["properties"] = {k: v for k, v in row.items() if k not in _EXPORT_FIXED}
    item["ref_labels"] = {}
    return item


def referenced(schema: dict[str, dict[str, Any]], slugs: Iterable[str]) -> list[str]:
    """그 타입들의 참조 칸(`object_ref`)이 가리키는, 그 밖의 타입 — 대상에 있는 것만."""
    wanted = [slug for slug in slugs if slug in schema]
    out: dict[str, None] = {}
    for slug in wanted:
        for prop in schema[slug].get("properties") or []:
            target = prop.get("ref_type_slug") if isinstance(prop, dict) else None
            if prop.get("data_type") == "object_ref" and target in schema:
                out[str(target)] = None
    return [one for one in out if one not in wanted]


def export_groups(schema: dict[str, dict[str, Any]], slugs: Iterable[str]) -> list[str] | None:
    """그 타입들을 읽으려면 내보낼 사이드바 묶음 — 참조 칸이 가리키는 타입의 묶음까지(그래야
    참조가 식별자로 온다). 묶음이 없는 타입이 있으면 None(내보내기로는 못 읽는다)."""
    wanted = {slug for slug in slugs if slug in schema}
    for slug in list(wanted):
        for prop in schema[slug].get("properties") or []:
            target = prop.get("ref_type_slug") if isinstance(prop, dict) else None
            if prop.get("data_type") == "object_ref" and target and target in schema:
                wanted.add(str(target))
    groups: set[str] = set()
    for slug in wanted:
        group = schema[slug].get("nav_group_slug")
        if not group or schema[slug].get("kind_class") == "system":
            return None
        groups.add(str(group))
    return sorted(groups)


class ExportReader:
    """대상 SP 를 **묶음 내보내기 한 번**으로 읽는다 — 작업을 넣고 기다려 결과 파일을 받는다.
    시스템 관리자 토큰이어야 하고, 타입이 사이드바 묶음에 들어야 한다.

    내보내기를 못 쓰면(권한 · 묶음 밖 타입 · 결과 크기 상한 · 옛 SP) `fallback` 에 까닭을 적고
    목록 API(`TargetReader`)로 읽는다 — 대조가 멈추지는 않는다. SP v0.4.73 까지는 객체 32,768개
    부터 실패했고(매개변수 한도), v0.4.74 부터는 **한 봉투에 객체 + 선 50만 줄**을 넘으면 읽기
    전에 409(`APP-BUNDLES-0034`)로 거절한다 — 그 글(큰 타입)이 `fallback` 에 실린다. 큰 대상은
    코어로 열어 `CoreReader` 로 읽는다."""

    def __init__(self, target: Target, slugs: Iterable[str]) -> None:
        self.lister = TargetReader(target)
        self.target = target
        self._schema = self.lister.schema()
        self._items: dict[str, list[dict[str, Any]]] | None = None
        self.fallback = ""
        self.notice = ""
        groups = export_groups(self._schema, slugs)
        if not self._schema:
            self.fallback = "대상의 정의를 읽지 못했습니다"
        elif groups is None:
            self.fallback = "사이드바 그룹에 속하지 않은 타입이 있습니다"
        elif groups:
            self._load(groups)

    def _load(self, groups: list[str]) -> None:
        server, token = self.target.server, self.target.token
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-Client": "datarelay",
        }
        raw = json.dumps({"groups": groups, "allow_outside_refs": True}).encode("utf-8")
        url = f"{server.rstrip('/')}/api/bundles/export"
        try:
            status, answer = sp.pipeline._send(server, "POST", url, headers, raw, who="대상")
            if status != 202:
                sp.pipeline._refused("대상", status, answer)
            job = sp.pipeline._wait_job(server, token, answer, who="대상")
            envelope = sp.pipeline._get_json(
                server, token, f"/api/jobs/{job['id']}/download", who="대상"
            )
        except sp.pipeline.Stop as stop:
            self.fallback = (
                f"번들 내보내기({', '.join(groups)})를 사용할 수 없습니다: {_short(stop)}"
            )
            return
        if not isinstance(envelope, dict):
            self.fallback = "번들 내보내기 결과를 읽을 수 없습니다"
            return
        exported = {
            str(one.get("slug"))
            for one in (envelope.get("ontology") or {}).get("types") or []
            if isinstance(one, dict)
        }
        items: dict[str, list[dict[str, Any]]] = {slug: [] for slug in exported}
        batches = envelope.get("objects") or []
        del envelope  # 줄을 객체 모양으로 옮기며 놓는다 — 큰 대상이면 봉투만 수백 MB 다
        while batches:
            batch = batches.pop()
            slug = str(batch.get("type_slug") or "")
            if slug in items:
                rows = batch.get("rows") or []
                items[slug].extend(_export_item(row) for row in rows if isinstance(row, dict))
        self._items = items

    @property
    def via(self) -> str:
        return "내보내기" if self._items is not None else self.lister.via

    @property
    def keyed(self) -> bool:
        return self._items is not None

    blind: frozenset[str] = frozenset()

    @property
    def slow(self) -> str:
        return self.lister.slow

    def referenced(self, slugs: Iterable[str]) -> list[str]:
        return [] if self._items is not None else self.lister.referenced(slugs)

    def objects(self, type_slug: str) -> Iterable[dict[str, Any]] | None:
        if type_slug not in self._schema:
            return None
        if self._items is not None and type_slug in self._items:
            return self._items.pop(type_slug)
        return self.lister.objects(type_slug)

    def managed_by(self) -> dict[str, str | None]:
        return {slug: one.get("managed_by") for slug, one in self._schema.items()}


def best_reader(target: Target, slugs: Iterable[str]) -> Reader:
    """대상을 읽을 길 — 견주는 타입이 **다 코어로 열렸으면 코어 API**, 대상이 목록을 **커서로
    넘기면 목록 API(커서)**, 아니면 **묶음 내보내기**, 그것도 안 되면 **목록 API(offset)**
    (까닭을 `fallback` 에). 한 대조는 한 길로 읽는다 — 섞으면 참조를 푸는 법(식별자 · id)이
    타입마다 달라진다. 커서 목록을 내보내기보다 앞에 두는 것은 **메모리 때문이다** — 내보내기는
    봉투(객체 + 선 50만 줄까지)를 통째로 받아 쥐고, 커서 목록은 쪽마다 흘려 바구니에 넣는다."""
    lister = TargetReader(target)
    schema = lister.schema()
    present = [slug for slug in slugs if slug in schema]
    if not schema:
        lister.fallback = "대상의 정의를 읽지 못했습니다"
        return lister
    core = lister.core_types()
    if present and set(present) <= core:
        return CoreReader(lister, schema)
    closed = ", ".join(sorted(set(present) - core))
    if lister.cursors(present):
        if closed:
            lister.notice = (
                f"코어 공개되지 않은 타입({closed})이 있어 목록 API(커서)로 조회했습니다"
            )
        return lister
    exported = ExportReader(target, present)
    # 코어로 열기로 한 타입 하나를 빠뜨려도 대조는 돈다 — 무엇이 빠졌는지는 보고서가 말한다.
    if closed and exported.keyed:
        exported.notice = (
            f"코어 공개되지 않은 타입({closed})이 있어 번들 내보내기로 조회했습니다"
        )
    elif closed:
        exported.fallback = f"코어 공개되지 않은 타입({closed}) · {exported.fallback}"
    return exported


@dataclass
class TypeDrift:
    rows: int = 0
    """기준의 줄."""
    missing: list[str] = field(default_factory=list)
    deprecated: list[str] = field(default_factory=list)
    changed: dict[str, list[str]] = field(default_factory=dict)
    """{식별자: 다른 칸}."""
    extra: list[str] = field(default_factory=list)
    unverified: int = 0
    """확인 못 한 참조 칸 — 상대를 이 대조에서 받지 않았고 이름도 다르다."""
    managed: bool = False
    """대상의 그 타입을 이 원천이 잠갔나 — 그래야 「대상에만」 을 보정 계획이 사용
    중지한다."""
    absent: bool = False
    """대상에 타입이 없다."""

    @property
    def drift(self) -> int:
        return len(self.missing) + len(self.deprecated) + len(self.changed) + len(self.extra)


@dataclass
class EdgeDrift:
    """출발 타입 하나의 **관계** — 기준의 선과 대상의 선(코어 API, 기간마다 한 줄)을 견준다.
    선은 `edge_text` 의 글(「출발 -관계-> 도착 (기간)」)로 센다."""

    rows: int = 0
    """기준의 선."""
    missing: list[str] = field(default_factory=list)
    changed: dict[str, list[str]] = field(default_factory=dict)
    """{선: 다른 칸(근거 · 관계 속성)}."""
    extra: list[str] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)
    """견주지 못한 관계 종류 — 출발 · 도착 타입이 코어로 열리지 않았다."""
    managed: list[str] = field(default_factory=list)
    """이 원천이 잠근 관계 종류 — 그 종류의 「대상에만」 만 보정 계획이 끊는다."""
    cut: int = 0
    """「대상에만」 중 잠긴 종류의 선 — 보정 계획이 끊는 수. 본보기는 잘리고 선의 글로는 종류를
    가려 셀 수 없어 따로 남긴다(화면의 셈)."""
    graves: list[dict[str, Any]] = field(default_factory=list, repr=False, compare=False)
    """끊을 선(잠긴 종류의 「대상에만」) — 보정 계획이 무덤으로 싣는다. 파일에 남기지 않는다
    (보정 계획은 늘 다시 견준다)."""

    @property
    def drift(self) -> int:
        return len(self.missing) + len(self.changed) + len(self.extra)


@dataclass
class Report:
    at: str
    baseline: str
    source: str
    types: dict[str, TypeDrift] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    via: str = ""
    """대상을 어떻게 읽었나 — 코어 · 목록 · 내보내기."""
    notes: list[str] = field(default_factory=list)
    """대조는 됐지만 알릴 것 — 느린 길로 읽은 까닭."""
    deferred: str = ""
    """**미룬 대조** — 대상에서 계획을 적용하는 중이라 읽지 않았거나 읽은 것을 버렸다(까닭).
    보고서 파일 · 이력에 남기지 않는다(지난 대조가 그대로 마지막 대조다). 타이머가 다음
    차례에 다시 넣는다."""
    relations: dict[str, EdgeDrift] = field(default_factory=dict)
    """출발 타입마다 관계 — 견주지 않았으면 비었다(옛 SP · 코어로 안 연 타입)."""

    @property
    def drift(self) -> int:
        return sum(one.drift for one in self.types.values()) + sum(
            one.drift for one in self.relations.values()
        )

    def summary(self) -> str:
        if self.deferred:
            return self.deferred
        if self.problems:
            return "대조하지 못했습니다. " + " / ".join(self.problems)
        rows = sum(one.rows for one in self.types.values())
        edges = sum(one.rows for one in self.relations.values())
        base = f"객체 {rows}건" + (f" · 관계 {edges}건" if self.relations else "")
        if not self.drift:
            note = f"대상과 일치합니다({base})."
        else:
            parts = []
            for label, count in (
                ("누락", sum(len(one.missing) for one in self.types.values())),
                ("사용 중지", sum(len(one.deprecated) for one in self.types.values())),
                ("값 불일치", sum(len(one.changed) for one in self.types.values())),
                ("대상에만 존재", sum(len(one.extra) for one in self.types.values())),
                ("관계 누락", sum(len(one.missing) for one in self.relations.values())),
                ("관계 값 불일치", sum(len(one.changed) for one in self.relations.values())),
                ("대상에만 있는 관계", sum(len(one.extra) for one in self.relations.values())),
            ):
                if count:
                    parts.append(f"{label} {count}")
            note = f"대상 불일치 {self.drift}건({' · '.join(parts)}) · 기준 {base}."
        unverified = sum(one.unverified for one in self.types.values())
        if unverified:
            note += f" 미확인 참조 {unverified}건."
        for one in self.notes:
            note += f" {one}."
        return note

    def to_json(self, sample: int | None = None) -> dict[str, Any]:
        def cut(items: list[str]) -> list[str]:
            return items if sample is None else items[:sample]

        return {
            "at": self.at,
            "baseline": self.baseline,
            "source": self.source,
            "drift": self.drift,
            "summary": self.summary(),
            "problems": list(self.problems),
            "via": self.via,
            "notes": list(self.notes),
            "types": {
                slug: {
                    "rows": one.rows,
                    "missing": cut(one.missing),
                    "deprecated": cut(one.deprecated),
                    "changed": {key: one.changed[key] for key in cut(sorted(one.changed))},
                    "extra": cut(one.extra),
                    "counts": {
                        "missing": len(one.missing),
                        "deprecated": len(one.deprecated),
                        "changed": len(one.changed),
                        "extra": len(one.extra),
                    },
                    "unverified": one.unverified,
                    "managed": one.managed,
                    "absent": one.absent,
                }
                for slug, one in self.types.items()
            },
            "relations": {
                slug: {
                    "rows": one.rows,
                    "missing": cut(one.missing),
                    "changed": {key: one.changed[key] for key in cut(sorted(one.changed))},
                    "extra": cut(one.extra),
                    "counts": {
                        "missing": len(one.missing),
                        "changed": len(one.changed),
                        "extra": len(one.extra),
                    },
                    "cut": one.cut,
                    "unchecked": list(one.unchecked),
                    "managed": list(one.managed),
                }
                for slug, one in self.relations.items()
            },
        }

    @classmethod
    def from_json(cls, body: dict[str, Any]) -> Report:
        types = {
            str(slug): TypeDrift(
                rows=int(one.get("rows") or 0),
                missing=list(one.get("missing") or []),
                deprecated=list(one.get("deprecated") or []),
                changed={str(k): list(v) for k, v in (one.get("changed") or {}).items()},
                extra=list(one.get("extra") or []),
                unverified=int(one.get("unverified") or 0),
                managed=bool(one.get("managed")),
                absent=bool(one.get("absent")),
            )
            for slug, one in (body.get("types") or {}).items()
        }
        # 관계를 견주기 전(2026-12-18)의 보고서에는 이 칸이 없다.
        relations = {
            str(slug): EdgeDrift(
                rows=int(one.get("rows") or 0),
                missing=list(one.get("missing") or []),
                changed={str(k): list(v) for k, v in (one.get("changed") or {}).items()},
                extra=list(one.get("extra") or []),
                unchecked=list(one.get("unchecked") or []),
                managed=list(one.get("managed") or []),
                cut=int(one.get("cut") or 0),
            )
            for slug, one in (body.get("relations") or {}).items()
        }
        return cls(
            at=str(body.get("at") or ""),
            baseline=str(body.get("baseline") or ""),
            source=str(body.get("source") or ""),
            types=types,
            problems=list(body.get("problems") or []),
            via=str(body.get("via") or ""),
            notes=list(body.get("notes") or []),
            relations=relations,
        )


# --- 값 견주기 ------------------------------------------------------------------------------


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == []


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


def _moment(value: Any) -> datetime | None:
    text = str(value).strip()
    if len(text) < 10 or text[4] != "-":
        return None
    try:
        found = datetime.fromisoformat(text.replace(" ", "T", 1))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def _scalar_same(expected: Any, actual: Any) -> bool:
    if str(expected).strip() == str(actual).strip():
        return True
    if isinstance(actual, bool) or str(actual).lower() in ("true", "false"):
        return str(expected).strip().lower() == str(actual).lower()
    left, right = _number(expected), _number(actual)
    if left is not None and right is not None:
        return math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-9)
    then, now = _moment(expected), _moment(actual)
    return then is not None and now is not None and then == now


def _values(value: Any) -> list[Any]:
    if isinstance(value, list):
        return [one for one in value if not _empty(one)]
    if isinstance(value, str) and _MULTI in value:
        return [one.strip() for one in value.split(_MULTI) if one.strip()]
    return [value]


class _Refs:
    """대상의 id → (식별자, 이름) — 같은 대조에서 받은 객체 · 그 줄의 `ref_labels`."""

    def __init__(self) -> None:
        self.keys: dict[str, str] = {}

    def add(self, items: Iterable[dict[str, Any]]) -> None:
        for one in items:
            if one.get("id") and one.get("key"):
                self.keys[str(one["id"])] = str(one["key"])

    def same(self, expected: Any, actual: Any, labels: dict[str, str]) -> bool | None:
        """참조 칸이면 True · False, 확인 못 하면 None. 참조가 아니면 그냥 견준다."""
        wanted = [str(one).strip() for one in _values(expected)]
        have = _values(actual)
        if not any(str(one) in labels or str(one) in self.keys for one in have):
            return sorted(map(str, wanted)) == sorted(map(str, have)) or (
                len(wanted) == len(have) == 1 and _scalar_same(wanted[0], have[0])
            )
        names: list[set[str]] = []
        unknown = False
        for one in have:
            ident = str(one)
            options = {x for x in (self.keys.get(ident), labels.get(ident)) if x}
            if ident not in self.keys:
                unknown = True
            names.append(options)
        if len(wanted) == len(names) and all(
            any(want in options for options in names) for want in wanted
        ):
            return True
        return None if unknown else False


#: SP 의 객체 id 모양 — 목록의 참조 칸 값이 이것이면 식별자로 푼다.
_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _ids_in(item: dict[str, Any]) -> Iterator[str]:
    """줄의 칸 값 중 id 모양인 것 — 바구니를 견주기 전에 풀 id."""
    for value in (item.get("properties") or {}).values():
        for one in _values(value):
            if isinstance(one, str) and _ID.match(one):
                yield one


class _DiskRefs(_Refs):
    """id → 식별자를 **디스크의 표**(SQLite)에 — 목록 API 로 받은 객체가 수십만이어도 메모리에
    다 들지 않는다. 바구니를 견주기 전에 그 바구니의 줄이 가리키는 id 만 꺼낸다(`load`)."""

    #: 한 번에 묻는 id 수 — SQLite 의 매개변수 한도보다 한참 아래.
    CHUNK = 500
    #: 이만큼 모아 한 번에 적는다.
    BATCH = 5000

    def __init__(self, file: Path) -> None:
        super().__init__()
        file.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(file)
        self._db.execute("PRAGMA journal_mode=OFF")
        self._db.execute("PRAGMA synchronous=OFF")
        self._db.execute("CREATE TABLE IF NOT EXISTS ids (id TEXT PRIMARY KEY, key TEXT)")
        self._waiting: list[tuple[str, str]] = []

    def add(self, items: Iterable[dict[str, Any]]) -> None:
        for one in items:
            self.add_one(one)

    def add_one(self, item: dict[str, Any]) -> None:
        if item.get("id") and item.get("key"):
            self._waiting.append((str(item["id"]), str(item["key"])))
            if len(self._waiting) >= self.BATCH:
                self._flush()

    def _flush(self) -> None:
        if self._waiting:
            self._db.executemany("INSERT OR REPLACE INTO ids VALUES (?, ?)", self._waiting)
            self._waiting = []

    def load(self, ids: Iterable[str]) -> None:
        """`same` 이 볼 id 를 이것들로 — 앞 바구니의 것은 놓는다."""
        self._flush()
        wanted = sorted(set(ids))
        self.keys = {}
        for at in range(0, len(wanted), self.CHUNK):
            chunk = wanted[at : at + self.CHUNK]
            marks = ",".join("?" * len(chunk))
            query = f"SELECT id, key FROM ids WHERE id IN ({marks})"
            self.keys.update(self._db.execute(query, chunk).fetchall())

    def close(self) -> None:
        self._db.close()


def _diff_row(
    row: dict[str, Any],
    item: dict[str, Any],
    refs: _Refs,
    blind: frozenset[str] = frozenset(),
) -> tuple[list[str], int]:
    """(다른 칸, 확인 못 한 칸). `blind` 는 읽은 길이 주지 않는 칸 — 확인 못 함으로 센다."""
    props = item.get("properties") or {}
    labels = {str(k): str(v) for k, v in (item.get("ref_labels") or {}).items()}
    differs: list[str] = []
    unverified = 0
    for column, expected in row.items():
        if column.startswith("_") or column in _NOT_COMPARED or _empty(expected):
            continue
        if column in blind:
            unverified += 1
            continue
        actual = item.get(column) if column in _FIXED else props.get(column)
        if _empty(actual):
            differs.append(column)
            continue
        verdict = refs.same(expected, actual, labels)
        if verdict is None:
            unverified += 1
        elif not verdict:
            differs.append(column)
    return differs, unverified


# --- 대조 · 보정 계획 -------------------------------------------------------------------


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


#: 바구니 하나에 드는 줄 — 기준 · 대상의 줄을 식별자의 해시로 나눠 바구니마다 견준다
#: (시험이 줄여 여러 바구니로 나눠 본다).
BUCKET_ROWS = spill.BUCKET_ROWS


def _head(run: Path, applied_run: str) -> dict[str, Any]:
    manifest, problems = diff_head(run)
    if problems:
        raise ReconcileError(f"기준 출력을 읽을 수 없습니다({applied_run}): {problems}")
    return manifest


def _ranked(slugs: Iterable[str], manifest: dict[str, Any], folder: str) -> list[str]:
    """틀의 `load` 와 같은 타입 차례 — 파일 이름 차례로 처음 나온 차례, 그다음 `*_order`."""
    order = [str(one) for one in manifest.get(f"{folder}_order") or []]
    return sorted(
        dict.fromkeys(slugs), key=lambda one: order.index(one) if one in order else len(order)
    )


def _files(run: Path, folder: str) -> int:
    return len(list((run / folder).glob("*.json"))) if (run / folder).is_dir() else 0


def _bucket(slug: str, key: str, count: int) -> int:
    return spill.bucket_of(f"{slug}\x00{key}", count)


@dataclass
class _Base:
    """기준(적용한 출력)의 객체 — 바구니에 나눠 둔다. 줄은 메모리에 들지 않는다."""

    manifest: dict[str, Any]
    rows: dict[str, int]
    """타입마다 기준의 줄 — 틀의 차례로."""
    held: spill.Spill


def _base(work: Workdir, applied_run: str, folder: Path) -> _Base:
    run = work.path(applied_run)
    manifest = _head(run, applied_run)
    count = spill.count_for(
        _files(run, sp.pipeline.OBJECTS_DIR) * int(sp.pipeline.MAX_ROWS), BUCKET_ROWS
    )
    held = spill.Spill(folder / "base", count)
    problems: list[str] = []
    rows: dict[str, int] = {}
    for slug, _workspace, batch in diff_batches(run, sp.pipeline.OBJECTS_DIR, problems):
        rows.setdefault(slug, 0)
        for row in batch:
            if isinstance(row, dict):
                key = str(row.get("key"))
                held.put(_bucket(slug, key, count), [slug, key, row])
                rows[slug] += 1
    held.close()
    if problems:
        held.drop()
        raise ReconcileError(f"기준 출력을 읽을 수 없습니다({applied_run}): {problems}")
    ranked = _ranked(rows, manifest, sp.pipeline.OBJECTS_DIR)
    return _Base(manifest=manifest, rows={slug: rows[slug] for slug in ranked}, held=held)


def _compare(
    pipeline: Pipeline,
    work: Workdir,
    applied_run: str,
    folder: Path,
    reader: Reader | None,
    report: Report,
) -> Reader:
    """**기준도 대상도 메모리에 다 들지 않는다** — 둘 다 (타입, 식별자)의 해시로 바구니에 나눠
    두고 바구니마다 견준다(`BUCKET_ROWS` 줄씩). 한 식별자는 늘 한 바구니라 결과가 한꺼번에
    견준 것과 같다. 대상은 타입마다 **흘려** 받는다. 참조가 id 로 오면(목록 API) id → 식별자를
    디스크의 표에 적어 두고(`_DiskRefs`) 바구니마다 그 바구니의 id 만 꺼낸다."""
    base = _base(work, applied_run, folder)
    count = base.held.count
    there = spill.Spill(folder / "target", count)
    if reader is None:
        reader = best_reader(pipeline.target, base.rows)
    keyed = bool(getattr(reader, "keyed", False))
    refs: _Refs = _Refs() if keyed else _DiskRefs(folder / "ids.sqlite")
    try:
        fallback = str(getattr(reader, "fallback", "") or "")
        if fallback:
            report.notes.append(f"목록 API로 조회했습니다. 사유: {fallback}")
        notice = str(getattr(reader, "notice", "") or "")
        if notice:
            report.notes.append(notice)
        blind = frozenset(getattr(reader, "blind", frozenset()))
        managed = reader.managed_by()
        if isinstance(refs, _DiskRefs):
            # 참조가 가리키는 다른 타입(기준정보 · 다른 원천의 것)도 id 만 적어 둔다 — 안
            # 그러면 그 참조는 이름으로만 견줘 「확인 못 함」 이 는다(내보내기는 그 묶음까지
            # 내보낸다).
            others = getattr(reader, "referenced", None)
            unread: list[str] = []
            for slug in others(base.rows) if callable(others) else []:
                try:
                    refs.add(reader.objects(slug) or [])
                except ReconcileError:
                    unread.append(slug)
            if unread:
                report.notes.append(
                    f"참조 대상 타입({', '.join(unread)})을 조회하지 못해 그 참조는 이름으로 "
                    "비교했습니다"
                )
        for slug, rows in base.rows.items():
            one = report.types.setdefault(slug, TypeDrift(rows=rows))
            one.managed = bool(managed.get(slug)) and managed.get(slug) == pipeline.source
            items = reader.objects(slug)
            if items is None:
                one.absent = True
                report.problems.append(f"대상에 타입이 없습니다: {slug}")
                continue
            for item in items:
                key = str(item.get("key") or "")
                if isinstance(refs, _DiskRefs):
                    refs.add_one(item)
                if key:
                    there.put(_bucket(slug, key, count), [slug, key, item])
        there.close()
        # 읽은 길은 다 읽은 뒤에 — 옛 SP 면 첫 쪽에서야 offset 으로 넘기는 줄 안다.
        report.via = str(getattr(reader, "via", ""))
        slow = str(getattr(reader, "slow", "") or "")
        if slow:
            report.notes.append(slow)
        for bucket in range(count):
            wanted: dict[tuple[str, str], dict[str, Any]] = {
                (slug, key): row for slug, key, row in base.held.read(bucket)
            }
            if isinstance(refs, _DiskRefs):
                refs.load(one for _s, _k, item in there.read(bucket) for one in _ids_in(item))
            seen: set[tuple[str, str]] = set()
            for slug, key, item in there.read(bucket):
                if (slug, key) in seen:
                    continue
                one = report.types[slug]
                row = wanted.get((slug, key))
                if row is None:
                    if item.get("status") != "deprecated":
                        one.extra.append(key)
                    continue
                seen.add((slug, key))
                if item.get("status") == "deprecated":
                    one.deprecated.append(key)
                differs, unverified = _diff_row(row, item, refs, blind)
                one.unverified += unverified
                if differs:
                    one.changed[key] = differs
            for slug, key in wanted.keys() - seen:
                report.types[slug].missing.append(key)
            del wanted, seen
    finally:
        if isinstance(refs, _DiskRefs):
            refs.close()
        there.drop()
        base.held.drop()
    for one in report.types.values():
        one.missing.sort()
        one.extra.sort()
        one.deprecated.sort()
        one.changed = dict(sorted(one.changed.items()))
    return reader


def _day(value: Any) -> str | None:
    """선 기간의 끝 — 날짜(`YYYY-MM-DD`)로 맞춘다(대상은 날짜로 준다). 비면 None(기한 없음)."""
    if _empty(value):
        return None
    text = str(value).strip()
    return text[:10] if len(text) >= 10 and text[4] == "-" and text[7] == "-" else text


def edge_text(
    src: Any, relation: Any, dst: Any, valid_from: Any = None, valid_to: Any = None
) -> str:
    """보고서 · 화면에 적는 선 — 「출발 -관계-> 도착」, 기간이 있으면 「(시작~끝)」 을 붙인다.
    선의 정체(세 끝 · 기간, SP ADR 0039)가 같으면 글도 같다 — 대조는 이 글로 견준다."""
    text = f"{src} -{relation}-> {dst}"
    start, end = _day(valid_from), _day(valid_to)
    if start or end:
        text += f" ({start or ''}~{end or ''})"
    return text


def _edge_values(row: dict[str, Any]) -> dict[str, Any]:
    """기준의 선에서 견줄 값 — 관계 종류 · 근거 · 관계 속성. 관계 속성은 행의 `properties`
    안에 있다(틀의 `RELATION_FIELDS` — 선 한 줄의 칸은 넷과 그것뿐이다)."""
    props = row.get("properties")
    return {
        "relation": str(row.get("relation")),
        "evidence_note": row.get("evidence_note"),
        "properties": dict(props) if isinstance(props, dict) else {},
    }


def _diff_edge(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    """다른 칸 — 기준이 보낸 근거(`evidence_note`)와 관계 속성만(빈 칸은 「안 보냄」)."""
    differs: list[str] = []
    note = expected.get("evidence_note")
    if (
        not _empty(note)
        and str(note).strip() != str(actual.get("evidence_note") or "").strip()
    ):
        differs.append("evidence_note")
    props = actual.get("properties") or {}
    plain = _Refs()
    for column, value in (expected.get("properties") or {}).items():
        if _empty(value):
            continue
        found = props.get(column)
        if _empty(found) or not plain.same(value, found, {}):
            differs.append(column)
    return differs


def _edge_reader(reader: Any) -> Any | None:
    """관계를 읽을 길 — 코어 API 를 묻는 목록 읽기(`TargetReader`). 코어 · 내보내기 읽기는
    그것을 `lister` 로 든다. 관계를 주지 않는 읽기(시험의 가짜)면 None — 견주지 않는다."""
    for one in (reader, getattr(reader, "lister", None)):
        if one is not None and all(
            callable(getattr(one, name, None))
            for name in ("edges", "edge_kinds", "relation_types")
        ):
            return one
    return None


def _compare_edges(
    pipeline: Pipeline,
    work: Workdir,
    applied_run: str,
    folder: Path,
    reader: Reader,
    report: Report,
) -> None:
    """**관계 대조** — 기준의 선(파일마다 흘려)과 대상의 선(코어 API
    `/api/core/{타입}/relations` · `shape=sp`, 출발 타입마다 흘려)을 (출발 타입, 선)의 해시로
    바구니에 나눠 견준다(객체와 같은 방식 — 메모리에 다 들지 않는다). 선의 정체는 세 끝과
    기간이다(`edge_text`).

    - 견주는 관계 종류: 기준에 있는 종류와, 이 원천이 잠근 종류 중 그 타입에서 출발하는 것 —
      그중 **양 끝 타입이 코어로 열린 것**만(카탈로그의 `relations`). 못 견준 종류는 알린다.
    - 빠짐 · 다름(근거 · 관계 속성) · 대상에만. 대상에만 있는 선은 **잠긴 관계 종류**에서만
      보정 계획이 끊는다(기간까지 적어 그 선만 — `period`).
    - 기간 전부를 주는 모양이 없는 옛 SP(0.4.77 까지)는 견주지 않는다 — 오늘 유효한 선만으로는
      지난 · 앞으로의 선을 「빠짐」 으로 잘못 센다.

    도착 타입은 정체에 넣지 않는다 — relay 의 선에는 없다. 끝이 인터페이스인 종류에서 같은
    식별자가 두 타입에 있으면 한 선으로 센다."""
    run = work.path(applied_run)
    if report.problems or not _files(run, sp.pipeline.RELATIONS_DIR):
        return
    source = _edge_reader(reader)
    if source is None:
        return
    kinds_of = source.edge_kinds()
    if kinds_of is None:
        report.notes.append(
            "대상 SP가 관계의 기간 전체를 제공하지 않아(SP v0.4.78부터 지원) 관계는 대조하지 "
            "않았습니다"
        )
        return
    manifest = _head(run, applied_run)
    count = spill.count_for(
        _files(run, sp.pipeline.RELATIONS_DIR) * int(sp.pipeline.MAX_ROWS), BUCKET_ROWS
    )
    base = spill.Spill(folder / "edges-base", count)
    there = spill.Spill(folder / "edges-target", count)
    try:
        rows: dict[str, int] = {}
        kinds: dict[str, set[str]] = {}
        problems: list[str] = []
        for slug, _workspace, batch in diff_batches(run, sp.pipeline.RELATIONS_DIR, problems):
            for row in batch:
                if not isinstance(row, dict):
                    continue
                text = edge_text(
                    row.get("src"),
                    row.get("relation"),
                    row.get("dst"),
                    row.get("valid_from"),
                    row.get("valid_to"),
                )
                base.put(_bucket(slug, text, count), [slug, text, _edge_values(row)])
                rows[slug] = rows.get(slug, 0) + 1
                kinds.setdefault(slug, set()).add(str(row.get("relation")))
        base.close()
        if problems:
            raise ReconcileError(f"기준 출력을 읽을 수 없습니다({applied_run}): {problems}")
        defined = source.relation_types()
        mine = {
            kind
            for kind, one in defined.items()
            if one.get("managed_by") and one.get("managed_by") == pipeline.source
        }
        compared: dict[str, set[str]] = {}
        unchecked: set[str] = set()
        for slug in _ranked(rows, manifest, sp.pipeline.RELATIONS_DIR):
            drift = report.relations.setdefault(slug, EdgeDrift(rows=rows[slug]))
            wanted = kinds[slug] | {
                kind for kind in mine if slug in (defined[kind].get("src_type_slugs") or [])
            }
            opened = kinds_of.get(slug, set())
            drift.unchecked = sorted(kinds[slug] - opened)
            drift.managed = sorted(wanted & opened & mine)
            compared[slug] = wanted & opened
            unchecked.update(drift.unchecked)
            if not compared[slug]:
                continue
            for item in source.edges(slug):
                relation = str(item.get("relation"))
                if item.get("deleted") or relation not in compared[slug]:
                    continue
                for period in item.get("periods") or []:
                    if not isinstance(period, dict):
                        continue
                    start, end = period.get("valid_from"), period.get("valid_to")
                    text = edge_text(item.get("src"), relation, item.get("dst"), start, end)
                    there.put(
                        _bucket(slug, text, count),
                        [
                            slug,
                            text,
                            {
                                "src": item.get("src"),
                                "relation": relation,
                                "dst": item.get("dst"),
                                "dst_type": item.get("dst_type") or "",
                                "valid_from": _day(start),
                                "valid_to": _day(end),
                                "evidence_note": period.get("evidence_note") or "",
                                "properties": period.get("properties") or {},
                            },
                        ],
                    )
        there.close()
        if unchecked:
            report.notes.append(
                f"관계 종류({', '.join(sorted(unchecked))})는 출발 또는 도착 타입이 코어로 "
                "공개되지 않아 대조하지 못했습니다"
            )
        for bucket in range(count):
            expected = {(slug, text): values for slug, text, values in base.read(bucket)}
            seen: set[tuple[str, str]] = set()
            for slug, text, item in there.read(bucket):
                if (slug, text) in seen:
                    continue
                seen.add((slug, text))
                drift = report.relations[slug]
                values = expected.get((slug, text))
                if values is None:
                    drift.extra.append(text)
                    if item["relation"] in drift.managed:
                        drift.graves.append(
                            {
                                "type_slug": slug,
                                "src": item["src"],
                                "relation": item["relation"],
                                "dst": item["dst"],
                                "dst_type": item["dst_type"],
                                "valid_from": item["valid_from"],
                                "valid_to": item["valid_to"],
                                "period": True,
                            }
                        )
                    continue
                differs = _diff_edge(values, item)
                if differs:
                    drift.changed[text] = differs
            for slug, text in expected.keys() - seen:
                if expected[(slug, text)]["relation"] in compared.get(slug, set()):
                    report.relations[slug].missing.append(text)
            del expected, seen
    finally:
        base.drop()
        there.drop()
    for one in report.relations.values():
        one.missing.sort()
        one.extra.sort()
        one.graves.sort(key=lambda grave: edge_text(**_edge_ends(grave)))
        one.cut = len(one.graves)
        one.changed = dict(sorted(one.changed.items()))


def _edge_ends(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row.get(key) for key in ("src", "relation", "dst", "valid_from", "valid_to")}


def _applying(state: State, submit: Submitter) -> str:
    """대상 SP 가 기다리는 계획을 **지금 적용하고 있으면** 그 계획(앞 8자) — 아니면(모르면) 빈
    글."""
    pending = state.pending
    if pending is None or not pending.job_id or not submit.applying(pending.job_id):
        return ""
    return pending.job_id[:8]


def compare(
    pipeline: Pipeline,
    work: Workdir,
    reader: Reader | None = None,
    submit: Submitter | None = None,
) -> Report:
    """대상과 기준을 견주고 보고서를 작업 폴더(`reconcile.json`) · 이력에 남긴다.

    **적용보다 뒤에** — 대상 SP 가 계획을 적용하는 중이면 읽지 않고, 읽는 사이에 적용이
    시작됐으면 읽은 것을 버린다(둘 다 `deferred`, 보고서 · 이력은 그대로)."""
    submit = submit or Submitter(pipeline.target)
    state = work.load_state()
    changed = baseline.rebase(work, state, pipeline.target.server)
    waiting = _applying(state, submit)
    if waiting:
        told = (
            f"대상 SP에서 계획({waiting})을 적용하고 있어 대조를 연기했습니다. 적용이 끝난 후 "
            "다시 대조합니다."
        )
        return Report(at=_now(), baseline="", source=pipeline.source, deferred=told)
    note = settle_pending(work, state, submit)
    before = state.applied_run
    # 나눠 보내는 계획이 일부만 들어갔으면 그 조각까지 기준에 접는다 — 안 그러면 들어간 것을
    # 「대상에만 있음」 · 「다름」 으로 센다.
    baseline.fold(work, state)
    if note or state.applied_run != before:
        work.save_state(state)
    changed += baseline.release(work, state, pipeline.others, submit)
    report = Report(at=_now(), baseline=state.applied_run or "", source=pipeline.source)
    if not state.applied_run:
        report.problems.append(
            f"{changed}실행한 계획을 적용한 후 대조하세요."
            if changed
            else "적용한 계획이 없어 비교할 기준 출력이 없습니다."
        )
        return report
    if changed:
        report.notes.append(changed.strip().rstrip("."))
    # 기다리는 계획 — 읽는 사이에 대상에서 그것을 적용하기 시작하면 반쯤 들어간 것을 읽는다.
    waited = state.pending.job_id if state.pending is not None else ""
    folder = work.path(f"work/{stamp()}.reconcile.spill")
    try:
        used = _compare(pipeline, work, state.applied_run, folder, reader, report)
        noted = len(report.notes)
        try:
            _compare_edges(pipeline, work, state.applied_run, folder, used, report)
        except ReconcileError as failure:
            # 관계는 객체에 덧붙는 대조다 — 관계를 못 읽었다고 객체의 결과까지 버리지 않는다.
            report.relations = {}
            del report.notes[noted:]
            report.notes.append(f"관계는 대조하지 못했습니다({failure})")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if waited and submit.applied(waited):
        report.deferred = (
            f"대조 중에 대상 SP에서 계획({waited[:8]}) 적용이 시작되어 결과를 폐기했습니다. "
            "적용이 끝난 후 다시 대조합니다."
        )
        return report
    work.write_json(REPORT, report.to_json())
    state = work.load_state()
    state.history.append(
        {
            "at": report.at,
            "event": "reconciled",
            "drift": report.drift,
            "problems": list(report.problems),
            "summary": report.summary(),
        }
    )
    work.save_state(state)
    return report


def last_report(work: Workdir) -> Report | None:
    body = work.read_json(REPORT)
    return Report.from_json(body) if isinstance(body, dict) else None


def _resent(row: dict[str, Any]) -> dict[str, Any]:
    """기준의 줄을 다시 보낼 모양 — **빈 칸은 뺀다.** 대조가 견주지 않아 보고에도 없는 칸이다.
    `null` 로 실으면 대상은 「비움」 으로 읽어, 기준이 모르는 대상의 값(못 읽은 칸 —
    `relay_core.unread`)까지 지운다."""
    return {
        name: value
        for name, value in row.items()
        if name in ("key", "label") or not _empty(value)
    }


def resync(
    pipeline: Pipeline,
    work: Workdir,
    reader: Reader | None = None,
    submit: Submitter | None = None,
) -> Outcome:
    """**보정 계획** — 지금 다시 견주고, 어긋난 줄을 기준 그대로 다시 보내는 미리보기를
    올린다.

    - 빠짐 · 다름은 기준의 줄 그대로, 안 씀은 `status: active` 를 더해 되살린다.
    - 대상에만 있는 것은 잠긴 타입에서만 무덤(사용 중지)으로.
    - 다시 보내는 객체에 닿는 기준의 선을 함께 — 대상에 이미 있으면 「그대로」 다.
    - 관계: 빠짐 · 다름은 기준의 선 그대로, 대상에만 있는 선은 잠긴 관계 종류에서만 그 기간의
      선을 끊는다(관계 무덤 · `period`).

    적용을 기다리는 계획이 있으면 올리지 않는다 — 그것을 덮으면 사람이 보던 계획이 사라진다."""
    submit = submit or Submitter(pipeline.target)
    state = work.load_state()
    baseline.rebase(work, state, pipeline.target.server)
    waiting = _applying(state, submit)
    if waiting:
        return Outcome(
            "waiting",
            f"대상 SP에서 계획({waiting})을 적용하고 있습니다. 적용이 끝난 후 보정 계획을 "
            "다시 생성하세요.",
        )
    if settle_pending(work, state, submit):
        work.save_state(state)
    baseline.release(work, state, pipeline.others, submit)
    if state.pending is not None:
        return Outcome(
            "waiting",
            f"적용 대기 중인 계획({state.pending.job_id[:8]})이 있어 보정 계획을 생성하지 "
            "않았습니다. 계획을 적용하거나 다시 실행한 후 대조하세요.",
        )
    report = compare(pipeline, work, reader, submit)
    if report.deferred:
        return Outcome("waiting", f"{report.deferred} 보정 계획은 그 후에 다시 생성하세요.")
    if report.problems:
        return Outcome("blocked", report.summary())
    if not report.drift:
        return Outcome("nothing", report.summary())

    assert report.baseline  # compare 가 기준 없음을 problems 로 돌려준다
    run = work.path(report.baseline)
    manifest_before = _head(run, report.baseline)
    # 기준은 파일 하나씩 흘려 읽고 **어긋난 줄만** 든다.
    picks = {
        slug: (set(drift.missing) | set(drift.changed) | set(drift.deprecated))
        for slug, drift in report.types.items()
    }
    found: dict[str, list[dict[str, Any]]] = {}
    workspaces: dict[str, Any] = {}
    problems: list[str] = []
    for slug, workspace, batch in diff_batches(run, sp.pipeline.OBJECTS_DIR, problems):
        workspaces[slug] = workspace
        keys = picks.get(slug)
        if not keys:
            continue
        revive = set(report.types[slug].deprecated)
        found.setdefault(slug, []).extend(
            {**_resent(row), **({"status": "active"} if str(row.get("key")) in revive else {})}
            for row in batch
            if isinstance(row, dict) and str(row.get("key")) in keys
        )
    if problems:
        raise ReconcileError(f"기준 출력을 읽을 수 없습니다({report.baseline}): {problems}")
    send: dict[str, list[dict[str, Any]]] = {}
    resent: dict[str, set[str]] = {}
    graves: list[dict[str, Any]] = []
    counts: dict[str, Any] = {"objects": {}, "relations": {}}
    for slug, drift in report.types.items():
        revive = set(drift.deprecated)
        rows = found.get(slug, [])
        if rows:
            send[slug] = rows
            resent[slug] = {str(row.get("key")) for row in rows}
        gone = drift.extra if drift.managed else []
        graves.extend({"type_slug": slug, "key": key, "merged_into": None} for key in gone)
        counts["objects"][slug] = {
            "created": len(drift.missing),
            "changed": len(set(drift.changed) | revive),
            "unchanged": 0,
            "gone": len(gone),
        }
    # 관계 — 빠짐 · 다름은 기준의 선을 다시, 잠긴 관계 종류의 「대상에만」 은 끊는다.
    edge_picks = {
        slug: set(drift.missing) | set(drift.changed)
        for slug, drift in report.relations.items()
    }
    edge_graves = [grave for drift in report.relations.values() for grave in drift.graves]
    if not send and not graves and not any(edge_picks.values()) and not edge_graves:
        return Outcome(
            "nothing",
            report.summary() + " 보정 계획에 포함할 항목이 없습니다. 대상에만 존재하는 객체 · "
            "관계는 잠기지 않은 타입 · 관계 종류이므로 사람이 판단합니다.",
        )
    every = set().union(*resent.values()) if resent else set()
    touching: dict[str, list[dict[str, Any]]] = {}
    created: dict[str, int] = {}
    for slug, _workspace, batch in diff_batches(run, sp.pipeline.RELATIONS_DIR, problems):
        mine = resent.get(slug, set())
        picked = edge_picks.get(slug, set())
        missing = set(report.relations[slug].missing) if slug in report.relations else set()
        rows = touching.setdefault(slug, [])
        for row in batch:
            if not isinstance(row, dict):
                continue
            text = edge_text(
                row.get("src"),
                row.get("relation"),
                row.get("dst"),
                row.get("valid_from"),
                row.get("valid_to"),
            )
            if text in picked or str(row.get("src")) in mine or str(row.get("dst")) in every:
                rows.append(row)
                created[slug] = created.get(slug, 0) + (text in missing)
    if problems:
        raise ReconcileError(f"기준 출력을 읽을 수 없습니다({report.baseline}): {problems}")
    edges = {
        slug: touching[slug]
        for slug in _ranked(touching, manifest_before, sp.pipeline.RELATIONS_DIR)
        if touching[slug]
    }
    cut_of: dict[str, int] = {}
    for grave in edge_graves:
        cut_of[grave["type_slug"]] = cut_of.get(grave["type_slug"], 0) + 1
    for slug in dict.fromkeys([*edges, *cut_of]):
        rows = edges.get(slug, [])
        counts["relations"][slug] = {
            "created": created.get(slug, 0),
            "changed": len(rows) - created.get(slug, 0),
            "unchanged": 0,
            "gone": cut_of.get(slug, 0),
        }

    when = stamp()
    folder = work.path(f"sends/{when}-resync")
    folder.mkdir(parents=True)
    order = write_batches(folder, sp.pipeline.OBJECTS_DIR, send, workspaces)
    edge_order = write_batches(folder, sp.pipeline.RELATIONS_DIR, edges, {})
    manifest = dict(manifest_before)
    manifest["objects_order"] = [
        slug for slug in manifest_before.get("objects_order", []) if slug in order
    ] or order
    manifest["relations_order"] = [
        slug for slug in manifest_before.get("relations_order", []) if slug in edge_order
    ] or edge_order
    manifest["source"] = pipeline.source
    manifest["title"] = f"{manifest.get('title') or pipeline.slug} — 대조 보정 계획"
    (folder / sp.pipeline.MANIFEST).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if graves or edge_graves:
        (folder / sp.pipeline.TOMBSTONES).write_text(
            json.dumps(
                {"objects": graves, "relations": edge_graves}, ensure_ascii=False, indent=2
            ),
            encoding="utf-8",
        )
    if (run / sp.pipeline.ONTOLOGY).exists():
        (folder / sp.pipeline.ONTOLOGY).write_bytes((run / sp.pipeline.ONTOLOGY).read_bytes())

    try:
        origin = origin_for(pipeline, folder)
        sent = propose(submit, folder, pipeline.target, origin=origin)
    except SubmitError as failure:
        return Outcome(
            "blocked", f"{report.summary()} 보정 계획을 생성하지 못했습니다: {failure}"
        )
    plan = sent.plan
    # 거부된 행은 뺀다 — 기준에는 그대로 남으므로 다음 대조가 다시 말한다.
    left_out = refused_text(sent.refused)
    if sent.empty:
        return Outcome(
            "blocked",
            f"{report.summary()} {left_out}보정 계획에 남은 항목이 없습니다.",
            link=plan.link,
        )
    lessen(counts, _less(report, sent.refused))
    state = work.load_state()
    state.pending = pending_of(
        sent,
        work,
        run=report.baseline,
        send=f"sends/{when}-resync",
        origin="reconcile",
        part_mb=pipeline.target.part_mb,
    )
    event: dict[str, Any] = {
        "at": _now(),
        "event": "planned",
        "origin": "reconcile",
        "job_id": plan.job_id,
        "ok": plan.ok,
        "counts": counts,
    }
    if sent.cut.parts:
        event["parts"] = len(sent.cut.parts)
    state.history.append(event)
    work.save_state(state)
    return Outcome(
        "planned" if plan.ok else "blocked",
        f"{report.summary()} {left_out}보정 계획: {state.pending.summary}",
        link=plan.link,
        counts=counts,
    )


def _less(report: Report, rows: Iterable[Refused]) -> dict[tuple[str, str], Counter[str]]:
    """보정 계획의 건수에서 뺄 수 — 거부된 행이 빠짐 · 다름 · 대상에만 가운데 무엇이었나."""
    out: dict[tuple[str, str], Counter[str]] = {}
    for one in rows:
        objects = one.kind == sp.pipeline.OBJECTS_DIR
        name = one.ident if objects else edge_text(*one.ident)
        drift = (report.types if objects else report.relations).get(one.slug)
        missing = drift is not None and name in drift.missing
        what = "gone" if one.gone else "created" if missing else "changed"
        out.setdefault((one.kind, one.slug), Counter())[what] += 1
    return out
