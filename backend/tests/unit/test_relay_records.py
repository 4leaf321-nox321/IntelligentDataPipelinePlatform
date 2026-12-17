"""받은 행이 디스크로 넘쳐도(`records.Records`) 미러에 넣은 결과 · 수 · 받기 점검의 재료가
메모리에서 한 것과 같다 — 같은 키가 여러 번 오면 받은 차례대로, 삭제 표시 · 전량의 부재
대조까지.
"""

from __future__ import annotations

import random
from pathlib import Path

from relay_core.adapters.base import Fetched
from relay_core.mirror import Merge
from relay_core.records import Records, SourceRecord, spill_to


def _row(rng: random.Random, n: int) -> SourceRecord:
    key = f"K{rng.randrange(n):04d}"
    if rng.random() < 0.1:
        return SourceRecord(key=key, deleted=True)
    return SourceRecord(
        key=key,
        values={"A": rng.choice(["", "x", "y"]), "B": str(rng.randrange(3))},
        updated_at=f"2026-11-0{rng.randrange(1, 9)}",
    )


def test_넘친_행으로_넣어도_미러와_수가_같다(tmp_path: Path) -> None:
    rng = random.Random(7)
    for turn in range(12):
        old = sorted(
            {
                one.key: one for one in (_row(rng, 300) for _ in range(250)) if not one.deleted
            }.values(),
            key=lambda one: one.key,
        )
        incoming = [_row(rng, 300) for _ in range(rng.randrange(1, 400))]
        full = turn % 3 == 0
        plain = Merge(Fetched(records=list(incoming), full=full))
        want = list(plain.rows(iter(old)))

        folder = tmp_path / f"spill-{turn}"
        with spill_to(folder):
            spilled = Records(keep=17)
            spilled.extend(incoming)
        assert spilled.spilled and len(spilled) == len(incoming)
        assert spilled.latest == max(one.updated_at for one in incoming if one.updated_at)
        merged = Merge(Fetched(records=spilled, full=full))
        got = list(merged.rows(iter(old)))
        assert got == want, turn
        assert merged.applied == plain.applied and merged.count == plain.count
        assert merged.tally == plain.tally
        spilled.close()
        assert not folder.exists()


def test_넘치기_전에는_받은_차례_넘친_뒤에는_키_차례(tmp_path: Path) -> None:
    rows = [SourceRecord(key=key) for key in ("C", "A", "B", "A")]
    small = Records(keep=100)
    small.extend(rows)
    assert [one.key for one in small] == ["C", "A", "B", "A"] and not small.spilled
    assert small[1].key == "A" and [one.key for one in small[:2]] == ["C", "A"]
    with spill_to(tmp_path / "s"):
        big = Records(keep=2)
        big.extend(rows)
    assert [one.key for one in big] == ["A", "A", "B", "C"]  # 같은 키는 받은 차례
    # 넘칠 자리가 없으면(정의 시험 · 시험) 메모리에 둔다.
    loose = Records(keep=2)
    loose.extend(rows)
    assert not loose.spilled and len(loose) == 4


def _at(key: str, at: str, name: str = "", *, deleted: bool = False) -> SourceRecord:
    return SourceRecord(key=key, values={"name": name}, updated_at=at, deleted=deleted)


def test_옛_변경은_새_변경을_이기지_않는다() -> None:
    """같은 키의 갱신이 여러 파티션(Kafka)으로 오면 받은 차례가 일어난 차례가 아니다 — 옛
    갱신이 새 갱신을 덮었다(2026-12-13 점검). 증분에서는 미러보다 옛 변경을 버린다."""
    from relay_core.mirror import Mirror
    from relay_core.records import older

    assert older("2026-11-01T00:00:00Z", "2026-11-02T00:00:00+09:00")
    assert older("1733980000000", "1733980000001") and not older("12", "12")
    assert not older("2026-11-01", "2026-11-02T00:00:00Z")  # 꼴이 다르면 받은 차례
    assert not older(None, "2026-11-02T00:00:00Z") and not older("x", "y")

    base = [_at("A", "2026-11-02T00:00:00Z", "새 이름"), _at("B", "2026-11-01T00:00:00Z", "B")]
    late = [
        _at("A", "2026-11-01T00:00:00Z", "옛 이름"),  # 다른 파티션에서 늦게 온 옛 갱신
        _at("B", "2026-11-03T00:00:00Z", deleted=True),
        _at("B", "2026-11-02T00:00:00Z", "지운 뒤 늦게 온 옛 갱신"),
        _at("C", "2026-11-03T00:00:00Z", "C"),
    ]
    merge = Merge(Fetched(records=late, complete=True, full=False))
    rows = {one.key: one.values["name"] for one in merge.rows(iter(base))}
    assert rows == {"A": "새 이름", "C": "C"} and merge.stale == 2
    mirror = Mirror(base)
    mirror.apply(Fetched(records=late, complete=True, full=False))
    assert {one.key: one.values["name"] for one in mirror.records()} == rows

    # 전량이면 원천의 지금이 정본이다 — 백업에서 되돌린 값(옛 시각)도 그대로 받는다.
    whole = Merge(Fetched(records=[_at("A", "2026-10-01T00:00:00Z", "되돌린 값")], full=True))
    assert [one.values["name"] for one in whole.rows(iter(base[:1]))] == ["되돌린 값"]
