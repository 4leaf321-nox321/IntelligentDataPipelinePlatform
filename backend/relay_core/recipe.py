"""레시피(`sp-table/1`)의 **모양** — 변환기가 실행을 시작할 때 하는 검사를 저장 · 사용할 때
먼저 한다.

레시피는 대화의 AI 나 화면의 JSON 편집으로도 들어온다. 모양이 틀린 것(`"match": "code"` 처럼
객체 자리에 글자)을 그대로 사용하면 그 파이프라인의 실행만이 아니라, 레시피를 읽어 그리는 연결
지도 · 타이머의 실행 등록까지 함께 멈춘다. 검사는 따로 적지 않고 변환기의
것(`sp_table.Mapping`)을 그대로 부른다 — 두 벌이면 도구를 올릴 때 갈린다.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from relay_core import sp

#: 모양이 틀린 레시피를 읽다가 나는 예외 — 이것을 읽어 그리는 자리들이 받는다.
MALFORMED = (AttributeError, KeyError, TypeError, ValueError)


def flaw(body: Any) -> str:
    """변환기가 받지 않거나 화면이 읽을 수 없는 까닭 한 줄 — 맞으면 빈 글. 읽는 열이 원천에
    있는지는 보지 않는다(어댑터를 아는 쪽의 일이다)."""
    from relay_core.describe import lineage  # 그쪽도 이 파일을 읽는다

    if not isinstance(body, dict):
        return "JSON 객체가 아닙니다"
    header = sorted(set(_columns(body)))
    table = sp.table.Table("", "utf-8", header, [], 0, "")
    try:
        sp.table.Mapping(body, table, keys=lambda _target: set())
        lineage(body, {})
    except sp.table.Stop as refused:
        return str(refused).removeprefix("대응 파일: ")
    except MALFORMED as failure:
        return f"객체나 목록이 있어야 할 자리에 다른 값이 있습니다({failure})"
    return ""


def _columns(spec: Any) -> Iterator[str]:
    """레시피 어디서든 읽는 열 — 해석기 · 근거 · 관계의 속성까지."""
    if isinstance(spec, dict):
        for name, one in spec.items():
            if name in sp.table._COLUMN_KEYS and isinstance(one, str):
                yield one.strip()
            else:
                yield from _columns(one)
    elif isinstance(spec, list):
        for one in spec:
            yield from _columns(one)
