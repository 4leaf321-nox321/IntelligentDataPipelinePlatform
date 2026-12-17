"""후속 수신처의 표시 이름 — 대상 SP 가 발급한 토큰의 이름 대신 지도 · 대상 목록에 보일 이름.

후속 수신처(대상 SP 코어 현황의 수신자)의 이름은 대상 SP 에서 토큰을 발급할 때
적은 용도다. 발급한 사람이 급히 적은 이름(`test` · `tok-1`)이 연결 지도에 그대로
나온다. 그런데 SP 에는 토큰 이름을 바꾸는 API 가 없고(발급 · 목록 · 폐기뿐,
2026-12-17 확인), 이름을 바꾸려고 다시 발급하면 받아 가는 쪽의 설정을 고쳐야 한다.
그래서 이 플랫폼에 **보이는 이름만** 따로 둔다 — 대상 SP 의 토큰은 그대로다.

- 키는 (대상 주소, 토큰 id) — 이름은 겹칠 수 있지만 id 는 SP 가 폐기할 때 쓰는
  번호라 바뀌지 않는다.
- 파일은 공용 중계 폴더의 `consumer-names.json` — 허용 주소 · 대상 상태와 같은
  자리라 이중화의 두 서버가 함께 본다.
- 비우면 토큰 이름으로 돌아간다. 바꾼 것은 감사에 남는다.
"""

from __future__ import annotations

import fcntl
import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import get_settings
from app.modules.accounts.models import User
from app.shared import audit
from app.shared.errors import AppError, NotFound, code

FILE = "consumer-names.json"
#: 표시 이름 하나의 길이 — SP 의 토큰 이름과 같은 상한.
MAX_NAME = 100
#: 표시 이름 전체의 상한 — 폐기된 토큰의 이름이 남아도 파일이 끝없이 늘지 않게.
MAX_NAMES = 2000


def path() -> Path:
    return get_settings().relay_work_dir.parent / FILE


def stored() -> dict[str, dict[str, str]]:
    """`{대상 주소: {토큰 id: 표시 이름}}` — 없거나 읽지 못하면 빈 것(토큰 이름이 보인다)."""
    try:
        body = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(body, dict):
        return {}
    return {
        str(server): {str(key): str(name) for key, name in names.items() if name}
        for server, names in body.items()
        if isinstance(names, dict)
    }


@contextmanager
def _locked() -> Iterator[None]:
    """이중화의 두 서버가 같은 중계 폴더를 쓴다 — 고치는 동안 잠근다."""
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target.with_name("consumer-names.lock"), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _token_name(server: str, token_id: str) -> str | None:
    """대상 상태에 저장된 그 토큰의 이름 — 대상 상태에 없는 토큰이면 None."""
    from app.modules.relay import targets

    for one in (targets.load().get(server) or {}).get("consumers") or []:
        if str(one.get("id") or "") == token_id:
            return str(one.get("name") or "")
    return None


def _clean_name(name: str) -> str:
    shown = name.strip()
    if len(shown) > MAX_NAME:
        raise AppError(code("RELAY", 52), f"표시 이름은 최대 {MAX_NAME}자입니다.", status=422)
    if any(ord(char) < 32 or ord(char) == 127 for char in shown):
        raise AppError(
            code("RELAY", 52),
            "표시 이름에는 줄바꿈이나 제어 문자를 입력할 수 없습니다.",
            status=422,
        )
    return shown


def put(db: Session, user: User, server: str, token_id: str, name: str) -> dict[str, Any]:
    """대상 `server` 의 토큰 `token_id` 에 표시 이름 `name` 을 붙인다 — 비우면 뗀다."""
    from app.modules.relay import services

    known = {one.target_server for one in services.catalog(db) if one.target_server}
    if server not in known:
        raise NotFound(code("RELAY", 51), f"등록된 대상이 아닙니다: {server}")
    try:
        token = str(uuid.UUID(token_id))
    except ValueError:
        raise AppError(
            code("RELAY", 52), f"토큰 id 형식이 아닙니다: {token_id[:64]}", status=422
        ) from None
    shown = _clean_name(name)
    token_name = _token_name(server, token)
    # 이름을 붙이는 것은 지금 그 대상의 후속 수신처인 토큰에만 — 떼는 것은 폐기된
    # 토큰에도 된다.
    if shown and token_name is None:
        raise NotFound(
            code("RELAY", 51),
            "대상의 후속 수신처에 없는 토큰입니다. 연결 지도에서 [대상 다시 조회]를 "
            "클릭한 뒤 다시 시도하세요.",
        )
    if shown == token_name:
        shown = ""  # 토큰 이름과 같으면 따로 둘 까닭이 없다
    with _locked():
        names = stored()
        before = names.get(server, {}).get(token, "")
        mine = names.setdefault(server, {})
        if shown:
            if not before and sum(len(one) for one in names.values()) >= MAX_NAMES:
                raise AppError(
                    code("RELAY", 52),
                    f"표시 이름은 최대 {MAX_NAMES}개입니다. 폐기된 토큰의 표시 이름을 먼저 "
                    "삭제하세요.",
                    status=422,
                )
            mine[token] = shown
        else:
            mine.pop(token, None)
        body = {key: value for key, value in names.items() if value}
        file = path()
        scratch = file.with_name(f".{file.name}.{os.getpid()}.tmp")
        scratch.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(scratch, file)
    if before != shown:
        audit.record(
            db,
            action="relay.consumer_name.set",
            actor=user,
            target_table="relay_consumer_names",
            target_id=uuid.UUID(token),
            target_label=f"후속 수신처 {token_name or token}",
            changes={"server": server, "before": before, "after": shown},
        )
        db.commit()
    return {"server": server, "token_id": token, "token_name": token_name or "", "name": shown}
