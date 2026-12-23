"""연결 지도와 파이프라인 상세의 모양 — 화면(`src/modules/relay`)이 이것을 그린다."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from pydantic import BaseModel, Field, model_validator


class MapNode(BaseModel):
    id: str
    kind: str
    """system · endpoint · pipeline · target · type · downstream."""
    label: str
    sub: str = ""
    """이름 아래 작은 글 — 주소 · 판 · 마지막 실행."""
    status: str = ""
    """파이프라인: ok · pending · blocked · late · failed · broken · never · draft · stopped ·
    ended. 대상: ok · unreachable · mismatch · draft(초안만 보내는 곳) · ended(사용을 종료한
    것만 보내던 곳) — 뒤의 둘은 묻지 않았다."""
    status_label: str = ""
    link: str = ""
    """눌렀을 때 갈 곳 — 파이프라인 상세, 대기 계획(대상 SP 의 작업 화면) …"""
    detail: dict[str, Any] = Field(default_factory=dict)


class MapEdge(BaseModel):
    source: str
    target: str
    weight: int = 0
    """선 굵기 — 지난 실행에서 그 길로 간 건수(파이프라인 → 대상). 모르면 0."""
    status: str = ""


class RelayMap(BaseModel):
    generated_at: str
    nodes: list[MapNode]
    edges: list[MapEdge]
    problems: list[str] = Field(default_factory=list)


class RelayHealth(BaseModel):
    """중계가 돌고 있나 — 사내 모니터링이 로그인 없이 읽는다(`pulse.health`)."""

    status: str
    """`ok` · `stopped`(HTTP 503)."""
    stopped: list[str] = []
    """멈춘 것 — `timer`(실행 주기 타이머) · `worker`(작업 워커)."""
    timer_checked_at: str | None = None
    """타이머가 마지막으로 한 바퀴를 끝낸 때 — 기록이 없으면(설치 직후) None."""
    worker_seen_at: str | None = None
    workers: int = 0


class AlertWebhookOut(BaseModel):
    """알림 웹훅(`webhook.py`)의 상태 — 주소 전체는 싣지 않는다(토큰이 들어 있다)."""

    configured: bool
    host: str = ""
    last_at: str | None = None
    last_ok: bool | None = None
    last_error: str = ""


class AlertWebhookTestOut(BaseModel):
    ok: bool
    message: str


class OverviewItem(BaseModel):
    """확인이 필요한 파이프라인 하나 — 상태가 문제이거나 마지막 대조가 불일치 · 대조 실패."""

    slug: str
    status: str
    status_label: str
    system: str = ""
    target: str = ""
    reason: str = ""
    """상태 라벨 외에 볼 것 — 실패 · 지연 · 수신 검증의 사유, 계획 건수, 불일치 건수, 늘어난
    전송 보류 건수."""
    drift: bool = False
    """마지막 대조가 불일치 · 대조 실패다."""
    withheld_new: int = 0
    """전송 보류가 마지막 적용 이후 늘어난 건수(`relay_core.withheld`)."""
    link: str = ""
    last_job_at: str | None = None


class OverviewTarget(BaseModel):
    name: str
    server: str
    status: str
    """ok · unreachable · draft."""
    status_label: str
    version: str | None = None
    checked_at: str | None = None
    """대상 상태를 조회한 시각 — 타이머가 조회해 둔 값이면 그때."""


class RelayOverview(BaseModel):
    """운영 요약(`overview.py`) — 지도와 같은 판정. 정상인 파이프라인은 건수로만 담는다."""

    generated_at: str
    total: int
    """파이프라인 수 — 사용을 종료한 것(`counts.ended`)은 빼고."""
    counts: dict[str, int]
    """상태별 파이프라인 수 — `{ok: 40, failed: 2, …}`."""
    labels: dict[str, str]
    """상태의 화면 라벨 — `{failed: "실패", …}`."""
    attention: list[OverviewItem]
    """급한 차례 — 실패 · 정의 오류 · 중단 · 지연 · 회수 후 중지 · 적용 대기, 그다음 불일치 ·
    전송 보류 증가."""
    targets: list[OverviewTarget] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)


class LineageStep(BaseModel):
    target_type: str
    target_field: str
    target_label: str = ""
    target_data_type: str = ""
    target_missing: bool = False
    """대상 SP 의 정의에 그 칸이 없다 — 화면이 빨갛게."""
    columns: list[str]
    source_paths: list[str]
    transform: str


class RetryOut(BaseModel):
    """실패한 타이머 실행의 자동 재시도(`RELAY_RETRY_MINUTES`)."""

    number: int
    """몇 번째 재시도인가(1부터)."""
    of: int
    at: str
    """이때 뒤 타이머의 첫 차례에 넣는다."""


class RelayJob(BaseModel):
    id: str
    kind: str
    status: str
    created_at: str
    finished_at: str | None = None
    summary: str = ""
    error: str | None = None
    retry: int = 0
    """몇 번째 자동 재시도인가 — 0 이면 재시도가 아니다."""
    follow: int = 0
    """몇 번째 후속 실행인가 — 다른 파이프라인이 적용된 뒤 타이머가 한 번 더 돌린 것."""


class WithheldExample(BaseModel):
    text: str
    """원천의 값 — 시스템 관리자에게만 보인다."""
    rows: int


class WithheldPlace(BaseModel):
    """변환하지 못한 값 · 값 충돌 — 자리(타입의 속성 · 관계의 끝)와 사유마다 한 줄."""

    owner: str
    """타입 — 관계면 「관계 <종류>」."""
    name: str
    """속성 — `key`(식별자) · `label`(이름) · 관계의 `src` · `dst`."""
    why: str
    rows: int
    """변환하지 못한 원천 행의 수, 값 충돌이면 객체(선)의 수."""
    kinds: int = 0
    """서로 다른 원천 값의 수."""
    more: bool = False
    """서로 다른 값이 너무 많아 `kinds` 를 다 세지 않았다."""
    kept: int = 0
    """그 가운데 기준에 있던 값(객체 · 관계)을 대상에 그대로 둔 수."""
    examples: list[WithheldExample] = Field(default_factory=list)


class WithheldRow(BaseModel):
    key: str
    why: str
    """대상의 응답."""


class WithheldRefusal(BaseModel):
    """대상이 거부한 행 — 타입(관계 종류)마다 한 줄."""

    owner: str
    gone: bool = False
    """삭제(사용 중지 · 관계 해제)를 거부했다."""
    rows: int
    examples: list[WithheldRow] = Field(default_factory=list)


class WithheldOut(BaseModel):
    """전송 보류(`relay_core.withheld`) — 마지막으로 비교까지 간 실행이 보내지 않고 남긴 것."""

    at: str = ""
    run: str = ""
    count: int
    before: int = 0
    """마지막 적용 때의 건수 — 이보다 늘었으면 확인할 것이다."""
    unread: int = 0
    """변환하지 못한 값."""
    conflicts: int = 0
    """값 충돌."""
    refused: int = 0
    """대상이 거부한 행."""
    kept: int = 0
    """기준에 있던 값을 대상에 그대로 둔 수."""
    awaiting: int = 0
    """그 가운데 대상에 없는 객체를 가리켜 보내지 못한 수 — 그 객체가 들어가면 풀린다."""
    follows: bool = False
    """그 객체를 보내는 파이프라인의 계획이 적용되면 타이머가 다시 돌린다(후속 실행). 거짓이면
    사람이 돌린다 — 실행 주기가 없거나 서버가 후속 실행을 쓰지 않는다."""
    places: list[WithheldPlace] = Field(default_factory=list)
    refusals: list[WithheldRefusal] = Field(default_factory=list)
    examples_hidden: bool = False
    """원천의 예시 값을 뺐다 — 원천의 날것은 관리자만 본다(`/sample` 과 같은 선)."""


class OwnerOut(BaseModel):
    """담당자(`owners.py`) — 이 파이프라인의 알림을 받는 사람."""

    id: uuid.UUID
    name: str
    department: str = ""
    """대표 소속 — 같은 이름을 가른다."""
    active: bool = True
    """거짓이면 정지된 계정이라 알림을 받지 못한다."""
    admin: bool = False
    """시스템 관리자인가 — 아무도 아니면 시스템 관리자에게도 함께 알린다."""


class OwnersIn(BaseModel):
    user_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)
    """담당자 전부 — 빈 목록이면 지정하지 않은 것으로 돌아간다."""
    approval: str = ""
    """토큰(MCP)의 변경 — 사람이 대화에서 승인한 말(`approval.py`)."""


class OwnerCandidate(BaseModel):
    id: uuid.UUID
    name: str
    login: str
    """로그인 아이디 — 같은 이름을 가른다."""
    active: bool = True


class OwnerCandidates(BaseModel):
    people: list[OwnerCandidate]
    total: int


class PipelineDetail(BaseModel):
    slug: str
    system: str
    source: str
    adapter_kind: str
    endpoint: str
    endpoint_label: str
    target_name: str
    target_server: str
    target_token_env: str
    definition_path: str
    recipe_path: str
    types: list[str]
    relations: list[str]
    status: str
    status_label: str
    problems: list[str]
    lineage: list[LineageStep]
    state: dict[str, Any]
    history: list[dict[str, Any]]
    jobs: list[RelayJob]
    target_schema_note: str = ""
    recipe_label: str = "파일"
    """지금 도는 레시피 — 「파일」 또는 「판 N」."""
    schedule_label: str = "수동"
    """일정 — 「매일 01:00」 · 「60분마다」 · 「수동」."""
    auto_apply_label: str = "미사용"
    """자동 적용 — 「미사용」 또는 기준 한 줄(타이머 실행 · 사람 적용 N번 뒤 · 변경 M건
    이하 …)."""
    intake_label: str = ""
    """받기 점검(`relay_core.intake`) — 「미사용」 또는 기준 한 줄(삭제 N건 · 미러의 M% 초과 ·
    빈 칸 K건 이상이면 멈춤)."""
    late: str = ""
    """늦음의 까닭(`services.lateness`) — 일정대로라면 끝났어야 할 실행이 끝나지 않았다. 비면
    늦지 않았다."""
    definition_label: str = "파일"
    """지금 서 있는 정의 — 「파일」 · 「버전 N」(사용 중인 판) · 「버전 N(사용 종료)」 ·
    「초안 N」(사용한 적이 없는 새 것)."""
    retry: RetryOut | None = None
    """마지막 실행이 실패했고 자동으로 다시 돌 차례가 있다 — 그 차례."""
    draft: bool = False
    """사용한 적이 없는 새 파이프라인 — 실행되지 않는다. 화면이 「사용」 을 권한다."""
    ended: bool = False
    """사용을 종료했다 — 실행되지 않는다. 버전을 다시 사용하면 이어서 돈다."""
    owners: list[OwnerOut] = Field(default_factory=list)
    """담당자 — 비었으면 시스템 관리자 전원이 알림을 받는다."""
    overlaps: list[str] = Field(default_factory=list)
    """타입 겹침 — 같은 대상의 같은 타입에 보내는 다른 파이프라인(`overlap.py`)."""
    withheld: WithheldOut | None = None
    """전송 보류 — 마지막 실행이 보내지 않은 항목. 없으면 None."""
    reconcile: dict[str, Any] | None = None
    target_version: str = ""
    """대상 SP 의 판(`/api/health`) — 못 닿았으면 빈 글."""
    target_deletes: bool = False
    """대상 SP 가 걷어내기의 지우기(`action: delete`)를 받나 — SP 0.4.101 부터."""
    retracted: int = 0
    """거둔 적이 있는 식별자의 수 — 「앞서 사용 중지로 걷어낸 것 지우기」 를 낼지."""
    """마지막 대조(`relay_core.reconcile.Report`) — 타입 · 갈래마다 본보기 20개까지. 전부는
    `GET /pipelines/{slug}/reconcile`. 대조한 적이 없으면 None."""
    reconcile_label: str = "수동"
    """대조의 일정 — 「7일마다 03:00」 · 「수동」(`RELAY_RECONCILE_DAYS` · `_AT`)."""


class TrendPlan(BaseModel):
    created: int = 0
    changed: int = 0
    gone: int = 0


class TrendRow(BaseModel):
    """실행 한 번(`relay_core.runner._record`) — 실패한 실행은 받은 수 · 미러가 비고 어디까지
    갔는지(`stage`)가 있다."""

    at: str
    status: str
    """nothing · planned · waiting · blocked · failed — 실행의 결과(자동 적용은 안 적는다)."""
    seconds: float = 0
    received: int | None = None
    full: bool | None = None
    """전량을 받았나 — 그날은 안 온 것이 삭제로 읽힌다."""
    mirror: int | None = None
    """그 실행 뒤 미러의 행 수(받기 점검이 멈췄으면 반영 전 그대로)."""
    added: int | None = None
    changed: int | None = None
    removed: int | None = None
    plan: TrendPlan | None = None
    """계획의 건수(객체 · 관계 합) — 비교까지 갔을 때만."""
    held: bool = False
    """받기 점검이 멈췄다."""
    withheld: int | None = None
    """전송 보류 건수 — 비교까지 갔고 보류한 것이 있을 때만."""
    stage: str | None = None
    """실패한 실행이 멈춘 단계 — 받기 · 미러 · 변환 · 비교 · 미리 보기."""
    memory: dict[str, float] | None = None
    """단계별 최고 메모리(MB) — 준비 · 수신 · 미러 · 변환 · 비교 · 미리 보기
    (`relay_core.memory`)."""
    peak_mb: float | None = None
    """그 실행의 최고 메모리(MB) — 단계별 값 중 가장 큰 것."""
    seconds_by_stage: dict[str, float] | None = None
    """단계별 소요 시간(초) — `relay_core.memory`."""
    mode: str | None = None
    """변환 방식 — `incremental`(증분) · `full`(전체)."""
    full_reason: str | None = None
    """전체 변환으로 간 까닭(`incremental` 이 아닐 때) — 첫 실행 · 레시피 변경 등."""
    compared: str | None = None
    """비교 방식 — `incremental`(건드린 것만) · `full`(출력 전체)."""


class TrendOut(BaseModel):
    rows: list[TrendRow]
    """오래된 것부터."""
    total: int
    """작업 폴더에 남은 줄 — `rows` 는 그 끝의 `limit` 개다."""


class CandidateOut(BaseModel):
    key: str
    label: str = ""
    score: float
    """0 ~ 1 — 표기와 식별자 · 이름 · 별칭이 얼마나 닮았나(규칙). 대상이 준 후보는 0.7
    부터."""
    why: str
    by: str
    """규칙(표기 견주기) · 대상(대상의 「여럿과 맞음」)."""


class ReferenceOut(BaseModel):
    """참조 대조가 못 찾은 원천 표기 하나 — 같은 대상 타입의 같은 표기는 한 줄(칸이
    여럿이어도)."""

    target: str
    """대상 타입(`match.keys`)."""
    text: str
    places: list[str]
    """그 표기가 나온 칸 — 「타입.칸」 · 「관계 <이름>.dst」."""
    columns: list[str]
    """원천의 열."""
    rows: int
    more: bool = False
    """행이 더 있다(틀은 20행까지만 적는다)."""
    sample_rows: list[int] = []
    candidates: list[CandidateOut] = []
    in_dictionary: str | None = None
    """지금 레시피의 relay 사전에 이미 있는 키 — 있는데도 미해결이면 그 키가 대상에 없거나,
    실행이 그 판보다 먼저였다."""


class SplitOut(BaseModel):
    """값 갈림 — 같은 식별자(선)인데 행마다 값이 다르다. 레시피(모으는 칸)나 원천에서
    고친다."""

    what: str
    question: str
    options: list[str]
    rows: int


class SplitFieldOut(BaseModel):
    """값이 갈리는 칸 — 객체마다 같은 칸이 갈리면 모으는 칸(join · collect)으로 바꿀 후보."""

    type_slug: str
    field: str
    entities: int
    """그 칸이 갈린 객체의 수(이번 실행)."""


class InboxOut(BaseModel):
    run: str = ""
    """미해결이 있는 마지막 실행(`runs/<때>`) — 없으면 빈 글(`note` 가 까닭)."""
    at: str = ""
    note: str = ""
    recipe_label: str = ""
    """대응을 더할 지금 레시피 — 「레시피 판 N」 · 「정의 파일의 레시피」."""
    llm: bool = False
    """GLM 이 설정됐나 — 그때만 「GLM 제안」 을 낸다."""
    references: list[ReferenceOut] = []
    splits: list[SplitOut] = []
    split_fields: list[SplitFieldOut] = []
    problems: list[str] = []
    """후보를 못 낸 까닭(대상에 못 닿음 · 대상 SP 의 타입이 아님)."""


class SuggestIn(BaseModel):
    target: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=200)
    column: str = Field("", max_length=80)


class SuggestOut(BaseModel):
    key: str | None
    """고른 키 — 고르지 않았으면 None(`note` 가 까닭)."""
    label: str = ""
    confidence: float = 0
    reason: str = ""
    note: str = ""


class EntryIn(BaseModel):
    target: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=200)
    key: str = Field(min_length=1, max_length=200)


class AggregateIn(BaseModel):
    type_slug: str = Field(min_length=1, max_length=80)
    field: str = Field(min_length=1, max_length=80)
    mode: str = Field("join", pattern="^(join|collect)$")
    separator: str = Field("; ", max_length=10)


class DraftIn(BaseModel):
    entries: list[EntryIn] = []
    aggregates: list[AggregateIn] = []
    """값이 갈리는 칸을 모으는 칸으로 — relay 사전과 함께 한 초안에."""
    note: str = Field("", max_length=500)


class TypeDraftIn(BaseModel):
    type_slug: str = Field(min_length=1, max_length=60)
    label: str = Field("", max_length=100)
    key_column: str = Field(min_length=1, max_length=120)
    label_column: str = Field("", max_length=120)
    columns: dict[str, list[str]]
    """열 → 표본 값들(탐색 · 정의 시험의 표본)."""
    system: str = Field("", max_length=80)
    nav_group: str | dict[str, Any] | None = None
    """사이드바 묶음 — 대상에 있는 묶음의 slug, 또는 새 묶음 `{slug, label, icon, …}`(정의의
    `groups` 로 함께 만든다). 비우면 묶음 없이."""


class RecipeOut(BaseModel):
    version: int
    status: str
    """draft · active · retired · discarded."""
    note: str
    client: str
    created_at: str
    activated_at: str | None = None


class RecipeIn(BaseModel):
    body: dict[str, Any]
    """`sp-table/1` 대응 파일 그대로."""
    note: str = ""


class RecipeSaved(BaseModel):
    version: int
    problems: list[str]
    """저장은 했지만 알아야 할 것 — 어댑터가 안 내는 열 · 비어 있는 types …"""


class DefinitionOut(BaseModel):
    version: int
    status: str
    """draft · active · retired · discarded."""
    note: str
    client: str
    created_at: str
    activated_at: str | None = None
    summary: str = ""
    """한 줄 — 「odata DevModels → jvhubtest · source plm」."""


class DefinitionIn(BaseModel):
    body: dict[str, Any]
    """`relay-pipeline/1` — `recipe` 칸은 없다(레시피는 레시피 판). 비밀은 환경 변수 이름만."""
    note: str = ""


class DefinitionSaved(BaseModel):
    version: int
    problems: list[str]
    """저장은 했지만 알아야 할 것 — 울타리 밖 주소 · 다른 source · 등록 안 된 대상 …"""


class DiscoverIn(BaseModel):
    adapter: dict[str, Any]
    """어댑터 설정 — 식별자(`key`) · 열(`columns`)은 아직 몰라도 된다."""


class SourceSpecIn(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    """지침서 주소 — OpenAPI(JSON · YAML) · `$metadata` · `?wsdl` · 문서 화면."""
    auth: dict[str, Any] | None = None
    """원천과 같은 모양의 인증(비밀은 `token_env` 이름만)."""


class ScaffoldIn(BaseModel):
    """한 번에 초안 — 원천 주소 · 인증 · 원천 이름 · 대상 타입만 있으면 된다."""

    adapter: dict[str, Any]
    """어댑터의 주소 · 인증(비밀은 이름만). 모양(행 자리 · 쪽 넘김 …)은 비워도 탐색으로
    채운다."""
    source: str = Field(min_length=1, max_length=40)
    type_slug: str = Field(min_length=1, max_length=80)
    type_label: str = Field("", max_length=100)
    key: str | list[str] | None = None
    label: str = Field("", max_length=120)
    columns: dict[str, str] | None = None
    target: dict[str, Any] | None = None
    target_from: str = Field("", max_length=80)
    """대상이 같은 파이프라인의 slug — 그 대상(주소 · 토큰 이름)을 쓴다."""
    system: str = Field("", max_length=80)
    schedule: dict[str, Any] | None = None
    reconcile: dict[str, Any] | bool | None = None
    """대조 일정(`relay_core.schedule.check_reconcile`) — 안 주면 서버의 기본."""
    note: str = Field("", max_length=200)
    split: bool = True
    """대상의 정의를 따라 한 행을 여러 타입 · 선으로 나눈다(같은 원천이 주인인 참조 타입) —
    false 면 `type_slug` 하나만."""
    sample_rows: list[dict[str, Any]] | None = Field(default=None, max_length=1000)
    """견본 행 — 원천을 탐색하지 않고 이것으로 칸 · 열 · 단서를 고르고 시험한다. 보내 주는
    원천(push)은 받은 것이 없으니 이것(또는 `columns`)으로 초안을 짓는다."""
    nav_group: str | dict[str, Any] | None = None
    """대상에 타입이 없을 때(SP 타입 정의 초안) 그 타입을 둘 사이드바 묶음 — 있는 묶음의 slug,
    또는 새 묶음 `{slug, label, icon, …}`. 비우면 대상의 묶음에서 고른다(같은 원천의 타입이 든
    묶음 › 이름이 원천과 같은 묶음 › 새 묶음)."""


class TypePlanIn(BaseModel):
    ontology: dict[str, Any]
    """SP 타입 정의 초안 — `type_draft` · 한 번에 초안(`type_missing`)의 `ontology` 그대로."""
    note: str = Field("", max_length=200)


class AllowedList(BaseModel):
    settings: list[str] = []
    """서버 설정(`.env`)의 것 — 화면에서 못 바꾼다."""
    screen: list[str] = []
    """화면에서 더한 것 — 재시작 없이 바꾼다."""
    definitions: list[str] = []
    """사용 중인 정의가 쓰는 것 — 저절로 허용된다."""


class AllowedHostsOut(BaseModel):
    """허용 주소 — 원천 · 대상 SP 를 따로. 대상 주소는 원천 주소로 못 쓴다."""

    source: AllowedList
    target: AllowedList
    updated_at: str | None = None
    updated_by: str | None = None


class AllowedHostsIn(BaseModel):
    source: list[str] = Field(default_factory=list, max_length=200)
    target: list[str] = Field(default_factory=list, max_length=200)
    approval: str = ""
    """토큰(MCP)의 변경 — 사람이 대화에서 승인한 말(`approval.py`)."""


class ConsumerNameIn(BaseModel):
    """후속 수신처의 표시 이름(`consumers.py`) — 대상 SP 의 토큰 이름은 그대로다."""

    server: str = Field(max_length=500)
    """대상 SP 의 주소 — 정의의 `target.server` 그대로(지도 마디의 `detail.server`)."""
    token_id: str = Field(max_length=64)
    """대상 SP 가 준 토큰의 id(지도 마디의 `detail.token_id`)."""
    name: str = Field(max_length=500)
    """보일 이름 — 빈 문자열이면 표시 이름을 삭제하고 토큰 이름으로 표시한다."""


class ConsumerNameOut(BaseModel):
    server: str
    token_id: str
    token_name: str
    """대상 SP 의 토큰 이름 — 대상 상태에 없는(폐기된) 토큰이면 빈 문자열."""
    name: str
    """지금의 표시 이름 — 빈 문자열이면 토큰 이름으로 표시한다."""


class SecretUse(BaseModel):
    pipeline: str
    role: str
    state: str


class SecretOut(BaseModel):
    """정의가 쓰는 비밀 하나 — **값은 없다**."""

    name: str
    status: str
    """`screen`(화면에서 넣음) · `server`(서버 설정) · `missing`(비어 있음)."""
    note: str = ""
    uses: list[SecretUse] = []
    updated_at: str | None = None
    updated_by: str | None = None
    forbidden: bool = False
    kind: str = "value"
    """`value`(값을 입력하는 것) · `cert`(서버의 인증서 파일 — 화면에서 바꾸지 않는다)."""
    expires_at: str | None = None
    """만료 시각 — 없으면 모르거나(`expires_basis` 도 없음) 만료가 없는 것."""
    expires_basis: str | None = None
    """어디서 알았나 — `target`(대상 SP) · `jwt`(값 안의 날짜) · `cert`(인증서) ·
    `entered`(사람이 적음). None 이면 모른다."""
    expires_stage: str = ""
    """`soon`(만료 예정) · `expired`(만료됨) · `rejected`(대상이 거부함) · 빈 글."""
    days_left: int | None = None
    expires_on: str | None = None
    """사람이 적은 만료일(`YYYY-MM-DD`)."""


class SecretIn(BaseModel):
    value: str | None = Field(default=None, min_length=1, max_length=8192)
    """비우면 만료일만 고친다(값은 그대로)."""
    expires_on: date | None = None
    """만료일(선택) — 그날까지 쓸 수 있는 것으로 본다. 비우면 만료일을 지운다."""

    @model_validator(mode="after")
    def _something(self) -> SecretIn:
        """빈 본문이 적어 둔 만료일을 지우지 않게 — 지우려면 `expires_on: null` 을 보낸다."""
        if self.value is None and "expires_on" not in self.model_fields_set:
            raise ValueError("값이나 만료일을 입력하세요.")
        return self


class SecretRequestIn(BaseModel):
    pipeline: str = Field(min_length=1, max_length=80)
    names: list[str] = Field(min_length=1, max_length=10)
    role: str = Field("원천 인증", max_length=20)


class DefinitionTestIn(BaseModel):
    recipe_version: int | None = None
    """이 레시피 판으로 바꿔 본다 — 비우면 켜진 레시피 판, 없으면 같은 slug 의 정의 파일 것."""
    limit: int = Field(default=10, ge=0, le=50)
    """돌려줄 표본 줄 수."""
    sample_rows: list[dict[str, Any]] | None = Field(default=None, max_length=1000)
    """견본 행 — 원천에서 받지 않고 이것으로 시험한다(원천이 보내거나 돌려주는 항목의 모양).
    보내 주는 원천을 사용하기 전에 끝까지 시험할 때."""


class RecipeTestIn(BaseModel):
    sample_rows: list[dict[str, Any]] | None = Field(default=None, max_length=1000)
    """견본 행 — 미러 대신 이것을 정의의 식별자 · 열로 펴서 바꿔 본다."""


# --- 거꾸로 보기 — 값의 출처(`relay_core.trace`) -----------------------------------------


class TraceSeen(BaseModel):
    value: str
    """원천 행의 원래 값."""
    rows: list[int]
    """그 값이 나온 원천 표의 행 번호(1행은 머리글)."""


class TraceField(BaseModel):
    name: str
    rule: str
    """사람이 읽는 레시피 규칙 한 줄."""
    columns: list[str]
    value: Any = None
    """기준 출력의 값."""
    kept: str = ""
    """이 속성을 전송 보류하고 대상의 값을 둔 사유 — 기준 값은 그때의 것이고, 지금 원천의 값과
    다를 수 있다. `key` 의 것이면 객체 전체를 두었다. 비면 보류하지 않았다."""
    seen: list[TraceSeen] = Field(default_factory=list)


class TraceRow(BaseModel):
    row: int
    values: dict[str, str]


class TraceRelation(BaseModel):
    relation: str
    direction: str
    """`out`(이 객체에서 나감) · `in`(이 객체로 들어옴)."""
    other: str


class TraceReconcile(BaseModel):
    state: str
    """`same` · `missing`(빠짐) · `deprecated`(안 씀) · `changed`(다름) · `extra`(대상에만) ·
    `unknown`(그 타입을 견주지 못함)."""
    at: str | None = None
    fields: list[str] = Field(default_factory=list)
    stale: bool = False
    """지금 기준을 적용하기 전의 대조 — 그 상태는 지금 기준의 것이 아니다."""


class TraceOut(BaseModel):
    type_slug: str
    key: str
    label: str = ""
    found: bool
    """기준 출력에 그 객체가 있나."""
    run: str = ""
    applied_at: str = ""
    basis: str
    recipe_basis: str
    note: str = ""
    fields: list[TraceField]
    rows: list[TraceRow]
    rows_total: int
    rows_hidden: bool = False
    """원천 행 · 원래 값(`seen`)을 뺐다 — 원천의 날것은 관리자만 본다(`/sample` 과 같은 선)."""
    relations: list[TraceRelation]
    reconcile: TraceReconcile | None = None
    problems: list[str]
