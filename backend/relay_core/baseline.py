"""기준 출력을 **믿어도 되나**.

기준(`State.applied_run`, 마지막 적용된 출력)은 「대상에 이것이 들어 있다」 는 기록이다. 실행은
그것과 다른 것만 보내고, 기준에 있는데 이번 출력에 없는 것은 사용 중지로 보낸다. 그 기록이
대상과 어긋나면 보낼 것을 안 보내고 남의 것을 끈다. 어긋나는 길은 둘이다(2026-12-23 점검 — 둘
다 재현했다):

- **정의의 대상을 바꿨다.** 기준도 대기 계획도 옛 대상의 것이다. 새 대상은 비어 있는데 실행은
  「변경 사항이 없습니다」 로 끝났다. 둘을 버리고 전부 보낸다(`rebase`).
- **같은 타입을 다른 파이프라인이 보냈다.** 파이프라인을 바꿔 끼우면 생긴다: 옛 것을 사용
  종료하고, 새 것이 그 타입을 보내고, 옛 것을 다시 사용한다. 옛 기준에 그 타입이 남아 있어,
  레시피에서 그 타입을 뺐으면 새 파이프라인의 객체를 모두 사용 중지로 보냈고, 빼지 않았으면
  대상에 남의 값이 있는데도 보낼 것이 없다고 했다. 그 타입만 기준에서 뺀다(`release`) —
  레시피가 아직 채우면 다음 계획이 그 타입을 전부 다시 보내고, 채우지 않으면 무덤 없이 손을
  뗀다.

두 파이프라인이 **지금 함께** 같은 타입을 채우는 겹침은 여기서 풀지 않는다 — 빼면 둘이 밤마다
전부를 다시 보낸다. 새 겹침은 사용할 때 막고(`app/modules/relay/overlap.py`), 이미 있는 것은
화면이 말한다. 한쪽이 그 타입에서 손을 떼면 그때 여기서 정리된다.

다른 파이프라인의 일은 부르는 쪽이 알려 준다(`definition.Others`) — 엔진은 제 작업 폴더만 본다.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from relay_core import parts, sp, unread, withheld
from relay_core.definition import Others, server_key
from relay_core.state import LEFT, State, Workdir

if TYPE_CHECKING:
    from relay_core.submit import Submitter

#: 한 문장에 적는 타입 수 — 나머지는 건수로.
LISTED = 5
#: 대상을 바꾸면 지우는 것 — 옛 대상의 대조 보고서 · 전송 보류 · 회수한 식별자(`retract`).
_OF_TARGET = ("reconcile.json", withheld.FILE, "retracted.json")
_HEAD = re.compile(r'^\s*\{\s*"type_slug"\s*:\s*"([^"\\]+)"')


class Unsettled(RuntimeError):
    """대기 계획이 들어갔는지 모른 채 그 계획을 거둘 수 없다."""

    expected = True
    """원인을 문장으로 아는 실패 — 작업 틀이 예외 이름 · 스택 없이 그 문장만 보인다."""


def _now() -> str:
    """때 — 견줄 것이라 마이크로초까지. 글자로 견줘도 차례가 맞다(모두 UTC)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _start_of(at: str) -> str:
    """초까지만 적은 때(`Pending.at`)를 `_now` 와 견줄 수 있게 — 그 초의 처음으로."""
    return at if "." in at else f"{at.removesuffix('Z')}.000000Z"


def listed(names: Iterable[str]) -> str:
    found = sorted(names)
    rest = len(found) - LISTED
    return ", ".join(found[:LISTED]) + (f" 외 {rest}개" if rest > 0 else "")


def type_of(file: Path) -> str:
    """출력 파일 하나의 타입 — 머리만 읽는다(한 파일이 5,000줄이다)."""
    with file.open(encoding="utf-8") as opened:
        found = _HEAD.match(opened.read(4096))
    if found:
        return found.group(1)
    body = json.loads(file.read_text(encoding="utf-8"))
    return str(body.get("type_slug") or file.stem)


def _batches(folder: Path) -> list[Path]:
    return [
        file
        for kind in (sp.pipeline.OBJECTS_DIR, sp.pipeline.RELATIONS_DIR)
        for file in sorted((folder / kind).glob("*.json"))
    ]


def types_in(folder: Path) -> set[str]:
    """출력 · 보낸 묶음에 든 타입 — 객체 · 관계(출발 타입) · 무덤의 것 모두."""
    found = {type_of(file) for file in _batches(folder)}
    graves = folder / sp.pipeline.TOMBSTONES
    if graves.is_file():
        body = json.loads(graves.read_text(encoding="utf-8"))
        for kind in ("objects", "relations"):
            found |= {str(one["type_slug"]) for one in body.get(kind) or []}
    return found


# --- 대상에 들어갔다 -------------------------------------------------------------------------


def land(work: Workdir, state: State, sent: str, *, seen: bool = False) -> None:
    """보낸 묶음(나눠 보냈으면 그 조각)이 **대상에 들어갔다** — 거기 든 타입의 때를 적는다.
    다른 파이프라인이 제 기준을 믿어도 되는지 이것으로 본다(`Others.landed`).

    `seen` 이면 대상 화면에서 적용한 것을 뒤늦게 알아챈 것이라 언제 들어갔는지 모른다. 남에게는
    지금으로(가장 늦게), 우리에게는 계획을 만든 때로(가장 이르게) 적는다 — 그 사이에 다른
    파이프라인이 보냈으면 어느 쪽이 나중인지 모르니 둘 다 전부 다시 보내는 쪽으로."""
    now, slugs = _now(), types_in(work.path(sent))
    state.landed.setdefault(state.server, {}).update(dict.fromkeys(slugs, now))
    pending = state.pending
    if pending is not None:
        at = _start_of(pending.at) if seen else now
        pending.since = dict.fromkeys(slugs, at) | pending.since


def advance(work: Workdir, state: State, run: str) -> None:
    """기준이 `run` 이 된다. **새로 든 타입은 방금 전부 보낸 것이다** — 그 때부터 이 타입의
    기준은 우리가 보낸 것만으로 대상과 같다. 나눠 보냈으면 **첫** 조각이 들어간 때다: 마지막
    조각의 때로 적으면 그 사이에 다른 파이프라인이 덮은 앞 조각을 우리 값으로 안다."""
    before = types_in(work.path(state.applied_run)) if state.applied_run else set()
    since = {
        **state.landed.get(state.server, {}),
        **(state.pending.since if state.pending is not None else {}),
    }
    loaded = {}
    for slug in types_in(work.path(run)):
        at = state.loaded.get(slug) if slug in before else since.get(slug, _now())
        if at:
            loaded[slug] = at
    state.loaded, state.applied_run = loaded, run


def fold(work: Workdir, state: State) -> None:
    """나눠 보내는 계획이 **일부만** 들어갔으면 그 조각을 기준에 접는다(`parts.fold`) — 새
    실행 · 대조가 기준을 보기 전에. 보정 계획은 기준 그대로를 다시 보내는 것이라 접을 것이
    없다(기준이 곧 목표다)."""
    pending = state.pending
    if pending is None or pending.part <= pending.folded:
        return
    if pending.origin == "run":
        out = f"{pending.run}-partial"
        parts.fold(
            work.path(state.applied_run) if state.applied_run else None,
            work.path(pending.run),
            [work.path(one) for one in pending.parts[pending.folded : pending.part]],
            work.path(out),
        )
        advance(work, state, out)
    pending.folded = pending.part


# --- 대상을 바꿨다 ---------------------------------------------------------------------------


def moved(state: Mapping[str, Any] | None, server: str) -> bool:
    """상태(`state.json`)의 기준 · 대기 계획이 **다른 대상의 것**인가. 어느 대상인지 적지 않은
    옛 상태는 지금 대상의 것으로 본다."""
    was = str((state or {}).get("server") or "")
    return bool(was and server and was != server_key(server))


def rebase(work: Workdir, state: State, server: str) -> str:
    """정의의 대상을 바꿨으면 옛 대상의 기준 · 대기 계획을 버린다 — 상태를 읽은 뒤 **맨
    먼저** 부른다(대기 계획의 번호를 새 대상에 묻지 않게). 미러 · 워터마크는 원천의 것이라
    그대로다: 다음 실행이 미러 전체를 새 대상에 보낸다. 옛 대상에 보낸 것은 거기 남는다."""
    now, was = server_key(server), state.server
    if not now or now == was:
        return ""
    pending = state.pending
    if was and pending is not None:
        # 들어갔는지 옛 대상에 더는 묻지 않는다 — 들어간 것으로 적어 둔다. 그쪽의 다른
        # 파이프라인이 제 기준을 덜 믿을 뿐이다(전부 한 번 더 보낸다).
        land(work, state, pending.send)
    state.server = now
    if state.applied_run is None and pending is None:
        return ""  # 아직 어디에도 보낸 것이 없다
    if not was:
        # 어느 대상인지 적지 않던 옛 상태 — 지금 대상의 것이고, 기준에 든 타입은 마지막 적용 때
        # 보낸 것으로 본다.
        if state.applied_run is not None:
            seen = types_in(work.path(state.applied_run))
            state.landed[now] = dict.fromkeys(sorted(seen), state.applied_at or "")
        work.save_state(state)
        return ""
    state.applied_run = state.applied_at = state.pending = None
    state.auto, state.loaded = "", {}
    said = [
        f"파이프라인의 대상이 변경되었습니다({was} → {now}). 기준 출력을 초기화하고 전체를 새 "
        "대상에 전송합니다. 이전 대상에 전송한 데이터는 그대로 남아 있습니다."
    ]
    if pending is not None and pending.job_id:
        said.append(_dropped(pending.job_id, "이전 대상"))
    state.history.append({"at": _now(), "event": "target_changed", "reasons": said})
    for name in _OF_TARGET:
        work.path(name).unlink(missing_ok=True)
    work.save_state(state)
    return f"{' '.join(said)} "


def _dropped(job_id: str, where: str) -> str:
    return (
        f"적용 대기 계획({job_id[:8]})을 취소했습니다. {where} SP의 [작업] 화면에 남은 해당 "
        "미리 보기는 적용하지 마세요."
    )


# --- 다른 파이프라인이 보냈다 ----------------------------------------------------------------


def outdated(work: Workdir, state: State, others: Others) -> dict[str, str]:
    """기준에 있지만 대상의 것은 **이 파이프라인이 보낸 것이 아니게 된** 타입 → 그것을 보내는
    파이프라인. 지금 채우는 쪽이 있거나(이 레시피는 채우지 않는다), 우리가 그 타입을 전부 보낸
    뒤에 다른 쪽이 보냈다."""
    if not state.applied_run or not (others.fills or others.landed):
        return {}
    found: dict[str, str] = {}
    for slug in sorted(types_in(work.path(state.applied_run))):
        at, sender = others.landed.get(slug, ("", ""))
        if slug in others.fills:
            found[slug] = others.fills[slug]
        elif at > state.loaded.get(slug, ""):
            found[slug] = sender
    return found


def _foreign(work: Workdir, state: State, others: Others) -> dict[str, str]:
    """대기 계획에 든, 지금은 다른 파이프라인이 채우는 타입 — 적용하면 그쪽 객체를 덮거나
    끈다."""
    if state.pending is None or not others.fills:
        return {}
    sent = types_in(work.path(state.pending.send))
    return {slug: others.fills[slug] for slug in sorted(sent & set(others.fills))}


def clashes(work: Workdir, state: State, others: Others) -> bool:
    """`release` 가 할 일이 있나."""
    return bool(outdated(work, state, others) or _foreign(work, state, others))


def release(work: Workdir, state: State, others: Others, submit: Submitter) -> str:
    """다른 파이프라인의 것이 된 타입을 기준에서 뺀다 — 기준을 보기 전에 부른다. **대기 계획도
    거둔다**: 옛 기준과 견줘 만든 것이라 그쪽 객체의 무덤이 들어 있을 수 있다. 대상에서 그
    계획을 적용하는 중이면 손대지 않고(빈 글), 적용했는지 알 수 없으면 `Unsettled` 다."""
    if not clashes(work, state, others):
        return ""
    foreign = _foreign(work, state, others)
    pending = state.pending
    said: list[str] = []
    if pending is not None:
        applying = submit.applying(pending.job_id) if pending.job_id else False
        if applying:
            return ""
        if applying is None:
            raise Unsettled(
                "대상에 연결할 수 없어 적용 대기 계획"
                f"({pending.job_id[:8]})의 적용 여부를 확인할 수 없습니다. 기준 출력을 정리할 "
                "수 없어 중단했습니다. 대상에 연결된 후 다시 시도하세요."
            )
        fold(work, state)
        if pending.job_id:
            said.append(_dropped(pending.job_id, "대상"))
        # 기준을 줄이기 **전에** 적는다 — 도중에 죽어도 옛 기준에서 나온 계획이 남지 않게.
        state.pending, state.auto = None, ""
        work.save_state(state)
    mine = outdated(work, state, others)
    _drop(work, state, set(mine))
    said = [*_sentences({**foreign, **mine}, others), *said]
    state.history.append({"at": _now(), "event": "released", "reasons": said})
    work.save_state(state)
    return f"{' '.join(said)} "


def trusted(
    work: Workdir, state: State, server: str, others: Others | None, scratch: Path
) -> Path | None:
    """실행이 견줄 기준 — **아무것도 바꾸지 않는다**(레시피 · 정의 시험). 뺄 타입이 있으면
    `scratch`(없어야 한다)에 뺀 사본을 짓는다."""
    if not state.applied_run or moved({"server": state.server}, server):
        return None
    run = work.path(state.applied_run)
    gone = set(outdated(work, state, others or Others()))
    if not gone:
        return run
    if not types_in(run) - gone:
        return None
    without(run, scratch, gone)
    return scratch


def _sentences(found: Mapping[str, str], others: Others) -> list[str]:
    groups: dict[tuple[bool, str], list[str]] = {}
    for slug, sender in found.items():
        groups.setdefault((slug in others.fills, sender), []).append(slug)
    return [
        f"{listed(slugs)} 타입은 {sender} 파이프라인이 전송하는 타입입니다. 기준 출력에서 "
        "제외했으며 대상의 객체는 변경하지 않습니다."
        if filled
        else f"{listed(slugs)} 타입은 이 파이프라인이 전송한 후에 {sender} 파이프라인이 "
        "전송했습니다. 기준 출력에서 제외했으며, 레시피에 있는 타입이면 전체를 다시 "
        "전송합니다."
        for (filled, sender), slugs in sorted(groups.items())
    ]


def _drop(work: Workdir, state: State, slugs: set[str]) -> None:
    """기준에서 그 타입을 뺀다 — 실행의 출력(`runs/<때>`)은 다음 증분 변환이 이어 붙이는
    것이라 두고, 사본(`-left`)을 기준으로 삼는다. 이미 사본이면 거기서 마저 뺀다. 남는 타입이
    없으면 기준이 없는 것이다(다음 실행이 첫 적재처럼 전부 보낸다)."""
    if not slugs or not state.applied_run:
        return
    run = work.path(state.applied_run)
    for slug in slugs:
        state.loaded.pop(slug, None)
    if not types_in(run) - slugs:
        state.applied_run = None
        return
    if not state.applied_run.endswith(LEFT):
        state.applied_run += LEFT
        copy = work.path(state.applied_run)
        if copy.exists():
            shutil.rmtree(copy)
        without(run, copy, slugs)
        return
    _strip(run, slugs)


def without(run: Path, out: Path, slugs: Collection[str]) -> None:
    """`run` 에서 그 타입을 뺀 사본을 `out`(없어야 한다)에 — 다 지은 뒤에 이름을 준다."""
    scratch = out.with_name(f"{out.name}.tmp")
    if scratch.exists():
        shutil.rmtree(scratch)
    shutil.copytree(run, scratch)
    _strip(scratch, slugs)
    scratch.rename(out)


def _strip(run: Path, slugs: Collection[str]) -> None:
    for file in _batches(run):
        if type_of(file) in slugs:
            file.unlink()
    manifest = run / sp.pipeline.MANIFEST
    body = json.loads(manifest.read_text(encoding="utf-8"))
    for kind in ("objects_order", "relations_order"):
        if isinstance(body.get(kind), list):
            body[kind] = [one for one in body[kind] if one not in slugs]
    manifest.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    # 못 읽던 칸의 기록도 — 이제 우리가 보낸 값이 아니다.
    file = run / unread.FILE
    if file.is_file():
        cells = json.loads(file.read_text(encoding="utf-8"))
        left = {slug: one for slug, one in cells.items() if slug not in slugs}
        file.write_text(json.dumps(left, ensure_ascii=False), encoding="utf-8")
