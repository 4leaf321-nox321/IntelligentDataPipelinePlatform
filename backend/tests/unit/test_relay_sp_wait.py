"""대상 SP 의 작업 기다리기(`relay_core.sp.wait_job`) — 「실행 중」 인 채 진행이 멎으면 끝없이
기다리지 않는다(2026-12-13 점검). 틀의 파일은 고치지 않고 그 함수 자리에 넣는다.
"""

from __future__ import annotations

from typing import Any

import pytest

from relay_core import sp


def _answers(monkeypatch: pytest.MonkeyPatch, *jobs: dict[str, Any]) -> list[str]:
    """대상이 차례로 돌려줄 작업 상태 — 마지막 것을 계속 돌려준다."""
    asked: list[str] = []
    queue = list(jobs)

    def send(_server: str, method: str, url: str, *_args: Any, **_kw: Any) -> tuple[int, Any]:
        asked.append(f"{method} {url}")
        return 200, queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(sp.pipeline, "_send", send)
    monkeypatch.setattr(sp.pipeline, "WAIT", lambda _seconds: None)
    return asked


def _running(stage: str, done: int) -> dict[str, Any]:
    return {"status": "running", "progress": {"stage": stage, "done": done, "total": 10}}


def test_틀의_자리에_들어가_묶음_보내기도_같은_기다리기를_쓴다() -> None:
    assert sp.pipeline._wait_job is sp.wait_job


def test_진행이_바뀌는_동안은_기다리고_끝나면_그_작업을_돌려준다(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sp, "STALL_SECONDS", sp.pipeline.POLL_SECONDS * 3)
    steps = [_running("적용", n) for n in range(8)]
    asked = _answers(monkeypatch, *steps, {"status": "done", "result": {"applied": True}})
    job = sp.wait_job("http://sp.test", "t", {"id": "j1"})
    assert job["result"] == {"applied": True}
    assert len(asked) == 9 and asked[0] == "GET http://sp.test/api/jobs/j1"


def test_실행_중인_채_진행이_멎으면_기다리기를_그만둔다(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sp, "STALL_SECONDS", 120.0)
    asked = _answers(monkeypatch, _running("적용", 1), _running("적용", 2))
    with pytest.raises(sp.pipeline.Stop) as stopped:
        sp.wait_job("http://sp.test", "t", {"id": "j1"}, who="대상 SP")
    message = str(stopped.value)
    assert "대상 SP의 작업(j1)이 2분 동안 '적용' 단계에서 진행이 없어" in message
    # 진행이 2 에서 멎은 뒤 120초(1.5초 간격 80번)를 더 보고 그만둔다.
    assert len(asked) == 2 + int(120 / sp.pipeline.POLL_SECONDS)


def test_실패_취소는_그_까닭으로_멈춘다(monkeypatch: pytest.MonkeyPatch) -> None:
    _answers(monkeypatch, {"status": "failed", "error": "디스크 부족"})
    with pytest.raises(sp.pipeline.Stop, match="실패했습니다: 디스크 부족"):
        sp.wait_job("http://sp.test", "t", {"id": "j1"})
