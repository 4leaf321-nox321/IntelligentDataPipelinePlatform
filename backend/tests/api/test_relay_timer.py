"""일정 타이머의 한 바퀴(`scripts/relay_due.py`) — **파이프라인 하나 · 단계 하나의 문제로
나머지를 멈추지 않는다**(2026-12-13 점검: 상태 파일 하나가 깨지면 모든 파이프라인의 실행 등록과
지연 감시가 함께 멈췄다).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.config import BACKEND_DIR, get_settings
from app.modules.relay import alerts, services
from tests.api.test_relay import _definition, _slug


def _broken(slug: str) -> None:
    """반쯤 쓰다 만 상태 파일 — 디스크가 찼거나 사람이 손으로 고치다 틀렸다."""
    folder = get_settings().relay_work_dir / slug
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "state.json").write_text('{"pending": {"job_id": ', encoding="utf-8")


def test_상태_파일이_깨진_파이프라인만_건너뛰고_나머지는_넣는다(
    registry: Path, db: Session
) -> None:
    good, bad = _slug(), _slug()
    _definition(registry, good, schedule={"every_minutes": 60})
    _definition(registry, bad, schedule={"every_minutes": 60})
    _broken(bad)

    failed: list[str] = []
    queued = services.enqueue_due(db, failed=failed)
    assert good in queued and bad not in queued
    assert len(failed) == 1 and failed[0].startswith(f"{bad}(실행 등록")

    failed.clear()
    alerts.watch_late(db, failed=failed)  # 예외 없이 끝난다
    assert [one.split("(")[0] for one in failed] == [bad]

    failed.clear()
    services.settle_all(db, failed)
    assert [one.split("(")[0] for one in failed] == [bad]


def _due_script() -> ModuleType:
    path = BACKEND_DIR / "scripts" / "relay_due.py"
    spec = importlib.util.spec_from_file_location("relay_due_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_단계_하나가_실패해도_뒤_단계는_돌고_종료_코드로_알린다(
    registry: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = _due_script()
    called: list[str] = []

    def down(*_args: Any) -> dict[str, Any]:
        raise OSError("대상 조회 중 네트워크 오류")

    def record(name: str, value: Any) -> Any:
        def fn(*_args: Any, **_kwargs: Any) -> Any:
            called.append(name)
            return value

        return fn

    monkeypatch.setattr(script.targets, "refresh", down)
    monkeypatch.setattr(script.services, "settle_all", record("settle", []))
    monkeypatch.setattr(script.services, "enqueue_due", record("enqueue", ["p1"]))
    monkeypatch.setattr(script.alerts, "watch_late", record("late", []))
    monkeypatch.setattr(script.digest, "send_if_due", record("digest", None))

    assert script.main() == 1
    assert called == ["settle", "enqueue", "late", "digest"]
    out = capsys.readouterr().out
    assert "작업 추가: p1" in out and "대상 조회: 대상 조회 중 네트워크 오류" in out
