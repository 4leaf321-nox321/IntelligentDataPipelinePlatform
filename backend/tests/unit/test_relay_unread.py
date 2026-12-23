"""전송 보류 — 문제가 있는 칸 · 행만 두고 나머지는 보낸다(`relay_core.unread` · `refused` ·
`kept` · `withheld`).

원천이 새 코드를 쓰기 시작하거나 날짜 모양을 바꾸면 변환기는 그 칸을 비운다. 예전에는 그 빈
칸을 「원천이 비웠다」 로 읽어 대상의 값을 지웠다(2026-12-22). 행마다 값이 다른 칸 하나, 대상이
받지 않는 행 하나는 나머지를 모두 막았다. 여기서는 가짜 대상에 번들을 **SP 의 규칙대로 반영해**
보고, 원천의 글자에서 따로 계산한 정답과 견준다 — 읽은 칸은 새 값, 원천이 비운 칸은 빈 값,
못 읽었거나 갈린 칸 · 대상이 거부한 행은 대상의 옛 것.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import random
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from relay_core import (
    autoapply,
    cli,
    compute,
    parts,
    refused,
    runner,
    sp,
    spill,
    unread,
    withheld,
)
from relay_core.autoapply import AutoApplyError, Policy
from relay_core.definition import Pipeline
from relay_core.records import SourceRecord
from relay_core.state import Workdir
from relay_core.submit import Plan
from relay_core.trace import trace
from tests.unit.test_relay_intake import _Adapter, _loaded, _model, _pipeline, _trend
from tests.unit.test_relay_rest import FakeSubmitter

KINDS = {"A": "양산", "B": "선행", "C": "개조"}
TASKS = {f"t{n}": f"TASK-{n}" for n in range(1, 7)}
RECIPE: dict[str, Any] = {
    "format": "sp-table/1",
    "title": "전송 보류 시험",
    "types": [
        {
            "type_slug": "plm_model",
            "key": {"column": "MODEL"},
            "label": {"column": "NAME"},
            "fields": {
                "kind": {"column": "KIND", "map": KINDS},
                "due": {"column": "DUE", "date": True},
                "weight": {"column": "WEIGHT", "number": {"unit": "kg"}},
                "qty": {"column": "QTY_N"},
                "base": {"column": "BASE", "match": {"keys": "@models.keys"}},
                "memo": {"column": "MEMO"},
            },
        },
        {
            "type_slug": "plm_task",
            "key": {"column": "TASK", "map": TASKS},
            "label": {"column": "TASK", "map": TASKS},
            "fields": {
                "kinds": {"collect": {"column": "KIND", "map": KINDS}},
                "dues": {"join": {"column": "DUE", "date": True}, "separator": " / "},
            },
        },
    ],
    "relations": [
        {
            "relation": "plm_model_of",
            "type_slug": "plm_model",
            "src": {"key_of": "plm_model"},
            "dst": {"key_of": "plm_task"},
        },
        {
            "relation": "plm_task_base",
            "type_slug": "plm_task",
            "src": {"key_of": "plm_task"},
            "dst": {"column": "BASE", "match": {"keys": "@models.keys"}},
        },
    ],
}
COMPUTED = {"QTY_N": {"number": "QTY"}}
BLANK, UNREAD = object(), object()


@dataclasses.dataclass
class Rules:
    """대상이 받지 않는 것 — 날마다 바뀐다(권한 · 정의가 바뀐 날)."""

    memos: frozenset[str] = frozenset()
    """이 메모가 든 모델의 행은 거부한다."""
    locked: frozenset[str] = frozenset()
    """이 모델은 사용 중지하지도, 관계를 끊지도 않는다."""


class Hub:
    """대상 SP 흉내 — 번들을 SP 의 규칙대로 반영한다(v0.4.122 로 확인한 것):

    - 줄에 **없는 칸**과 빈 글자는 「안 보냄」(그대로 둔다). `null` 과 `\\null` 은 **비움**
      이다. 이름만 `null` 도 「안 보냄」 이다.
    - 무덤은 사용 중지다 — 값은 남고, 같은 식별자가 다시 오면 그 객체가 되살아난다. 사용
      중지된 것도 「이미 있는」 식별자다.

    미리 보기(`preview`)는 SP 의 답과 같은 모양이다: 오류가 있는 배치는 반영하지 않고 다음
    배치를 본다."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, dict[str, Any]]] = {}
        self.retired: dict[str, dict[str, dict[str, Any]]] = {}
        self.links: set[tuple[str, str, str]] = set()

    def known(self, slug: str, keys: list[str]) -> set[str]:
        return set(keys) & {*self.objects.get(slug, {}), *self.retired.get(slug, {})}

    def put(self, batch: Any) -> None:
        into = self.objects.setdefault(batch.type_slug, {})
        retired = self.retired.setdefault(batch.type_slug, {})
        for row in batch.rows:
            one = into.setdefault(row["key"], retired.pop(row["key"], {}))
            for name, value in row.items():
                if name in ("key", "status") or name.startswith("_"):
                    continue
                if value == "" or (name == "label" and value is None):
                    continue
                if value in (None, "\\null", []):
                    one.pop(name, None)
                else:
                    one[name] = value

    def link(self, batch: Any) -> None:
        self.links |= {(row["src"], row["relation"], row["dst"]) for row in batch.rows}

    def bury(self, graves: dict[str, Any]) -> None:
        for grave in graves.get("relations") or []:
            self.links.remove((grave["src"], grave["relation"], grave["dst"]))
        for grave in graves.get("objects") or []:
            slug, key = grave["type_slug"], grave["key"]
            self.retired.setdefault(slug, {})[key] = self.objects[slug].pop(key)

    def apply(self, send: Path) -> None:
        run = sp.pipeline.load(send)
        for batch in run.objects:
            self.put(batch)
        for batch in run.relations:
            self.link(batch)
        self.bury(run.tombstones or {})

    def preview(self, run: Any, rules: Rules) -> dict[str, Any]:
        draft = copy.deepcopy(self)
        there = {
            relation["relation"]: (relation["src"]["key_of"], relation["dst"].get("key_of"))
            for relation in RECIPE["relations"]
        }

        def answer(whys: list[str]) -> dict[str, Any]:
            rows = [
                {"row": n, "action": "error" if why else "update", "message": why}
                for n, why in enumerate(whys, start=1)
            ]
            return {"rows": rows, "errors": []}

        out: dict[str, Any] = {"ok": True, "objects": [], "relations": []}
        for batch in run.objects:
            whys = ["메모" if one.get("memo") in rules.memos else "" for one in batch.rows]
            if not any(whys):
                draft.put(batch)
            out["objects"].append({"plan": answer(whys), "error": None})
        for batch in run.relations:
            whys = []
            for one in batch.rows:
                src, dst = there[one["relation"]]
                found = one["src"] in draft.objects.get(src, {}) and one[
                    "dst"
                ] in draft.objects.get(dst or "plm_model", {})
                whys.append("" if found else "객체를 찾을 수 없습니다")
            out["relations"].append({"plan": answer(whys), "error": None})
        graves = run.tombstones or {}
        whys = [
            "잠김" if one.get("key", one.get("src")) in rules.locked else ""
            for kind in ("objects", "relations")
            for one in graves.get(kind) or []
        ]
        out["tombstones"] = answer(whys)
        plans = [one["plan"] for one in (*out["objects"], *out["relations"])]
        plans.append(out["tombstones"])
        out["ok"] = all(row["action"] != "error" for one in plans for row in one["rows"])
        return out


class Picky(FakeSubmitter):
    """어떤 행은 받지 않는 대상(`Hub.preview`) — 진짜 `Submitter.preview` 와 같은 차례로
    읽는다."""

    def __init__(self, hub: Hub) -> None:
        super().__init__()
        self.hub, self.rules = hub, Rules()

    def preview(self, run: Path, *, origin: dict[str, str] | None = None) -> Plan:
        plan = super().preview(run, origin=origin)
        loaded = sp.pipeline.load(run)
        wrong = refused.unfit(loaded, self.hub.known)
        if wrong:
            return dataclasses.replace(plan, job_id="", ok=False, refused=wrong)
        result = self.hub.preview(loaded, self.rules)
        found = () if result["ok"] else refused.refused_in(loaded, result)
        assert result["ok"] or found  # 여기 오류는 모두 행의 것이다
        return dataclasses.replace(plan, ok=result["ok"], refused=found)


class Truth:
    """정답 — 원천의 글자에서 **엔진 없이** 계산한 「대상에 있어야 할 것」.

    `models` · `tasks` 는 대상에서 쓰는 것이고 `retired` 는 사용 중지된 것(값은 남는다)이다.
    relay 가 넣은 적이 없는 것(`mine` 에 없다)은 처음 붙기 전부터 대상에 있던 것이다 — 원천에
    그 식별자가 나오기 전까지 relay 는 건드리지 않는다."""

    def __init__(self, hub: Hub) -> None:
        self.models: dict[str, dict[str, Any]] = copy.deepcopy(hub.objects["plm_model"])
        self.tasks = {
            key: {name: _parts(name, value) for name, value in one.items()}
            for key, one in hub.objects["plm_task"].items()
        }
        self.retired: dict[str, dict[str, Any]] = {}
        self.mine: set[str] = set()
        self.unsure: set[tuple[str, str]] = set()
        """모으는 칸 가운데 대상에 무엇이 있는지 relay 가 모르는 것 — 읽은 것만으로 보낸다."""
        self.links: set[tuple[str, str, str]] = set()

    def advance(self, rows: dict[str, dict[str, str]], keys: set[str], rules: Rules) -> None:
        def pick(text: str, table: Mapping[str, Any]) -> Any:
            return BLANK if not text else table.get(text, UNREAD)

        dates = {"2026-03-01": "2026-03-01", "2026/03/02": "2026-03-02"}
        numbers = {"12kg": 12, "7": 7}
        quantities = {"1,200": "1200", "35": "35"}
        cells: dict[str, dict[str, list[Any]]] = {}
        members: dict[str, list[dict[str, str]]] = {}
        links: set[tuple[str, str, str]] = set()
        lost: list[tuple[Any, str, Any]] = []
        keyless = False
        for _key, row in sorted(rows.items()):
            task = pick(row["TASK"], TASKS)
            base = pick(row["BASE"], {one: one for one in keys})
            found = {
                "label": pick(row["NAME"], {row["NAME"]: row["NAME"]}),
                "kind": pick(row["KIND"], KINDS),
                "due": pick(row["DUE"], dates),
                "weight": pick(row["WEIGHT"], numbers),
                "qty": pick(row["QTY"], quantities),
                "base": base,
                "memo": pick(row["MEMO"], {row["MEMO"]: row["MEMO"]}),
            }
            for name, value in found.items():
                cells.setdefault(row["MODEL"], {}).setdefault(name, []).append(value)
            keyless |= task is UNREAD
            if task not in (BLANK, UNREAD):
                members.setdefault(task, []).append(row)
            for ends in ((row["MODEL"], "plm_model_of", task), (task, "plm_task_base", base)):
                if BLANK in ends:
                    continue
                if UNREAD in ends:
                    lost.append(ends)
                else:
                    links.add(ends)

        # 관계는 객체 다음에 들어가고 무덤은 맨 뒤다 — 끝점은 지금 있거나 이번에 들어간 것이면
        # 된다.
        there = {*self.models, *self.tasks}
        self._models(cells, rules)
        self._tasks(members, dates, keyless=keyless)
        there |= {*self.models, *self.tasks}
        added = {one for one in links - self.links if one[0] in there and one[2] in there}
        stay = {
            link
            for link in self.links - links
            if link[0] in rules.locked
            or any(
                relation == link[1]
                and (src is UNREAD or src == link[0])
                and (dst is UNREAD or dst == link[2])
                for src, relation, dst in lost
            )
        }
        self.links = (self.links & links) | added | stay

    def _models(self, cells: dict[str, dict[str, list[Any]]], rules: Rules) -> None:
        for key, own in cells.items():
            before = self.models.get(key) or self.retired.get(key) or {}
            one: dict[str, Any] = {}
            sent: dict[str, Any] = {}
            for name, got in own.items():
                said = {None if value in (BLANK, UNREAD) else value for value in got}
                if len(said) > 1 or UNREAD in got:  # 갈렸거나 못 읽었다 — 대상의 값
                    one[name] = before.get(name)
                else:
                    sent[name] = one[name] = said.pop()
            one = {name: value for name, value in one.items() if value is not None}
            if (key not in self.mine or one != before) and (
                "label" not in one or sent.get("memo") in rules.memos
            ):
                continue  # 대상이 그 행을 받지 않는다 — 있던 그대로다
            self.models[key] = one
            self.retired.pop(key, None)
            self.mine.add(key)
        for key in (self.mine & set(self.models)) - set(cells) - rules.locked:
            self._retire(self.models, key)

    def _tasks(
        self, members: dict[str, list[dict[str, str]]], dates: dict[str, str], *, keyless: bool
    ) -> None:
        for key, rows_of in members.items():
            before = self.tasks.get(key) or self.retired.get(key) or {}
            one: dict[str, Any] = {"label": key}
            for name, column, table in (("kinds", "KIND", KINDS), ("dues", "DUE", dates)):
                texts = [row[column] for row in rows_of if row[column]]
                read = list(dict.fromkeys(table[one] for one in texts if one in table))
                missed = any(one not in table for one in texts)
                blind = key not in self.mine or (key, name) in self.unsure
                was = [] if blind else before.get(name, [])
                if missed and set(was) - set(read):
                    one[name] = was  # 못 읽은 것이 빠진 그것일 수 있다
                elif read:
                    one[name] = read
                    self.unsure.discard((key, name))
                elif missed:  # 보낼 것이 없다 — 대상의 것이 무엇이든 그대로다
                    if name in before:
                        one[name] = before[name]
                        self.unsure |= {(key, name)} if blind else set()
                else:
                    self.unsure.discard((key, name))
            self.tasks[key] = one
            self.retired.pop(key, None)
            self.mine.add(key)
        if not keyless:  # 식별자를 못 읽은 행의 과제일 수 있으면 사라진 것으로 보지 않는다
            for key in (self.mine & set(self.tasks)) - set(members):
                self._retire(self.tasks, key)

    def _retire(self, live: dict[str, dict[str, Any]], key: str) -> None:
        self.retired[key] = live.pop(key)
        self.mine.discard(key)
        self.unsure = {one for one in self.unsure if one[0] != key}

    def matches(self, hub: Hub) -> None:
        tasks = {
            key: {name: _parts(name, value) for name, value in one.items()}
            for key, one in hub.objects.get("plm_task", {}).items()
        }
        assert hub.objects.get("plm_model", {}) == self.models
        assert tasks == self.tasks
        assert hub.links == self.links


def _parts(name: str, value: Any) -> Any:
    return value.split(" / ") if name == "dues" else value


def _settled() -> Hub:
    """처음 붙는 날의 대상 — 원천에 있을 객체 몇이 이미 옛 값을 들고 있다."""
    hub = Hub()
    hub.objects["plm_model"] = {
        f"M{number}": {
            "label": f"옛 모델 {number}",
            "kind": "옛 종류",
            "due": "2020-01-01",
            "weight": 1,
            "qty": "9",
            "base": "M1",
            "memo": "옛 메모",
        }
        for number in range(1, 25, 3)
    }
    hub.objects["plm_task"] = {
        f"TASK-{number}": {"label": "옛 과제", "kinds": ["옛 종류"], "dues": "2020-01-01"}
        for number in (1, 2, 3)
    }
    return hub


class World:
    """무작위로 바뀌는 원천 — 모델은 한 행이거나 두 행이다(두 행의 값이 다르면 값 충돌). 과제는
    여러 행에서 모은다. 대상의 규칙(`rules`)도 같이 바뀐다."""

    def __init__(self, root: Path, rng: random.Random) -> None:
        self.root, self.rng = root, rng
        self.keys = {f"M{n}" for n in range(1, 20, 2)}
        self.rows: dict[str, dict[str, str]] = {}
        self.rules = Rules()
        self._keys()
        for number in rng.sample(range(1, 25), 14):
            self.rows[f"R{number:02d}"] = self._row(number, spoil=0.15)
        twice = min(self.rows)  # 첫날부터 값이 갈린 모델 하나
        self.rows[f"{twice}b"] = {**self.rows[twice], "MEMO": "다"}

    def _keys(self) -> None:
        text = "\n".join(sorted(self.keys)) + "\n"
        (self.root / "models.keys").write_text(text, encoding="utf-8")

    def _row(self, number: int, *, spoil: float) -> dict[str, str]:
        rng = self.rng

        def pick(good: list[str], bad: str) -> str:
            return bad if rng.random() < spoil else rng.choice([*good, *good, ""])

        return {
            "MODEL": f"M{number}",
            "NAME": rng.choice([f"모델 {number}", f"모델 {number}'"]),
            "KIND": pick(list(KINDS), "새 코드"),
            "DUE": pick(["2026-03-01", "2026/03/02"], "언젠가"),
            "WEIGHT": pick(["12kg", "7"], "3 파운드"),
            "QTY": pick(["1,200", "35"], "많이"),
            "BASE": pick([f"M{n}" for n in range(1, 20, 2)], "M999"),
            "TASK": pick(list(TASKS), "t99"),
            "MEMO": rng.choice(["가", "나", ""]),
        }

    def change(self) -> None:
        rng = self.rng
        for _ in range(rng.randint(1, 5)):
            kind = rng.random()
            if kind < 0.6 and self.rows:
                key = rng.choice(list(self.rows))
                fresh = self._row(int(key[1:3]), spoil=0.45)
                for name in rng.sample([one for one in fresh if one != "MODEL"], 3):
                    self.rows[key] = {**self.rows[key], name: fresh[name]}
            elif kind < 0.72:
                number = rng.randint(1, 24)
                self.rows[f"R{number:02d}"] = self._row(number, spoil=0.2)
            elif kind < 0.82 and self.rows:  # 같은 모델의 둘째 행 — 몇 칸이 다르다
                key = rng.choice(list(self.rows))[:3]
                if key in self.rows:
                    fresh = self._row(int(key[1:3]), spoil=0.2)
                    names = rng.sample([one for one in fresh if one != "MODEL"], 2)
                    self.rows[f"{key}b"] = {
                        **self.rows[key],
                        **{name: fresh[name] for name in names},
                    }
            elif len(self.rows) > 3:
                del self.rows[rng.choice(list(self.rows))]
        if rng.random() < 0.3:
            self.keys ^= {f"M{rng.randrange(1, 20, 2)}"}
            self._keys()
        if rng.random() < 0.5:
            self.rules = Rules(
                memos=frozenset(rng.sample(["가", "나"], rng.choice([0, 0, 1]))),
                locked=frozenset(f"M{n}" for n in rng.sample(range(1, 25), 8)),
            )

    @property
    def records(self) -> list[SourceRecord]:
        return [SourceRecord(key=key, values=dict(one)) for key, one in self.rows.items()]


def _files(folder: Path) -> dict[str, bytes]:
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file() and path.name not in (sp.table.REPORT, withheld.FILE)
    }


def _report(folder: Path) -> dict[str, Any]:
    body: dict[str, Any] = json.loads((folder / withheld.FILE).read_text(encoding="utf-8"))
    return body


@pytest.mark.parametrize("seed", range(16))
def test_대상에는_읽은_값과_받아들인_행만_반영되고_나머지는_옛_것이_남는다(
    tmp_path: Path, seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """여러 날을 이어 돌리며 번들을 가짜 대상에 반영해 정답과 견준다. 증분으로 돈 것과 전체로
    돈 것은 보낼 폴더도, 적용한 뒤의 기준도 바이트까지 같다."""
    if seed % 2:  # 타입마다 파일이 여럿, 바구니도 여럿
        monkeypatch.setattr(sp.pipeline, "MAX_ROWS", 4)
        monkeypatch.setattr(spill, "BUCKET_ROWS", 5)
    clock = {"now": ""}
    monkeypatch.setattr(runner, "stamp", lambda: clock["now"])
    monkeypatch.setattr(sp.pipeline, "_stamp", lambda: "2026-01-01T00:00:00Z")
    rng = random.Random(seed)
    hub = _settled()
    truth = Truth(hub)
    sides: list[tuple[_Adapter, Pipeline, Workdir, Picky]] = []
    for name in ("incremental", "full"):
        adapter = _Adapter()
        pipeline = dataclasses.replace(
            _pipeline(tmp_path / name, adapter), computed=COMPUTED, intake=None
        )
        pipeline.recipe.write_text(json.dumps(RECIPE, ensure_ascii=False), encoding="utf-8")
        sides.append((adapter, pipeline, Workdir(tmp_path / name / "work", "t"), Picky(hub)))
    world = World(tmp_path / "incremental", rng)
    seen: dict[str, Any] = {
        name: 0 for name in ("kept", "standing", "conflicts", "refused", "left", "unsure")
    }
    seen["modes"] = set()
    asked = world.rules

    for number in range(12):
        clock["now"] = f"20260101T{number:012d}Z"
        text = (tmp_path / "incremental" / "models.keys").read_text(encoding="utf-8")
        (tmp_path / "full" / "models.keys").write_text(text, encoding="utf-8")
        statuses: list[str] = []
        for index, (adapter, pipeline, work, fake) in enumerate(sides):
            adapter.records, fake.rules = world.records, world.rules
            outcome = runner.run(pipeline, work, fake, incremental_plan=index == 0)  # type: ignore[arg-type]
            statuses.append(outcome.status)
        assert statuses[0] == statuses[1]
        ours, theirs = sides[0][2], sides[1][2]
        seen["modes"].add(_trend(ours)[-1]["mode"])
        mine, twin = ours.load_state(), theirs.load_state()
        report, other = ours.read_json(withheld.FILE), theirs.read_json(withheld.FILE)
        assert _counted(report) == _counted(other)
        for name in ("kept", "conflicts", "refused"):
            seen[name] += report[name]
        if statuses[0] == "planned":
            asked = world.rules
            assert mine.pending and twin.pending
            send = ours.path(mine.pending.send)
            assert _files(send) == _files(theirs.path(twin.pending.send))
            assert mine.pending.run == twin.pending.run
            assert _files(ours.path(mine.pending.run)) == _files(theirs.path(twin.pending.run))
            seen["standing"] += mine.pending.run.endswith("-kept")
        if statuses[0] in ("planned", "waiting") and rng.random() < 0.7:
            assert mine.pending is not None
            hub.apply(ours.path(mine.pending.send))
            for _adapter, pipeline, work, fake in sides:
                assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
            truth.advance(world.rows, world.keys, asked)
            truth.matches(hub)
            seen["unsure"] += _same_as(ours.path(str(ours.load_state().applied_run)), hub)
        elif statuses[0] == "nothing":  # 보낼 것이 없다 — 정답도 그대로여야 한다
            seen["left"] += bool(report["refused"])
            truth.advance(world.rows, world.keys, world.rules)
            truth.matches(hub)
        if rng.random() < 0.85:
            world.change()
    assert seen["kept"] and seen["standing"] and "incremental" in seen["modes"]
    assert seen["conflicts"] and seen["refused"], seen


def _counted(report: dict[str, Any]) -> dict[str, Any]:
    """두 갈래의 보고에서 같아야 하는 것 — 예시의 차례까지."""
    return {name: value for name, value in report.items() if name not in ("at", "asked")}


def _same_as(baseline: Path, hub: Hub) -> int:
    """적용한 뒤의 기준은 **대상에 있는 것 그대로**다 — 대조가 이것으로 견준다. 다른 것은 못
    읽어 보내지 않은 칸뿐이고, 그 칸은 기준 옆에 적혀 있다(`unread.FILE`). 그런 칸의 수를
    돌려준다."""
    run = sp.pipeline.load(baseline)
    memory = unread.recall(baseline)
    unsure = 0
    found: dict[str, set[str]] = {}
    for batch in run.objects:
        slug = batch.type_slug
        for row in batch.rows:
            key = str(row["key"])
            assert key not in found.setdefault(slug, set())
            found[slug].add(key)
            mine = {
                name: value
                for name, value in row.items()
                if name != "key" and not name.startswith("_") and value not in (None, "", [])
            }
            there = hub.objects[slug][key]
            assert {name: there.get(name) for name in mine} == mine
            extra = set(there) - set(mine)
            assert all(memory._has(slug, name, key) for name in extra), (slug, key, extra)
            unsure += len(extra)
    links = [(r["src"], r["relation"], r["dst"]) for b in run.relations for r in b.rows]
    assert len(links) == len(set(links)) and set(links) == hub.links
    return unsure


# --- 하루씩 따라가기 -------------------------------------------------------------------


def _day(
    adapter: _Adapter, pipeline: Pipeline, work: Workdir, fake: FakeSubmitter, *rows: Any
) -> runner.Outcome:
    """바뀐 행만 온 날 — 증분 수신."""
    adapter.full, adapter.records = False, list(rows)
    return runner.run(pipeline, work, fake)  # type: ignore[arg-type]


def _rows(work: Workdir, kind: str = "objects") -> dict[str, dict[str, Any]]:
    pending = work.load_state().pending
    assert pending is not None
    out: dict[str, dict[str, Any]] = {}
    for file in sorted((work.path(pending.send) / kind).glob("*.json")):
        for row in json.loads(file.read_text(encoding="utf-8"))["rows"]:
            out[str(row.get("key") or (row["src"], row["dst"]))] = row
    return out


def test_원천이_새_코드를_쓰면_대상의_값을_지우지_않고_알린다(tmp_path: Path) -> None:
    adapter, pipeline, work, fake = _loaded(tmp_path)
    previews = len(fake.previews)

    outcome = _day(
        adapter, pipeline, work, fake, *(_model(n, kind="새 코드") for n in range(1, 41))
    )
    assert outcome.status == "nothing" and len(fake.previews) == previews
    assert "변환하지 못한 값 40건" in outcome.message, outcome.message
    assert "plm_model.model_kind: 값 매핑에 없는 값 40건" in outcome.message
    assert "대상의 기존 값 40건은 유지합니다" in outcome.message
    assert _trend(work)[-1]["withheld"] == 40
    report = work.read_json(withheld.FILE)
    assert (report["count"], report["kept"], report["before"]) == (40, 40, 0)
    (place,) = report["places"]
    assert place["examples"] == [{"text": "새 코드", "rows": 40}]


def test_못_읽은_칸은_다른_변경과_함께_보내지_않고_기준에_옛_값을_남긴다(
    tmp_path: Path,
) -> None:
    adapter, pipeline, work, fake = _loaded(tmp_path, count=10)

    def model(kind: str, name: str = "이름 바뀜") -> SourceRecord:
        one = _model(1, kind=kind)
        return SourceRecord(key=one.key, values={**one.values, "MODEL_NAME": name})

    assert _day(adapter, pipeline, work, fake, model("새 코드")).status == "planned"
    row = _rows(work)["M001"]
    assert row["label"] == "이름 바뀜" and "model_kind" not in row  # 「안 보냄」
    state = work.load_state()
    assert state.pending and state.pending.run == f"{state.pending.raw}-kept"
    runner.apply(pipeline, work, fake)  # type: ignore[arg-type]

    # 기준은 대상에 있는 것 — 옛 값과 그 까닭.
    seen = trace(work, pipeline.recipe, "plm_model", "M001")
    kind = next(one for one in seen.fields if one.name == "model_kind")
    assert kind.value == "양산" and seen.basis == "기준 실행의 원천 표"

    # 그대로면 보낼 것이 없다 — 다음 날도, 그다음 날도.
    for _ in range(2):
        again = _day(adapter, pipeline, work, fake)
        assert again.status == "nothing" and "변환하지 못한 값 1건" in again.message
    # 원천이 **정말 비우면** 대상에서도 비운다 — 기준에 옛 값이 남아 있어야 안다.
    assert _day(adapter, pipeline, work, fake, model("")).status == "planned"
    assert _rows(work)["M001"]["model_kind"] == "\\null"
    runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
    assert not work.path(str(work.load_state().applied_run)).name.endswith("-kept")
    assert work.read_json(withheld.FILE)["count"] == 0
    # 레시피가 읽을 수 있는 값이 오면 그 값이 간다.
    assert _day(adapter, pipeline, work, fake, model("B")).status == "planned"
    assert _rows(work)["M001"]["model_kind"] == "선행"


def test_기준에_없던_객체의_못_읽은_칸도_보내지_않고_정말_비우면_한_번_비운다(
    tmp_path: Path,
) -> None:
    """대상에는 그 객체가 이미 있을 수 있다 — 운영 허브에 처음 붙는 날, 사용 중지된 것이
    되살아나는 날. 빈 채로(`null`) 실으면 대상의 값이 지워진다."""
    adapter, fake = _Adapter(), FakeSubmitter()
    pipeline, work = _pipeline(tmp_path, adapter), Workdir(tmp_path / "work", "t")
    first = _day(
        adapter, pipeline, work, fake, _model(1, kind="새 코드"), _model(2, kind=""), _model(3)
    )
    assert first.status == "planned" and "변환하지 못한 값 1건" in first.message
    rows = _rows(work)
    assert "model_kind" not in rows["M001"]  # 대상의 값이 무엇이든 그대로다
    assert rows["M002"]["model_kind"] is None and rows["M003"]["model_kind"] == "양산"
    runner.apply(pipeline, work, fake)  # type: ignore[arg-type]

    # 대상에 무엇이 있는지 기준은 모른다 — 못 읽은 칸이었다는 것만 안다.
    baseline = work.path(str(work.load_state().applied_run))
    assert json.loads((baseline / unread.FILE).read_text(encoding="utf-8")) == {
        "plm_model": {"model_kind": ["M001"]}
    }
    assert _day(adapter, pipeline, work, fake).status == "nothing"
    assert _day(adapter, pipeline, work, fake, _model(1, kind="")).status == "planned"
    assert {key: row["model_kind"] for key, row in _rows(work).items()} == {"M001": "\\null"}
    runner.apply(pipeline, work, fake)  # type: ignore[arg-type]
    baseline = work.path(str(work.load_state().applied_run))
    assert not (baseline / unread.FILE).exists()
    again = _day(adapter, pipeline, work, fake, _model(3, kind="B"))
    assert again.status == "planned" and set(_rows(work)) == {"M003"}


def test_지난_기준의_줄에는_그때_못_읽은_칸만_따라온다(tmp_path: Path) -> None:
    """기준에 지난 줄을 남기는 자리(둔 객체 · 거부된 행 · 들어가지 않은 조각)가 같이 쓴다. 다른
    줄의 것까지 옮기면, 이미 비워 보낸 칸을 실행마다 또 비워 보낸다."""

    def put(name: str, body: dict[str, Any]) -> Path:
        (tmp_path / name).mkdir()
        (tmp_path / name / unread.FILE).write_text(json.dumps(body), encoding="utf-8")
        return tmp_path / name

    before = put("before", {"a": {"kind": ["A1", "A2"]}, "b": {"kind": ["A1"]}})
    standing = put("standing", {"a": {"kind": ["A3"], "due": ["A1", "A3"]}})
    unread.carry(standing, unread.recall(before), [("a", "A1"), ("a", "A9")])
    assert json.loads((standing / unread.FILE).read_text(encoding="utf-8")) == {
        "a": {"due": ["A3"], "kind": ["A1", "A3"]}
    }
    # 옮길 것도 있던 것도 없으면 파일을 만들지 않는다.
    empty = tmp_path / "empty"
    empty.mkdir()
    unread.carry(empty, unread.recall(empty), [("a", "A1")])
    assert not (empty / unread.FILE).exists()


def test_접은_기준은_들어간_객체의_것만_이번_실행의_못_읽은_칸을_적는다(
    tmp_path: Path,
) -> None:
    def out(name: str, rows: dict[str, Any], cells: dict[str, Any] | None = None) -> Path:
        folder = tmp_path / name
        (folder / "objects").mkdir(parents=True)
        body = {"type_slug": "a", "rows": [{"key": key, **one} for key, one in rows.items()]}
        (folder / "bundle.json").write_text(json.dumps({"format": sp.pipeline.FORMAT}))
        (folder / "objects" / "a.json").write_text(json.dumps(body), encoding="utf-8")
        if cells:
            (folder / unread.FILE).write_text(json.dumps({"a": cells}), encoding="utf-8")
        return folder

    old, new = {"label": "옛"}, {"label": "새"}
    baseline = out("before", {"A1": old, "A2": old, "A3": old}, {"kind": ["A1", "A2"]})
    full = out("full", {"A1": new, "A2": new, "A3": new}, {"due": ["A1", "A2", "A3"]})
    part = out("part", {"A1": new})
    parts.fold(baseline, full, [part], tmp_path / "folded")
    (batch,) = sp.pipeline.load(tmp_path / "folded").objects
    assert {row["key"]: row["label"] for row in batch.rows} == {
        "A1": "새",
        "A2": "옛",
        "A3": "옛",
    }
    folded = json.loads((tmp_path / "folded" / unread.FILE).read_text(encoding="utf-8"))
    assert folded == {"a": {"due": ["A1"], "kind": ["A2"]}}


def test_계산_필드가_바꾸지_못한_값도_지우지_않는다(tmp_path: Path) -> None:
    adapter, pipeline, work, fake = _loaded(tmp_path, count=10)
    recipe = json.loads(pipeline.recipe.read_text(encoding="utf-8"))
    recipe["types"][0]["fields"]["model_kind"] = {"column": "WEIGHT"}
    pipeline.recipe.write_text(json.dumps(recipe, ensure_ascii=False), encoding="utf-8")
    pipeline = dataclasses.replace(pipeline, computed={"WEIGHT": {"number": "KIND"}})
    first = _day(adapter, pipeline, work, fake, *(_model(n, kind="12") for n in range(1, 11)))
    assert first.status == "planned", first.message
    runner.apply(pipeline, work, fake)  # type: ignore[arg-type]

    outcome = _day(adapter, pipeline, work, fake, _model(1, kind="열둘"), _model(2, kind=""))
    assert outcome.status == "planned"
    assert set(_rows(work)) == {"M002"}  # 비운 것만 비운다
    assert _rows(work)["M002"]["model_kind"] == "\\null"
    (place,) = work.read_json(withheld.FILE)["places"]
    assert place["why"] == unread.COMPUTED and place["examples"][0]["text"] == "열둘"


def test_계산의_실패는_그것을_읽는_뒤의_계산에도_이어진다() -> None:
    rules: dict[str, dict[str, Any]] = {
        "N": {"number": "RAW"},
        "AT": {"datetime": "WHEN", "format": "%Y%m%d"},
        "NAME": {"template": "{ID}-{N}"},
        "FIXED": {"replace": "N", "map": {"1": "하나"}},
        "PICK": {"first": ["N", "ID"]},
        "ONLY": {"first": ["N", "AT"]},
    }

    def lost(**row: str) -> dict[str, str]:
        base = {"ID": "M1", "RAW": "", "WHEN": ""}
        return compute.unread(compute.values_with({**base, **row}, rules), rules)

    assert lost(RAW="12", WHEN="20260301") == {}
    assert lost() == {}  # 빈 값은 못 바꾼 것이 아니다
    found = lost(RAW="열둘")
    # 첫 번째 값(`PICK`)은 식별자로 얻었다 — 잃은 것이 없다.
    assert found == {"N": "열둘", "NAME": "열둘", "FIXED": "열둘", "ONLY": "열둘"}
    assert set(lost(WHEN="언젠가")) == {"AT", "ONLY"}


def test_식별자를_너무_많이_들면_그_칸은_전부_대상의_값을_둔다(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(unread, "MAX_KEYS", 3)
    found = unread.Unread({})
    for number in range(6):
        found.cell("plm_model", "kind", f"M{number}", "값 매핑에 없는 값", "새 코드")
    # 상한을 넘은 칸은 적지 않은 객체의 것도 둔다 — 덜 지우는 쪽.
    assert found.keep("plm_model", "M999", {"kind": None}, {"kind": "양산"}) == {
        "kind": "양산"
    }
    assert found.keep("plm_model", "M999", {"name": None}, {"name": "가"}) == {}
    assert found.count == 6
    for number in range(6):
        found.end("plm_model", "plm_model_of", f"M{number}", None)
    assert found.keeps_link("plm_model", ("M999", "plm_model_of", "T9", None, None))


def test_자동_적용은_전송_보류가_늘면_멈추고_적용하면_그_수가_기준이_된다(
    tmp_path: Path,
) -> None:
    adapter, pipeline, work, fake = _loaded(tmp_path)
    policy = Policy(after_manual=1, max_withheld=5)

    def changed(number: int, kind: str) -> SourceRecord:
        one = _model(number, kind=kind)
        return SourceRecord(key=one.key, values={**one.values, "MODEL_NAME": f"새 {number}"})

    def timer(*rows: SourceRecord, policy: Policy = policy) -> runner.Outcome:
        outcome = _day(adapter, pipeline, work, fake, *rows)
        return autoapply.after_run(pipeline, work, outcome, policy, fake)  # type: ignore[arg-type]

    assert timer(*(changed(n, "새 코드") for n in range(1, 6))).status == "applied"  # 5건 이하
    held = timer(*(changed(n, "새 코드") for n in range(6, 13)))  # 7건이 더 늘었다
    assert held.status == "planned"
    assert "전송 보류가 마지막 적용보다 7건 늘어 기준 5건을 초과합니다" in held.message
    assert runner.apply(pipeline, work, fake).status == "applied"  # type: ignore[arg-type]
    # 사람이 적용했다 — 12건이 새 기준이다. 늘지 않으면 자동으로 이어진다.
    assert timer(changed(50, "B")).status == "applied"
    assert work.read_json(withheld.FILE)["before"] == 12
    # `null` 이면 보지 않는다.
    many = tuple(changed(n, "새 코드") for n in range(20, 45))
    assert timer(*many, policy=Policy(after_manual=1, max_withheld=None)).status == "applied"


def test_명령줄은_전송_보류가_늘었으면_1로_끝난다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """야간 작업의 경보로 쓰는 값이다 — 보낼 것이 없어도 못 읽은 것이 늘었으면 사람이 본다."""
    adapter, pipeline, work, fake = _loaded(tmp_path, count=10)
    monkeypatch.setattr(cli, "load", lambda _file: pipeline)
    monkeypatch.setattr(cli, "Workdir", lambda *_: work)
    monkeypatch.setattr(runner, "Submitter", lambda _target: fake)
    adapter.full, adapter.records = False, []
    assert cli.main(["run", "정의.json"]) == 0
    adapter.records = [_model(1, kind="새 코드")]
    assert cli.main(["run", "정의.json"]) == 1
    assert "변환하지 못한 값 1건" in capsys.readouterr().out


def test_자동_적용의_보류_기준은_정의에서_검사한다() -> None:
    assert autoapply.check({"max_withheld": None}) == Policy(max_withheld=None)
    assert "전송 보류 증가 100건 이하" in autoapply.label(Policy())
    assert "전송 보류 제한 없음" in autoapply.label(Policy(max_withheld=None))
    for wrong in (-1, True, "많이"):
        with pytest.raises(AutoApplyError, match="max_withheld"):
            autoapply.check({"max_withheld": wrong})
