"""`/api/relay` — 연결 지도 · 파이프라인 상세 · 실행(작업).

정의는 시험이 임시 폴더에 쓴다(지어낸 원천 · 대상). 대상 · 원천에 닿지 않는 것도 지도가 그리는
대로 본다 — 「못 닿음」 · 「실패」 가 그림에 나와야 사람이 안다.
"""

from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import get_settings
from tests.api.conftest import Signed, work_until

#: 아무도 안 듣는 자리 — 연결이 바로 거절된다(지도 · 실행이 「못 닿음」 을 그리는지 본다).
NOWHERE = "http://127.0.0.1:9"


def _definition(root: Path, slug: str, **over: Any) -> Path:
    body: dict[str, Any] = {
        "format": "relay-pipeline/1",
        "slug": slug,
        "source": "plm",
        "system": "PLM",
        "adapter": {
            "kind": "odata",
            "service_url": f"{NOWHERE}/odata/v4/Plm",
            "entity_set": "DevModels",
            "key": "ModelId",
            "retries": 1,
            "columns": {
                "MODEL_ID": "ModelId",
                "MODEL_NAME": "Name",
                "KIND": "KindCode",
                "BASE": "BaseModelId",
            },
        },
        "recipe": "recipe.table.json",
        "target": {
            "name": "자주검증 Datahub",
            "server": NOWHERE,
            "token_env": "RELAY_T_TOKEN",
        },
        **over,
    }
    path = root / f"{slug}.json"
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    return path


def _slug() -> str:
    return f"plm-{uuid.uuid4().hex[:6]}"


def test_지도는_정의에서_원천_API_파이프라인_대상_타입을_잇는다(
    client: TestClient, member: Signed, registry: Path
) -> None:
    slug = _slug()
    _definition(registry, slug)
    (registry / "draft.example.json").write_text(
        (registry / f"{slug}.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    got = client.get("/api/relay/map", headers=member.headers)
    assert got.status_code == 200, got.text
    body = got.json()
    kinds: dict[str, list[dict[str, Any]]] = {}
    for one in body["nodes"]:
        kinds.setdefault(one["kind"], []).append(one)
    assert [one["label"] for one in kinds["system"]] == ["PLM"]
    assert kinds["endpoint"][0]["label"].startswith("OData DevModels")
    (pipeline,) = kinds["pipeline"]  # 본보기(*.example.json)는 지도에 안 선다
    assert pipeline["label"] == slug and pipeline["status"] == "never"
    assert pipeline["link"] == f"/relay/pipelines/{slug}"
    (target,) = kinds["target"]
    assert target["status"] == "unreachable" and body["problems"]
    assert [one["label"] for one in kinds["type"]] == ["plm_model"]
    pairs = {(edge["source"], edge["target"]) for edge in body["edges"]}
    assert (pipeline["id"], target["id"]) in pairs and (
        target["id"],
        kinds["type"][0]["id"],
    ) in pairs


def test_상태_파일이_깨진_파이프라인_하나가_지도와_요약을_막지_않는다(
    client: TestClient, admin: Signed, registry: Path
) -> None:
    """지도 · 일일 요약은 파이프라인을 모두 훑는다 — 하나의 깨진 파일이 예외를 내면 아무것도 안
    보이고, 아침 요약도 오지 않는다. 깨진 것은 정의 오류로 서고 할 일을 말한다."""
    bad, good = _slug(), _slug()
    _definition(registry, bad)
    _definition(registry, good)
    folder = get_settings().relay_work_dir / bad
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("state.json", "withheld.json", "reconcile.json"):
        (folder / name).write_text('{"watermark": "2026-', encoding="utf-8")

    nodes = client.get("/api/relay/map", headers=admin.headers).json()["nodes"]
    status = {one["label"]: one for one in nodes if one["kind"] == "pipeline"}
    assert status[good]["status"] == "never"
    assert status[bad]["status"] == "broken"
    (why,) = status[bad]["detail"]["problems"]
    assert "상태 파일을 읽을 수 없습니다" in why and "백업에서" in why
    summary = client.get("/api/relay/overview", headers=admin.headers).json()
    assert [one["slug"] for one in summary["attention"]] == [bad]
    detail = client.get(f"/api/relay/pipelines/{bad}", headers=admin.headers)
    assert detail.status_code == 200 and detail.json()["problems"] == [why]


def test_깨진_정의도_지도에_선다(client: TestClient, member: Signed, registry: Path) -> None:
    slug = _slug()
    _definition(registry, slug, recipe="없는-레시피.json")
    nodes = client.get("/api/relay/map", headers=member.headers).json()["nodes"]
    (pipeline,) = [one for one in nodes if one["kind"] == "pipeline" and one["label"] == slug]
    assert pipeline["status"] == "broken" and pipeline["detail"]["problems"]


def test_상세는_필드_계보와_비밀이_아닌_것만_보인다(
    client: TestClient, member: Signed, registry: Path
) -> None:
    slug = _slug()
    _definition(registry, slug)
    got = client.get(f"/api/relay/pipelines/{slug}", headers=member.headers)
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["target_token_env"] == "RELAY_T_TOKEN"  # 이름만 — 값은 어디에도 안 나간다
    kind = next(one for one in body["lineage"] if one["target_field"] == "model_kind")
    assert kind["source_paths"] == ["KindCode"] and kind["transform"] == "값 매핑 2개"
    assert "토큰" in body["target_schema_note"]
    missing = client.get("/api/relay/pipelines/none-such", headers=member.headers)
    assert missing.status_code == 404


def test_실행은_시스템_관리자만_작업으로_넣고_실패는_지도에_나온다(
    client: TestClient,
    member: Signed,
    admin: Signed,
    registry: Path,
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    slug = _slug()
    _definition(registry, slug)
    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    refused = client.post(f"/api/relay/pipelines/{slug}/run", headers=member.headers)
    assert refused.status_code == 403, refused.text

    queued = client.post(f"/api/relay/pipelines/{slug}/run", headers=admin.headers)
    assert queued.status_code == 202, queued.text
    job_id = queued.json()["job_id"]
    with caplog.at_level(logging.WARNING, logger="app.modules.jobs.services"):
        work_until(db, uuid.UUID(job_id))
    job = client.get(f"/api/jobs/{job_id}", headers=admin.headers).json()
    assert job["kind"] == "relay_run" and job["status"] == "failed", job
    assert "연결할 수 없습니다" in (job["error"] or "") or "실패" in (job["error"] or "")
    # 원인을 문장으로 아는 실패 — 예외 이름 없이 문장만, 로그는 스택 없이 경고로.
    assert not job["error"].startswith("SourceError"), job["error"]
    failed = [
        one
        for one in caplog.records
        if one.name == "app.modules.jobs.services" and job_id in one.getMessage()
    ]
    assert failed and all(
        one.levelno == logging.WARNING and not one.exc_info for one in failed
    )

    nodes = client.get("/api/relay/map", headers=admin.headers).json()["nodes"]
    (pipeline,) = [one for one in nodes if one["kind"] == "pipeline" and one["label"] == slug]
    assert pipeline["status"] == "failed"
    detail = client.get(f"/api/relay/pipelines/{slug}", headers=admin.headers).json()
    assert detail["jobs"][0]["id"] == job_id and detail["jobs"][0]["status"] == "failed"
    home = client.get("/api/server/maintenance", headers=admin.headers).json()
    assert any(one["key"] == "relay_trouble" and one["count"] >= 1 for one in home)


def test_타이머는_차례가_된_것만_한_번_넣는다(registry: Path, db: Session) -> None:
    from app.modules.relay import services

    scheduled, manual = _slug(), _slug()
    _definition(registry, scheduled, schedule={"every_minutes": 60})
    _definition(registry, manual)
    first = services.enqueue_due(db)
    assert scheduled in first and manual not in first
    # 이미 대기 중이면 또 넣지 않는다 — 원천이 느려 한 바퀴가 5분을 넘어도 겹치지 않게.
    assert scheduled not in services.enqueue_due(db)


def test_틀린_일정은_정의_오류로_지도에_선다(
    client: TestClient, member: Signed, registry: Path
) -> None:
    slug = _slug()
    _definition(registry, slug, schedule={"daily_at": "26:00"})
    nodes = client.get("/api/relay/map", headers=member.headers).json()["nodes"]
    (pipeline,) = [one for one in nodes if one["kind"] == "pipeline" and one["label"] == slug]
    assert pipeline["status"] == "broken"
    assert any("daily_at" in one for one in pipeline["detail"]["problems"])
