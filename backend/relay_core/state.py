"""파이프라인의 상태 — 작업 폴더 하나(`<work>/<slug>/`).

    mirror.json    원천 키마다 최신 행
    state.json     워터마크 · 지난번 **적용된** 출력 · 대기 중인 계획 · 받기 점검의 멈춤
    trend.json     실행마다 한 줄 — 받은 행 · 미러 · 계획의 건수 · 걸린 시간(실행 추이)
    runs/<때>/     그 실행의 전체 출력(레시피 변환 결과) — 대상에 그대로 둔 것이 있는 계획은
                   그것을 얹은 `<때>-kept` 가 기준이 된다(`relay_core.kept`)
    sends/<때>/    대상에 보낸 것(바뀐 줄 · 무덤)
    work/          변환에 넣은 원천 표(CSV)

`runs/` · `sends/` · `work/` 는 실행마다 하나씩 는다 — 최근 몇 개와 상태가 가리키는 것만 남기고
정리한다(`Workdir.prune`).

1차는 파일이다 — 3단계에서 화면과 함께 DB 로 옮긴다. **쓸 때는 임시 파일에 쓰고 바꿔 끼운다** —
도중에 죽어도 반쯤 쓴 상태 파일이 남지 않는다.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from relay_core.adapters.base import Fetched
from relay_core.intake import Tally
from relay_core.kept import SUFFIX as KEPT
from relay_core.mirror import Applied, Changes, Merge, Mirror, write_csv
from relay_core.records import SourceRecord


@dataclass
class Pending:
    run: str
    """그 계획의 전체 출력(`runs/…`) — 적용되면 이것이 다음 비교의 기준이 된다."""
    send: str
    job_id: str
    ok: bool
    digest: str
    summary: str
    at: str
    origin: str = "run"
    """그 계획이 어디서 왔나 — `run`(원천이 바뀜) · `reconcile`(대조의 보정 계획) ·
    `retract`(보낸 것 걷어내기)."""
    parts: list[str] = field(default_factory=list)
    """나눠 보내면 조각 폴더들(`sends/<때>/parts/001` …, `relay_core.parts`) — 비면 `send`
    하나다. `digest` 는 그때도 **전체** 묶음의 지문이다."""
    part: int = 0
    """지금 조각(0부터) — `job_id` 가 그 조각의 계획이고, 앞 조각들은 적용됐다. `job_id` 가
    비면 그 조각은 아직 미리 보지 않았다(「적용」 이 미리 보고 잇는다)."""
    folded: int = 0
    """적용된 조각 중 기준(`applied_run`)에 이미 접어 넣은 수(`parts.fold`)."""
    since: dict[str, str] = field(default_factory=dict)
    """타입 → 이 계획에서 **처음** 들어간 때(`baseline.land`) — 나눠 보내는 사이에 다른
    파이프라인이 그 타입을 보냈으면 앞서 들어간 조각은 그쪽 값으로 덮였다."""

    @property
    def total(self) -> int:
        return max(1, len(self.parts))

    @property
    def sending(self) -> str:
        """지금 적용할 묶음 — 나눠 보내면 그 조각."""
        return self.parts[self.part] if self.parts else self.send

    @property
    def raw(self) -> str:
        """그 계획을 만든 변환의 출력 — `run` 에 대상에 그대로 둔 것을 얹었으면 얹기 전의
        것(원천이 그때와 같은지 견준다)."""
        return self.run.removesuffix(KEPT)


def _pending(raw: dict[str, Any], since: Any) -> Pending:
    """상태 파일의 대기 계획 — 모르는 칸은 버린다. 되돌리기(롤백)는 이미지만 바꾸므로 **다음
    판이 적은 상태를 이 판이 읽을 수 있어야** 한다."""
    known = {one.name for one in fields(Pending)}
    body = {name: value for name, value in raw.items() if name in known}
    return Pending(**{**body, "since": dict(since or {})})


def run_stamp(run: str) -> str:
    """`runs/<때>…` 의 때 — 그 실행의 원천 표 · 레시피 사본(`work/<때>.…`)을 찾는다."""
    matched = _RUN_NAME.match(run.rsplit("/", 1)[-1])
    return matched.group(1) if matched else ""


@dataclass
class State:
    watermark: str | None = None
    applied_run: str | None = None
    applied_at: str | None = None
    pending: Pending | None = None
    incrementals: int = 0
    """마지막 전량 뒤 증분을 몇 번 받았나 — `full_every` 가 그 수로 전량 날을 정한다."""
    history: list[dict[str, Any]] = field(default_factory=list)
    held: dict[str, Any] | None = None
    """받기 점검이 멈춘 것(`intake`) — `{"at", "findings", "reasons"}`. 사람이 「확인 후 진행」
    하거나 원천이 바로잡혀 실행이 지나가면 비운다."""
    blank_watch: dict[str, int] = field(default_factory=dict)
    """실행을 넘어 센 빈 칸(`intake.carry`) — 칸 → 앞선 실행들이 비운 기존 행의 수."""
    stopped: dict[str, Any] | None = None
    """멈춤(`retract` — 보낸 것을 걷어냄) — `{"at", "by", "why", "scope"}`. 실행 · 타이머가
    돌지 않는다. 사람이 화면에서 「다시 켜기」 하면 비운다(`retract.resume`)."""
    auto: str = ""
    """자동 적용이 **시작한** 계획의 묶음(`Pending.send`) — 도중에 대상이 끊겨 작업이 실패하면
    계획은 그대로 대기한다. 다음 실행이 같은 계획을 만나면 이것을 보고 자동 적용을 잇는다
    (`autoapply`). 사람이 그 적용을 취소하면 비운다."""
    server: str = ""
    """기준 출력 · 대기 계획이 **어느 대상의 것인가**(`definition.server_key`). 정의의 대상과
    다르면 버린다(`baseline.rebase`). 이 칸이 생기기 전의 상태는 비어 있다."""
    loaded: dict[str, str] = field(default_factory=dict)
    """기준의 타입 → 그 타입을 **전부 보낸 때**. 그 뒤로는 바뀐 것만 보냈으므로, 이때 뒤에 다른
    파이프라인이 같은 타입을 보냈으면 기준이 대상과 다르다(`baseline.outdated`)."""
    landed: dict[str, dict[str, str]] = field(default_factory=dict)
    """대상 → 타입 → 이 파이프라인이 보낸 것이 마지막으로 들어간 때. 다른 파이프라인이 제
    기준을 믿어도 되는지 본다(`definition.Others`) — 대상을 바꿔도 남긴다."""


#: 실행마다 생기는 이름 — `stamp()` 모양(대상에 그대로 둔 것을 얹은 기준은 `-kept`, 보정
#: 계획의 묶음은 `-resync`, 조각을 접은 기준은 `-partial`, 걷어내기의 새 기준 · 묶음은
#: `-retract`, 다른 파이프라인의 것이 된 타입을 뺀 기준은 `-left` 가 붙는다 — 그 계획의 시각
#: 그대로). 정리는 **이 모양만** 지운다 — 시험의 임시 폴더(`tmp…`)나 사람이 둔 파일은
#: 건드리지 않는다.
LEFT = "-left"
_RUN_NAME = re.compile(rf"^(\d{{8}}T\d{{12}}Z)(-kept)?(-resync|-partial|-retract)?({LEFT})?$")
#: 변환에 넣은 원천 표 · 레시피 사본, 나눠 변환 · 비교 · 받기 · 대조의 바구니(`<때>.spill` ·
#: `<때>.send.spill` · `.fetch.spill` · `.reconcile.spill` — 끝나면 지우지만 도중에 죽으면
#: 남는다).
_SOURCE_NAME = re.compile(
    r"^(\d{8}T\d{12}Z)\."
    r"(source\.csv|recipe\.table\.json|spill|send\.spill|fetch\.spill|reconcile\.spill|edges|changes|base)$"
)
#: 정리하는 곳 — (폴더, 이름 모양).
_PRUNED = (("runs", _RUN_NAME), ("sends", _RUN_NAME), ("work", _SOURCE_NAME))
#: 실행 추이의 파일과 남기는 줄 — 매일 밤 한 번이면 1년 남짓.
TREND = "trend.json"
TREND_MAX = 400


#: 미러 파일의 한 줄(`_stage_rows`)의 앞 — 그 뒤가 키의 JSON 글자다.
_KEY_HEAD = '{"key": "'
_scan_string: Callable[[str, int], tuple[str, int]] = vars(json.JSONDecoder())["parse_string"]


def stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")


class Workdir:
    def __init__(self, root: Path, slug: str) -> None:
        self.root = root / slug
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, relative: str) -> Path:
        return self.root / relative

    def _write(self, name: str, body: Any) -> None:
        target = self.root / name
        scratch = target.with_suffix(target.suffix + ".tmp")
        scratch.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(scratch, target)

    def load_state(self) -> State:
        file = self.root / "state.json"
        if not file.exists():
            return State()
        raw = json.loads(file.read_text(encoding="utf-8"))
        pending = raw.get("pending")
        return State(
            watermark=raw.get("watermark"),
            applied_run=raw.get("applied_run"),
            applied_at=raw.get("applied_at"),
            pending=_pending(pending, raw.get("pending_since")) if pending else None,
            incrementals=int(raw.get("incrementals") or 0),
            history=list(raw.get("history") or []),
            held=raw.get("held") or None,
            blank_watch={
                str(k): int(v) for k, v in dict(raw.get("blank_watch") or {}).items()
            },
            stopped=raw.get("stopped") or None,
            auto=str(raw.get("auto") or ""),
            server=str(raw.get("server") or ""),
            loaded=dict(raw.get("loaded") or {}),
            landed={str(k): dict(v) for k, v in dict(raw.get("landed") or {}).items()},
        )

    def save_state(self, state: State) -> None:
        body = asdict(state)
        body["history"] = body["history"][-50:]
        if body["pending"]:
            # v0.2.25 까지는 `pending` 에 모르는 칸이 있으면 상태를 읽지 못한다 — 되돌리면
            # 대기 계획이 있는 파이프라인이 모두 멈춘다. 그 뒤에 생긴 칸은 밖에 적는다.
            body["pending_since"] = body["pending"].pop("since")
        self._write("state.json", body)

    def prune(self, keep: int) -> list[str]:
        """지난 실행의 출력 · 보낸 묶음 · 변환 중간 표를 정리한다 — 폴더마다 **최근 `keep` 개와
        상태가 가리키는 것**(기준 출력, 대기 계획의 출력 · 묶음)만 남긴다. 지운 것의 상대
        경로를 돌려준다. `keep` 이 0 이면 안 지운다.

        최근 것을 남기는 까닭은 둘이다 — 「멈춤」 안내가 사람에게 가장 최근 실행의
        `unresolved.json` 을 열어 보라고 하고, 이중화의 다른 워커가 같은 파이프라인을 지금
        돌리는 중이면 그 폴더(가장 최근)를 만들고 있다."""
        if keep <= 0:
            return []
        from relay_core.incremental import index_run

        state = self.load_state()
        # 색인이 이어질 실행(`incremental.sqlite`)도 남긴다 — 지난 출력에 끼워 짓는다.
        held = {state.applied_run, index_run(self)}
        if state.pending:
            held |= {state.pending.run, state.pending.send, state.pending.raw}
        # 원천 표(work/)는 실행 시각으로 — 조각을 접은 기준(`<때>-partial`)도 그 실행의
        # 것을 쓴다.
        stamps = {when for one in held if one and (when := run_stamp(one))}
        removed: list[str] = []
        for folder, shape in _PRUNED:
            base = self.root / folder
            if not base.is_dir():
                continue
            found = sorted(
                (one.name, matched.group(1))
                for one in base.iterdir()
                if (matched := shape.match(one.name))
            )
            # work/ 는 실행 하나에 파일이 여럿(원천 표 · 레시피) — 실행 시각으로 묶어 센다.
            recent = {when for _name, when in found} if folder == "work" else set()
            recent = set(sorted(recent)[-keep:])
            doomed = (
                [one for one in found if one[1] not in recent]
                if folder == "work"
                else found[:-keep]
            )
            for name, when in doomed:
                relative = f"{folder}/{name}"
                # 원천 표(work/)는 그 실행이 남으면 같이 남는다 — 기준이 무엇에서 나왔나.
                if relative in held or (folder == "work" and when in stamps):
                    continue
                target = base / name
                try:
                    if target.is_dir():
                        shutil.rmtree(target)
                    else:
                        target.unlink()
                except FileNotFoundError:
                    continue  # 다른 워커가 방금 지웠다
                removed.append(relative)
        return removed

    def read_json(self, name: str) -> Any:
        """작업 폴더의 JSON 하나(`reconcile.json` …) — 없으면 None."""
        file = self.root / name
        return json.loads(file.read_text(encoding="utf-8")) if file.exists() else None

    def write_json(self, name: str, body: Any) -> None:
        self._write(name, body)

    def add_trend(self, entry: dict[str, Any]) -> None:
        """실행 추이에 한 줄 — 최근 `TREND_MAX` 줄만 남긴다. 작업 기록(DB)은 `JOB_TTL_DAYS` 뒤
        지워지므로 추이는 여기 둔다(백업이 맨 위의 *.json 을 담는다)."""
        rows = self.read_json(TREND)
        rows = rows if isinstance(rows, list) else []
        rows.append(entry)
        self._write(TREND, rows[-TREND_MAX:])

    def load_mirror(self) -> Mirror:
        """미러를 메모리로 — 화면 · 레시피 시험처럼 미러를 쥐고 쓸 때. 실행은 들지 않는다
        (`merge_mirror` · `MirrorFile`)."""
        return Mirror(self.mirror_rows())

    def mirror_rows(self) -> Iterator[SourceRecord]:
        """`mirror.json` 을 **한 행씩** 키 차례로. 한 줄에 한 행인 모양(`_write_mirror`)이
        아니면(옛 판) 통째로 읽어 차례로 낸다."""
        file = self.root / "mirror.json"
        if not file.exists():
            return
        with file.open(encoding="utf-8") as handle:
            if handle.readline().strip() == "[" and _line_shaped(handle.readline()):
                handle.seek(0)
                handle.readline()
                for line in handle:
                    text = line.strip()
                    if not text or text == "]":
                        continue
                    yield _record(json.loads(text.rstrip(",")))
                return
        # 옛 판(0.2.2 까지)은 들여쓴 JSON 한 덩이였다 — 첫 줄은 같은 `[` 이고 둘째 줄이 `{` 다.
        yield from Mirror.from_rows(json.loads(file.read_text(encoding="utf-8"))).records()

    def mirror_keys(self) -> Iterator[str]:
        """미러의 키만 차례로 — 줄의 앞(`{"key": "…"`)만 읽고 값은 풀지 않는다."""
        file = self.root / "mirror.json"
        if not file.exists():
            return
        with file.open(encoding="utf-8") as handle:
            if handle.readline().strip() == "[" and _line_shaped(handle.readline()):
                handle.seek(0)
                handle.readline()
                for line in handle:
                    if line.startswith(_KEY_HEAD):
                        yield _scan_string(line, len(_KEY_HEAD))[0]
                    elif (text := line.strip()) and text != "]":
                        yield str(json.loads(text.rstrip(","))["key"])
                return
        for one in self.mirror_rows():
            yield one.key

    def mirror_size(self) -> int:
        """미러의 행 수 — 한 줄에 한 행인 모양이면 줄만 센다(읽어 풀지 않는다)."""
        file = self.root / "mirror.json"
        if not file.exists():
            return 0
        with file.open(encoding="utf-8") as handle:
            if handle.readline().strip() == "[" and _line_shaped(handle.readline()):
                handle.seek(0)
                return sum(1 for line in handle if line.strip() not in ("", "[", "]"))
        return sum(1 for _ in self.mirror_rows())

    def mirror_mark(self) -> str:
        """지금 미러 파일의 표지 — 파일이 바뀌면 달라진다(미러는 늘 통째로 갈아 끼운다). 증분
        계획의 색인이 **어느 미러를 본 것인지** 가리는 데 쓴다: 미러를 반영한 뒤 변환이
        멈췄거나 백업에서 미러만 되돌렸으면 색인과 어긋난다."""
        try:
            found = (self.root / "mirror.json").stat()
        except FileNotFoundError:
            return ""
        return f"{found.st_size}:{found.st_mtime_ns}"

    def save_mirror(self, mirror: Mirror) -> None:
        self._write_mirror(mirror.records())

    def merge_mirror(self, fetched: Fetched) -> tuple[Applied, int]:
        """받은 것을 미러 파일에 흘려 반영한다 — `Mirror.apply` 와 같은 규칙 · 같은 수.
        메모리에는 받은 것만 든다. (반영한 수, 새 미러의 행 수)."""
        staged = self.stage_mirror(fetched)
        staged.commit()
        return staged.applied, staged.size

    def stage_mirror(self, fetched: Fetched, changes: Changes | None = None) -> Staged:
        """반영할 새 미러를 **임시 파일에만** 쓴다 — `commit` 해야 미러가 된다. 실행은 그
        사이에 받기 점검(`intake`)을 보고, 멈추면 `discard` 한다(미러는 그대로). `changes` 를
        주면 바뀐 행을 거기 적는다(증분 계획)."""
        if changes is not None:
            changes.base = self.mirror_mark()
        merge = Merge(fetched, changes)
        scratch = self._stage_rows(merge.rows(self.mirror_rows()))
        return Staged(
            applied=merge.applied,
            size=merge.count,
            tally=merge.tally,
            scratch=scratch,
            target=self.root / "mirror.json",
        )

    def _write_mirror(self, rows: Iterable[SourceRecord]) -> None:
        os.replace(self._stage_rows(rows), self.root / "mirror.json")

    def _stage_rows(self, rows: Iterable[SourceRecord]) -> Path:
        """**한 행씩 흘려 쓴다** — 미러 전체를 글 하나로 만들면(들여쓰기까지) 원천이 수십만
        행일 때 그 글만 수백 MB 다. 모양은 같은 JSON 배열(행마다 한 줄)이다. 임시 파일에 다
        쓰고 그 자리를 돌려준다 — 바꿔 끼우기 전까지 읽던 옛 파일은 그대로다."""
        target = self.root / "mirror.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        scratch = target.with_suffix(".json.tmp")
        with scratch.open("w", encoding="utf-8") as handle:
            handle.write("[")
            for index, one in enumerate(rows):
                row: dict[str, Any] = {"key": one.key, "values": dict(one.values)}
                row["updated_at"] = one.updated_at
                handle.write(",\n" if index else "\n")
                handle.write(json.dumps(row, ensure_ascii=False))
            handle.write("\n]\n")
        return scratch


@dataclass
class Staged:
    """임시 파일에 다 쓴 새 미러(`Workdir.stage_mirror`) — 수(`applied` · `size`)와 점검의
    재료(`tally`)는 이미 맞다."""

    applied: Applied
    size: int
    tally: Tally
    scratch: Path
    target: Path

    def commit(self) -> None:
        os.replace(self.scratch, self.target)

    def discard(self) -> None:
        self.scratch.unlink(missing_ok=True)


def _line_shaped(line: str) -> bool:
    """한 줄에 한 행인 미러의 둘째 줄인가 — 행 하나(`{"key": …}`)이거나 빈 미러의 `]`."""
    text = line.strip().rstrip(",")
    if text == "]":
        return True
    try:
        return isinstance(json.loads(text), dict)
    except ValueError:
        return False


def _record(row: dict[str, Any]) -> SourceRecord:
    return SourceRecord(
        key=str(row["key"]),
        values={str(k): str(v) for k, v in dict(row.get("values") or {}).items()},
        updated_at=row.get("updated_at"),
    )


@dataclass
class MirrorFile:
    """파일에 있는 미러 — 메모리에 들지 않고 원천 표를 쓴다(`convert.write_source`)."""

    work: Workdir
    size: int

    def __len__(self) -> int:
        return self.size

    def rows(self) -> Iterator[SourceRecord]:
        return self.work.mirror_rows()

    def write_csv(self, path: Path) -> Path:
        return write_csv(self.work.mirror_rows, path)
