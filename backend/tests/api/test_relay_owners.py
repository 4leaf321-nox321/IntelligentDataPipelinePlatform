"""담당자 — 파이프라인의 알림을 받을 사람(`relay/owners.py`).

전에는 모든 파이프라인의 알림을 시스템 관리자 전원이 받았다(2026-12-23 분석). 지정하면 그
사람에게만 가되, **손쓸 수 있는 사람이 모르는 실패**는 생기지 않아야 한다.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.modules.accounts.models import User
from app.modules.audit.models import AuditEntry
from app.modules.notifications.models import Notification
from app.modules.relay import alerts, owners, services
from app.modules.relay.models import RelayOwner
from app.modules.workspaces.models import Workspace
from relay_core.runner import Outcome
from relay_core.state import Workdir
from tests.api.conftest import Signed, _make_user
from tests.api.test_relay import _definition, _slug
from tests.api.test_relay_alerts import _bell, _scripted, _timer
from tests.api.test_relay_approval import _approver
from tests.api.test_relay_overview import _scripted_many, _titles

Person = Callable[..., User]


@pytest.fixture
def person(db: Session, workspace: Workspace) -> Person:
    def make(label: str, *, admin: bool = False) -> User:
        return _make_user(db, workspace, label=label, is_system_admin=admin, role="member")

    return make


def _put(
    client: TestClient, who: dict[str, str], slug: str, *people: User, **more: Any
) -> Any:
    return client.put(
        f"/api/relay/pipelines/{slug}/owners",
        json={"user_ids": [str(one.id) for one in people], **more},
        headers=who,
    )


def _fails(registry: Path, monkeypatch: pytest.MonkeyPatch, times: int = 1) -> str:
    """실행이 실패할 파이프라인."""
    slug = _slug()
    _definition(registry, slug)
    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    _scripted(monkeypatch, slug, [RuntimeError("원천에 연결할 수 없습니다")] * times)
    return slug


FAILED = "relay.run.failed"


def test_담당자를_지정한_파이프라인의_알림은_그_사람에게만_간다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    person: Person,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mine, plain = person("담당", admin=True), person("구경")
    slug, other = _fails(registry, monkeypatch), _slug()
    _definition(registry, other)
    assert _put(client, admin.headers, slug, mine).status_code == 200
    _timer(db, services.RUN_KIND, slug)
    assert (FAILED, f"{slug} 실행 실패") in _bell(db, mine.email, slug)
    assert _bell(db, admin.email, slug) == [] == _bell(db, plain.email, slug)

    # 지정하지 않은 파이프라인은 전처럼 시스템 관리자 전원에게.
    everyone = owners.recipients(db, [other])
    assert {mine.id} < set(everyone) and plain.id not in everyone
    # 묶은 알림은 저마다의 사람을 합치고, 파이프라인의 일이 아니면(타이머 · 만료) 관리자에게.
    assert owners.recipients(db, [slug]) == [mine.id]
    assert set(owners.recipients(db, [slug, other])) == set(everyone)
    assert set(owners.recipients(db, [])) == set(everyone)


def test_담당자_가운데_시스템_관리자가_없으면_관리자에게도_함께_알린다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    person: Person,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """실행 · 적용은 관리자만 한다 — 손쓸 수 있는 사람이 모르는 실패를 만들지 않는다."""
    slug, plain = _fails(registry, monkeypatch), person("담당")
    _put(client, admin.headers, slug, plain)
    _timer(db, services.RUN_KIND, slug)
    assert _bell(db, admin.email, slug) == [(FAILED, f"{slug} 실행 실패")]
    assert (FAILED, f"{slug} 실행 실패") in _bell(db, plain.email, slug)


@pytest.mark.parametrize("gone", ["정지", "삭제"])
def test_담당자의_계정이_모두_막혔으면_지정하지_않은_것과_같다(
    client: TestClient, registry: Path, db: Session, admin: Signed, person: Person, gone: str
) -> None:
    from sqlalchemy import func

    slug, mine = _slug(), person("담당", admin=True)
    _definition(registry, slug)
    _put(client, admin.headers, slug, mine)
    assert owners.recipients(db, [slug]) == [mine.id]
    db.refresh(mine)
    if gone == "정지":
        mine.status = "suspended"
    else:
        mine.status, mine.deleted_at = "suspended", func.now()
    db.commit()
    left = owners.recipients(db, [slug])
    assert mine.id not in left and len(left) >= 1
    # 정지된 사람은 화면에 그렇다고 보이고(바꿀 일이다), 삭제한 계정은 없는 것이다.
    shown = client.get(f"/api/relay/pipelines/{slug}", headers=admin.headers).json()["owners"]
    assert [one["active"] for one in shown] == ([False] if gone == "정지" else [])


def test_나중에_묶인_파이프라인의_담당자도_묶음을_한_번_듣는다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    person: Person,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = f"SYS{uuid.uuid4().hex[:6]}"
    slugs = [_slug() for _ in range(5)]
    for slug in slugs:
        _definition(registry, slug, system=system)
    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    down, ok = RuntimeError("원천에 연결할 수 없습니다"), Outcome("nothing", "변경 없음")
    _scripted_many(monkeypatch, {slug: [down, ok] for slug in slugs})
    first, last = person("첫째", admin=True), person("넷째", admin=True)
    for slug in slugs[:3]:
        _put(client, admin.headers, slug, first)
    for slug in slugs[3:]:
        _put(client, admin.headers, slug, last)

    for slug in slugs:
        _timer(db, services.RUN_KIND, slug)
    grouped = f"{system} 실행 실패 — 파이프라인"
    assert _titles(db, first.email, f"{system} 실행") == [(FAILED, f"{grouped} 3개")]
    # 넷째는 묶음이 생긴 뒤에 실패했다 — 그 담당자는 그때 처음 듣고, 다섯째에는 이미 들었다.
    assert _titles(db, last.email, f"{system} 실행") == [(FAILED, f"{grouped} 4개")]
    assert _titles(db, admin.email, f"{system} 실행") == []

    for slug in slugs:
        _timer(db, services.RUN_KIND, slug)
    again = ("relay.run.recovered", f"{system} 실행 복구 — 파이프라인 5개")
    assert again in _titles(db, first.email, f"{system} 실행 복구")
    assert again in _titles(db, last.email, f"{system} 실행 복구")


def test_받은_사람을_적기_전의_묶음은_관리자가_들은_것으로_본다(
    registry: Path, db: Session, admin: Signed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v0.2.25 가 만든 묶음(`told` 없음)에 하나가 더해져도 관리자에게 또 알리지 않는다."""
    system = f"SYS{uuid.uuid4().hex[:6]}"
    slugs = [_slug() for _ in range(4)]
    for slug in slugs:
        _definition(registry, slug, system=system)
    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    for slug in slugs[:3]:
        work = Workdir(get_settings().relay_work_dir, slug)
        work.write_json(alerts.FILE, {"run": "failed"})
    groups = {**alerts._load_groups(), system: {"slugs": slugs[:3], "at": "2026"}}
    alerts._save_groups(groups)
    _scripted(monkeypatch, slugs[3], [RuntimeError("원천에 연결할 수 없습니다")])
    _timer(db, services.RUN_KIND, slugs[3])
    assert _titles(db, admin.email, f"{system} 실행") == []
    assert alerts._load_groups()[system]["slugs"] == sorted(slugs)


def test_화면은_담당자를_통째로_정하고_새로_지정된_사람에게_알린다(
    client: TestClient, registry: Path, db: Session, admin: Signed, person: Person
) -> None:
    slug, one, two = _slug(), person("하나"), person("둘")
    _definition(registry, slug)
    me = db.scalars(select(User).where(User.email == admin.email)).one()
    got = _put(client, admin.headers, slug, one, me)
    assert got.status_code == 200, got.text
    assert {(row["name"], row["admin"], row["department"]) for row in got.json()} == {
        ("하나", False, "시험팀"),
        ("admin", True, "시험팀"),
    }
    # 스스로 맡은 것은 알릴 일이 아니다.
    told = [("relay.owner", f"{slug} 담당자 지정")]
    assert _bell(db, one.email, slug) == told and _bell(db, admin.email, slug) == []

    _put(client, admin.headers, slug, one, two)
    _put(client, admin.headers, slug, two, one)  # 같은 사람들 — 바뀐 것이 없다
    assert _bell(db, one.email, slug) == told == _bell(db, two.email, slug)
    logged = db.scalars(
        select(AuditEntry.changes)
        .where(AuditEntry.action == "relay.owners.set", AuditEntry.target_label == slug)
        .order_by(AuditEntry.created_at)
    ).all()
    assert [set(row["after"]) for row in logged] == [{"하나", "admin"}, {"하나", "둘"}]

    # 목록 · 상세는 누구나 본다 — 문제를 본 사람이 누구에게 물을지 안다.
    nodes = client.get("/api/relay/map", headers=admin.headers).json()["nodes"]
    (node,) = [row for row in nodes if row["id"] == f"pipeline:{slug}"]
    assert set(node["detail"]["owners"]) == {"하나", "둘"}

    assert _put(client, admin.headers, slug).json() == []
    assert db.scalars(select(RelayOwner).where(RelayOwner.pipeline_slug == slug)).all() == []


def test_쓸_수_없는_계정은_새로_지정하지_못하지만_있던_사람은_둘_수_있다(
    client: TestClient, registry: Path, db: Session, admin: Signed, person: Person
) -> None:
    slug, old, new, blocked = _slug(), person("전임"), person("후임"), person("정지됨")
    _definition(registry, slug)
    _put(client, admin.headers, slug, old)
    old.status = blocked.status = "suspended"
    db.commit()

    refused = _put(client, admin.headers, slug, old, blocked)
    assert refused.status_code == 422 and "정지됨" in refused.json()["error"]["message"]
    assert refused.json()["error"]["code"].endswith("RELAY-0056")
    nobody = client.put(
        f"/api/relay/pipelines/{slug}/owners",
        json={"user_ids": [str(uuid.uuid4())]},
        headers=admin.headers,
    )
    assert nobody.status_code == 422
    assert _put(client, admin.headers, slug, old, new).status_code == 200
    crowd = [person(f"사람{n}") for n in range(owners.MAX_OWNERS + 1)]
    assert _put(client, admin.headers, slug, *crowd).status_code == 422


def test_관리자만_정하고_토큰은_사람의_승인이_있어야_한다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    member: Signed,
    person: Person,
) -> None:
    slug, one = _slug(), person("하나")
    _definition(registry, slug)
    assert _put(client, member.headers, slug, one).status_code == 403
    assert client.get("/api/relay/owner-candidates", headers=member.headers).status_code == 403
    assert _put(client, admin.headers, _slug(), one).status_code == 404

    token = _approver(client, admin)
    unsaid = _put(client, token, slug, one)
    assert unsaid.status_code == 422 and "승인 문구" in unsaid.json()["error"]["message"]
    done = _put(client, token, slug, one, approval="하나 님으로 해 주세요")
    assert done.status_code == 200, done.text
    said = db.scalars(
        select(AuditEntry.changes).where(
            AuditEntry.action == "relay.approve.owners", AuditEntry.target_label == slug
        )
    ).one()
    assert said["approval"] == "하나 님으로 해 주세요"


def test_고를_사람은_이름이나_아이디로_찾고_정지된_계정도_그렇다고_보인다(
    client: TestClient, db: Session, admin: Signed, person: Person
) -> None:
    mark = uuid.uuid4().hex[:6]
    people = [person(f"사람-{mark}-{n}") for n in range(3)]
    people[0].status = "suspended"
    db.commit()

    def found(q: str) -> dict[str, Any]:
        got = client.get("/api/relay/owner-candidates", params={"q": q}, headers=admin.headers)
        body: dict[str, Any] = got.json()
        return body

    named = found(f"사람-{mark}")
    assert named["total"] == 3
    assert [one["active"] for one in named["people"]] == [False, True, True]
    assert [one["name"] for one in found(people[1].email)["people"]] == [f"사람-{mark}-1"]
    assert len(found("")["people"]) <= owners.CANDIDATES


def test_계정을_지우면_담당자에서도_빠진다(
    client: TestClient, registry: Path, db: Session, admin: Signed, person: Person
) -> None:
    slug, one = _slug(), person("하나")
    _definition(registry, slug)
    _put(client, admin.headers, slug, one)
    db.execute(delete(Notification).where(Notification.user_id == one.id))
    from app.modules.workspaces.models import WorkspaceMember

    db.execute(delete(WorkspaceMember).where(WorkspaceMember.user_id == one.id))
    db.delete(one)
    db.commit()
    assert db.scalars(select(RelayOwner).where(RelayOwner.pipeline_slug == slug)).all() == []
