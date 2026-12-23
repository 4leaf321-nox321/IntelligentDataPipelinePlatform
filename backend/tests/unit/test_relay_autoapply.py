"""자동 적용 — 사람이 켠 기준을 **모두** 넘은 계획만 적용하고, 못 넘으면 까닭을 남기고
기다린다.

원천 · 대상은 `test_relay_rest` 의 것 그대로(가짜 원천 · 가짜 제출기).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from relay_core import autoapply, runner
from relay_core.adapters.rest import RestSource
from relay_core.autoapply import AutoApplyError, Policy, check
from relay_core.state import Workdir
from tests.unit import test_relay_parts as split_tests
from tests.unit.test_relay_parts import small_parts  # noqa: F401 - 픽스처
from tests.unit.test_relay_rest import ROWS, FakeSubmitter, _pipeline


def test_기준은_켜야_있고_모르는_칸은_거절한다() -> None:
    assert check(None) is None and check(False) is None
    assert check(True) == Policy(after_manual=3, max_changes=500, allow_gone=False)
    assert check({"max_changes": 10}) == Policy(max_changes=10)
    # null 은 건수 제한 없음 — 빠진 것(기본 500)과 다르다.
    assert check({"max_changes": None}) == Policy(max_changes=None)
    assert check({"after_manual": 2}).max_changes == 500  # type: ignore[union-attr]
    for wrong in (
        {"after_manual": 0},
        {"max_changes": -1},
        {"max_changes": "all"},
        {"max_changes": True},
        {"allow_gone": "yes"},
        {"x": 1},
        3,
    ):
        with pytest.raises(AutoApplyError):
            check(wrong)
    assert autoapply.label(None) == "미사용"
    assert "3회 이후" in autoapply.label(Policy())
    assert "변경 500건 이하" in autoapply.label(Policy())
    assert "변경 건수 제한 없음" in autoapply.label(Policy(max_changes=None))


def _run(pipeline: Any, work: Workdir, fake: FakeSubmitter, policy: Policy) -> runner.Outcome:
    outcome = runner.run(pipeline, work, fake)  # type: ignore[arg-type]
    return autoapply.after_run(pipeline, work, outcome, policy, fake)  # type: ignore[arg-type]


def test_사람이_정한_횟수만큼_적용한_뒤부터_자동이다(tmp_path: Path) -> None:
    rows = [dict(one) for one in ROWS]
    work = Workdir(tmp_path / "work", "t")
    fake = FakeSubmitter()
    policy = Policy(after_manual=1)

    first = _run(_pipeline(tmp_path, rows), work, fake, policy)
    assert first.status == "planned" and "자동 적용 보류" in first.message
    skipped = work.load_state().history[-1]
    assert skipped["event"] == "auto_skipped" and "0회" in skipped["reasons"][0]

    assert runner.apply(_pipeline(tmp_path, rows), work, fake).status == "applied"  # type: ignore[arg-type]

    rows[0].update(name="갤럭시 S", updated_at="2026-11-04T00:00:00Z")
    later = _run(_pipeline(tmp_path, rows), work, fake, policy)
    assert later.status == "applied" and "자동 적용" in later.message, later.message
    state = work.load_state()
    assert state.pending is None and state.history[-1] == {
        **state.history[-1],
        "event": "applied",
        "by": "auto",
    }
    # 자동으로 한 것은 「사람이 적용한 것」 이 아니다
    assert autoapply.manual_applies(state) == 1


def test_변경이_많거나_지움이_있으면_사람에게_넘긴다(tmp_path: Path) -> None:
    rows = [dict(one) for one in ROWS]
    work = Workdir(tmp_path / "work", "t")
    fake = FakeSubmitter()
    runner.run(_pipeline(tmp_path, rows), work, fake)  # type: ignore[arg-type]
    runner.apply(_pipeline(tmp_path, rows), work, fake)  # type: ignore[arg-type]

    rows[0].update(name="갤럭시 S", updated_at="2026-11-04T00:00:00Z")
    rows[2].update(deleted=True, updated_at="2026-11-04T00:00:01Z")
    pipeline = _pipeline(tmp_path, rows)
    pipeline.adapter.source = RestSource(
        **{**pipeline.adapter.source.__dict__, "deleted": "deleted"}
    )
    strict = _run(pipeline, work, fake, Policy(after_manual=1, max_changes=0))
    assert strict.status == "planned"
    reasons = work.load_state().history[-1]["reasons"]
    assert any("기준 0건" in one for one in reasons) and any("삭제" in one for one in reasons)

    # 건수 제한을 풀어도 지움은 따로 본다(`allow_gone`).
    state = work.load_state()
    assert state.pending is not None
    unlimited = autoapply.decide(
        Policy(after_manual=1, max_changes=None),
        state,
        runner.Outcome(
            "planned", "", counts={"objects": {"m": {"created": 10**6, "gone": 1}}}
        ),
    )
    assert unlimited == ["삭제 1건이 포함되어 있습니다"]

    # 같은 계획이 기다리는 중 — 다시 돌아도 「waiting」 이라 자동 적용을 다시 보지 않는다
    again = _run(pipeline, work, fake, Policy(after_manual=1, allow_gone=True))
    assert again.status == "waiting"


class _Cuts(FakeSubmitter):
    """적용하는 도중에 연결이 끊기는 대상 — `cut` 번째 적용에서."""

    cut = 0

    def apply(self, job_id: str) -> dict[str, Any]:
        self.cut -= 1
        if self.cut == 0:
            raise ConnectionError("대상에 연결할 수 없습니다")
        return super().apply(job_id)


def test_적용하다_끊긴_자동_적용은_다음_실행이_잇는다(tmp_path: Path) -> None:
    """원천이 그대로라 다음 실행(자동 재시도)은 「같은 계획이 대기 중」 으로 끝난다 — 예전에는
    기준을 넘은 계획이 사람을 기다린 채 남았다."""
    rows = [dict(one) for one in ROWS]
    work, fake, policy = Workdir(tmp_path / "work", "t"), _Cuts(), Policy(after_manual=1)
    runner.run(_pipeline(tmp_path, rows), work, fake)  # type: ignore[arg-type]
    runner.apply(_pipeline(tmp_path, rows), work, fake)  # type: ignore[arg-type]

    rows[0].update(name="갤럭시 S", updated_at="2026-11-04T00:00:00Z")
    fake.cut = 1
    with pytest.raises(ConnectionError):
        _run(_pipeline(tmp_path, rows), work, fake, policy)
    state = work.load_state()
    assert state.pending is not None and autoapply.unfinished(state)

    # 정의에서 자동 적용을 껐거나 기준을 못 넘으면 잇지 않는다.
    strict = Policy(after_manual=9)
    held = _run(_pipeline(tmp_path, rows), work, fake, strict)
    assert held.status == "waiting" and "자동 적용 보류" in held.message

    previews = len(fake.previews)
    again = _run(_pipeline(tmp_path, rows), work, fake, policy)
    assert again.status == "applied" and len(fake.previews) == previews
    state = work.load_state()
    assert state.pending is None and state.history[-1]["by"] == "auto"
    assert not autoapply.unfinished(state)


@pytest.mark.usefixtures("small_parts")
def test_나눠_보내다_끊긴_자동_적용은_그_조각부터_잇는다(tmp_path: Path) -> None:
    rows = split_tests._rows()
    pipeline = split_tests._split_pipeline(tmp_path, rows)
    work, fake = Workdir(tmp_path / "work", "t"), _Cuts()
    policy = Policy(after_manual=1, max_changes=None)
    # 사람이 한 번 적용한 것으로 — 첫 적재는 자동으로 하지 않는다.
    state = work.load_state()
    state.history.append({"event": "applied", "by": "user"})
    work.save_state(state)

    fake.cut = 2  # 첫 조각은 들어가고 둘째에서 끊긴다
    with pytest.raises(ConnectionError):
        _run(pipeline, work, fake, policy)
    pending = work.load_state().pending
    assert pending is not None and pending.part == 1 and pending.total > 2

    again = _run(pipeline, work, fake, policy)
    assert again.status == "applied", again.message
    state = work.load_state()
    assert state.pending is None and state.applied_run == pending.run
    assert len(fake.applied_jobs) == pending.total  # 들어간 조각을 다시 넣지 않았다
