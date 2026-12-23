"""파이프라인 정의의 판 — 원천(어댑터) · 대상 · `source` · 일정을 **AI 가 MCP 로 짓는다.**

    종류   어댑터마다 적을 칸과 그 설명(`kinds`) — 코드의 설명을 그대로 읽어 준다.
    탐색   어댑터 설정으로 원천에 닿아(식별자 · 열을 아직 몰라도) 칸의 자리 · 보기 값 · 열
           제안을 받는다. 저장하지 않는다.
    초안   판 번호가 하나 는다. 켜진 판은 그대로다. 비밀을 적으면 거절한다.
    시험   그 판으로 원천을 **받아 보고**(전량 · 저장 안 함), 대상의 판 · 토큰 · 타입을 보고,
           레시피(고른 판 › 켜진 판 › 같은 slug 의 정의 파일)로 바꿔 본다 — **대상에 아무것도
           안 보낸다.**
    켜기   **사람이 정한다**(화면, 또는 대화에서 승인 — `approval`). 다음 실행부터 이 판이
           돈다 — 같은 slug 의 정의 파일을 이긴다. 다른 파이프라인이 이미 채우는 타입을 또
           채우게 되면 거절한다(`overlap`).
    종료   쓰던 판을 물리고 대신할 판을 두지 않는다 — 그 파이프라인은 멈춘다(`end`).

탐색 · 시험은 서버가 바깥에 닿는 일이라 울타리(`guard`)를 먼저 지난다.
"""

from __future__ import annotations

import ast
import inspect
import json
import textwrap
from dataclasses import MISSING, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.modules.accounts.models import User
from app.modules.relay import guard, overlap
from app.modules.relay.models import RelayDefinition
from app.shared import audit
from app.shared.errors import AppError, Conflict, Forbidden, NotFound, code
from relay_core import baseline
from relay_core.adapters.rest import Auth
from relay_core.definition import (
    ADAPTERS,
    SECRET_FIELDS,
    DefinitionError,
    build_adapter,
    check_adapter,
    check_body,
    env_names,
    server_key,
)
from relay_core.describe import Described, describe, describe_body, find
from relay_core.mirror import Mirror
from relay_core.schedule import ScheduleError, check
from relay_core.state import Workdir

#: 정의의 맨 위 칸 — 모르는 칸은 거절한다.
TOP_KEYS = {
    "format",
    "slug",
    "source",
    "system",
    "schedule",
    "reconcile",
    "auto_apply",
    "intake",
    "computed",
    "adapter",
    "target",
    "note",
}

#: 탐색 · 시험이 돌려줄 표본의 줄 수 · 글 길이 상한 — MCP 응답이 끝없이 커지지 않게.
SAMPLE_MAX = 50
TEXT_MAX = 300


def _invalid(message: str) -> AppError:
    return AppError(code("RELAY", 9), message, status=422)


# --- 판 ---------------------------------------------------------------------------------


def versions(db: Session, slug: str) -> list[RelayDefinition]:
    return list(
        db.scalars(
            select(RelayDefinition)
            .where(RelayDefinition.pipeline_slug == slug)
            .order_by(RelayDefinition.version.desc())
        )
    )


def get(db: Session, slug: str, version: int) -> RelayDefinition:
    row = db.scalar(
        select(RelayDefinition).where(
            RelayDefinition.pipeline_slug == slug, RelayDefinition.version == version
        )
    )
    if row is None:
        raise NotFound(
            code("RELAY", 16), f"{slug}에 해당 정의 버전이 없습니다(버전 {version})."
        )
    return row


def active(db: Session, slug: str) -> RelayDefinition | None:
    return db.scalar(
        select(RelayDefinition).where(
            RelayDefinition.pipeline_slug == slug, RelayDefinition.status == "active"
        )
    )


#: 지도에 설 판을 고르는 차례 — 앞의 것이 이긴다.
_STANDS = ("active", "retired", "draft")


def current(db: Session) -> dict[str, RelayDefinition]:
    """slug 마다 지도에 설 판 — 켜진 판, 없으면 **마지막으로 쓰던 판**(사용을 종료한
    파이프라인 — 그 뒤에 지은 초안이 있어도 종료된 것이다), 그것도 없으면 가장 새 초안(켜진 적
    없는 새 파이프라인)."""
    out: dict[str, RelayDefinition] = {}
    rows = db.scalars(
        # 상태마다 하나씩만 — 지난 판은 파이프라인마다 수십 개가 쌓인다.
        select(RelayDefinition)
        .distinct(RelayDefinition.pipeline_slug, RelayDefinition.status)
        .where(RelayDefinition.status.in_(_STANDS))
        .order_by(
            RelayDefinition.pipeline_slug,
            RelayDefinition.status,
            RelayDefinition.activated_at.desc().nulls_last(),
            RelayDefinition.version.desc(),
        )
    )
    for row in rows:
        held = out.get(row.pipeline_slug)
        if held is None or _STANDS.index(row.status) < _STANDS.index(held.status):
            out[row.pipeline_slug] = row
    return out


def describe_row(row: RelayDefinition, file: Described | None) -> Described:
    """판 하나를 비밀 없이 — 레시피는 같은 slug 의 정의 파일 것을 빌린다(있으면). 켜진 레시피
    판은 `services.catalog` 가 그 위에 얹는다."""
    label = {
        "active": f"버전 {row.version}",
        "retired": f"버전 {row.version}(사용 종료)",
    }.get(row.status, f"초안 {row.version}")
    found = describe_body(
        dict(row.body), path=Path(f"<정의 버전:{row.pipeline_slug}>"), base=None, origin=label
    )
    found.slug = row.pipeline_slug
    found.draft = row.status != "active"
    found.ended = row.status == "retired"
    if file is not None and file.recipe is not None:
        from app.modules.relay import recipes

        found.recipe = file.recipe
        try:
            body = json.loads(file.recipe.read_text(encoding="utf-8"))
        except (OSError, ValueError) as failure:
            found.problems.append(f"레시피를 읽을 수 없습니다: {failure}")
        else:
            recipes.with_recipe(found, body, "파일")
    return found


# --- 종류 · 탐색 -----------------------------------------------------------------------------


def _field_docs(shape: type[Any]) -> dict[str, str]:
    """데이터클래스 칸 아래의 설명 글(`\"\"\"…\"\"\"`) — 코드의 설명이 곧 안내다."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(shape)))
    except (OSError, TypeError, SyntaxError):
        return {}
    out: dict[str, str] = {}
    body = tree.body[0].body if tree.body and isinstance(tree.body[0], ast.ClassDef) else []
    for one, after in zip(body, [*body[1:], None], strict=True):
        if (
            isinstance(one, ast.AnnAssign)
            and isinstance(one.target, ast.Name)
            and isinstance(after, ast.Expr)
            and isinstance(after.value, ast.Constant)
            and isinstance(after.value.value, str)
        ):
            out[one.target.id] = " ".join(after.value.value.split())
    return out


def _fields_of(shape: type[Any], need: tuple[str, ...]) -> list[dict[str, Any]]:
    docs = _field_docs(shape)
    out: list[dict[str, Any]] = []
    for one in fields(shape):
        if one.name in SECRET_FIELDS:
            continue
        default: Any = None
        if one.default is not MISSING:
            default = one.default
        elif one.default_factory is not MISSING:
            made = one.default_factory()
            default = {} if isinstance(made, Auth) else made
        out.append(
            {
                "name": one.name,
                "type": str(one.type),
                "required": one.name in need,
                "default": default
                if isinstance(default, (str, int, float, bool, dict, list)) or default is None
                else str(default),
                "doc": docs.get(one.name, ""),
            }
        )
    return out


def kinds() -> dict[str, Any]:
    """어댑터 종류마다 — 설명 · 꼭 적을 칸 · 모든 칸(기본값 · 설명). 비밀 칸은 없다."""
    out: list[dict[str, Any]] = []
    for kind, (shape, _adapter, need) in ADAPTERS.items():
        module = inspect.getmodule(shape)
        doc = inspect.cleandoc((module.__doc__ if module else "") or "")
        out.append(
            {
                "kind": kind,
                "doc": doc,
                "required": list(need),
                "fields": _fields_of(shape, need),
            }
        )
    # 비밀의 값을 담는 칸(`token` · `cert_password`)은 정의에 없다 — 이름의 칸(`*_env`)만.
    auth = [
        one for one in _fields_of(Auth, ()) if one["name"] not in ("token", "cert_password")
    ]
    for name, doc in (
        (
            "token_env",
            "인증 정보(토큰, 비밀번호)를 담은 환경 변수 이름. 값은 정의에 입력하지 않음.",
        ),
        (
            "cert_password_env",
            "클라이언트 인증서의 키 암호를 담은 환경 변수 이름(암호가 있을 때만 입력).",
        ),
    ):
        auth.append(
            {"name": name, "type": "str", "required": False, "default": "", "doc": doc}
        )
    return {"kinds": out, "auth": auth, "secret_fields": sorted(SECRET_FIELDS)}


def _trim(value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return value if len(value) <= TEXT_MAX else value[:TEXT_MAX] + "…"
    if isinstance(value, list):
        return [_trim(one, depth + 1) for one in value[:200]]
    if isinstance(value, dict):
        return {str(k): _trim(v, depth + 1) for k, v in list(value.items())[:500]}
    return value


def _fence(db: Session) -> guard.Fence:
    from app.modules.relay import services

    return guard.fence(services.catalog(db))


#: 견본 행의 상한 — 시험은 요청 안에서 돈다.
SAMPLE_ROWS_MAX = 1000


def trial_inbox(slug: str) -> Path:
    """보내 주는 원천의 **시험 수신함** — 원천이 `?trial=1` 로 보낸 것. 실행은 읽지 않는다
    (정의 시험 · 탐색만 — 받을 함 `inbox/` 가 비었을 때)."""
    return get_settings().relay_work_dir / slug / "trial-inbox"


def _push_inbox(slug: str) -> tuple[Path, str]:
    """시험이 읽을 받을 함 — 진짜 받을 함에 묶음이 있으면 그것, 없으면 시험 수신함."""
    from relay_core.adapters.push import SUFFIX

    real = get_settings().relay_work_dir / slug / "inbox"
    if real.is_dir() and any(one.name.endswith(SUFFIX) for one in real.iterdir()):
        return real, "수신함"
    trial = trial_inbox(slug)
    if trial.is_dir() and any(one.name.endswith(SUFFIX) for one in trial.iterdir()):
        return trial, "테스트 수신함(?trial=1로 수신한 데이터, 실행에는 사용하지 않음)"
    return real, "수신함"


def sample_records(spec: dict[str, Any], items: list[Any]) -> list[Any]:
    """견본 행 → 미러의 행 — 원천이 보내거나 돌려주는 **항목의 모양**(JSON 객체)으로 받아
    정의의 식별자 · 열 · 삭제 표시 · 펴기로 편다(진짜 받기와 같은 길, `records_of`)."""
    from relay_core.adapters.rest import SourceError, check_shape, records_of

    if len(items) > SAMPLE_ROWS_MAX:
        raise _invalid(f"샘플 데이터는 최대 {SAMPLE_ROWS_MAX}행입니다(입력 {len(items)}행).")
    kind = str(spec.get("kind") or "rest")
    if kind == "xml":
        raise _invalid(
            "XML 원천은 샘플 데이터로 테스트할 수 없습니다. 원천에서 수신해 테스트하세요."
        )
    columns = spec.get("columns")
    if columns in (None, "*", {}):
        first = next((one for one in items if isinstance(one, dict)), {})
        columns = {str(k): str(k) for k, v in first.items() if not isinstance(v, dict | list)}
    try:
        check_shape(spec.get("key") or "", str(spec.get("explode") or ""))
        out: list[Any] = []
        for item in items:
            out += records_of(
                item,
                key=spec.get("key") or "",
                columns=dict(columns),
                deleted=spec.get("deleted"),
                updated_at=spec.get("updated_at"),
                explode=str(spec.get("explode") or ""),
            )
    except SourceError as failure:
        raise _invalid(f"샘플 데이터를 행으로 변환할 수 없습니다: {failure}") from failure
    return out


def discover(
    db: Session,
    spec: dict[str, Any],
    *,
    slug: str = "",
    sample_rows: list[Any] | None = None,
) -> dict[str, Any]:
    """어댑터 설정으로 원천에 닿아 본다 — 저장하지 않는다. 식별자 · 열은 비워도 된다.
    `sample_rows` 면 원천에 닿지 않고 그 항목들로 칸 · 열 · 단서를 고른다. 보내 주는 원천은
    `slug` 의 받을 함(없으면 시험 수신함)을 읽는다."""
    from app.modules.relay import services
    from relay_core.adapters.explore import suggest

    if sample_rows is not None:
        if not isinstance(spec, dict):
            raise _invalid("adapter는 JSON 객체여야 합니다.")
        guard.check_no_secrets(spec, "adapter")
        kind = str(spec.get("kind") or "rest")
        items = [one for one in sample_rows[:SAMPLE_ROWS_MAX] if isinstance(one, dict)]
        found = suggest(items)
        return {
            "kind": kind,
            "ok": True,
            "probe": f"샘플 데이터 {len(items)}건(원천에서 수신하지 않음)",
            "sample_rows": True,
            "found": _trim(found),
        }

    if not isinstance(spec, dict):
        raise _invalid("adapter는 JSON 객체여야 합니다.")
    guard.check_no_secrets(spec, "adapter")
    try:
        kind, checked = check_adapter(spec, partial=True)
    except DefinitionError as failure:
        raise _invalid(str(failure)) from failure
    guard.check_env(spec)
    guard.check_source(kind, checked, _fence(db))
    inbox, where = _push_inbox(slug) if kind == "push" and slug else (None, "")
    try:
        adapter = build_adapter(
            spec,
            services.secrets_env(),
            partial=True,
            file_roots=get_settings().relay_file_root_paths,
            cert_root=get_settings().relay_cert_path,
            inbox=inbox,
        )
    except DefinitionError as failure:
        raise _invalid(str(failure)) from failure
    out: dict[str, Any] = {"kind": kind, "ok": True, "probe": ""}
    if where:
        out["inbox"] = where
    if checked.get("key"):
        try:
            out["probe"] = adapter.probe()
        except Exception as failure:  # 원천이 무엇을 던지든 AI 에게 까닭을 보인다
            out["probe_error"] = str(failure)
    try:
        out["found"] = _trim(adapter.discover())
    except Exception as failure:
        out.update(ok=False, error=str(failure))
    hidden: dict[str, Any] = guard.hide_secrets(out, _known_secrets(spec))
    return hidden


def _known_secrets(body: Any) -> list[str | None]:
    """정의가 푸는 비밀의 값 — 원천이 되돌려 찍었으면 AI 에게 가기 전에 가린다."""
    from app.modules.relay import services

    env = services.secrets_env()
    return [env.get(name) for name in env_names(body)]


def source_spec(db: Session, url: str, auth: dict[str, Any] | None) -> dict[str, Any]:
    """원천의 **API 지침서**(OpenAPI · Swagger · OData `$metadata` · WSDL)를 받아 추린다 —
    저장하지 않는다. 주소 · 비밀은 원천과 같은 울타리(`guard.check_source`)를 지난다."""
    from app.modules.relay import services
    from relay_core.adapters import spec as reader
    from relay_core.adapters.rest import SourceError
    from relay_core.definition import build_auth

    given = dict(auth or {})
    guard.check_no_secrets(given, "auth")
    shaped = {"base_url": url, "path": "", "auth": given}
    guard.check_env(shaped)
    guard.check_source("rest", shaped, _fence(db))
    try:
        built = build_auth(given, services.secrets_env(), get_settings().relay_cert_path)
    except DefinitionError as failure:
        raise _invalid(str(failure)) from failure
    try:
        raw, kind = reader.fetch(url, built)
    except SourceError as failure:
        return {"ok": False, "url": url, "error": str(failure)}
    return {"ok": True, "url": url, **reader.summarize(raw, kind, url)}


# --- 초안 · 켜기 -----------------------------------------------------------------------------


def _check(db: Session, slug: str, body: Any) -> tuple[dict[str, Any], list[str]]:
    """저장 전에 — 거절할 것은 예외로, 알아 둘 것은 `problems` 로."""
    from app.modules.relay import services

    if not isinstance(body, dict):
        raise _invalid("정의는 JSON 객체여야 합니다.")
    body = dict(body)
    problems: list[str] = []
    if "recipe" in body:
        body.pop("recipe")
        problems.append(
            "recipe 항목은 제외했습니다. DB의 정의는 레시피 버전을 사용합니다(사용 중인 "
            "버전이 없으면 같은 slug의 정의 파일 레시피)."
        )
    unknown = sorted(set(body) - TOP_KEYS)
    if unknown:
        raise _invalid(
            f"알 수 없는 항목입니다: {', '.join(unknown)} "
            f"(허용 항목: {', '.join(sorted(TOP_KEYS))})"
        )
    guard.check_no_secrets(body)
    try:
        got_slug, source = check_body(body)
        check(body.get("schedule"))
    except (DefinitionError, ScheduleError) as failure:
        raise _invalid(str(failure)) from failure
    if got_slug != slug:
        raise _invalid(f"정의의 slug({got_slug})가 주소의 slug({slug})와 일치하지 않습니다.")
    guard.check_env(body)

    kind, spec = check_adapter(dict(body["adapter"]))
    fenced = _fence(db)
    try:
        guard.check_source(kind, spec, fenced)
    except AppError as failure:
        problems.append(
            f"원천: {failure.message.rstrip('.')}. 테스트와 실행 전에 해결해야 합니다."
        )
    try:
        guard.check_target(dict(body["target"]), fenced)
    except AppError as failure:
        problems.append(f"대상: {failure.message.rstrip('.')}. 테스트 전에 해결해야 합니다.")

    running = [one for one in services.catalog(db) if not one.draft]
    for one in (other for other in running if other.slug == slug):
        if one.source and one.source != source:
            problems.append(
                f"source가 현재 사용 중인 정의({one.origin})의 {one.source!r}와 다릅니다. "
                "대상 타입의 잠금(managed_by)과 일치하지 않아 적재가 거부됩니다."
            )
    targets = {one.target_server for one in running}
    server = str(dict(body["target"]).get("server") or "").rstrip("/")
    if targets and server not in targets:
        problems.append(
            f"대상 {server}는 현재 사용 중인 정의의 대상이 아닙니다. 등록된 SP 인스턴스인지 "
            "확인하세요."
        )
    return body, problems


def save_draft(
    db: Session, user: User, request: Request, slug: str, body: Any, note: str
) -> tuple[RelayDefinition, list[str]]:
    cleaned, problems = _check(db, slug, body)
    latest = db.scalar(
        select(func.max(RelayDefinition.version)).where(RelayDefinition.pipeline_slug == slug)
    )
    via_token = getattr(request.state, "token_scopes", None) is not None
    row = RelayDefinition(
        pipeline_slug=slug,
        version=int(latest or 0) + 1,
        status="draft",
        body=cleaned,
        note=note.strip(),
        client=request.headers.get("X-Client") or ("토큰" if via_token else "화면"),
        created_by_id=user.id,
    )
    db.add(row)
    db.flush()
    audit.record(
        db,
        action="relay.definition.draft",
        actor=user,
        target_table="relay_definitions",
        target_id=row.id,
        target_label=f"{slug} 정의 버전 {row.version}",
        changes={"note": row.note, "client": row.client},
    )
    db.commit()
    db.refresh(row)
    found = describe_row(row, None)
    return row, problems + [one for one in found.problems if one not in problems]


def _fenced_for_token(
    db: Session, kind: str, spec: dict[str, Any], target: dict[str, Any]
) -> None:
    """대화에서 승인한 **버전의 사용**도 울타리 안이어야 한다 — 초안 저장은 울타리 밖의
    주소 · 다른 곳에 묶인 인증 정보를 「문제」 로만 적는다. 사용하면 그 주소가 울타리에 들고
    인증 정보가 거기로 실려 가는데, 사람이 승인한 것은 「버전 N 사용」 이지 새 주소가
    아니었다(2026-11-27 점검 — 대상 SP 의 토큰 이름을 다른 호스트의 원천에 적은 초안을
    토큰이 사용할 수 있었다).
    화면의 사람은 그대로 사용한다(주소를 보고 정한다)."""
    fenced = _fence(db)
    try:
        guard.check_source(kind, spec, fenced)
        guard.check_target(target, fenced)
    except AppError as refused:
        raise Forbidden(
            refused.code,
            f"{refused.message} 이 버전은 토큰(MCP)으로 사용할 수 없습니다. 허용 주소를 먼저 "
            "추가하거나 화면에서 사용하세요.",
        ) from None


def activate(
    db: Session,
    user: User,
    request: Request,
    slug: str,
    version: int,
    *,
    approval: str | None = None,
) -> RelayDefinition:
    """화면의 사람이나, 대화에서 승인받은 토큰(`approval.py` — `relay:approve`)만 사용한다."""
    from app.modules.relay import approval as approving

    approved = approving.check(
        request, user, what="정의 버전의 사용", refused=14, approval=approval
    )
    overlap.lock(db)  # 레시피 · 다른 파이프라인을 읽기 전에
    row = get(db, slug, version)
    if row.status == "active":
        return row
    if row.status == "discarded":
        raise Conflict(code("RELAY", 17), f"폐기한 초안은 사용할 수 없습니다(버전 {version}).")
    try:
        check_body(row.body)
    except DefinitionError as failure:
        raise _invalid(str(failure)) from failure
    guard.check_env(row.body)
    kind, spec = check_adapter(dict(row.body["adapter"]))
    if kind == "file" and not guard.source_url(kind, spec):
        guard.check_source(kind, spec, guard.Fence())  # 파일 폴더는 켜는 사람도 못 넘는다
    if approved.via_token:
        _fenced_for_token(db, kind, spec, dict(row.body["target"]))
    recipe, _label = _recipe_for(db, slug, None)
    server = str(dict(row.body["target"]).get("server") or "").rstrip("/")
    overlap.check(db, slug, server, overlap.types_of(recipe))
    before = active(db, slug)
    db.execute(
        update(RelayDefinition)
        .where(RelayDefinition.pipeline_slug == slug, RelayDefinition.status == "active")
        .values(status="retired")
    )
    row.status = "active"
    row.activated_by_id = user.id
    row.activated_at = datetime.now(UTC)
    audit.record(
        db,
        action="relay.definition.activate",
        actor=user,
        target_table="relay_definitions",
        target_id=row.id,
        target_label=f"{slug} 정의 버전 {row.version}",
        changes={"was": before.version if before else None},
    )
    approving.record(
        db, user, approved, action="definition.activate", target=slug, version=row.version
    )
    db.commit()
    db.refresh(row)
    return row


def end(
    db: Session,
    user: User,
    request: Request,
    slug: str,
    version: int,
    *,
    approval: str | None = None,
) -> RelayDefinition:
    """**사용 종료** — 사용 중인 버전을 물리고 대신할 버전을 두지 않는다. 그 파이프라인은 실행
    · 대조 · 푸시 수신을 멈춘다(같은 slug 의 정의 파일이 있어도 그것이 대신 돌지 않는다 —
    `current`). 작업 폴더 · 대상에 보낸 것 · 대기 계획은 그대로라, 버전을 다시 사용하면 이어서
    돈다.

    전에는 물릴 길이 없었다 — 파이프라인을 새것으로 바꾸려면 옛 레시피에서 타입을 빼야 했고,
    그러면 다음 계획이 대상의 객체를 모두 사용 중지로 보낸다(2026-12-23)."""
    from app.modules.relay import approval as approving
    from app.modules.relay import services

    approved = approving.check(
        request, user, what="파이프라인의 사용 종료", refused=54, approval=approval
    )
    row = get(db, slug, version)
    if row.status != "active":
        raise Conflict(
            code("RELAY", 17),
            f"사용 중인 버전만 사용을 종료할 수 있습니다. 정의 버전 {version}은 사용 중이 "
            "아닙니다.",
        )
    # 타이머가 차례가 된 실행을 넣는 것과 엇갈리지 않게 — 넣은 것을 여기서 보거나, 여기서
    # 끝낸 것을 타이머가 본다.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": services.DUE_LOCK})
    if services.busy(db, slug):
        # 도는 작업은 정의를 이미 읽어 끝까지 간다 — 종료했다고 한 뒤에 대상에 들어가면 안
        # 된다.
        raise Conflict(
            code("RELAY", 43),
            f"{slug}의 작업이 대기 중이거나 실행 중입니다. 작업이 끝난 후 사용을 종료하세요.",
        )
    row.status = "retired"
    audit.record(
        db,
        action="relay.definition.end",
        actor=user,
        target_table="relay_definitions",
        target_id=row.id,
        target_label=f"{slug} 정의 버전 {row.version}",
    )
    approving.record(
        db, user, approved, action="definition.end", target=slug, version=row.version
    )
    db.commit()
    db.refresh(row)
    return row


# --- 시험 ----------------------------------------------------------------------------------


def _target_check(
    target: dict[str, Any], env: Any, wanted: list[str], relations: list[str] | None = None
) -> dict[str, Any]:
    from app.modules.relay import services

    server = str(target.get("server") or "").rstrip("/")
    out: dict[str, Any] = {"server": server, "reachable": False}
    status_code, health = services.probe_http(server, "", "/api/health")
    if status_code != 200 or not isinstance(health, dict):
        out["error"] = f"대상에 연결할 수 없습니다({status_code or '응답 없음'})."
        return out
    out.update(reachable=True, slug=health.get("slug"), version=health.get("version"))
    name = str(target.get("token_env") or "")
    token = env.get(name, "")
    if not token:
        out["token"] = (
            f"인증 정보 미입력: {name}. 대상 토큰을 [중계 › 인증 정보] 화면에서 입력하거나 "
            "서버 설정(.env)에 추가하세요."
        )
        return out
    status_code, schema = services.probe_http(server, token, "/api/ontology/schema")
    if status_code != 200 or not isinstance(schema, dict):
        out["token"] = (
            f"토큰으로 대상의 정의를 조회할 수 없습니다({status_code or '응답 없음'})."
        )
        return out
    have = {str(one.get("slug")): one for one in schema.get("types") or []}
    out["token"] = "정상"
    out["types_present"] = [one for one in wanted if one in have]
    out["types_missing"] = [one for one in wanted if one not in have]
    out["managed_by"] = {one: have[one].get("managed_by") for one in out["types_present"]}
    kinds = {
        str(one.get("slug")): one
        for one in schema.get("relation_types") or []
        if isinstance(one, dict)
    }
    wanted_kinds = list(dict.fromkeys(relations or []))
    out["relations_present"] = [one for one in wanted_kinds if one in kinds]
    out["relations_missing"] = [one for one in wanted_kinds if one not in kinds]
    if out["relations_present"]:
        out["relation_managed_by"] = {
            one: kinds[one].get("managed_by") for one in out["relations_present"]
        }
    return out


def _relation_drafts(
    recipe: dict[str, Any],
    missing: list[str],
    seen: dict[str, Any] | None,
    system: str,
) -> dict[str, Any] | None:
    """대상에 없는 관계 종류의 초안 — `type_plan` 에 그대로 싣는 `{"relation_types": […]}` 와
    관계 종류마다 표본의 모양 · 볼 것. 시험의 변환 결과(`seen`)가 있으면 모양까지."""
    from relay_core.typedraft import relation_draft

    if not missing:
        return None
    drafts: list[dict[str, Any]] = []
    notes: dict[str, Any] = {}
    for one in recipe.get("relations") or []:
        slug = str(one.get("relation") or "")
        if slug not in missing or slug in notes:
            continue
        got = (seen or {}).get(slug)
        try:
            made = relation_draft(
                recipe,
                one,
                pairs=got["pairs"] if got else ([] if seen is not None else None),
                properties=got["properties"] if got else None,
                system=system,
            )
        except ValueError as failure:
            notes[slug] = {"error": str(failure)}
            continue
        drafts.append(made["relation_type"])
        notes[slug] = {"observed": made["observed"], "check": made["check"]}
    return {
        "relation_types": drafts,
        "by_relation": notes,
        "next": "대상에 없는 관계 종류의 초안입니다. by_relation의 check를 확인해 이름 · 개수 "
        '제약을 정한 후 type_plan(slug, {"relation_types": …})로 대상에 계획을 생성하세요. '
        "관계 종류는 원천 이름으로 잠깁니다.",
    }


def _recipe_for(
    db: Session, slug: str, recipe_version: int | None
) -> tuple[dict[str, Any] | None, str]:
    from app.modules.relay import recipes

    if recipe_version is not None:
        return recipes.get(db, slug, recipe_version).body, f"레시피 버전 {recipe_version}"
    row = recipes.active(db, slug)
    if row is not None:
        return row.body, f"사용 중인 레시피 버전 {row.version}"
    root = get_settings().relay_pipelines_dir
    for path in find(root) if root.is_dir() else []:
        one = describe(path)
        if one.slug == slug and one.recipe is not None:
            try:
                found = json.loads(one.recipe.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None, "정의 파일의 레시피(읽을 수 없음)"
            return found, "정의 파일의 레시피"
    return None, ""


def trial(
    db: Session,
    slug: str,
    version: int,
    *,
    recipe_version: int | None = None,
    limit: int = 10,
    sample_rows: list[Any] | None = None,
) -> dict[str, Any]:
    """그 판으로 원천을 받아 보고 · 대상을 보고 · 레시피로 바꿔 본다 — **아무것도 안
    보낸다.** `sample_rows` 면 원천에서 받지 않고 그 견본 행으로(보내 주는 원천을 사용하기
    전에 끝까지 시험할 때). 보내 주는 원천은 받을 함이 비었으면 시험 수신함을 읽는다.

    결과의 보기 값은 탐색처럼 비밀을 가린다(`guard.hide_secrets`) — `columns: "*"` 면 원천의
    칸이 다 실린다."""
    found = _trial(
        db,
        slug,
        version,
        recipe_version=recipe_version,
        limit=limit,
        sample_rows=sample_rows,
    )
    known = _known_secrets(get(db, slug, version).body)
    # 원천의 값이 실리는 곳만 — 대상 점검(`target.token` 「정상」 …)은 우리가 쓴 말이다.
    for part in ("source", "intake", "recipe"):
        if part in found:
            found[part] = guard.hide_secrets(found[part], known)
    target = found.get("target")
    if isinstance(target, dict) and "relation_drafts" in target:
        target["relation_drafts"] = guard.hide_secrets(target["relation_drafts"], known)
    return found


def _trial(
    db: Session,
    slug: str,
    version: int,
    *,
    recipe_version: int | None,
    limit: int,
    sample_rows: list[Any] | None,
) -> dict[str, Any]:
    from app.modules.relay import recipes, services
    from relay_core.adapters.base import Fetched

    row = get(db, slug, version)
    body = dict(row.body)
    try:
        check_body(body)
    except DefinitionError as failure:
        raise _invalid(str(failure)) from failure
    guard.check_env(body)
    kind, spec = check_adapter(dict(body["adapter"]))
    fenced = _fence(db)
    guard.check_source(kind, spec, fenced)
    guard.check_target(dict(body["target"]), fenced)
    env = services.secrets_env()
    described = describe_row(row, None)
    out: dict[str, Any] = {"version": version, "problems": list(described.problems)}

    recipe_body, recipe_label = _recipe_for(db, slug, recipe_version)
    wanted = overlap.types_of(recipe_body)
    wanted_relations = [
        str(one["relation"])
        for one in (recipe_body or {}).get("relations") or []
        if isinstance(one, dict) and one.get("relation")
    ]
    out["target"] = _target_check(dict(body["target"]), env, wanted, wanted_relations)
    system = str(body.get("system") or body.get("source") or "")
    drafts = _relation_drafts(
        recipe_body or {}, out["target"].get("relations_missing") or [], None, system
    )
    if drafts:
        out["target"]["relation_drafts"] = drafts
    server = str(dict(body["target"]).get("server") or "").rstrip("/")
    was = services.read_state(slug) or {}
    if baseline.moved(was, server) and (was.get("applied_run") or was.get("pending")):
        out["problems"].append(
            f"이 버전은 대상을 변경합니다({was['server']} → {server_key(server)}). 사용한 후 "
            "첫 실행은 전체를 새 대상에 전송하며, 이전 대상에 전송한 데이터는 그대로 "
            "남습니다. 이전 대상의 데이터를 정리하려면 이 버전을 사용하기 전에 [회수]하세요."
        )
    # 겹치는 버전의 사용은 거부된다(`overlap.check`) — 시험에서 먼저 말한다.
    out["problems"] += [
        f"{one.sentence()} {one.remedy()}"
        for one in overlap.others(slug, server, wanted, services.catalog(db))
    ]

    cap = get_settings().relay_trial_rows
    inbox, where = _push_inbox(slug) if kind == "push" else (None, "")
    if sample_rows is not None:
        # 원천에 닿지 않는다 — 비밀 · 받을 함 없이 견본으로 끝까지(정의의 모양은 위에서 봤다).
        records = sample_records(dict(body["adapter"]), list(sample_rows))
        fetched = Fetched(records=records, complete=True, full=False)
        probe = f"샘플 데이터 {len(sample_rows)}건(원천에서 수신하지 않음)"
    else:
        try:
            adapter = build_adapter(
                dict(body["adapter"]),
                env,
                file_roots=get_settings().relay_file_root_paths,
                cert_root=get_settings().relay_cert_path,
                inbox=inbox,
            )
            probe = adapter.probe()
            fetched = adapter.fetch(None, limit=cap or None)
        except Exception as failure:  # 원천이 무엇을 던지든 까닭을 보인다
            out["source"] = {"ok": False, "error": str(failure)}
            return out
    seen: dict[str, None] = {}
    filled: set[str] = set()
    for one in fetched.records:
        for column, value in one.values.items():
            seen.setdefault(column, None)
            if str(value).strip():
                filled.add(column)
    declared = list(described.columns) if not described.columns_all else list(seen)
    out["source"] = {
        "ok": True,
        "probe": probe,
        "rows": len(fetched.records),
        "deleted": sum(1 for one in fetched.records if one.deleted),
        "complete": fetched.complete,
        # 상한에 닿아 멈춘 것만 — 어댑터는 상한일 때만 덜 받고 돌아온다(그 밖은 예외)
        "capped": cap
        if cap and not fetched.complete and len(fetched.records) >= cap
        else None,
        "watermark": fetched.watermark,
        "columns": list(seen),
        "always_empty": [one for one in declared if one not in filled],
        "sample": [
            _trim({"key": one.key, **dict(one.values)})
            for one in fetched.records[: max(0, min(limit, SAMPLE_MAX))]
        ],
    }
    if where:
        out["source"]["inbox"] = where
    if sample_rows is not None:
        out["source"]["sample_rows"] = True
        out["intake"] = {
            "note": "샘플 데이터이므로 수신 검증(대량 삭제, 빈 필드)을 수행하지 않았습니다."
        }
    else:
        out["intake"] = _intake_preview(body, slug, fetched)
    if not fetched.records and recipe_body is not None:
        out["recipe"] = {"used": recipe_label, "rows": {}, "note": recipes.EMPTY_NOTE}
        return out
    if recipe_body is None:
        out["recipe"] = {
            "note": "레시피가 아직 없습니다. recipe_draft_save로 작성한 후 recipe_version을 "
            "지정해 다시 테스트하세요."
        }
        return out
    mirror = Mirror()
    mirror.apply(fetched)
    work = Workdir(get_settings().relay_work_dir, slug)
    out["recipe"] = {
        "used": recipe_label,
        "problems": recipes.review(described, recipe_body),
        **recipes.dry_run(
            mirror,
            recipe_body,
            work,
            described.source,
            # 견본 행은 원천의 전부가 아니다 — 견주면 나머지가 다 지움(무덤)으로 보인다.
            compare=fetched.complete and sample_rows is None,
            # 울타리(`guard.check_target`)를 지난 대상 — 참조 대조가 그 식별자를 읽는다.
            target=(server, env.get(str(dict(body["target"]).get("token_env") or ""), "")),
            computed=dict(body.get("computed") or {}),
            others=overlap.elsewhere(db, slug, server, wanted),
        ),
    }
    seen = out["recipe"].pop("_relations_seen", None)
    if drafts and seen is not None:
        # 시험이 변환한 관계로 다시 — 관계 속성의 데이터 타입과 표본의 모양까지.
        out["target"]["relation_drafts"] = _relation_drafts(
            recipe_body, out["target"]["relations_missing"], seen, system
        )
    return out


#: 시험에서 받기 점검을 미리 볼 미러의 상한 — 미러를 한 번 다 읽으므로(요청 안이다).
PREVIEW_MIRROR_MAX = 500_000


def _intake_preview(body: dict[str, Any], slug: str, fetched: Any) -> dict[str, Any]:
    """**이 정의로 받으면** 받기 점검에 걸리나 — 시험이 받은 행을 지금 미러와 견준다(쓰지
    않는다). 칸 이름을 바꾼 정의 판을 사용하기 전에 「빈 칸으로 멈출 것」 을 알게. 앞부분만
    받은 시험이라 안 온 것(부재)은 삭제로 보지 않는다 — 삭제 표시만 센다."""
    from relay_core import intake
    from relay_core.mirror import Merge

    root = get_settings().relay_work_dir / slug
    if not (root / "mirror.json").is_file():
        return {
            "checked": False,
            "note": "아직 미러가 없어 수신 검증은 첫 실행부터 적용됩니다.",
        }
    work = Workdir(get_settings().relay_work_dir, slug)
    size = work.mirror_size()
    if size > PREVIEW_MIRROR_MAX:
        return {
            "checked": False,
            "note": f"미러가 커서({size:,}건) 테스트에서는 수신 검증을 미리 확인하지 "
            "않았습니다.",
        }
    merge = Merge(fetched)
    for _row in merge.rows(work.mirror_rows()):
        pass
    found = intake.inspect(
        intake.check(body.get("intake")), merge.tally, work.load_state().blank_watch
    )
    return {
        "checked": True,
        "held": found.held,
        "reasons": found.reasons(),
        "note": "테스트로 수신한 행을 현재 미러와 비교했습니다. 일부 행만 수신한 경우 "
        "수신되지 않은 행은 삭제로 처리하지 않았습니다.",
    }


def discard(db: Session, user: User, slug: str, version: int) -> RelayDefinition:
    """초안을 버린다 — 초안만. 켜진 적 없는 새 파이프라인은 초안을 다 버리면 지도에서
    빠진다. 토큰도 된다(켜는 일이 아니다 — AI 가 자기 시험 초안을 치운다)."""
    row = get(db, slug, version)
    if row.status != "draft":
        raise Conflict(
            code("RELAY", 17),
            f"초안만 폐기할 수 있습니다. 정의 버전 {version}의 상태는 '{row.status}'입니다.",
        )
    row.status = "discarded"
    audit.record(
        db,
        action="relay.definition.discard",
        actor=user,
        target_table="relay_definitions",
        target_id=row.id,
        target_label=f"{slug} 정의 버전 {row.version}",
    )
    db.commit()
    db.refresh(row)
    return row
