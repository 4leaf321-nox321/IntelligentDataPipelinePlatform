"""레시피의 모양(`relay_core.recipe`) — 변환기가 받지 않을 것을 저장 · 사용할 때 말한다.

모양이 틀린 레시피 하나가 연결 지도와 타이머를 모두 멈출 수 있었다(2026-12-23 검토). 끝의
무작위 시험은 맞는 레시피의 한 자리를 아무 값으로나 바꿔, **받은 것은 모두 읽을 수 있는지**
본다.
"""

from __future__ import annotations

import copy
import json
import random
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app.modules.relay import overlap, recipes
from relay_core.describe import Described, describe
from relay_core.recipe import flaw
from tests.unit.test_relay_core import RECIPE

ROOT = Path(__file__).resolve().parents[3]

#: 규칙을 골고루 쓴 레시피 — 해석기 · 사전 · 참조 대조 · 집계 · 단위 · 관계의 속성과 근거.
RICH: dict[str, Any] = {
    "format": "sp-table/1",
    "dictionaries": {"colors": ["BK", "WH"]},
    "parsers": {
        "code": {
            "column": "CODE",
            "separator": "-",
            "slots": [
                {"name": "family", "pattern": "[A-Z]+", "kinds": {"시험": "T.*"}},
                {"name": "color", "dictionary": "colors", "optional": True},
            ],
            "checks": [{"slot": "family", "suffix_of": "NAME"}],
        }
    },
    "types": [
        {
            "type_slug": "lot",
            "key": {"column": "LOT", "upper": True},
            "label": {"column": "NAME"},
            "fields": {
                "made": {"column": "MADE", "date": True},
                "kind": {"column": "KIND", "map": {"A": "양산"}, "blank": ["-"]},
                "weight": {
                    "column": "WEIGHT",
                    "number": {"unit": "g", "accept": {"kg": 1000}},
                },
                "line": {"column": "LINE", "match": {"keys": "line"}},
                "tags": {"collect": {"column": "TAG"}},
                "notes": {"join": {"column": "NOTE"}, "separator": ", "},
                "source": {"value": "MES"},
                "color": {"parser": "code", "slot": "color"},
            },
        },
        {"type_slug": "line", "key": {"column": "LINE"}},
    ],
    "relations": [
        {
            "relation": "made_on",
            "type_slug": "lot",
            "src": {"key_of": "lot"},
            "dst": {"key_of": "line"},
            "properties": {"shift": {"column": "SHIFT"}},
            "evidence_note": {"column": "WHY"},
        }
    ],
}


def test_맞는_레시피는_모두_받는다() -> None:
    """저장소의 레시피와 시험의 것 — 여기서 거절하면 잘 돌던 레시피를 사용할 수 없게 된다."""
    assert flaw(RECIPE) == ""
    assert flaw(RICH) == ""
    found = [
        file
        for file in ROOT.glob("**/*.json")
        if not {"node_modules", ".work", ".venv", "venv"} & set(file.parts)
        and '"sp-table/1"' in file.read_text(encoding="utf-8", errors="ignore")[:20_000]
    ]
    for file in found:
        body = json.loads(file.read_text(encoding="utf-8"))
        if isinstance(body, dict) and body.get("format") == "sp-table/1":
            assert flaw(body) == "", file


@pytest.mark.parametrize(
    ("at", "wrong", "said"),
    [
        (("types", 0, "fields", "line", "match"), "line", "lot.line 의 match 에는 keys"),
        (("types", 0, "fields", "kind"), "KIND", "lot.kind 는 {...} 여야 합니다"),
        (("types", 0, "fields"), ["KIND"], "다른 값이 있습니다"),
        (("types", 0), "lot", "다른 값이 있습니다"),
        (("types", 1, "type_slug"), "lot", "두 번 나옵니다"),
        (("relations", 0, "dst"), None, "relations[1].dst 는 {...} 여야 합니다"),
        (("format",), "sp-table/2", "sp-table/1"),
        ((), "레시피", "JSON 객체가 아닙니다"),
    ],
)
def test_모양이_틀리면_어디가_틀렸는지_말한다(
    at: tuple[Any, ...], wrong: Any, said: str
) -> None:
    body: Any = copy.deepcopy(RICH)
    if not at:
        body = wrong
    else:
        spot = body
        for name in at[:-1]:
            spot = spot[name]
        spot[at[-1]] = wrong
    assert said in flaw(body) and not flaw(body).startswith("대응 파일")


def _spots(body: Any, at: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    if at:
        yield at
    for name, one in (
        body.items()
        if isinstance(body, dict)
        else enumerate(body)
        if isinstance(body, list)
        else ()
    ):
        yield from _spots(one, (*at, name))


def test_받은_레시피는_지도와_화면이_읽을_수_있다(tmp_path: Path) -> None:
    rng = random.Random(7)
    odd: list[Any] = [None, "글자", "", 7, 0, True, [], ["글자"], [None], {}, {"a": 1}, [[1]]]
    spots = list(_spots(RICH))
    accepted = 0
    for _ in range(3000):
        body = copy.deepcopy(RICH)
        at = rng.choice(spots)
        spot = body
        for name in at[:-1]:
            spot = spot[name]
        spot[at[-1]] = copy.deepcopy(rng.choice(odd))
        broken = flaw(body)
        found = Described(path=Path("p"), slug="p", columns_all=True)
        recipes.with_recipe(found, body, "버전 1")  # 던지지 않는다
        if broken:
            assert recipes.review(found, body) == [f"{recipes.MALFORMED_RECIPE}: {broken}"]
            continue
        accepted += 1
        # 받은 것은 읽힌다 — 읽지 못하면 정의 오류로 보여 돌지 않는다.
        unread = [one for one in found.problems if one.startswith(recipes.MALFORMED_RECIPE)]
        assert unread == [], (at, spot[at[-1]])
        overlap.types_of(body)
    assert accepted > 300  # 거의 다 거절했으면 아무것도 본 것이 아니다


def test_정의_파일의_레시피가_틀려도_정의를_읽는다(tmp_path: Path) -> None:
    body = copy.deepcopy(RECIPE)
    body["types"][0]["fields"]["model_kind"] = {"column": "KIND", "match": "kind"}
    (tmp_path / "plm.table.json").write_text(json.dumps(body), encoding="utf-8")
    definition = {
        "format": "relay-pipeline/1",
        "slug": "plm",
        "source": "plm",
        "adapter": {"kind": "file", "location": "/x.csv", "columns": "*"},
        "recipe": "plm.table.json",
        "target": {"name": "sp", "server": "http://sp.test", "token_env": "T"},
    }
    file = tmp_path / "pipeline.json"
    file.write_text(json.dumps(definition), encoding="utf-8")
    problems = describe(file).problems
    assert any("레시피의 형식이 올바르지 않습니다" in one for one in problems), problems
