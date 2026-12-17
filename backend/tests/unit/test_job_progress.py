"""작업의 진행 보고(`jobs.services.progress_reporter`) — DB 가 잠깐 끊겨도 몇 시간째 도는
작업을 버리지 않는다(2026-12-13 점검). 끊김이 길면 그때는 실패로 끝낸다.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from app.config import get_settings
from app.modules.jobs import services


def _script(monkeypatch: pytest.MonkeyPatch, answers: list[Any]) -> None:
    def report(*_args: Any) -> bool:
        one = answers.pop(0)
        if isinstance(one, Exception):
            raise one
        return bool(one)

    monkeypatch.setattr(services, "report_progress", report)


def _down() -> OperationalError:
    return OperationalError("UPDATE jobs", {}, Exception("server closed the connection"))


def test_한_번의_끊김은_건너뛰고_다음_보고가_취소를_본다(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _script(monkeypatch, [_down(), False, True])
    progress = services.progress_reporter(uuid.uuid4(), "w1")
    progress("변환", 1, 3)  # 끊김 — 작업은 이어 간다
    progress("변환", 2, 3)
    with pytest.raises(services.Cancelled):
        progress("변환", 3, 3)


def test_끊김이_멎은_작업의_기준보다_길면_실패로_끝낸다(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "worker_stale_seconds", 0)
    _script(monkeypatch, [_down(), _down()])
    progress = services.progress_reporter(uuid.uuid4(), "w1")
    progress("적용", 0, 0)
    with pytest.raises(OperationalError):
        progress("적용", 0, 0)
