"""**한 타입은 한 길로만 채운다**(ADR 0001) — 사용 중인 두 파이프라인이 같은 대상의 같은 타입에
보내는 **타입 겹침**을 새로 만들지 않는다.

두 파이프라인은 서로를 모른다. 대조는 상대가 보낸 객체를 「대상에만 있음」 으로 보고, 원천이
잠근 타입이면 보정 계획이 그것을 사용 중지로 보낸다. 식별자까지 겹치면 값이 실행마다 번갈아
바뀌고, 한쪽 원천에서 사라진 객체가 다른 쪽 것까지 끈다. 전에는 정의 테스트가 경고만 해서
그대로 사용할 수 있었다(2026-12-23 분석).

**타입을 옮기는 도중도 겹침이다.** 레시피에서 타입을 빼면 다음 계획이 그 타입의 객체를 모두
사용 중지로 보낸다. 그 계획을 적용하기 전에 다른 파이프라인이 같은 타입을 채우면, 나중에 적용한
계획이 방금 넣은 것을 끈다. 그래서 레시피에서 빠졌어도 **기준 출력에 남은 타입**은 아직 그
파이프라인의 것으로 본다(`_settled`). 파이프라인을 통째로 바꾸는 것이면 옛 것을 [사용
종료]한다 — 사용 중지로 보낼 계획 자체가 생기지 않는다.

**종료한 것을 다시 사용할 때도** 그 사이에 다른 파이프라인이 보낸 타입이 있을 수 있다. 옛 기준
출력을 그대로 믿으면 그쪽 객체를 끈다 — 누가 언제 보냈는지를 `elsewhere` 가 모아 실행에 넘기고,
엔진이 그 타입을 기준에서 뺀다(`relay_core.baseline`). 한쪽이 겹친 타입에서 손을 뗄 때도 같다.

**같은 대상인지는 주소의 정체로 본다**(`definition.server_key`) — 대소문자 · 기본 포트 · 끝의
`/` 만 다르게 적은 같은 대상을 다른 것으로 보면 겹침을 놓친다.

**이미 있는 겹침은 막지 않는다.** 막으면 겹친 채로 도는 파이프라인을 고칠 수도 없다. 연결
지도와 파이프라인 상세가 말한다(`standing` · `others`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.modules.relay import services
from app.shared.errors import Conflict, code
from relay_core.baseline import listed, moved, types_in
from relay_core.definition import Others, server_key
from relay_core.describe import Described

log = logging.getLogger(__name__)

#: 두 파이프라인을 같은 순간에 사용하면 둘 다 「겹치지 않는다」 고 본다 — 한 번에 하나씩.
LOCK = "datarelay:relay_types"


@dataclass(frozen=True)
class Overlap:
    """같은 대상의 같은 타입에 보내는 다른 파이프라인 하나."""

    slug: str
    types: tuple[str, ...] = ()
    """그 파이프라인의 레시피가 채우는 타입."""
    leaving: tuple[str, ...] = ()
    """그 레시피에서는 뺐지만, 그 변경이 대상에 아직 적용되지 않은 타입."""

    def sentence(self) -> str:
        said = []
        if self.types:
            said.append(
                f"{listed(self.types)} 타입은 {self.slug} 파이프라인이 같은 대상에 이미 "
                "전송합니다. 한 타입을 두 파이프라인이 전송하면 서로의 데이터를 사용 "
                "중지합니다."
            )
        if self.leaving:
            said.append(
                f"{listed(self.leaving)} 타입은 {self.slug} 파이프라인의 레시피에서 "
                "제외되었지만 그 변경이 대상에 아직 적용되지 않았습니다. 나중에 적용하는 "
                "계획이 이 파이프라인이 전송한 객체를 사용 중지합니다."
            )
        return " ".join(said)

    def remedy(self) -> str:
        """막혔을 때 할 일."""
        said = []
        if self.types:
            said.append(
                f"{self.slug} 파이프라인을 더 쓰지 않으면 먼저 [사용 종료]하고, 함께 쓰려면 "
                "한쪽 레시피에서 이 타입을 제외하세요."
            )
        if self.leaving:
            said.append(
                f"{self.slug} 파이프라인을 실행하고 그 계획을 적용한 후 다시 시도하세요."
            )
        return " ".join(said)


def types_of(recipe: dict[str, Any] | None) -> list[str]:
    """레시피가 채우는 타입 — `types` 의 항목은 모두 객체를 만든다(참조만 하는 타입은 관계 ·
    참조 칸에 이름으로만 있다)."""
    return [
        str(one["type_slug"])
        for one in (recipe or {}).get("types") or []
        if isinstance(one, dict) and "type_slug" in one
    ]


def taken(db: Session, slug: str, server: str) -> dict[str, str]:
    """같은 대상에서 다른 파이프라인이 채우는 타입 → 그 파이프라인 — 거기는 객체를 만들지 않고
    참조만 한다(일괄 초안, `scaffold`)."""
    out: dict[str, str] = {}
    for one in services.catalog(db):
        if one.slug != slug and not one.draft and one.target_key == server_key(server):
            for type_slug in one.types:
                out.setdefault(type_slug, one.slug)
    return out


def _settled(slug: str, state: Mapping[str, Any], server: str) -> set[str]:
    """그 대상의 기준 출력(마지막 적용된 것)에 든 타입 — 대상을 바꾼 뒤 아직 돌지 않아 옛
    대상의 것이 남아 있으면 없는 것이다. 읽을 수 없어도 없는 것으로 본다: 그 파이프라인은 제
    실행에서 멈추고, **다른** 파이프라인의 실행 · 사용까지 멈출 일은 아니다."""
    applied = state.get("applied_run")
    if not applied or moved(state, server):
        return set()
    try:
        return types_in(get_settings().relay_work_dir / slug / str(applied))
    except (OSError, ValueError, KeyError, TypeError) as failure:
        log.warning("%s 파이프라인의 기준 출력을 읽지 못했습니다: %s", slug, failure)
        return set()


def elsewhere(db: Session, slug: str, server: str, types: Iterable[str]) -> Others:
    """**같은 대상에 보내는 다른 파이프라인** — 이 파이프라인의 기준 출력을 믿어도 되는지
    엔진이 본다(`relay_core.baseline`). 사용을 종료했거나 정의가 없어진 것도 작업 폴더에
    남은 상태로 본다: 대상에 보낸 것은 그대로 있다."""
    mine, key = set(types), server_key(server)
    known = {one.slug: one for one in services.catalog(db)}
    root = get_settings().relay_work_dir
    kept = {file.parent.name for file in root.glob("*/state.json")} if root.is_dir() else set()
    fills: dict[str, str] = {}
    landed: dict[str, tuple[str, str]] = {}
    for name in sorted({*known, *kept} - {slug}):
        one = known.get(name)
        now = one is not None and not one.draft and one.target_key == key
        filled = set(one.types) if one is not None and now else set()
        for type_slug in filled - mine:
            fills.setdefault(type_slug, name)
        for type_slug, at in _landings(name, one, server).items():
            # 지금 함께 채우는 것은 뺀다 — 이미 있는 겹침이다(`standing`).
            if type_slug not in filled and at > landed.get(type_slug, ("", ""))[0]:
                landed[type_slug] = (at, name)
    return Others(fills, landed)


def _landings(slug: str, found: Described | None, server: str) -> dict[str, str]:
    """그 파이프라인이 이 대상에 보낸 타입 → 마지막으로 들어간 때(`State.landed`). 그것을 적지
    않던 옛 상태가 아직 한 번도 돌지 않았으면 정의의 대상에 마지막 적용 때 보낸 것으로 본다
    (`baseline.rebase` 가 첫 실행에서 하는 것과 같다)."""
    state = services.read_state(slug) or {}
    if state.get("server"):
        return dict((state.get("landed") or {}).get(server_key(server)) or {})
    if found is None or found.target_key != server_key(server):
        return {}
    at = str(state.get("applied_at") or "")
    return dict.fromkeys(_settled(slug, state, server), at) if at else {}


def others(
    slug: str,
    server: str,
    types: Iterable[str],
    catalog: list[Described],
    *,
    settled: bool = True,
) -> list[Overlap]:
    """그 타입들을 같은 대상에 이미 채우는 다른 파이프라인. `settled` 가 거짓이면 레시피만
    본다(화면을 열 때마다 — 기준 출력의 파일을 읽지 않는다)."""
    wanted, key = set(types), server_key(server)
    found: list[Overlap] = []
    for one in catalog:
        if one.draft or one.slug == slug or one.target_key != key or not wanted:
            continue
        both = wanted & set(one.types)
        state = services.read_state(one.slug) or {} if settled else {}
        leaving = (wanted & _settled(one.slug, state, server)) - both
        if both or leaving:
            found.append(Overlap(one.slug, tuple(sorted(both)), tuple(sorted(leaving))))
    return found


def lock(db: Session) -> None:
    """버전의 사용은 **한 번에 하나씩**(커밋할 때 풀린다) — 무엇이든 읽기 전에 부른다. 기다리는
    사이에 다른 사용이 끝났을 수 있어, 앞서 읽은 것은 버린다."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": LOCK})
    db.expire_all()


def check(db: Session, slug: str, server: str, types: Iterable[str]) -> None:
    """버전을 사용하기 직전에(`lock` 을 쥐고) — **새로 겹치면** 거부한다. 이 파이프라인이
    지금도 같은 대상에 보내는 타입은 보지 않는다(이미 있는 겹침)."""
    catalog = services.catalog(db)
    now = next((one for one in catalog if one.slug == slug and not one.draft), None)
    had = set(now.types) if now is not None and now.target_key == server_key(server) else set()
    clash = others(slug, server, set(types) - had, catalog)
    if clash:
        raise Conflict(
            code("RELAY", 53),
            " ".join(f"{one.sentence()} {one.remedy()}" for one in clash),
            details={
                "overlaps": [
                    {
                        "pipeline": one.slug,
                        "types": list(one.types),
                        "leaving": list(one.leaving),
                    }
                    for one in clash
                ]
            },
        )


def standing(catalog: list[Described]) -> list[str]:
    """이미 겹쳐 도는 것 — 연결 지도 위에 적을 말(파이프라인의 짝마다 한 줄)."""
    senders: dict[tuple[str, str], list[Described]] = {}
    for one in catalog:
        if not one.draft and one.target_server:
            for type_slug in dict.fromkeys(one.types):
                senders.setdefault((one.target_key, type_slug), []).append(one)
    groups: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    for (_server, type_slug), found in sorted(senders.items()):
        if len(found) > 1:
            name = found[0].target_name or found[0].target_server
            key = (name, tuple(sorted(one.slug for one in found)))
            groups.setdefault(key, []).append(type_slug)
    return [
        f"타입 겹침: {', '.join(slugs)} 파이프라인이 같은 대상({name})에 {listed(types)} "
        "타입을 함께 전송합니다. 서로의 데이터를 사용 중지할 수 있으므로 한 파이프라인만 "
        "전송하게 하세요."
        for (name, slugs), types in groups.items()
    ]
