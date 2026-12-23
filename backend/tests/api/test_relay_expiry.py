"""인증 정보의 만료를 미리 알린다(`relay/expiry.py`).

대상 토큰은 대상 SP 에 묻는다. 이 플랫폼은 SP 의 틀에서 갈라져 나와 **토큰 목록이 같은
코드**라, 여기서는 이 앱의 `/api/auth/tokens` 를 대상으로 써서 진짜 응답으로 본다.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.modules.relay import expiry, services, shared
from tests.api.conftest import Signed, maintenance_counts
from tests.api.test_relay import NOWHERE, _definition, _slug
from tests.api.test_relay_recipes import _pat

Asked = list[tuple[str, str]]


def _issue(client: TestClient, who: Signed, days: int | None) -> tuple[str, str]:
    """진짜 토큰 하나 — (평문, id)."""
    made = client.post(
        "/api/auth/tokens",
        json={"name": "relay", "scopes": ["read"], "expires_in_days": days},
        headers=who.headers,
    )
    assert made.status_code == 201, made.text
    return made.json()["token"], made.json()["pat"]["id"]


@pytest.fixture
def target(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Asked:
    """대상 SP 노릇을 이 앱이 한다 — 무엇을 물었는지 적는다."""
    asked: Asked = []

    def probe(server: str, token: str, path: str) -> tuple[int, Any]:
        asked.append((server, path))
        got = client.get(path, headers={"Authorization": f"Bearer {token}"})
        return got.status_code, got.json()

    monkeypatch.setattr(services, "probe_http", probe)
    return asked


def _told(db: Session, email: str) -> list[tuple[str, str, str]]:
    from app.modules.accounts.models import User
    from app.modules.notifications.models import Notification

    db.expire_all()
    user_id = db.scalar(select(User.id).where(User.email == email))
    rows = db.scalars(
        select(Notification).where(
            Notification.user_id == user_id, Notification.kind == "relay.credential.expiring"
        )
    )
    return [(one.title, one.body or "", one.link or "") for one in rows]


def _check(db: Session, now: datetime | None = None) -> list[str]:
    names = expiry.check(db, now)
    db.commit()
    return names


def _secret(name: str, client: TestClient, who: Signed) -> dict[str, Any]:
    listed = client.get("/api/relay/secrets", headers=who.headers).json()
    return next(one for one in listed if one["name"] == name)


def test_대상_토큰의_만료를_대상에_물어_단계마다_한_번_알린다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    member: Signed,
    target: Asked,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slug = _slug()
    _definition(registry, slug)
    token, _id = _issue(client, admin, 30)
    monkeypatch.setenv("RELAY_T_TOKEN", token)
    now = datetime.now(UTC)

    assert _check(db, now) == []  # 30일 남았다
    assert _check(db, now + timedelta(days=15)) == []
    assert _check(db, now + timedelta(days=17)) == ["RELAY_T_TOKEN"]
    assert _check(db, now + timedelta(days=18)) == []  # 같은 단계
    assert _check(db, now + timedelta(days=28)) == ["RELAY_T_TOKEN"]
    assert _check(db, now + timedelta(days=31)) == ["RELAY_T_TOKEN"]
    assert _check(db, now + timedelta(days=32)) == []

    titles = [one[0] for one in _told(db, admin.email)]
    assert sorted(titles) == [
        "인증 정보 만료 예정 — RELAY_T_TOKEN",
        "인증 정보 만료 예정 — RELAY_T_TOKEN",
        "인증 정보 만료됨 — RELAY_T_TOKEN",
    ]
    _title, body, link = _told(db, admin.email)[0]
    assert slug in body and link == "/relay/secrets?name=RELAY_T_TOKEN"
    assert _told(db, member.email) == []


def test_대상에는_한_시간에_한_번만_묻고_토큰을_바꾸면_바로_다시_묻는다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    target: Asked,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _definition(registry, _slug())
    monkeypatch.setenv("RELAY_T_TOKEN", _issue(client, admin, 5)[0])
    now = datetime.now(UTC)
    assert _check(db, now) == ["RELAY_T_TOKEN"]
    for minutes in (5, 30, 55):
        _check(db, now + timedelta(minutes=minutes))
    assert target == [(NOWHERE, "/api/auth/tokens")]
    _check(db, now + timedelta(minutes=61))
    assert len(target) == 2

    fresh = _issue(client, admin, 365)[0]
    monkeypatch.setenv("RELAY_T_TOKEN", fresh)
    # 옛 토큰에 대한 답은 새 토큰의 것이 아니다 — 묻기 전에는 모른다.
    assert _secret("RELAY_T_TOKEN", client, admin)["expires_basis"] is None
    _check(db, now + timedelta(minutes=62))
    assert len(target) == 3
    shown = _secret("RELAY_T_TOKEN", client, admin)
    assert (shown["expires_basis"], shown["expires_stage"]) == ("target", "")
    assert 364 <= shown["days_left"] <= 366


def test_폐기한_토큰은_만료일_전이라도_알린다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    target: Asked,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _definition(registry, _slug())
    token, pat_id = _issue(client, admin, 365)
    monkeypatch.setenv("RELAY_T_TOKEN", token)
    now = datetime.now(UTC)
    assert _check(db, now) == []
    assert (
        client.delete(f"/api/auth/tokens/{pat_id}", headers=admin.headers).status_code == 204
    )
    assert _check(db, now + timedelta(hours=2)) == ["RELAY_T_TOKEN"]
    assert _check(db, now + timedelta(hours=4)) == []
    ((title, body, _link),) = _told(db, admin.email)
    assert title == "인증 정보 거부됨 — RELAY_T_TOKEN" and "폐기" in body
    assert _secret("RELAY_T_TOKEN", client, admin)["expires_stage"] == "rejected"
    assert maintenance_counts(client, admin)["relay_expiry"] == 1


def test_만료가_없는_토큰과_답하지_않는_대상은_알리지_않는다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    target: Asked,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _definition(registry, _slug())
    monkeypatch.setenv("RELAY_T_TOKEN", _issue(client, admin, None)[0])
    assert _check(db) == []
    shown = _secret("RELAY_T_TOKEN", client, admin)
    assert (shown["expires_basis"], shown["expires_at"]) == ("target", None)

    # 이 경로가 없는 옛 SP · 끊긴 연결 · 목록에 없는 토큰 — 모르는 것이다.
    answers: list[tuple[int, Any]] = [
        (404, None),
        (0, None),
        (403, {}),
        (200, []),
        (200, {"items": []}),
    ]
    for answer in answers:
        assert expiry.ask(NOWHERE, "sp_pat_abc", lambda *_a, got=answer: got) is None


def test_연결이_끊기면_지난_답을_그대로_쓴다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    target: Asked,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _definition(registry, _slug())
    monkeypatch.setenv("RELAY_T_TOKEN", _issue(client, admin, 10)[0])
    now = datetime.now(UTC)
    assert _check(db, now) == ["RELAY_T_TOKEN"]
    monkeypatch.setattr(services, "probe_http", lambda *_a: (0, None))
    assert _check(db, now + timedelta(hours=2)) == []
    assert _secret("RELAY_T_TOKEN", client, admin)["expires_stage"] == "soon"
    assert _check(db, now + timedelta(days=8)) == ["RELAY_T_TOKEN"]


def test_초안의_대상에는_토큰을_보내지_않는다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    target: Asked,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """초안의 주소는 사람이 아직 확인하지 않은 주소다(AI 가 적었을 수 있다)."""
    slug = _slug()
    body = json.loads(_definition(registry, slug).read_text(encoding="utf-8"))
    (registry / f"{slug}.json").unlink()
    saved = client.post(
        f"/api/relay/pipelines/{slug}/definitions",
        json={"body": body, "note": "시험"},
        headers=admin.headers,
    )
    assert saved.status_code == 201, saved.text
    monkeypatch.setenv("RELAY_T_TOKEN", "t")
    assert _check(db) == [] and target == []


def test_파일에는_토큰이_남지_않는다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    target: Asked,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _definition(registry, _slug())
    token = _issue(client, admin, 5)[0]
    monkeypatch.setenv("RELAY_T_TOKEN", token)
    _check(db)
    kept = shared.path(expiry.FILE).read_text(encoding="utf-8")
    assert "RELAY_T_TOKEN" in kept
    assert token not in kept and token[-20:] not in kept


# --- 대상에 물을 수 없는 것 -----------------------------------------------------------------


def _source_token(registry: Path, slug: str) -> Path:
    """원천도 토큰을 쓰는 파이프라인."""
    path = _definition(registry, slug)
    body = json.loads(path.read_text(encoding="utf-8"))
    body["adapter"]["auth"] = {"kind": "bearer", "token_env": "PLM_API_TOKEN"}
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return path


def test_JWT_는_값_안의_날짜를_읽는다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _source_token(registry, _slug())
    ends = datetime.now(UTC) + timedelta(days=2)
    monkeypatch.setenv("PLM_API_TOKEN", jwt.encode({"exp": ends}, "k" * 32, algorithm="HS256"))
    assert _check(db) == ["PLM_API_TOKEN"]
    shown = _secret("PLM_API_TOKEN", client, admin)
    assert (shown["expires_basis"], shown["expires_stage"]) == ("jwt", "soon")
    for odd in ("eyJhbGciOiJIUzI1NiJ9.e30.x", "eyJ.a.b", "그냥 비밀번호", "a.b.c"):
        assert expiry._jwt_expiry(odd) is None


def test_사람이_만료일만_나중에_적을_수_있다(
    client: TestClient, registry: Path, db: Session, admin: Signed
) -> None:
    _source_token(registry, _slug())
    url = "/api/relay/secrets/PLM_API_TOKEN"
    soon = (date.today() + timedelta(days=9)).isoformat()

    early = client.put(url, json={"expires_on": soon}, headers=admin.headers)
    assert early.status_code == 422 and "값을 먼저" in early.text

    saved = client.put(url, json={"value": "api-key"}, headers=admin.headers)
    assert saved.status_code == 200, saved.text
    assert _check(db) == []  # 언제 만료되는지 모른다
    assert client.put(url, json={}, headers=admin.headers).status_code == 422

    assert client.put(url, json={"expires_on": soon}, headers=admin.headers).status_code == 200
    assert services.secrets_env()["PLM_API_TOKEN"] == "api-key"  # 값은 그대로다
    shown = _secret("PLM_API_TOKEN", client, admin)
    assert (shown["expires_on"], shown["expires_basis"]) == (soon, "entered")
    assert shown["updated_by"] == admin.email
    assert _check(db) == ["PLM_API_TOKEN"]

    # 새 값은 새 만료일이다 — 적지 않으면 모르는 것이지 옛 날짜가 아니다.
    client.put(url, json={"value": "api-key-2"}, headers=admin.headers)
    assert _secret("PLM_API_TOKEN", client, admin)["expires_on"] is None

    client.put(url, json={"expires_on": soon}, headers=admin.headers)
    client.put(url, json={"expires_on": None}, headers=admin.headers)
    assert _secret("PLM_API_TOKEN", client, admin)["expires_basis"] is None


def test_서버_설정에_둔_값에도_만료일을_적는다(
    client: TestClient, registry: Path, admin: Signed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source_token(registry, _slug())
    monkeypatch.setenv("PLM_API_TOKEN", "from-server")
    url = "/api/relay/secrets/PLM_API_TOKEN"
    past = (date.today() - timedelta(days=1)).isoformat()
    saved = client.put(url, json={"expires_on": past}, headers=admin.headers)
    assert saved.json() == {"name": "PLM_API_TOKEN", "status": "server"}
    shown = _secret("PLM_API_TOKEN", client, admin)
    assert (shown["status"], shown["expires_stage"]) == ("server", "expired")
    assert shown["updated_at"] is None  # 값을 화면에서 넣은 적은 없다


def test_만료일도_토큰으로는_적을_수_없다(
    client: TestClient, registry: Path, admin: Signed, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source_token(registry, _slug())
    monkeypatch.setenv("PLM_API_TOKEN", "x")
    got = client.put(
        "/api/relay/secrets/PLM_API_TOKEN",
        json={"expires_on": "2030-01-01"},
        headers=_pat(client, admin),
    )
    assert got.status_code == 403


def test_보이지_않는_문자가_섞인_값은_받지_않는다(
    client: TestClient, registry: Path, admin: Signed
) -> None:
    """메신저 · 웹에서 복사한 토큰에 섞이는 폭 없는 공백 — 화면에는 똑같이 보인다."""
    _source_token(registry, _slug())
    url = "/api/relay/secrets/PLM_API_TOKEN"
    for value in ("abc\u200bdef", "\ufeffabc"):
        got = client.put(url, json={"value": value}, headers=admin.headers)
        assert got.status_code == 422 and "보이지 않는 문자" in got.text
    assert client.put(url, json={"value": "비밀 번호"}, headers=admin.headers).is_success


@pytest.mark.parametrize(
    ("server", "token"),
    [
        ("http://127.0.0.1:1", "abc\u200bdef"),
        ("http://[대상", "x"),
        ("http://127.0.0.1:x", ""),
    ],
)
def test_물을_수_없는_대상_하나가_나머지의_조회를_멈추지_않는다(
    server: str, token: str
) -> None:
    """서버의 `.env` 에 둔 값은 화면의 검사를 지나지 않는다."""
    assert services.probe_http(server, token, "/api/health") == (0, None)


def test_끝이_없다는_뜻으로_적은_날은_만료_없음이다(
    client: TestClient, registry: Path, db: Session, admin: Signed
) -> None:
    """9999-12-31 하나로 [인증 정보] 화면 · 관리자 홈 · 만료 확인이 모두 오류로 끝났다."""
    _source_token(registry, _slug())
    url = "/api/relay/secrets/PLM_API_TOKEN"
    for day in ("9999-12-31", "9000-01-01"):
        saved = client.put(
            url, json={"value": "api-key", "expires_on": day}, headers=admin.headers
        )
        assert saved.status_code == 200, saved.text
        shown = _secret("PLM_API_TOKEN", client, admin)
        assert (shown["expires_on"], shown["expires_basis"]) == (day, "entered")
        assert (shown["expires_at"], shown["expires_stage"], shown["days_left"]) == (
            None,
            "",
            None,
        )
        assert _check(db) == []
    # 해를 잘못 적은 것은 만료된 것으로 보인다 — 적은 사람이 알아챈다.
    client.put(
        url, json={"value": "api-key", "expires_on": "0026-12-31"}, headers=admin.headers
    )
    assert _secret("PLM_API_TOKEN", client, admin)["expires_stage"] == "expired"


@pytest.mark.parametrize("ends", ["9999-12-31T23:59:59+00:00", "0001-01-01T00:00:00+00:00"])
def test_대상과_인증서와_토큰이_적은_끝없는_날도_만료_없음이다(
    registry: Path, db: Session, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    _definition(registry, _slug())
    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    answer = {"prefix": "x", "expires_at": ends, "revoked_at": None}
    monkeypatch.setattr(services, "probe_http", lambda *_a: (200, [answer]))
    assert _check(db) == []
    (fact,) = [one for one in expiry.facts(db) if one.name == "RELAY_T_TOKEN"]
    assert (fact.basis, fact.expires_at, fact.last_day) == (expiry.TARGET, None, None)

    at = datetime.fromisoformat(ends)
    assert expiry._ending(at) is None
    soon = datetime(2030, 1, 1, tzinfo=UTC)
    assert expiry._ending(soon) == soon


def test_그날까지는_쓸_수_있는_것으로_본다() -> None:
    ends = expiry._entered_expiry("2027-03-10")
    assert ends is not None and ends.isoformat().startswith("2027-03-11T00:00:00")
    assert expiry._entered_expiry("2027-13-40") is None


def _certificate(days: int) -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "relay")])
    now = datetime.now(UTC)
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=300))
        .not_valid_after(now + timedelta(days=days))
        .sign(key, hashes.SHA256())
    )
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return private + made.public_bytes(serialization.Encoding.PEM)


def test_남은_날은_날짜로_센다() -> None:
    """날짜 옆에 나오는 수다 — 사람이 달력에서 세는 것과 같아야 한다. 알림의 차례도 그 수로."""

    def at(day: int, hour: int, month: int = 12) -> datetime:
        return datetime(2026 if month == 12 else 2027, month, day, hour).astimezone()

    entered = expiry.Fact(
        name="K",
        basis=expiry.ENTERED,
        expires_at=expiry._entered_expiry("2027-01-01"),
    )
    assert entered.days_left(at(23, 9)) == 9
    assert expiry._when(entered, at(23, 9)) == "2027-01-01 만료(9일 남음)"
    assert expiry._when(entered, at(1, 23, month=1)) == "2027-01-01 만료(오늘)"
    assert expiry._when(entered, at(2, 0, month=1)) == "2027-01-01에 만료됨"
    # 14일 전은 12월 18일 0시부터다.
    assert expiry._step(entered, at(17, 23), (14, 3)) == 0
    assert expiry._step(entered, at(18, 0), (14, 3)) == 1
    assert entered.stage(at(17, 23)) == "" and entered.stage(at(18, 0)) == "soon"

    token = expiry.Fact(name="T", basis=expiry.TARGET, expires_at=at(1, 14, month=1))
    assert expiry._when(token, at(31, 23)) == "2027-01-01 14:00 만료(1일 남음)"
    assert expiry._when(token, at(1, 9, month=1)) == "2027-01-01 14:00 만료(오늘)"
    assert expiry._when(token, at(1, 14, month=1)) == "2027-01-01 14:00에 만료됨"


def test_인증서는_파일의_끝나는_날을_읽는다(
    client: TestClient, registry: Path, db: Session, admin: Signed
) -> None:
    slug = _slug()
    path = _definition(registry, slug)
    body = json.loads(path.read_text(encoding="utf-8"))
    body["adapter"]["auth"] = {"kind": "none", "cert": "plm-client.pem"}
    path.write_text(json.dumps(body), encoding="utf-8")
    assert _check(db) == []  # 파일이 없으면 모른다

    folder = get_settings().relay_cert_path
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plm-client.pem").write_bytes(_certificate(3))
    assert _check(db) == ["plm-client.pem"]
    ((title, text, link),) = _told(db, admin.email)
    assert title == "인증 정보 만료 예정 — plm-client.pem"
    assert "파일을 교체" in text and "[인증 정보]에서 변경" not in text
    assert link == "/relay/secrets"  # 입력 창을 열 것이 없다
    shown = _secret("plm-client.pem", client, admin)
    assert (shown["kind"], shown["expires_stage"]) == ("cert", "soon")
    assert shown["uses"][0]["pipeline"] == slug

    # SFTP 의 SSH 개인 키도 같은 칸에 적는다 — 만료가 없다.
    (folder / "plm-client.pem").write_bytes(b"-----BEGIN OPENSSH PRIVATE KEY-----\nAA\n")
    assert expiry._cert_expiry("plm-client.pem") is None


def test_여럿이_함께_급해지면_알림_하나로(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    target: Asked,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _source_token(registry, _slug())
    monkeypatch.setenv("RELAY_T_TOKEN", _issue(client, admin, 5)[0])
    monkeypatch.setenv(
        "PLM_API_TOKEN",
        jwt.encode(
            {"exp": datetime.now(UTC) - timedelta(days=1)}, "k" * 32, algorithm="HS256"
        ),
    )
    assert sorted(_check(db)) == ["PLM_API_TOKEN", "RELAY_T_TOKEN"]
    ((title, body, link),) = _told(db, admin.email)
    assert title == "인증 정보 만료 예정 · 만료 2건" and link == "/relay/secrets"
    assert body.index("PLM_API_TOKEN") < body.index("RELAY_T_TOKEN")  # 급한 것부터


def test_설정을_비우면_알리지도_홈에_세지도_않는다(
    client: TestClient,
    registry: Path,
    db: Session,
    admin: Signed,
    target: Asked,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _definition(registry, _slug())
    monkeypatch.setenv("RELAY_T_TOKEN", _issue(client, admin, 5)[0])
    monkeypatch.setattr(get_settings(), "relay_expiry_days", "")
    assert _check(db) == [] and target == []
    assert "relay_expiry" not in maintenance_counts(client, admin)


@pytest.mark.parametrize("bad", ["0", "14,x", "400", "1,2,3,4,5,6"])
def test_틀린_설정은_뜰_때_거절한다(bad: str) -> None:
    from app.config import Settings

    with pytest.raises(ValueError, match="RELAY_EXPIRY_DAYS"):
        Settings(relay_expiry_days=bad)
