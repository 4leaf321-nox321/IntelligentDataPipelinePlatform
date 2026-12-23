"""정의를 **비밀 없이** 읽는다 — 연결 지도 · 파이프라인 상세 · MCP 가 쓴다.

달리지 않으므로 토큰이 필요 없다(`definition.load` 는 달리려고 비밀까지 푼다). 그리고 **필드
계보**를 정의에서 계산한다 — 대상 SP 의 `타입.속성` 하나가 레시피의 어느 칸 · 어느 변환을 거쳐
원천 API 의 어느 자리에서 오나. 손으로 적은 표가 아니라 정의 자신에서 나오므로 정의와 화면이
갈리지 않는다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from relay_core import autoapply, compute, intake
from relay_core.autoapply import Policy
from relay_core.definition import (
    FORMAT,
    DefinitionError,
    check_adapter,
    column_default,
    server_key,
)
from relay_core.recipe import MALFORMED, flaw
from relay_core.schedule import Reconcile, ScheduleError, check, check_reconcile, label
from relay_core.trace import number_text


@dataclass
class Step:
    """대상 속성 하나의 계보."""

    target_type: str
    target_field: str
    """`key` · `label` · 속성 key · 관계(`→ relation`)."""
    columns: list[str]
    """레시피가 읽는 원천 표의 열."""
    source_paths: list[str]
    """그 열이 원천 응답의 어디서 오나(`task.code`)."""
    transform: str
    """사람이 읽는 변환 한 줄 — 「값 대응 3개」 · 「날짜」 · 「타입 plm_task 의 식별자」 …"""


@dataclass
class Described:
    path: Path
    slug: str = ""
    source: str = ""
    adapter_kind: str = ""
    system: str = ""
    """원천 시스템의 이름 — 정의의 `system`(없으면 `source` 를 대문자로)."""
    endpoint: str = ""
    endpoint_label: str = ""
    columns: dict[str, str] = field(default_factory=dict)
    columns_all: bool = False
    """어댑터가 `columns: "*"` — 원천의 머리글 그대로(열 이름을 정의만으로는 모른다)."""
    recipe: Path | None = None
    target_name: str = ""
    target_server: str = ""
    target_token_env: str = ""
    types: list[str] = field(default_factory=list)
    relations: list[str] = field(default_factory=list)
    lineage: list[Step] = field(default_factory=list)
    schedule: dict[str, Any] | None = None
    schedule_label: str = "수동"
    reconcile: Reconcile | None = None
    """정의의 대조 일정(`reconcile`) — None 이면 서버의 기본(`RELAY_RECONCILE_DAYS` · `_AT`).
    채운 일정 · 이름은 `app/modules/relay/services.reconcile_rule`."""
    auto_apply: Policy | None = None
    auto_apply_label: str = "미사용"
    intake_label: str = intake.label(intake.Policy())
    """자동 적용 — 「미사용」 또는 기준 한 줄(`relay_core.autoapply`)."""
    origin: str = "파일"
    """정의가 어디서 왔나 — 「파일」 · 「버전 N」(켜진 판) · 「버전 N(사용 종료)」 · 「초안
    N」(켜진 적이 없는 새 파이프라인)."""
    body: dict[str, Any] = field(default_factory=dict)
    draft: bool = False
    """사용 중인 판이 없다 — 지도에 서지만 돌지 않고, 그 원천 · 대상에 묻지도 않는다. 켜진 적
    없는 새 파이프라인의 초안이거나, `ended` 면 쓰다가 사용을 종료한 것이다."""
    ended: bool = False
    """사용을 종료했다 — 쓰던 정의 판이 있는데 지금 사용 중인 판이 없다(`draft` 도 참이다)."""
    recipe_label: str = "파일"
    """지금 도는 레시피 — 「파일」(정의의 `recipe`) 또는 「판 N」(켜진 판,
    `app/modules/relay`)."""
    problems: list[str] = field(default_factory=list)
    """정의를 읽다가 난 문제 — 지도는 그 파이프라인을 「깨짐」 으로 그린다(안 그리면 없는 줄
    안다)."""

    @property
    def target_key(self) -> str:
        """대상의 정체(`definition.server_key`) — 두 파이프라인이 같은 대상에 보내나는 이것으로
        견준다. 주소를 다르게 적은 같은 대상을 다른 것으로 보면 겹침을 놓친다."""
        return server_key(self.target_server)


def _transform(spec: dict[str, Any]) -> str:
    parts: list[str] = []
    if "key_of" in spec:
        return f"타입 {spec['key_of']}의 식별자"
    if "value" in spec:
        return f"고정값 {spec['value']!r}"
    if "parser" in spec:
        part = "의 종류" if spec.get("part") == "kind" else ""
        return f"해석기 {spec['parser']} › {spec.get('slot')}{part}"
    if spec.get("upper"):
        parts.append("대문자 변환")
    if spec.get("date"):
        parts.append("날짜 변환")
    if "number" in spec:
        parts.append(number_text(spec["number"]))
    if spec.get("map"):
        parts.append(f"값 매핑 {len(spec['map'])}개")
    if spec.get("blank"):
        parts.append(f"빈 값 처리 {len(spec['blank'])}개")
    if spec.get("match"):
        parts.append(f"대상의 {spec['match'].get('keys')}와 대조")
    if "collect" in spec:
        parts.append("집계(목록)")
    if "join" in spec:
        parts.append("집계(문자열 결합)")
    return " · ".join(parts) or "변환 없음"


def _columns_of(
    spec: Any, recipe: dict[str, Any], types: dict[str, dict[str, Any]]
) -> list[str]:
    if not isinstance(spec, dict):
        return []
    if "column" in spec:
        return [str(spec["column"])]
    if "key_of" in spec:
        return _columns_of((types.get(spec["key_of"]) or {}).get("key"), recipe, types)
    if "parser" in spec:
        parser = (recipe.get("parsers") or {}).get(spec["parser"]) or {}
        return [str(parser["column"])] if parser.get("column") else []
    for inner in ("collect", "join"):
        if isinstance(spec.get(inner), dict):
            return _columns_of(spec[inner], recipe, types)
    return []


def lineage(
    recipe: dict[str, Any], columns: dict[str, str], *, same: bool = False
) -> list[Step]:
    """레시피(`sp-table/1`)의 칸마다 — 열 · 원천 자리 · 변환. `same` 이면 열 이름이 곧 원천의
    자리다(어댑터 `columns: "*"` — 머리글 그대로)."""
    types = {
        str(one["type_slug"]): one for one in recipe.get("types") or [] if "type_slug" in one
    }
    steps: list[Step] = []

    def add(type_slug: str, name: str, spec: Any) -> None:
        cols = _columns_of(spec, recipe, types)
        steps.append(
            Step(
                target_type=type_slug,
                target_field=name,
                columns=cols,
                source_paths=[columns.get(one, one if same else "") for one in cols],
                transform=_transform(spec) if isinstance(spec, dict) else "변환 없음",
            )
        )

    for slug, one in types.items():
        add(slug, "key", one.get("key"))
        add(slug, "label", one.get("label") or one.get("key"))
        for name, spec in (one.get("fields") or {}).items():
            add(slug, str(name), spec)
    for one in recipe.get("relations") or []:
        add(str(one.get("type_slug")), f"→ {one.get('relation')}", one.get("dst"))
    return steps


def describe(path: Path) -> Described:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as failure:
        out = Described(path=path)
        out.problems.append(f"정의를 읽을 수 없습니다: {failure}")
        return out
    return describe_body(body, path=path, base=path.parent)


def describe_body(
    body: dict[str, Any], *, path: Path, base: Path | None, origin: str = "파일"
) -> Described:
    """정의(JSON)를 비밀 없이 — 파일이면 `base` 가 그 폴더, DB 의 판이면 `base` 가 없다
    (레시피는 레시피 판에서)."""
    out = Described(path=path, origin=origin, body=body)
    if body.get("format") != FORMAT:
        out.problems.append(f"format이 {FORMAT}이 아닙니다")
    out.slug = str(body.get("slug") or path.stem)
    out.source = str(body.get("source") or "")
    out.system = str(body.get("system") or out.source.upper())
    try:
        out.schedule = check(body.get("schedule"))
        out.schedule_label = label(out.schedule)
    except ScheduleError as failure:
        out.problems.append(str(failure))
    try:
        out.reconcile = check_reconcile(body.get("reconcile"))
    except ScheduleError as failure:
        out.problems.append(str(failure))
    try:
        out.auto_apply = autoapply.check(body.get("auto_apply"))
        out.auto_apply_label = autoapply.label(out.auto_apply)
    except autoapply.AutoApplyError as failure:
        out.problems.append(str(failure))
    try:
        out.intake_label = intake.label(intake.check(body.get("intake")))
    except intake.IntakeError as failure:
        out.problems.append(str(failure))
    adapter = dict(body.get("adapter") or {})
    try:
        out.adapter_kind, checked = check_adapter(adapter)
    except DefinitionError as failure:
        out.problems.append(str(failure))
        out.adapter_kind, checked = str(adapter.get("kind") or "?"), adapter
    columns = checked.get("columns", column_default(out.adapter_kind)) or {}
    out.columns = (
        {} if isinstance(columns, str) else {str(k): str(v) for k, v in dict(columns).items()}
    )
    out.columns_all = isinstance(columns, str)
    # 계산 칸도 레시피가 읽는 열이다 — 칸 대응 표가 그 입력의 원천 자리까지 잇는다.
    try:
        rules = compute.check(body.get("computed"), out.columns)
    except compute.ComputeError as failure:
        out.problems.append(str(failure))
        rules = {}
    for name, rule in rules.items():
        sources = [out.columns.get(one, one) for one in compute.inputs(rule)]
        out.columns[name] = f"계산({compute.describe(rule)}): {' + '.join(sources)}"
    if out.adapter_kind == "odata":
        where = str(checked.get("service_url") or "")
        out.endpoint = f"{where.rstrip('/')}/{checked.get('entity_set', '')}"
        out.endpoint_label = f"OData {checked.get('entity_set', '')}"
    elif out.adapter_kind == "file":
        where = str(checked.get("location") or "")
        out.endpoint = where
        out.endpoint_label = f"파일 {where.rsplit('/', 1)[-1]}"
    elif out.adapter_kind == "xml":
        where = str(checked.get("url") or "")
        out.endpoint = where
        soap = checked.get("envelope") or checked.get("soap_action")
        out.endpoint_label = ("SOAP " if soap else "XML ") + where.rsplit("/", 1)[-1]
    elif out.adapter_kind == "kafka":
        brokers = [one.strip() for one in str(checked.get("bootstrap") or "").split(",")]
        where = f"kafka://{brokers[0]}" if brokers and brokers[0] else ""
        out.endpoint = f"{where}/{checked.get('topic', '')}"
        out.endpoint_label = f"Kafka {checked.get('topic', '')}"
    elif out.adapter_kind == "push":
        where = ""
        out.endpoint = f"/api/relay/inbound/{out.slug}"
        out.endpoint_label = "푸시 수신(push)"
    else:
        where = str(checked.get("base_url") or "")
        out.endpoint = f"{where.rstrip('/')}{checked.get('path', '')}"
        method = str(checked.get("method") or "GET").upper()
        out.endpoint_label = f"{method} {checked.get('path', '')}"
    host = urlsplit(where).netloc
    if host:
        out.endpoint_label += f" · {host}"
    target = dict(body.get("target") or {})
    out.target_name = str(target.get("name") or "")
    out.target_server = str(target.get("server") or "").rstrip("/")
    out.target_token_env = str(target.get("token_env") or "")
    if base is None or not body.get("recipe"):
        return out  # 레시피는 판에서 — 부르는 쪽이 `with_recipe` 로 채운다
    recipe_path = (base / str(body.get("recipe") or "")).resolve()
    if not recipe_path.is_file():
        out.problems.append(f"레시피가 없습니다: {recipe_path}")
        return out
    out.recipe = recipe_path
    try:
        recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    except ValueError as failure:
        out.problems.append(f"레시피를 읽을 수 없습니다: {failure}")
        return out
    try:
        out.types = [
            str(one["type_slug"]) for one in recipe.get("types") or [] if "type_slug" in one
        ]
        out.relations = sorted(
            {
                str(one.get("relation"))
                for one in recipe.get("relations") or []
                if one.get("relation")
            }
        )
        out.lineage = lineage(recipe, out.columns, same=out.columns_all)
    except MALFORMED as failure:
        # 던지면 정의를 모두 읽는 자리(지도 · 타이머)가 이 파일 하나로 멈춘다.
        out.problems.append(f"레시피의 형식이 올바르지 않습니다: {flaw(recipe) or failure}")
        return out
    unknown = sorted({c for step in out.lineage for c in step.columns} - set(out.columns))
    if unknown and not out.columns_all:
        out.problems.append(
            f"레시피가 사용하는 열을 어댑터가 제공하지 않습니다: {', '.join(unknown)}"
        )
    return out


def find(root: Path) -> list[Path]:
    """`root` 아래의 정의 파일 전부 — `format` 이 `relay-pipeline/1` 인 JSON.
    `*.example.json` 은 본보기라 뺀다(같은 타입을 두 길로 채우는 정의가 지도에 서지 않게)."""
    found: list[Path] = []
    for path in sorted(root.rglob("*.json")):
        if path.name.endswith(".example.json"):
            continue
        try:
            head = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(head, dict) and head.get("format") == FORMAT:
            found.append(path)
    return found
