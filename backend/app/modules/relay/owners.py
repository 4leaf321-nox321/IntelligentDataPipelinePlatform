"""**담당자** — 파이프라인의 알림을 받을 사람.

파이프라인이 늘면 시스템 관리자 전원이 모든 파이프라인의 알림을 받는다. 모두가 받는 알림은
아무도 맡지 않고, 곧 읽히지 않는다(2026-12-23 분석). 담당자를 지정한 파이프라인의 알림은 그
사람들에게만 간다(`alerts.tell`).

- **권한은 바꾸지 않는다.** 실행 · 적용은 그대로 시스템 관리자만 한다(ADR 0001 §6). 그래서
  담당자 가운데 시스템 관리자가 없으면 시스템 관리자에게도 함께 알린다 — 손쓸 수 있는 사람이
  모르는 실패가 생기지 않게.
- **받을 사람이 없어지지 않는다.** 담당자의 계정이 모두 정지됐거나 삭제됐으면 지정하지 않은
  것과 같다(시스템 관리자 전원).
- 일일 요약(`digest`) · 타이머와 워커의 중단(`pulse`) · 인증 정보 만료(`expiry`)는 설치 전체의
  일이라 시스템 관리자에게 간다. 담당자가 놓친 것도 이튿날 아침의 요약에서 관리자가 본다.
- 정의의 판이 아니라 따로 둔다 — 사람이 바뀔 때마다 새 판을 지어 시험하게 하지 않는다.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable

from fastapi import Request
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.modules.accounts import services as accounts
from app.modules.accounts.models import User
from app.modules.notifications import services as notifications
from app.modules.relay import approval as approving
from app.modules.relay import services
from app.modules.relay.models import RelayOwner
from app.modules.relay.schemas import OwnerCandidate, OwnerCandidates, OwnerOut
from app.modules.workspaces.models import Workspace
from app.shared import audit
from app.shared.errors import AppError, code

#: 한 파이프라인의 담당자 수 — 모두를 적으면 지정하지 않은 것과 같아진다.
MAX_OWNERS = 10
#: 고를 사람을 한 번에 보이는 수 — 더 있으면 검색어를 더 치게 한다.
CANDIDATES = 20
LOCK = "datarelay:relay_owners"


def _rows(db: Session, slugs: Iterable[str] | None = None) -> dict[str, list[User]]:
    """파이프라인마다 담당자 — 지정한 차례로. 삭제한 계정은 없는 것이다(정지된 계정은 있되
    알림을 받지 못한다 — 화면이 그렇다고 말한다)."""
    query = (
        select(RelayOwner.pipeline_slug, User)
        .join(User, User.id == RelayOwner.user_id)
        .where(User.deleted_at.is_(None))
        .order_by(RelayOwner.created_at, User.display_name, User.id)
    )
    if slugs is not None:
        query = query.where(RelayOwner.pipeline_slug.in_(list(slugs)))
    out: dict[str, list[User]] = defaultdict(list)
    for slug, user in db.execute(query):
        out[slug].append(user)
    return dict(out)


def names(db: Session) -> dict[str, list[str]]:
    """파이프라인 → 담당자의 이름 — 지도 · 목록이 한 번에 읽는다."""
    return {slug: [one.display_name for one in found] for slug, found in _rows(db).items()}


def listing(db: Session, slug: str) -> list[OwnerOut]:
    found = _rows(db, [slug]).get(slug, [])
    homes = {one.home_workspace_id for one in found if one.home_workspace_id}
    departments: dict[uuid.UUID, str] = {}
    if homes:
        named = select(Workspace.id, Workspace.name).where(Workspace.id.in_(homes))
        departments = {key: name for key, name in db.execute(named)}
    return [
        OwnerOut(
            id=one.id,
            name=one.display_name,
            department=departments.get(one.home_workspace_id, "")
            if one.home_workspace_id
            else "",
            active=one.can_sign_in,
            admin=one.is_system_admin,
        )
        for one in found
    ]


def recipients(db: Session, slugs: Iterable[str]) -> list[uuid.UUID]:
    """그 파이프라인들의 알림을 받을 사람 — 여럿을 묶은 알림이면 저마다의 사람을 합친다.
    파이프라인과 상관없는 알림(`slugs` 가 비었다)은 시스템 관리자에게."""
    admins = notifications.system_admins(db)
    wanted = sorted(set(slugs))
    if not wanted:
        return admins
    chosen = _rows(db, wanted)
    out: list[uuid.UUID] = []
    for slug in wanted:
        mine = [one for one in chosen.get(slug, []) if one.can_sign_in]
        out += [one.id for one in mine]
        if not any(one.is_system_admin for one in mine):
            out += admins
    return list(dict.fromkeys(out))


def candidates(db: Session, viewer: User, query: str) -> OwnerCandidates:
    """담당자로 고를 사람 — 이름 · 로그인 아이디로 찾는다. 정지된 계정도 까닭과 함께
    보인다(없는 사람으로 읽히지 않게)."""
    found, total = accounts.SYSTEM_SOURCE.search(db, viewer, query.strip(), CANDIDATES, 0)
    return OwnerCandidates(
        people=[
            OwnerCandidate(id=one.id, name=one.label, login=one.hint, active=one.active)
            for one in found
        ],
        total=total,
    )


def put(
    db: Session,
    user: User,
    request: Request,
    slug: str,
    user_ids: list[uuid.UUID],
    *,
    approval: str = "",
) -> list[OwnerOut]:
    """담당자를 통째로 정한다 — 빈 목록이면 지정하지 않은 것(시스템 관리자 전원)으로
    돌아간다."""
    services.by_slug(slug, db)  # 없는 파이프라인이면 404
    approved = approving.check(
        request, user, what="담당자 변경", refused=55, approval=approval
    )
    wanted = list(dict.fromkeys(user_ids))
    if len(wanted) > MAX_OWNERS:
        raise AppError(code("RELAY", 56), f"담당자는 최대 {MAX_OWNERS}명입니다.", status=422)
    # 두 사람이 같은 때 저장해도 하나씩 — 나중 것이 남는다.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"{LOCK}:{slug}"})
    before = _rows(db, [slug]).get(slug, [])
    kept = {one.id for one in before}
    people = {one.id: one for one in db.scalars(select(User).where(User.id.in_(wanted)))}
    # 이미 담당자인 사람은 정지됐어도 둘 수 있다 — 다른 사람을 더하는 일이 막히지 않게.
    unusable = [
        one
        for one in wanted
        if one not in kept and (one not in people or not people[one].can_sign_in)
    ]
    if unusable:
        said = ", ".join(
            people[one].display_name if one in people else str(one) for one in unusable
        )
        raise AppError(
            code("RELAY", 56),
            f"사용할 수 없는 계정입니다: {said}. 사용 중인 계정을 선택하세요.",
            status=422,
        )
    added = [one for one in wanted if one not in kept]
    if not added and len(wanted) == len(before):
        return listing(db, slug)
    db.execute(
        delete(RelayOwner).where(
            RelayOwner.pipeline_slug == slug, RelayOwner.user_id.not_in(wanted)
        )
    )
    for one in added:
        db.add(RelayOwner(pipeline_slug=slug, user_id=one, created_by_id=user.id))
        if one != user.id:  # 스스로 맡은 것은 알릴 일이 아니다
            notifications.notify(
                db,
                user_id=one,
                kind=notifications.RELAY_OWNER,
                title=f"{slug} 담당자 지정",
                body=(
                    f"{user.display_name}님이 담당자로 지정했습니다. 이 파이프라인의 실행 "
                    "실패 · 지연, 적용 대기, 전송 보류, 대상 불일치 알림을 받습니다."
                ),
                link=f"/relay/pipelines/{slug}",
            )
    db.flush()
    after = listing(db, slug)
    shown = {
        "before": [one.display_name for one in before],
        "after": [one.name for one in after],
    }
    audit.record(
        db,
        action="relay.owners.set",
        actor=user,
        target_table="relay_pipelines",
        target_id=None,
        target_label=slug,
        changes=shown,
    )
    approving.record(db, user, approved, action="owners", target=slug, **shown)
    db.commit()
    return after
