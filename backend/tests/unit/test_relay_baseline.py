"""기준 출력을 믿어도 되나(`relay_core.baseline`) — 정의의 대상을 바꿨거나, 다른 파이프라인이
같은 타입을 보냈으면 그 기준과 견주지 않는다.

끝의 무작위 시험은 파이프라인 여럿이 타입을 주고받고 대상을 옮기는 동안, 누구도 남의 객체를
끄지 않고 끝에는 대상이 그 타입을 채우는 파이프라인의 원천과 같아지는지 본다. 다른 파이프라인의
일은 실제 코드(`overlap.elsewhere`)가 모은다.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.modules.relay import overlap, services
from relay_core import autoapply, baseline, incremental, intake, reconcile, runner, sp, unread
from relay_core.definition import Others, Pipeline, Target, server_key
from relay_core.describe import Described
from relay_core.records import SourceRecord
from relay_core.retract import RetractError, Scope, resume, retract
from relay_core.state import Pending, State, Workdir
from relay_core.submit import SubmitError
from tests.unit.test_relay_core import RECIPE
from tests.unit.test_relay_intake import _Adapter, _model
from tests.unit.test_relay_reconcile import FakeReader
from tests.unit.test_relay_rest import FakeSubmitter

HUB, OTHER_HUB = "http://hub.example", "http://other.example:8443/sp"
LATER, EARLIER = "9999", "0001"


def _recipe(*types: str) -> dict[str, Any]:
    """그 타입들을 같은 행에서 채운다 — 타입마다 같은 타입의 앞 모델로 관계 하나."""
    one, link = RECIPE["types"][0], RECIPE["relations"][0]
    return {
        **copy.deepcopy(RECIPE),
        "types": [{**copy.deepcopy(one), "type_slug": slug} for slug in types],
        "relations": [
            {
                **copy.deepcopy(link),
                "relation": f"{slug}_from",
                "type_slug": slug,
                "src": {"key_of": slug},
            }
            for slug in types
        ],
    }


def _pipeline(
    root: Path, adapter: _Adapter, *types: str, server: str = HUB, others: Others | None = None
) -> Pipeline:
    root.mkdir(parents=True, exist_ok=True)
    recipe = root / f"{'-'.join(types)}.table.json"
    recipe.write_text(json.dumps(_recipe(*types), ensure_ascii=False), encoding="utf-8")
    return Pipeline(
        slug="t",
        source="plm",
        adapter=adapter,  # type: ignore[arg-type]
        recipe=recipe,
        target=Target(name="sp", server=server, token="x"),
        path=root / "pipeline.json",
        others=others or Others(),
    )


@dataclasses.dataclass
class Bench:
    """원천 셋(`M001` …)에서 `lot` · `line` 을 채워 적용까지 마친 파이프라인 하나."""

    root: Path
    adapter: _Adapter
    work: Workdir
    fake: FakeSubmitter

    def run(self, *types: str, others: Others | None = None, server: str = HUB) -> Any:
        made = _pipeline(self.root, self.adapter, *types, server=server, others=others)
        return runner.run(made, self.work, self.fake)  # type: ignore[arg-type]

    def apply(self, *types: str, others: Others | None = None, server: str = HUB) -> Any:
        made = _pipeline(self.root, self.adapter, *types, server=server, others=others)
        return runner.apply(made, self.work, self.fake)  # type: ignore[arg-type]

    @property
    def state(self) -> State:
        return self.work.load_state()


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    adapter = _Adapter()
    adapter.records = [_model(1), _model(2, base="M001"), _model(3)]
    made = Bench(tmp_path, adapter, Workdir(tmp_path / "work", "t"), FakeSubmitter())
    assert made.run("lot", "line").status == "planned"
    assert made.apply("lot", "line").status == "applied"
    return made


def _graves(run: Path) -> list[str]:
    graves = sp.pipeline.load(run).tombstones or {}
    return sorted(
        {
            str(one["type_slug"])
            for kind in ("objects", "relations")
            for one in graves.get(kind, [])
        }
    )


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("http://hub.example", "https://HUB.example/"),
        ("http://hub.example:80", "http://hub.example"),
        ("https://hub.example:443/sp/", "https://hub.example/sp"),
        ("hub.example:8080", "http://hub.example:8080"),
        ("http://[::1]:8087", "http://[::1]:8087/"),
    ],
)
def test_같은_대상을_다르게_적은_주소는_하나로_본다(one: str, other: str) -> None:
    assert server_key(one) == server_key(other) != ""


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("http://hub.example", "http://hub.example:8080"),
        ("http://hub.example/a", "http://hub.example/b"),
        ("http://hub.example", "http://10.0.0.1"),  # 같은지 알 수 없다
        ("http://hub.example:port", "http://hub.example"),
    ],
)
def test_다른_대상은_다르게_본다(one: str, other: str) -> None:
    assert server_key(one) != server_key(other)
    assert server_key("") == ""


# --- 다른 파이프라인이 이어받은 타입 ---------------------------------------------------------


def test_이제_다른_파이프라인이_채우는_타입은_무덤_없이_손을_뗀다(bench: Bench) -> None:
    """옛 파이프라인을 다시 쓰며 레시피에서 그 타입을 뺐다 — 기준에는 남아 있다."""
    alone = bench.run("line")
    assert alone.counts["objects"]["lot"]["gone"] == 3  # 이어받은 쪽이 없으면 사용 중지다
    assert bench.state.pending is not None

    said = bench.run("line", others=Others(fills={"lot": "heir"}))
    assert said.status == "nothing", said.message
    assert "lot 타입은 heir 파이프라인이 전송하는 타입입니다" in said.message
    assert "취소했습니다" in said.message  # 앞서 만든 「모두 사용 중지」 계획
    state = bench.state
    assert state.pending is None and state.applied_run and state.applied_run.endswith("-left")
    assert baseline.types_in(bench.work.path(state.applied_run)) == {"line"}
    assert [one["event"] for one in state.history][-2:] == ["released", "nothing"]

    # 한 번 손을 뗐으면 끝이다 — 남은 타입은 여느 때처럼 바뀐 것만 간다.
    bench.adapter.records = [_model(1, kind="B"), _model(2, base="M001")]
    after = bench.run("line", others=Others(fills={"lot": "heir"}))
    assert after.status == "planned" and "heir" not in after.message
    assert after.counts["objects"] == {
        "line": {"created": 0, "changed": 1, "unchanged": 1, "gone": 1}
    }
    assert bench.apply("line", others=Others(fills={"lot": "heir"})).status == "applied"
    assert bench.run("line").status == "nothing"


def test_나중에_다른_파이프라인이_보낸_타입은_전부_다시_보낸다(bench: Bench) -> None:
    """옛 → 새 → 옛으로 되돌렸다. 대상에는 새 것이 보낸 값이 있다."""
    heir = Others(landed={"lot": (LATER, "heir")})
    said = bench.run("lot", "line", others=heir)
    assert said.status == "planned", said.message
    assert "heir 파이프라인이 전송했습니다" in said.message
    assert said.counts["objects"] == {
        "lot": {"created": 3, "changed": 0, "unchanged": 0, "gone": 0},
        "line": {"created": 0, "changed": 0, "unchanged": 3, "gone": 0},
    }
    assert said.counts["relations"]["lot"]["created"] == 1
    rows = [
        row
        for batch in sp.pipeline.load(bench.fake.previews[-1]).objects
        for row in batch.rows
    ]
    assert {one["status"] for one in rows} == {"active"}  # 그쪽이 껐으면 되살린다

    assert bench.apply("lot", "line", others=heir).status == "applied"
    # 우리가 나중에 보냈다 — 같은 까닭으로 다시 보내지 않는다.
    state = bench.state
    past = Others(landed={"lot": (max(state.loaded.values()), "heir")})
    assert bench.run("lot", "line", others=past).status == "nothing"


def test_나눠_보내는_사이에_다른_파이프라인이_보냈으면_전부_다시_보낸다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """앞 조각의 객체는 그쪽 값으로 덮였다 — 마지막 조각의 때만 보면 우리 값으로 안다."""
    monkeypatch.setattr(runner, "MB", 1)
    adapter = _Adapter()
    adapter.records = [_model(1), *(_model(n, base="M001") for n in range(2, 31))]
    work, fake = Workdir(tmp_path / "work", "t"), _Cut(after=1)
    made = _pipeline(tmp_path, adapter, "lot")
    made = dataclasses.replace(made, target=dataclasses.replace(made.target, part_mb=2500))
    assert runner.run(made, work, fake).status == "planned"  # type: ignore[arg-type]
    with pytest.raises(SubmitError):
        runner.apply(made, work, fake)  # type: ignore[arg-type]
    pending = work.load_state().pending
    assert pending is not None and pending.part == 1 and pending.total > 2

    heir = Others(landed={"lot": (baseline._now(), "heir")})
    made = dataclasses.replace(made, others=heir)
    assert runner.apply(made, work, fake).status == "applied"  # type: ignore[arg-type]
    said = runner.run(made, work, fake)  # type: ignore[arg-type]
    assert said.counts["objects"]["lot"]["created"] == 30, said.message


def test_대상_화면에서_적용한_계획은_언제_들어갔는지_모르니_전부_다시_보낸다(
    bench: Bench,
) -> None:
    """옛 파이프라인의 계획을 SP 에서 적용했고, 그 뒤 새 파이프라인이 보냈다. 옛 것을 다시
    쓰며 알아챈 때는 그보다 나중이다."""
    again = Bench(
        bench.root, bench.adapter, Workdir(bench.root / "work2", "t"), FakeSubmitter()
    )
    assert again.run("lot").status == "planned"
    pending = again.state.pending
    assert pending is not None
    again.fake.applied_jobs.add(pending.job_id)
    heir = Others(landed={"lot": (baseline._now(), "heir")})
    said = again.run("lot", others=heir)
    assert said.counts["objects"]["lot"]["created"] == 3, said.message
    assert "heir" in said.message
    # 남에게는 방금 들어간 것이다 — 그쪽도 제 기준을 믿지 않는다.
    assert again.state.landed["hub.example"]["lot"] > heir.landed["lot"][0]
    # 다른 파이프라인이 그 타입을 보낸 적이 없으면 여느 때와 같다.
    assert again.apply("lot").status == "applied"
    assert again.run("lot").status == "nothing"


def test_전에_보낸_파이프라인이_있어도_우리가_나중이면_그대로_믿는다(bench: Bench) -> None:
    before = Others(landed={"lot": (EARLIER, "old"), "line": (EARLIER, "old")})
    assert bench.run("lot", "line", others=before).status == "nothing"
    assert not bench.state.applied_run or not bench.state.applied_run.endswith("-left")


def test_모든_타입을_이어받았으면_기준이_없는_것이다(bench: Bench) -> None:
    taken = Others(landed={"lot": (LATER, "heir"), "line": (LATER, "heir")})
    said = bench.run("lot", "line", others=taken)
    assert said.status == "planned" and bench.state.applied_run is None
    assert [one["created"] for one in said.counts["objects"].values()] == [3, 3]


def test_두_번에_나눠_손을_떼도_남은_타입의_기준은_온전하다(bench: Bench) -> None:
    others = Others(fills={"lot": "heir"})
    work, state = bench.work, bench.state
    fake: Any = bench.fake
    assert baseline.release(work, state, others, fake)
    first = state.applied_run
    assert baseline.release(work, state, others, fake) == ""  # 두 번 하지 않는다
    assert state.applied_run == first and set(state.loaded) == {"line"}
    manifest = json.loads(work.path(f"{first}/bundle.json").read_text(encoding="utf-8"))
    assert manifest["objects_order"] == ["line"]
    state.applied_run = f"{first}"
    assert baseline.release(work, state, Others(fills={"line": "heir"}), fake)
    assert state.applied_run is None and state.loaded == {}


def test_실행의_출력은_건드리지_않아_다음_증분_변환이_이어진다(bench: Bench) -> None:
    """기준 폴더에서 바로 지우면, 거기 이어 붙이는 다음 증분 변환에서 그 타입이 사라진다."""
    bench.adapter.records = [_model(1, kind="B"), _model(2, base="M001"), _model(3)]
    bench.adapter.full = False
    said = bench.run("lot", "line", others=Others(landed={"lot": (LATER, "heir")}))
    assert "증분 변환" in said.message, said.message
    assert said.counts["objects"]["lot"]["created"] == 3
    assert said.counts["objects"]["line"] == {
        "created": 0,
        "changed": 1,
        "unchanged": 2,
        "gone": 0,
    }
    assert incremental.index_run(bench.work)


def test_옛_기준에서_나온_계획은_적용하지_않는다(bench: Bench) -> None:
    """레시피에서 타입을 뺀 계획이 기다리는 사이에 다른 파이프라인이 그 타입을 이어받았다."""
    assert bench.run("line").status == "planned"
    done = set(bench.fake.applied_jobs)
    said = bench.apply("line", others=Others(fills={"lot": "heir"}))
    assert said.status == "blocked", said.message
    assert "heir" in said.message and "다시 실행" in said.message
    assert bench.fake.applied_jobs == done and bench.state.pending is None

    # 기준에 없어도(첫 적재가 기다리던 중) 그 타입이 든 계획은 남의 객체를 덮는다.
    again = Bench(
        bench.root, bench.adapter, Workdir(bench.root / "work2", "t"), FakeSubmitter()
    )
    assert again.run("lot", "line").status == "planned"
    assert again.apply("line", others=Others(fills={"lot": "heir"})).status == "blocked"
    assert again.fake.applied_jobs == set()
    # 이어받은 쪽의 첫 계획은 막지 않는다 — 앞의 파이프라인이 그 타입을 보낸 적이 있을 뿐이다.
    assert again.run("lot", "line").status == "planned"
    old = Others(landed={"lot": (LATER, "old"), "line": (LATER, "old")})
    assert again.apply("lot", "line", others=old).status == "applied"


def test_대상에서_이미_적용한_계획은_기준으로_올린_뒤에_본다(bench: Bench) -> None:
    others = Others(fills={"lot": "heir"})
    assert bench.run("line").status == "planned"
    pending = bench.state.pending
    assert pending is not None
    bench.fake.applying_jobs.add(pending.job_id)  # 대상에서 적용하는 중 — 손대지 않는다
    assert bench.apply("line", others=others).status == "waiting"
    assert bench.run("line", others=others).status == "waiting"
    assert bench.state.pending == pending

    bench.fake.applying_jobs.clear()
    bench.fake.applied_jobs.add(pending.job_id)
    assert bench.apply("line", others=others).status == "applied"
    assert bench.state.pending is None


class _Cut(FakeSubmitter):
    """적용을 `after` 번 한 뒤 한 번 끊긴다."""

    def __init__(self, after: int) -> None:
        super().__init__()
        self.after = after

    def apply(self, job_id: str) -> dict[str, Any]:
        self.after -= 1
        if self.after == -1:
            raise SubmitError("대상이 끊겼다")
        return super().apply(job_id)


class _Mute(FakeSubmitter):
    """대상에 닿지 않는다 — 적용했는지 모른다."""

    def applying(self, job_id: str) -> bool | None:
        return None

    landed = applying


def test_적용했는지_모르면_계획을_거두지_않고_멈춘다(bench: Bench) -> None:
    assert bench.run("line").status == "planned"
    before = bench.state
    mute: Any = _Mute()
    made = _pipeline(bench.root, bench.adapter, "line", others=Others(fills={"lot": "heir"}))
    for step in (runner.run, runner.apply):
        with pytest.raises(baseline.Unsettled, match="연결할 수 없어"):
            step(made, bench.work, mute)
    assert bench.state == before and mute.previews == []


def test_대조와_회수도_이어받은_타입은_보지_않는다(bench: Bench) -> None:
    others = Others(fills={"lot": "heir"})
    made = _pipeline(bench.root, bench.adapter, "line", others=others)
    reader: Any = FakeReader({"lot": [], "line": []}, {})
    fake: Any = bench.fake
    report = reconcile.compare(made, bench.work, reader, fake)
    assert set(report.types) == {"line"} and report.types["line"].missing
    assert "heir" in report.summary()

    said = retract(made, bench.work, Scope(all=True), submit=fake)
    assert said.status == "planned", said.message
    assert _graves(bench.fake.previews[-1]) == ["line"]


def test_이어받은_타입뿐이면_대조할_기준이_없다고_말한다(bench: Bench) -> None:
    others = Others(landed={"lot": (LATER, "heir"), "line": (LATER, "heir")})
    made = _pipeline(bench.root, bench.adapter, "lot", "line", others=others)
    reader: Any = FakeReader({}, {})
    report = reconcile.compare(made, bench.work, reader, bench.fake)  # type: ignore[arg-type]
    assert report.problems and "heir" in report.summary()
    assert "적용한 후 대조하세요" in report.summary()
    said = reconcile.resync(made, bench.work, reader, bench.fake)  # type: ignore[arg-type]
    assert said.status == "blocked"


def test_못_읽던_칸의_기록도_그_타입의_것은_뺀다(bench: Bench) -> None:
    run = bench.work.path(str(bench.state.applied_run))
    (run / unread.FILE).write_text(
        json.dumps({"lot": {"model_kind": ["M001"]}, "line": {"model_kind": ["M002"]}}),
        encoding="utf-8",
    )
    state, fake = bench.state, bench.fake
    baseline.release(bench.work, state, Others(fills={"lot": "heir"}), fake)  # type: ignore[arg-type]
    left = bench.work.path(str(state.applied_run)) / unread.FILE
    assert json.loads(left.read_text(encoding="utf-8")) == {"line": {"model_kind": ["M002"]}}
    assert len(json.loads((run / unread.FILE).read_text(encoding="utf-8"))) == 2


# --- 대상을 바꿨다 ---------------------------------------------------------------------------


def test_대상을_바꾸면_새_대상에_전부_보낸다(bench: Bench) -> None:
    bench.adapter.records[0] = _model(1, kind="B")
    assert bench.run("lot", "line").status == "planned"  # 옛 대상의 계획이 기다린다
    waiting = bench.state.pending
    assert waiting is not None
    bench.work.write_json("reconcile.json", {"drift": 3})
    size = bench.work.mirror_size()

    said = bench.run("lot", "line", server=OTHER_HUB)
    assert said.status == "planned", said.message
    assert [one["created"] for one in said.counts["objects"].values()] == [3, 3]
    assert "hub.example → other.example:8443/sp" in said.message
    assert waiting.job_id[:8] in said.message and "이전 대상" in said.message
    state = bench.state
    assert state.applied_run is None and state.applied_at is None
    assert state.server == "other.example:8443/sp" and bench.work.mirror_size() == size
    assert bench.work.read_json("reconcile.json") is None
    assert set(state.landed["hub.example"]) == {"lot", "line"}  # 거기 보낸 것은 거기 있다

    # 새 대상의 첫 적재를 옛 대상에서 쌓은 「사람 적용 N번」 으로 자동 적용하지 않는다.
    assert autoapply.manual_applies(state) == 0
    assert bench.apply("lot", "line", server=OTHER_HUB).status == "applied"
    assert autoapply.manual_applies(bench.state) == 1
    assert bench.run("lot", "line", server=OTHER_HUB).status == "nothing"


def test_주소를_다르게_적은_것은_대상을_바꾼_것이_아니다(bench: Bench) -> None:
    assert bench.run("lot", "line", server="https://HUB.example:443/").status == "nothing"


def test_대상을_바꾼_뒤의_적용_대조_회수는_옛_계획을_묻지_않는다(bench: Bench) -> None:
    class Strict(FakeSubmitter):
        def landed(self, job_id: str) -> bool | None:
            raise AssertionError(f"새 대상에 옛 대상의 계획을 물었다: {job_id}")

        applying = applied = landed

    bench.adapter.records[0] = _model(1, kind="B")
    strict, reader = Strict(), FakeReader({}, {})
    made = _pipeline(bench.root, bench.adapter, "lot", "line", server=OTHER_HUB)
    saved = (bench.work.root / "state.json").read_text(encoding="utf-8")
    for step in (
        lambda: runner.apply(made, bench.work, strict),  # type: ignore[arg-type]
        lambda: reconcile.compare(made, bench.work, reader, strict),  # type: ignore[arg-type]
        lambda: reconcile.resync(made, bench.work, reader, strict),  # type: ignore[arg-type]
        lambda: retract(made, bench.work, Scope(all=True), submit=strict),  # type: ignore[arg-type]
    ):
        (bench.work.root / "state.json").write_text(saved, encoding="utf-8")
        assert bench.run("lot", "line").status == "planned"
        step()
        state = bench.state
        assert state.pending is None and state.applied_run is None
        assert [one["event"] for one in state.history].count("target_changed") == 1


def test_회수하고_멈춘_뒤_대상을_바꿔도_재개할_수_있다(bench: Bench) -> None:
    made = _pipeline(bench.root, bench.adapter, "lot", "line")
    fake: Any = bench.fake
    assert retract(made, bench.work, Scope(all=True), submit=fake).status == "planned"
    with pytest.raises(RetractError):
        resume(bench.work, lambda _job: None)  # 닿지 않으면 재개하지 않는다
    said = resume(bench.work, lambda _job: None, server=OTHER_HUB)
    assert "대상이 변경되었습니다" in said and bench.state.stopped is None


def test_어느_대상인지_적지_않던_상태는_지금_대상의_것이다(bench: Bench) -> None:
    """v0.2.25 까지의 상태 파일 — 올린 뒤 첫 실행이 전부를 다시 보내면 안 된다."""
    file = bench.work.root / "state.json"
    raw = json.loads(file.read_text(encoding="utf-8"))
    for name in ("server", "loaded", "landed"):
        del raw[name]
    file.write_text(json.dumps(raw), encoding="utf-8")
    assert bench.run("lot", "line").status == "nothing"
    state = bench.state
    assert state.server == "hub.example"
    assert set(state.landed["hub.example"].values()) == {state.applied_at}
    # 언제 전부 보냈는지는 모른다 — 다른 파이프라인이 보낸 적이 있으면 한 번 다시 보낸다.
    other = Others(landed={"lot": (EARLIER, "x")})
    assert bench.run("lot", "line", others=other).counts["objects"]["lot"]["created"] == 3


def test_대상을_바꿨다가_첫_실행_전에_되돌리면_그대로_잇는다(bench: Bench) -> None:
    assert not baseline.moved(dataclasses.asdict(bench.state), "http://hub.example/")
    assert baseline.moved(dataclasses.asdict(bench.state), OTHER_HUB)
    assert not baseline.moved(None, OTHER_HUB) and not baseline.moved({}, OTHER_HUB)
    assert bench.run("lot", "line").status == "nothing"


def test_상태가_가리키는_기준은_정리에서_남고_지난_것은_지운다(bench: Bench) -> None:
    others = Others(fills={"lot": "heir"})
    for number in range(4):
        bench.adapter.records[0] = _model(1, kind="AB"[number % 2], base="")
        bench.run("line", others=others)
        bench.apply("line", others=others)
    state = bench.state
    baseline.release(bench.work, state, Others(fills={"none": "x"}), bench.fake)  # type: ignore[arg-type]
    bench.work.prune(1)
    left = {one.name for one in (bench.work.root / "runs").iterdir()}
    assert str(state.applied_run).removeprefix("runs/") in left
    assert not [one for one in left if one.endswith("-left")], left


# --- 무작위 ----------------------------------------------------------------------------------


class Hub:
    """대상 SP 하나의 객체 · 관계 — 번들을 SP 의 규칙대로 반영한다(`test_relay_unread.Hub`)."""

    def __init__(self) -> None:
        self.active: dict[tuple[str, str], dict[str, Any]] = {}
        self.retired: dict[tuple[str, str], dict[str, Any]] = {}
        self.links: set[tuple[str, str, str]] = set()

    def apply(self, folder: Path) -> None:
        run = sp.pipeline.load(folder)
        for batch in run.objects:
            for row in batch.rows:
                at = (batch.type_slug, str(row["key"]))
                if at not in self.active:
                    if at in self.retired and row.get("status") != "active":
                        self.retired[at].update(self._values(row))
                        continue  # 상태를 안 실으면 사용 중지는 그대로다
                    self.active[at] = self.retired.pop(at, {})
                self.active[at].update(self._values(row))
        for batch in run.relations:
            self.links |= {(row["src"], row["relation"], row["dst"]) for row in batch.rows}
        graves = run.tombstones or {}
        for one in graves.get("relations") or []:
            self.links.discard((one["src"], one["relation"], one["dst"]))
        for one in graves.get("objects") or []:
            at = (one["type_slug"], str(one["key"]))
            if at in self.active:
                self.retired[at] = self.active.pop(at)

    @staticmethod
    def _values(row: dict[str, Any]) -> dict[str, Any]:
        return {
            name: value
            for name, value in row.items()
            if name in ("label", "model_kind") and value not in (None, "")
        }


class Port(FakeSubmitter):
    """대상 SP 하나로 난 문 — 계획 번호는 대상마다 다르고, 남의 번호를 물으면 안 된다."""

    def __init__(self, name: str) -> None:
        super().__init__()
        self.name, self.hub = name, Hub()
        self.down_at: int | None = None
        self.sent_by: dict[str, set[str]] = {}
        """타입 → 여기에 그 타입을 넣은 파이프라인들."""

    def preview(self, run: Path, *, origin: dict[str, str] | None = None) -> Any:
        plan = super().preview(run, origin=origin)
        return dataclasses.replace(plan, job_id=f"{self.name}-{len(self.previews)}")

    def landed(self, job_id: str) -> bool | None:
        assert job_id.startswith(f"{self.name}-"), (self.name, job_id)
        return super().landed(job_id)

    def applying(self, job_id: str) -> bool | None:
        assert job_id.startswith(f"{self.name}-"), (self.name, job_id)
        return super().applying(job_id)

    def apply(self, job_id: str) -> dict[str, Any]:
        if self.down_at is not None:
            self.down_at -= 1
            if self.down_at < 0:
                raise SubmitError("대상이 끊겼다")
        self.enter(job_id)
        return super().apply(job_id)

    def enter(self, job_id: str) -> None:
        folder = self.previews[int(job_id.rsplit("-", 1)[1]) - 1]
        self.hub.apply(folder)
        for slug in baseline.types_in(folder):
            self.sent_by.setdefault(slug, set()).add(folder.parent.parent.name)


@dataclasses.dataclass
class Sender:
    """파이프라인 하나 — 제 원천이 있고, 채우는 타입 · 대상 · 사용 여부가 바뀐다."""

    slug: str
    adapter: _Adapter
    types: tuple[str, ...]
    server: str
    used: bool = True

    def describe(self) -> Described:
        return Described(
            path=Path(self.slug),
            slug=self.slug,
            types=list(self.types),
            target_server=self.server,
            draft=not self.used,
            ended=not self.used,
        )


SPELLED = {
    "a": ["http://hub.example", "https://HUB.example/", "http://hub.example:80"],
    "b": ["http://other.example:8443/sp", "http://Other.example:8443/sp/"],
}
TYPES = ("lot", "line", "test")
#: 기준을 버렸거나 뺀 적이 있다 — 그 전에 보낸 것 중 원천에서 사라진 것은 대상에 남는다.
MOVED = {"target_changed", "released"}


class World:
    def __init__(
        self, root: Path, rng: random.Random, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.root, self.rng = root, rng
        self.ports = {name: Port(name) for name in SPELLED}
        self.senders: dict[str, Sender] = {}
        for slug in ("one", "two", "three"):
            adapter = _Adapter()
            made = Sender(slug, adapter, (), rng.choice(SPELLED["a"]), used=False)
            self.senders[slug] = made
            self.edit(made, first=True)
        settings = SimpleNamespace(relay_work_dir=root / "work")
        monkeypatch.setattr(overlap, "get_settings", lambda: settings)
        monkeypatch.setattr(services, "get_settings", lambda: settings)
        monkeypatch.setattr(services, "catalog", lambda _db=None: self.catalog())
        monkeypatch.setattr(runner, "MB", 1)
        self.exact, self.flaky = 0, True
        # 일은 1분에 하나씩 일어난다 — 실제 시계로는 모두 같은 초 안이다.
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        monkeypatch.setattr(runner, "_now", lambda: self.tick("%Y-%m-%dT%H:%M:%SZ"))
        monkeypatch.setattr(baseline, "_now", lambda: self.tick("%Y-%m-%dT%H:%M:%S.%fZ"))

    def tick(self, form: str) -> str:
        self.now += timedelta(milliseconds=1)
        return self.now.strftime(form)

    def catalog(self) -> list[Described]:
        return [one.describe() for one in self.senders.values()]

    def port(self, one: Sender) -> Port:
        return self.ports["a" if server_key(one.server) == "hub.example" else "b"]

    def work(self, one: Sender) -> Workdir:
        return Workdir(self.root / "work", one.slug)

    def pipeline(self, one: Sender) -> Pipeline:
        made = _pipeline(self.root / one.slug, one.adapter, *one.types, server=one.server)
        return dataclasses.replace(
            made,
            slug=one.slug,
            target=dataclasses.replace(made.target, part_mb=2500),
            others=overlap.elsewhere(None, one.slug, one.server, one.types),  # type: ignore[arg-type]
        )

    # --- 일어나는 일 ---

    def edit(self, one: Sender, first: bool = False) -> None:
        rng = self.rng
        rows = {int(row.key[1:]): row for row in one.adapter.records}
        for number in range(1, 9) if first else rng.sample(range(1, 13), 3):
            if not first and rng.random() < 0.35:
                rows.pop(number, None)
                continue
            base = rng.choice(["", *(f"M{n:03d}" for n in rows if n != number)])
            made = _model(number, kind=rng.choice("AB"), base=base)
            name = f"{one.slug} {number} {rng.randint(1, 3)}"
            rows[number] = SourceRecord(
                key=made.key, values={**made.values, "MODEL_NAME": name}
            )
        for number, row in list(rows.items()):  # 없는 것을 가리키지 않게
            if row.values["BASE"] and int(row.values["BASE"][1:]) not in rows:
                rows[number] = SourceRecord(key=row.key, values={**row.values, "BASE": ""})
        one.adapter.records = [rows[number] for number in sorted(rows)]

    def use(self, one: Sender, types: tuple[str, ...], server: str, *, force: bool) -> None:
        """버전의 사용 — 겹치면 막는다(`overlap.check`). `force` 는 이미 있던 겹침이다."""
        same = one.used and server_key(server) == server_key(one.server)
        had = set(one.types) if same else set()
        clash = overlap.others(one.slug, server, set(types) - had, self.catalog())
        if clash and not (force and not any(found.leaving for found in clash)):
            return
        one.types, one.server, one.used = types, server, True

    def run(self, one: Sender) -> None:
        if not one.used:
            return
        made, work, port = self.pipeline(one), self.work(one), self.port(one)
        runner.run(made, work, port)  # type: ignore[arg-type]
        held = intake.Accept.of(work.load_state().held)
        if held is not None:  # 사람이 [확인 후 진행]을 누른다
            runner.run(made, work, port, accept=held)  # type: ignore[arg-type]

    def apply(self, one: Sender) -> None:
        if not one.used:
            return
        port = self.port(one)
        shared = {
            slug
            for other in self.senders.values()
            if other is not one
            and other.used
            and server_key(other.server) == server_key(one.server)
            for slug in other.types
        }
        there = {at for at in port.hub.active if at[0] in shared - set(one.types)}
        if self.flaky and self.rng.random() < 0.25:
            port.down_at = self.rng.randint(0, 2)
        try:
            runner.apply(self.pipeline(one), self.work(one), port)  # type: ignore[arg-type]
        except SubmitError:
            pass
        finally:
            port.down_at = None
        # **남의 타입은 하나도 끄지 않는다.**
        assert there <= set(port.hub.active), (one.slug, there - set(port.hub.active))

    def outside(self, one: Sender) -> None:
        """SP 화면에서 적용한다 — 사용을 종료한 파이프라인의 남은 계획일 수도 있다."""
        state = self.work(one).load_state()
        pending = state.pending
        if pending is None or not pending.job_id or not pending.ok:
            return
        port = self.ports[pending.job_id.split("-")[0]]
        if pending.job_id not in port.applied_jobs:
            port.enter(pending.job_id)
            port.applied_jobs.add(pending.job_id)

    def notice(self, one: Sender) -> None:
        """5분 타이머 — 대상에서 적용한 계획을 알아챈다(`services.settle_seen`)."""
        work = self.work(one)
        state = work.load_state()
        if state.pending is None or baseline.moved(dataclasses.asdict(state), one.server):
            return
        baseline.rebase(work, state, one.server)
        if runner.settle_pending(work, state, self.port(one)):  # type: ignore[arg-type]
            work.save_state(state)

    def replace(self, one: Sender) -> None:
        """파이프라인을 통째로 바꾼다 — 하나를 종료하고 같은 타입을 다른 것이 채운다."""
        if one.used:
            other = self.rng.choice([it for it in self.senders.values() if it is not one])
            one.used = False
            self.use(other, one.types, one.server, force=False)

    def step(self) -> None:
        rng = self.rng
        self.now += timedelta(minutes=1)
        one = rng.choice(list(self.senders.values()))
        act = rng.random()
        if act < 0.12:
            self.edit(one)
        elif act < 0.3:
            types = tuple(slug for slug in TYPES if rng.random() < 0.5) or (rng.choice(TYPES),)
            moved = rng.choice(SPELLED[rng.choice("ab")]) if rng.random() < 0.3 else one.server
            self.use(one, types, moved, force=rng.random() < 0.15)
        elif act < 0.42:
            self.replace(one)
        elif act < 0.45:
            one.used = False  # 사용 종료
        elif act < 0.5:
            self.outside(one)
        elif act < 0.56:
            self.notice(one)
        elif act < 0.66:
            self.run(one)
        elif act < 0.74:
            self.apply(one)
        else:  # 밤마다 하는 일
            self.run(one)
            self.apply(one)

    def settle(self) -> None:
        """겹침을 풀고, 남은 계획을 알아채고, 모두 끝까지 돈다."""
        self.flaky = False
        taken: set[tuple[str, str]] = set()
        for one in self.senders.values():
            if one.used:
                key = server_key(one.server)
                one.types = tuple(slug for slug in one.types if (key, slug) not in taken)
                taken |= {(key, slug) for slug in one.types}
                one.used = bool(one.types)
        for one in self.senders.values():
            self.notice(one)
        for _ in range(3):
            for one in self.rng.sample(list(self.senders.values()), len(self.senders)):
                self.run(one)
                self.apply(one)

    def check(self) -> None:
        for one in self.senders.values():
            if not one.used:
                continue
            port = self.port(one)
            hub, events = port.hub, {it["event"] for it in self.work(one).load_state().history}
            for slug in one.types:
                if port.sent_by.get(slug) == {one.slug} and not events & MOVED:
                    # 이 타입을 보낸 것이 이 파이프라인뿐이면 남은 것도 없어야 한다.
                    there = {key for type_slug, key in hub.active if type_slug == slug}
                    assert there == {row.key for row in one.adapter.records}, (one.slug, slug)
                    self.exact += 1
                for row in one.adapter.records:
                    found = hub.active.get((slug, row.key))
                    assert found is not None, (one.slug, slug, row.key)
                    assert found["label"] == row.values["MODEL_NAME"], (one.slug, slug, found)
                    kind = {"A": "양산", "B": "선행"}[row.values["KIND"]]
                    assert found["model_kind"] == kind, (one.slug, slug, found)
                    if row.values["BASE"]:
                        assert (row.key, f"{slug}_from", row.values["BASE"]) in hub.links
            # 다 맞았으면 밤마다 다시 보내지 않는다.
            said = runner.run(self.pipeline(one), self.work(one), self.port(one))  # type: ignore[arg-type]
            assert said.status == "nothing", (one.slug, said.message)


@pytest.mark.parametrize("seed", range(30))
def test_무작위로_타입을_주고받아도_남의_객체를_끄지_않고_끝에는_원천과_같다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    world = World(tmp_path, random.Random(seed), monkeypatch)
    for _ in range(70):
        world.step()
    world.settle()
    world.check()


def test_대기_계획의_번호가_없으면_대상에_묻지_않고_거둔다(bench: Bench) -> None:
    """나눠 보내는 계획의 다음 조각 — 아직 미리 보지 않아 번호가 없다."""
    state = bench.state
    send = str(bench.fake.previews[-1].relative_to(bench.work.root))
    state.pending = Pending(
        run=str(state.applied_run), send=send, job_id="", ok=True, digest="", summary="", at=""
    )
    said = baseline.release(bench.work, state, Others(fills={"lot": "heir"}), _Mute())  # type: ignore[arg-type]
    assert said and state.pending is None and "취소" not in said
