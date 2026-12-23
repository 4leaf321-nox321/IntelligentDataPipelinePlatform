"""인증 정보의 만료 — **만료된 날 실행이 실패해야 알던 것을 미리 알린다**(2026-12-23).

무엇이 언제 만료되나는 네 곳에서 안다. 앞의 것이 이긴다.

    대상 토큰   그 대상 SP 에 묻는다(`GET /api/auth/tokens` — 토큰은 제 주인의 토큰 목록을
                읽을 수 있다). 목록의 앞 글자(`prefix`)로 제 것을 찾는다. 401 이면 이미
                만료됐거나 폐기됐다.
    JWT         값 안의 `exp`
    인증서      서버의 인증서 폴더에 있는 파일(정의의 `auth.cert`)이 끝나는 날
    사람        [인증 정보]의 '만료일'(선택) — 원천이 주는 API 키 · 비밀번호는 값만 보고는
                알 수 없다

모르면 모르는 것이다 — 아무것도 짐작하지 않고 알리지 않는다.

타이머가 부른다(`check`). 대상에는 한 시간에 한 번만 묻는다. 알림은 단계(며칠 전 · 만료)가
바뀔 때 한 번이고, **사용 중인 정의가 쓰는 것만** 알린다.

값은 어디에도 남기지 않는다 — 파일에는 이름 · 대상 주소 · 만료 시각과, 그것이 **어느 값에 대한
답인지** 가르는 표(`_mark`)뿐이다. 새 토큰을 넣으면 표가 달라져 옛 답은 그 자리에서 쓰이지
않고, 다음 바퀴에 다시 묻는다 — 화면에서 넣었든 서버의 `.env` 를 고쳤든 같다.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import jwt
from cryptography import x509
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.modules.notifications import services as notifications
from app.modules.relay import alerts, secrets, services, shared, targets
from relay_core.describe import Described

log = logging.getLogger(__name__)

FILE = "credential-expiry.json"
LOCK = "datarelay:relay_expiry"
#: 대상에 다시 묻는 사이.
ASK_EVERY = timedelta(hours=1)
TOKENS_PATH = "/api/auth/tokens"

TARGET, JWT, CERT, ENTERED = "target", "jwt", "cert", "entered"
SOON, EXPIRED, REJECTED = "soon", "expired", "rejected"
#: 알림 하나에 적는 수 — 나머지는 건수로.
LISTED = 6
#: 이 해부터는 **만료 없음**이다 — 끝이 없다는 뜻으로 9999-12-31 을 적는다(X.509 의 관례이고,
#: 사람도 그렇게 적는다). 하루를 더하거나 빼면 달력을 벗어나 화면 전체가 오류로 끝난다.
NEVER = datetime(9000, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Fact:
    """인증 정보 하나의 만료 — 값은 없다."""

    name: str
    """환경 변수 이름 — 인증서는 파일 이름."""
    basis: str
    expires_at: datetime | None = None
    """None 이면 만료가 없다(대상 SP 가 그렇게 답했다)."""
    rejected: bool = False
    server: str = ""
    """대상 토큰이면 그 대상의 주소."""
    pipelines: list[str] = field(default_factory=list)
    """이것을 쓰는 **사용 중인** 파이프라인."""

    @property
    def key(self) -> str:
        return f"{self.name}|{self.server}"

    @property
    def last_day(self) -> date | None:
        """쓸 수 있는 마지막 날(서버의 현지 날짜) — 자정에 끝나면 그 전날이다. 그래서 사람이
        적은 만료일은 적은 그대로 나온다."""
        if self.expires_at is None:
            return None
        return (self.expires_at - timedelta(microseconds=1)).astimezone().date()

    def days_left(self, now: datetime) -> int | None:
        """며칠 남았나 — **날짜로** 센다(그날이면 0). 날짜와 나란히 보이는 수라 시간으로 재어
        올리면 사람이 센 것과 다르다: 1월 1일 만료가 12월 23일에 '10일 남음' 이었다."""
        last = self.last_day
        return None if last is None else (last - now.astimezone().date()).days

    def stage(self, now: datetime) -> str:
        """화면의 말 — `soon` · `expired` · `rejected`, 멀었거나 만료가 없으면 빈 글."""
        if self.rejected:
            return REJECTED
        if self.expires_at is None:
            return ""
        if now >= self.expires_at:
            return EXPIRED
        notice = get_settings().relay_expiry_notice
        left = self.days_left(now) or 0
        return SOON if notice and left <= max(notice) else ""


def _load() -> dict[str, dict[str, Any]]:
    """`{"targets": {"이름|주소": {of, expires_at, rejected, checked_at}}, "told": {…}}`."""
    body = shared.read(FILE)
    return {
        key: {k: v for k, v in (body.get(key) or {}).items() if isinstance(v, dict)}
        for key in ("targets", "told")
    }


def _at(value: Any) -> datetime | None:
    try:
        found = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def _mark(value: str) -> str:
    """값이 바뀌었나만 가르는 표 — 앱의 비밀키로 만들어, 이 파일만으로는 값을 맞혀 볼 수
    없다."""
    key = get_settings().jwt_secret.encode()
    return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()[:16]


# --- 대상에 묻는다 -----------------------------------------------------------------------


def ask(server: str, token: str, probe: targets.Probe) -> dict[str, Any] | None:
    """대상 SP 가 말하는 이 토큰의 만료 — 모르면 None(연결 안 됨 · 이 경로가 없는 옛 SP ·
    목록에서 찾지 못함)."""
    status, body = probe(server, token, TOKENS_PATH)
    if status == 401:
        return {"rejected": True}
    if status != 200 or not isinstance(body, list):
        return None
    mine = [
        one
        for one in body
        if isinstance(one, dict)
        and one.get("prefix")
        and token.startswith(str(one["prefix"]))
        and not one.get("revoked_at")
    ]
    if not mine:
        return None
    best = max(mine, key=lambda one: len(str(one["prefix"])))
    return {"rejected": False, "expires_at": best.get("expires_at")}


def _ask_due(
    saved: dict[str, dict[str, Any]],
    catalog: list[Described],
    env: Mapping[str, str],
    now: datetime,
) -> dict[str, dict[str, Any]]:
    """차례가 된 대상 토큰만 묻는다 — 답을 못 들으면 지난 답을 그대로 둔다."""
    wanted: dict[str, tuple[str, str]] = {}
    for one in catalog:
        token = env.get(one.target_token_env, "")
        if one.draft or not one.target_server or not token:
            continue
        wanted[f"{one.target_token_env}|{one.target_server}"] = (one.target_server, token)
    # 지금 값에 대한 답만 잇는다 — 값이 바뀌었으면 처음부터 다시 묻는다.
    kept = {
        key: saved[key]
        for key, (_server, token) in wanted.items()
        if (saved.get(key) or {}).get("of") == _mark(token)
    }
    due = {
        key: pair
        for key, pair in wanted.items()
        if (at := _at((kept.get(key) or {}).get("checked_at"))) is None
        or now - at >= ASK_EVERY
    }
    if not due:
        return kept
    with ThreadPoolExecutor(max_workers=min(targets.WORKERS, len(due))) as pool:
        answers = list(
            pool.map(lambda pair: ask(pair[0], pair[1], services.probe_http), due.values())
        )
    for (key, (_server, token)), answer in zip(due.items(), answers, strict=True):
        before = kept.get(key) or {}
        if answer is None:
            answer = {k: v for k, v in before.items() if k in ("rejected", "expires_at")}
        elif answer.get("rejected"):
            answer["expires_at"] = before.get("expires_at")  # 언제 만료였는지는 남긴다
        kept[key] = {**answer, "of": _mark(token), "checked_at": now.isoformat()}
    return kept


# --- 무엇이 언제 만료되나 -----------------------------------------------------------------


def _jwt_expiry(value: str) -> datetime | None:
    if not value.startswith("eyJ") or value.count(".") != 2:
        return None
    try:
        claims = jwt.decode(value, options={"verify_signature": False})
        return datetime.fromtimestamp(float(claims["exp"]), tz=UTC)
    except (jwt.PyJWTError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def _entered_expiry(value: Any) -> datetime | None:
    """사람이 적은 날 — 그날까지는 쓸 수 있는 것으로 본다(서버의 현지 시각)."""
    try:
        day = date.fromisoformat(str(value))
    except ValueError:
        return None
    if day.year >= NEVER.year:
        return NEVER
    return datetime.combine(day + timedelta(days=1), time.min).astimezone()


def _ending(at: datetime | None) -> datetime | None:
    """끝나는 때 — 끝이 없다는 뜻의 날(`NEVER`, 비운 날짜인 1년 1월 1일)이면 None 이다."""
    return at if at is not None and 1 < at.year < NEVER.year else None


def _cert_expiry(name: str) -> datetime | None:
    """인증서 파일이 끝나는 날 — 없거나, 인증서가 아니면(SFTP 의 SSH 개인 키) None."""
    file = get_settings().relay_cert_path / Path(name).name
    try:
        return x509.load_pem_x509_certificate(file.read_bytes()).not_valid_after_utc
    except (OSError, ValueError):
        return None


def _cert_names(body: Any) -> Iterator[str]:
    if isinstance(body, dict):
        for key, value in body.items():
            if key == "cert" and isinstance(value, str) and value:
                yield value
            else:
                yield from _cert_names(value)
    elif isinstance(body, list):
        for one in body:
            yield from _cert_names(one)


def facts(db: Session, catalog: list[Described] | None = None) -> list[Fact]:
    """지금 아는 만료 전부 — 대상의 답은 타이머가 적어 둔 것을 읽는다(여기서 묻지 않는다)."""
    catalog = services.catalog(db) if catalog is None else catalog
    env = services.secrets_env()
    answers, entered = _load()["targets"], secrets.entered_expiry()
    found: list[Fact] = []
    for name, where in secrets.uses(db, catalog).items():
        value = env.get(name, "")
        if not value:
            continue
        used = sorted({one["pipeline"] for one in where if one["state"] == secrets.IN_USE})
        asked = [
            (key.split("|", 1)[1], one)
            for key, one in answers.items()
            if key.split("|", 1)[0] == name
            and one.get("of") == _mark(value)
            and "rejected" in one
        ]
        if asked:
            for server, one in asked:
                here = {c.slug for c in catalog if c.target_server == server and not c.draft}
                found.append(
                    Fact(
                        name=name,
                        basis=TARGET,
                        expires_at=_ending(_at(one.get("expires_at"))),
                        rejected=bool(one.get("rejected")),
                        server=server,
                        pipelines=[slug for slug in used if slug in here],
                    )
                )
            continue
        for basis, at in (
            (JWT, _jwt_expiry(value)),
            (ENTERED, _entered_expiry(entered.get(name))),
        ):
            if at is not None:
                found.append(
                    Fact(name=name, basis=basis, expires_at=_ending(at), pipelines=used)
                )
                break
    certs: dict[str, set[str]] = {}
    for one in catalog:
        if not one.draft:
            for name in _cert_names((one.body or {}).get("adapter")):
                certs.setdefault(name, set()).add(one.slug)
    for name, slugs in sorted(certs.items()):
        at = _cert_expiry(name)
        if at is not None:
            found.append(
                Fact(name=name, basis=CERT, expires_at=_ending(at), pipelines=sorted(slugs))
            )
    return found


def due(db: Session, catalog: list[Described] | None = None) -> list[Fact]:
    """만료됐거나 곧 만료되는 것 — 사용 중인 파이프라인이 쓰는 것만. 홈의 '확인 필요' 가 센다.
    알림을 끈 설치(`RELAY_EXPIRY_DAYS` 가 빈 값)에서는 세지 않는다."""
    if not get_settings().relay_expiry_notice:
        return []
    now = datetime.now(UTC)
    return [one for one in facts(db, catalog) if one.pipelines and one.stage(now)]


# --- 알린다 -----------------------------------------------------------------------------


def _step(fact: Fact, now: datetime, notice: tuple[int, ...]) -> int:
    """알림의 단계 — 클수록 급하다. 0 이면 아직이다. 만료와 거부는 같은 단계다: 만료된 토큰은
    다음 확인에서 거부된다."""
    if fact.rejected or (fact.expires_at is not None and now >= fact.expires_at):
        return len(notice) + 1
    if fact.expires_at is None:
        return 0
    left = fact.days_left(now) or 0
    return sum(1 for days in notice if left <= days)


def check(db: Session, now: datetime | None = None) -> list[str]:
    """타이머가 부른다 — 차례가 된 대상에 묻고, 새로 급해진 것을 알린다. 알린 이름을
    돌려준다. **부르는 쪽이 커밋한다.**"""
    notice = get_settings().relay_expiry_notice
    if not notice:
        return []
    # 이중화의 두 타이머 가운데 한 대만.
    if not db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"), {"k": LOCK}):
        return []
    moment = now or datetime.now(UTC)
    catalog = services.catalog(db)
    saved = _load()
    answers = _ask_due(saved["targets"], catalog, services.secrets_env(), moment)
    shared.write(FILE, {**saved, "targets": answers})
    told: dict[str, dict[str, Any]] = {}
    fresh: list[Fact] = []
    for one in facts(db, catalog):
        step = _step(one, moment, notice) if one.pipelines else 0
        if not step:
            continue
        ends = one.expires_at.isoformat() if one.expires_at else ""
        before = saved["told"].get(one.key) or {}
        same = before.get("for") == ends
        if not same or step > int(before.get("step") or 0):
            fresh.append(one)
        told[one.key] = {
            "for": ends,
            "step": max(step, int(before.get("step") or 0)) if same else step,
        }
    if told != saved["told"]:
        shared.write(FILE, {"targets": answers, "told": told})
    if fresh:
        _tell(db, fresh, moment)
    return [one.name for one in fresh]


def _when(fact: Fact, now: datetime) -> str:
    if fact.rejected:
        return "대상이 토큰을 거부함(만료 또는 폐기)"
    assert fact.expires_at is not None
    # 사람이 적은 날은 적은 그대로 — 이튿날 0시로 적으면 하루 뒤로 읽힌다.
    shown = f"{fact.last_day}"
    if fact.basis != ENTERED:
        shown = f"{fact.expires_at.astimezone():%Y-%m-%d %H:%M}"
    if now >= fact.expires_at:
        return f"{shown}에 만료됨"
    left = fact.days_left(now)
    return f"{shown} 만료({f'{left}일 남음' if left else '오늘'})"


def _tell(db: Session, fresh: list[Fact], now: datetime) -> None:
    urgent = sorted(fresh, key=lambda one: (one.expires_at or now, one.name))
    lines = []
    for one in urgent[:LISTED]:
        more = f" 외 {len(one.pipelines) - 1}개" if len(one.pipelines) > 1 else ""
        lines.append(f"- {one.name}: {_when(one, now)}. 사용처 {one.pipelines[0]}{more}")
    if len(urgent) > LISTED:
        lines.append(f"외 {len(urgent) - LISTED}건은 [인증 정보]에서 확인하세요.")
    over = [one for one in urgent if one.rejected or (one.expires_at or now) <= now]
    if len(urgent) == 1:
        only = urgent[0]
        what = "거부됨" if only.rejected else ("만료됨" if over else "만료 예정")
        title = f"인증 정보 {what} — {only.name}"
    else:
        title = f"인증 정보 만료 예정 · 만료 {len(urgent)}건"
    files = any(one.basis == CERT for one in urgent)
    how = "새 값을 발급받아 [중계] › [인증 정보]에서 변경하세요."
    if files:
        how = (
            "인증서는 서버의 인증서 폴더에서 파일을 교체하세요."
            if all(one.basis == CERT for one in urgent)
            else f"{how} 인증서는 서버의 인증서 폴더에서 파일을 교체하세요."
        )
    single = urgent[0] if len(urgent) == 1 and urgent[0].basis != CERT else None
    alerts.tell(
        db,
        kind=notifications.RELAY_CREDENTIAL_EXPIRING,
        title=title,
        body="\n".join([f"만료된 후에는 실행과 적용이 실패합니다. {how}", *lines])[
            : alerts.BODY_MAX
        ],
        link=f"/relay/secrets?name={single.name}" if single else "/relay/secrets",
    )
