"""적용 취소 — 중계의 적용 작업을 취소하면 **대상 SP 의 적용 작업에도 취소를 보낸다**
(2026-12-13 점검: 화면은 「취소됨」 인데 대상에서는 적용이 끝까지 돌았다).

대상은 SP 의 작업 API 를 흉내 낸 `SEND` — 계획 작업의 `applied_by` 가 적용 작업이다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.modules.jobs.services import Cancelled, Lost
from app.modules.relay import jobs as relay_jobs
from relay_core import autoapply, sp
from relay_core.definition import Target
from relay_core.state import Pending, Workdir
from relay_core.submit import Submitter
from tests.unit.test_relay_rest import _pipeline

TARGET = Target(name="sp", server="http://sp.test", token="x")


def _sp(
    monkeypatch: pytest.MonkeyPatch, plan: dict[str, Any], cancel: tuple[int, Any]
) -> list[str]:
    asked: list[str] = []

    def send(method: str, url: str, *_args: Any, **_kw: Any) -> tuple[int, Any]:
        asked.append(f"{method} {url.removeprefix('http://sp.test')}")
        if method == "GET":
            return 200, plan
        return cancel

    monkeypatch.setattr(sp.pipeline, "SEND", send)
    return asked


@pytest.mark.parametrize(
    ("plan", "cancel", "answer"),
    [
        ({"applied_by": "c1"}, (200, {"status": "cancelled"}), "cancelled"),
        (
            {"applied_by": "c1"},
            (200, {"status": "running", "cancel_requested": True}),
            "requested",
        ),
        (
            {"applied_by": "c1"},
            (409, {"error": {"message": "이미 끝난 작업입니다."}}),
            "finished",
        ),
        ({"applied_by": None}, (500, None), "none"),
    ],
)
def test_대상의_적용_작업에_취소를_보낸다(
    monkeypatch: pytest.MonkeyPatch, plan: dict[str, Any], cancel: tuple[int, Any], answer: str
) -> None:
    asked = _sp(monkeypatch, plan, cancel)
    assert Submitter(TARGET).cancel_apply("p1") == answer
    expected = ["GET /api/jobs/p1"] + (
        ["POST /api/jobs/c1/cancel"] if plan["applied_by"] else []
    )
    assert asked == expected


def _waiting(tmp_path: Path) -> Workdir:
    work = Workdir(tmp_path / "work", "t")
    state = work.load_state()
    state.pending = Pending(
        run="runs/1", send="sends/1", job_id="p1", ok=True, digest="d", summary="", at=""
    )
    work.save_state(state)
    return work


def test_적용을_기다리다_취소되면_대상에도_취소를_보내고_이력에_남긴다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _sp(monkeypatch, {"applied_by": "c1"}, (200, {"status": "running"}))
    work = _waiting(tmp_path)
    state = work.load_state()
    state.auto = "sends/1"  # 자동 적용이 시작한 계획이다
    work.save_state(state)
    pipeline = _pipeline(tmp_path, [])

    with pytest.raises(Cancelled), relay_jobs._cancels_target(pipeline, work):
        raise Cancelled()
    # 사람이 멈췄다 — 다음 실행이 그 적용을 잇지 않는다.
    assert not autoapply.unfinished(work.load_state())
    assert asked[-1] == "POST /api/jobs/c1/cancel"
    last = work.load_state().history[-1]
    assert last["event"] == "apply_cancelled" and last["target"] == "requested"
    assert last["reasons"] == [relay_jobs.TARGET_CANCEL["requested"]]

    # 남이 되살려 집은 작업(`Lost`)은 그쪽이 계속 돈다 — 대상의 적용을 취소하지 않는다.
    asked.clear()
    with pytest.raises(Lost), relay_jobs._cancels_target(pipeline, work):
        raise Lost()
    assert asked == []
