"""후속 수신처의 표시 이름(`consumers.py`) — 대상 SP 가 발급한 토큰의 이름 대신 지도에
보일 이름.

대상 SP 의 토큰은 그대로이고(SP 에 이름을 바꾸는 API 가 없다), 이 플랫폼의 지도 · 대상
목록만 바뀐다.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.relay import services
from tests.api.conftest import Signed
from tests.api.test_relay import NOWHERE, _definition, _slug
from tests.api.test_relay_definitions import _code
from tests.api.test_relay_recipes import _pat

FIRST = "6a1f3c0e-2b4d-4e8f-9a7b-1c2d3e4f5a6b"
SECOND = "0b9e8d7c-6f5a-4b3c-8d2e-1f0a9b8c7d6e"


@pytest.fixture
def hub(registry: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """정의 하나와, 같은 이름의 수신자 토큰 둘을 답하는 대상 — 돌려준 목록을 고치면 다음 조회에
    그대로 나온다."""
    _definition(registry, _slug())
    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    consumers: list[dict[str, Any]] = [
        {"id": FIRST, "name": "tok-1", "owner": "품질", "last_used_at": "2026-12-01T08:00:00"},
        {"id": SECOND, "name": "tok-1", "owner": "설계", "last_used_at": None},
    ]

    def probe(server: str, token: str, path: str) -> tuple[int, Any]:
        if path == "/api/health":
            return 200, {"slug": "hub", "version": "v0.4.101", "app": "Hub"}
        if path == "/api/ontology/core-status":
            return 200, {"consumers": consumers}
        return 0, None

    monkeypatch.setattr(services, "probe_http", probe)
    return consumers


def _downstream(client: TestClient, who: Signed) -> dict[str, dict[str, Any]]:
    """`[대상 다시 조회]` 로 그린 지도의 후속 수신처 — 토큰 id 마다."""
    nodes = client.get("/api/relay/map?probe=true", headers=who.headers).json()["nodes"]
    return {
        one["detail"]["token_id"]: one
        for one in nodes
        if one["kind"] == "downstream" and one["detail"].get("server") == NOWHERE
    }


def _put(client: TestClient, headers: dict[str, str], **body: str) -> Any:
    return client.put(
        "/api/relay/consumer-names",
        json={"server": NOWHERE, "token_id": FIRST, "name": "품질 리포트", **body},
        headers=headers,
    )


def test_표시_이름은_지도에_보이고_대상의_토큰은_그대로다(
    client: TestClient,
    admin: Signed,
    member: Signed,
    db: Session,
    hub: list[dict[str, Any]],
) -> None:
    first = _downstream(client, member)
    # 이름이 같아도 토큰마다 한 칸 — 표시 이름이 한쪽에만 붙어야 한다.
    assert set(first) == {FIRST, SECOND}
    assert first[FIRST]["label"] == "tok-1" and first[FIRST]["detail"]["token_name"] == "tok-1"
    assert first[FIRST]["sub"].startswith("마지막 수신 2026-12-01")

    assert _put(client, member.headers).status_code == 403  # 시스템 관리자만
    saved = _put(client, admin.headers, name="  품질 리포트  ")
    assert saved.status_code == 200, saved.text
    assert saved.json() == {
        "server": NOWHERE,
        "token_id": FIRST,
        "token_name": "tok-1",
        "name": "품질 리포트",
    }
    now = _downstream(client, member)
    assert now[FIRST]["label"] == "품질 리포트"
    assert now[FIRST]["sub"] == "토큰 'tok-1' · 마지막 수신 2026-12-01T08:00"
    assert now[FIRST]["detail"]["token_name"] == "tok-1"
    assert now[SECOND]["label"] == "tok-1"

    from app.modules.audit.models import AuditEntry

    entry = db.scalars(
        select(AuditEntry).where(
            AuditEntry.action == "relay.consumer_name.set",
            AuditEntry.target_id == uuid.UUID(FIRST),
        )
    ).one()
    assert entry.changes == {"server": NOWHERE, "before": "", "after": "품질 리포트"}

    # 대상 SP 에서 토큰 이름이 바뀌어도 표시 이름은 id 에 붙어 있다.
    hub[0]["name"] = "quality-nightly"
    assert _downstream(client, member)[FIRST]["sub"].startswith("토큰 'quality-nightly'")

    # 비우거나 토큰 이름과 같게 하면 표시 이름이 없어지고 토큰 이름이 보인다.
    assert _put(client, admin.headers, name="quality-nightly").json()["name"] == ""
    assert _downstream(client, member)[FIRST]["label"] == "quality-nightly"
    assert _put(client, admin.headers, name="품질").json()["name"] == "품질"
    assert _put(client, admin.headers, name="").json()["name"] == ""
    assert _downstream(client, member)[FIRST]["label"] == "quality-nightly"


def test_표시_이름의_거절(
    client: TestClient, admin: Signed, hub: list[dict[str, Any]]
) -> None:
    _downstream(client, admin)  # 대상 상태를 저장해 둔다

    unknown = _put(client, admin.headers, server="http://elsewhere:8040")
    assert unknown.status_code == 404 and _code(unknown).endswith("RELAY-0051")
    gone = _put(client, admin.headers, token_id=str(uuid.uuid4()))
    assert gone.status_code == 404 and "[대상 다시 조회]" in gone.text
    # 폐기된 토큰의 표시 이름을 떼는 것은 된다.
    assert _put(client, admin.headers, token_id=str(uuid.uuid4()), name="").status_code == 200

    for bad in ({"token_id": "tok-1"}, {"name": "품질\n리포트"}, {"name": "가" * 101}):
        answer = _put(client, admin.headers, **bad)
        assert answer.status_code == 422 and _code(answer).endswith("RELAY-0052"), bad


def test_표시_이름은_쓰기_범위의_토큰으로도(
    client: TestClient, admin: Signed, hub: list[dict[str, Any]]
) -> None:
    """보이는 이름일 뿐 사람의 결정(`approval.py`)이 아니다 — `relay:write` 토큰(MCP)
    으로도 된다."""
    _downstream(client, admin)
    answer = _put(client, _pat(client, admin), name="품질 리포트")
    assert answer.status_code == 200, answer.text
    assert _downstream(client, admin)[FIRST]["label"] == "품질 리포트"
