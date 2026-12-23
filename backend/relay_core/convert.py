"""미러 → 실행 폴더 — **틀의 변환기(`sp_table`)의 규칙 그대로**, 나눠서(`relay_core.table`).

레시피는 지금 쓰는 `sp-table/1` 대응 파일이다. 행마다 AI 가 판단하지 않는다 — 같은 미러와 같은
레시피면 늘 같은 실행 폴더가 나온다(그래서 `diff` 가 맞는다).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from relay_core import inbox, spill, table
from relay_core.unread import Look, Unread, noise_of, survey


@dataclass(frozen=True)
class Converted:
    run: Path
    clean: bool
    """미해결(`unresolved.json`)이 없나. 있어도 **나머지는 보낸다** — 그 칸은 전송 보류로 세고
    대상의 값을 둔다(`unread`)."""
    report: str
    unread: Unread | None = None
    """이번 출력의 것을 믿지 않는 칸 — 원천에 값이 있는데 레시피가 읽지 못했거나, 행마다 값이
    다르다. 비교가 대상의 값을 지우지 않게."""
    unknown: str = ""
    """읽지 못한 미해결의 글 — 어느 객체의 어느 칸인지 몰라 **제출하지 않는다**."""


def finished(run: Path, clean: bool, report: str, unread: Unread) -> Converted:
    """변환을 마쳤다 — 미해결의 값 충돌을 보내지 않을 칸에 더하고(`Unread.clash`), 보내지 않을
    칸을 출력 옆에 적는다(`Unread.remember` — 이 출력이 기준이 되면 다음 비교가 읽는다). 틀은
    그 칸을 비워 내므로, 더하지 않으면 비교가 「원천이 비웠다」 로 읽고 대상의 값을 지운다.
    전체 변환과 증분 변환이 같이 쓴다."""
    unknown = ""
    if not clean:
        try:
            for one in inbox.conflicts(inbox.load(run)):
                key = None if one.link else one.key
                unread.clash(one.owner, one.name, key, " / ".join(one.options))
        except ValueError as found:
            unknown = str(found)
    unread.remember(run)
    return Converted(run, clean, report, unread, unknown)


class Source(Protocol):
    """원천 표를 쓸 수 있는 미러 — 메모리의 `Mirror` 나 파일의 `state.MirrorFile`."""

    def __len__(self) -> int: ...

    def write_csv(self, path: Path) -> Path: ...


def write_source(mirror: Source, recipe: Path, run: Path, *, work: Path) -> Path:
    """`work` 에 원천 표(CSV)와 **그때의 레시피 사본**을 쓴다 — 변환(`transform`)의 입력.
    사본은 거꾸로 보기(`trace`)가 쓴다 — 기준을 만든 뒤 레시피 판이 바뀌면 지금 레시피로는 그
    값이 어디서 왔는지 틀리게 말한다."""
    if len(mirror) == 0:
        raise ValueError("미러가 비어 있습니다. 수신한 행이 없습니다.")
    source = mirror.write_csv(work / f"{run.name}.source.csv")
    (work / f"{run.name}.recipe.table.json").write_bytes(recipe.read_bytes())
    return source


def transform(
    source: Path,
    recipe: Path,
    run: Path,
    *,
    server: str = "",
    token: str = "",
    bucket_rows: int = spill.BUCKET_ROWS,
    observer: table.Observer | None = None,
    look: Look | None = None,
) -> Converted:
    """원천 표 → `run` 의 실행 폴더(`run` 은 없어야 한다). `server` · `token` 은 레시피의 참조
    대조(`match`)가 대상 SP 의 식별자를 받을 때만 쓴다. `look` 은 못 읽은 값을 찾을 때 함께 볼
    계산 칸이다(`relay_core.unread`).

    틀의 변환기와 같은 결과를 **나눠서** 만든다(`relay_core.table`) — 표를 메모리에 들지 않고,
    행이 `bucket_rows` 를 넘으면 타입마다 식별자의 해시로 바구니에 나눠 모은다. 바구니는
    원천 표 옆(`<때>.spill`)에 두고 끝나면 지운다."""
    found: list[Unread] = []

    def after(spec: dict[str, Any], got: Any, mapping: Any, matchers: dict[str, Any]) -> None:
        found.append(survey(spec, got, matchers, noise_of(mapping), look or Look()))

    clean, report = table.convert(
        recipe,
        source,
        run,
        server=server,
        token=token,
        bucket_rows=bucket_rows,
        scratch=source.with_name(f"{run.name}.spill"),
        observer=observer,
        after=after,
    )
    return finished(run, bool(clean), str(report), found[0])


def convert(
    mirror: Source,
    recipe: Path,
    run: Path,
    *,
    work: Path,
    server: str = "",
    token: str = "",
) -> Converted:
    """`write_source` 다음 `transform` — 레시피 시험 · 정의 초안 시험이 쓴다. 미러는 메모리의
    `Mirror` 도, 파일의 `state.MirrorFile` 도 된다."""
    source = write_source(mirror, recipe, run, work=work)
    return transform(source, recipe, run, server=server, token=token, look=Look.of(mirror))
