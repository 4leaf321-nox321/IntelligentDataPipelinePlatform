"""실행 한 바퀴 — 받기 → 미러 → 변환 → 비교 → 미리보기. 적용은 따로(`apply`).

1. 대기 중인 계획이 있으면 먼저 「적용됐나」 를 묻는다 — 됐으면 그 출력이 새 기준이다. 정의의
   대상을 바꿨거나 다른 파이프라인이 같은 타입을 보냈으면 그 기준은 믿지 않는다(`baseline`).
2. 원천에서 받는다(워터마크 뒤로). 새 미러를 임시 파일에 쓰고 **받기 점검**(`intake` —
   대량 삭제 · 빈 칸)을 본다. 걸리면 아무것도 반영하지 않고 멈춘다(사람이 「확인 후
   진행」). 지나가면 미러를 바꿔 끼우고, 끝까지 받았으면 워터마크를 저장한다.
3. 미러를 레시피로 변환한다 — **바뀐 행이 닿는 객체만** 다시 모아 지난 출력에 끼운다
   (`relay_core.incremental`). 이어 갈 수 없으면(첫 실행 · 레시피가 바뀜 …) 미러 전체를, 표를
   메모리에 들지 않고 식별자로 나눠서(`relay_core.table`). 결과는 바이트까지 같다.
4. 지난번 **적용된** 출력과 견준다 — 건드린 것만(`incremental.delta`), 기준이 이어지지 않으면
   출력 전체를(`diff.delta`). 보낼 것이 없으면 끝.
5. 보낼 것이 대기 중인 계획과 같으면 새로 올리지 않는다 — 매일 밤 같은 계획이 쌓이지 않게.
   다르면 미리보기를 올리고 그것이 새 대기 계획이 된다. 크면 **나눠 보낸다**(`parts` — 첫
   조각만 미리 보고, 「적용」 이 조각마다 미리 보기 → 적용을 잇는다).

**문제가 있는 것만 두고 나머지는 보낸다**(전송 보류 — `withheld`). 원천에 값이 있는데 레시피가
읽지 못한 칸 · 행마다 값이 다른 칸은 지우지 않고 대상의 값을 두고(`unread`), 대상이 받지 않는
행은 그 행만 뺀다(`refused`). 둔 것은 적용한 뒤의 기준에도 옛 것으로 남아, 원인이 풀리면 다음
실행이 스스로 보낸다. 멈추는 것은 어느 칸 · 어느 행인지 가릴 수 없을 때뿐이다(권한 · 없는
타입).

실행마다 **실행 추이**(`trend.json`)에 한 줄을 남긴다 — 받은 행 · 미러 · 계획의 건수 · 걸린
시간. 실패한 실행도 남긴다(어디까지 갔는지와 함께).
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from relay_core import (
    baseline,
    compute,
    incremental,
    intake,
    memory,
    parts,
    records,
    refused,
    sp,
    withheld,
)
from relay_core.convert import transform, write_source
from relay_core.definition import Pipeline, Target
from relay_core.diff import Delta, delta
from relay_core.kept import SUFFIX as KEPT
from relay_core.state import MirrorFile, Pending, State, Workdir, stamp
from relay_core.submit import NotApplied, Plan, Submitter, digest_of
from relay_core.unread import Look, Unread, recall


@dataclass
class Outcome:
    status: str
    """nothing(보낼 것 없음) · planned(미리보기 올림) · waiting(같은 계획 대기 중) ·
    blocked(받기 점검 · 계획 오류) · applied(적용함)."""
    message: str
    link: str = ""
    counts: dict[str, Any] = field(default_factory=dict)
    memory: dict[str, Any] = field(default_factory=dict)
    """단계별 최고 메모리 — `{"memory": {단계: MB}, "peak_mb": MB}`(`relay_core.memory`)."""
    withheld: dict[str, Any] = field(default_factory=dict)
    """전송 보류 — `withheld.Report` 그대로. 비교까지 간 실행과, 거부된 행을 더 뺀 적용에
    있다."""


def summarize(result: dict[str, Any]) -> str:
    """SP 작업 결과의 한 줄 — 틀의 도구가 쓰는 요약을 그대로."""
    return str(sp.pipeline.summarize(result)).replace("\n", " / ") if result else ""


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def counts_of(found: Delta) -> dict[str, Any]:
    """비교 결과의 수 — 타입마다 생성 · 고침 · 그대로 · 무덤."""
    return {
        kind: {
            slug: {
                "created": one.created,
                "changed": one.changed,
                "unchanged": one.unchanged,
                "gone": one.gone,
            }
            for slug, one in group.items()
        }
        for kind, group in (("objects", found.objects), ("relations", found.relations))
    }


def settle_pending(work: Workdir, state: State, submit: Submitter) -> str:
    """대기 계획이 적용됐으면 기준으로 올린다 — 실행 · 대조가 먼저 부른다(SP 화면에서 적용한
    것을 모른 채 견주지 않게). 나눠 보내는 계획이면 **그 조각만** 들어간 것이다 — 다음 조각으로
    넘기고(아직 미리 보지 않음), 마지막 조각이면 기준으로 올린다."""
    pending = state.pending
    if pending is None or not pending.job_id:
        return ""
    # **끝나 들어간 것만** — 대기 · 실행 중인 적용은 아직이다(실패하면 대상에 없다,
    # `submit.apply_status`).
    if not submit.landed(pending.job_id):
        return ""
    baseline.land(work, state, pending.sending, seen=True)
    if pending.part + 1 < pending.total:
        number, total = pending.part + 1, pending.total
        state.history.append(
            {
                "at": _now(),
                "event": "part_applied",
                "job_id": pending.job_id,
                "part": number,
                "parts": total,
            }
        )
        pending.part, pending.job_id, pending.ok = number, "", True
        pending.summary = (
            f"대상 화면에서 분할 번들 {number}/{total}의 적용을 확인했습니다. [적용]을 "
            f"클릭하면 나머지 {total - number}개를 차례로 미리 보기 후 적용합니다."
        )
        return f"분할 번들 {number}/{total}의 적용을 확인했습니다. "
    baseline.advance(work, state, pending.run)
    state.applied_at = _now()
    state.history.append({"at": _now(), "event": "applied", "job_id": pending.job_id})
    state.pending = None
    return (
        f"적용 대기 계획({pending.job_id[:8]})이 적용되었습니다. 해당 출력을 새 기준 출력으로 "
        "사용합니다. "
    )


def _drop_stale(state: State, submit: Submitter, why: str) -> str:
    """보낼 것이 없는데 **실행이 만든 대기 계획**이 남아 있으면 거둔다 — 원천이 기준으로
    되돌아왔거나, 바뀐 것을 대상이 모두 거부했다(`why`). 그 계획을 적용하면 지금 원천에 없는
    옛 변경이 대상에 들어간다(2026-11-27 점검 — 「변경 없음」 이 그 계획을 그대로 두었다).

    대상에서 그 계획을 **적용하고 있으면**(또는 대상에 닿지 않아 모르면) 그대로 둔다 — 거두면
    그 적용이 들어간 것을 relay 가 모른다. 보정 계획(`reconcile`)은 원천이 아니라 대상의
    어긋남을 맞추는 것이라 거두지 않는다."""
    pending = state.pending
    if pending is None or pending.origin != "run" or pending.part > 0:
        return ""
    if pending.job_id and submit.applying(pending.job_id) is not False:
        return ""
    state.history.append({"at": _now(), "event": "discarded", "job_id": pending.job_id})
    state.pending = None
    if not pending.job_id:
        return ""
    return (
        f"{why} 대기 계획({pending.job_id[:8]})을 취소했습니다. "
        "대상 SP의 [작업] 화면에 남은 해당 미리 보기는 적용하지 마세요. "
    )


#: 조각 상한의 단위(바이트) — 시험은 작게 바꿔 작은 묶음을 나눠 본다.
MB = 1024 * 1024


def origin_for(pipeline: Pipeline, send: Path | str) -> dict[str, str] | None:
    """묶음에 실을 **원천 기록** — 이 설치 · 파이프라인 · 실행 번호(보내는 폴더의 이름 —
    `sends/<때>`, 보정 계획이면 `sends/<때>-resync`)와 화면 주소(SP ADR 0087).

    대상 SP 가 묶음 판과 그 판이 넣은 객체의 이력에 남기고, 이력이 `trace` 로 이 설치의
    「거꾸로 보기」 에 링크한다 — 예전에는 SP 이력에 「시스템 관리자 · 일괄 가져오기」 만
    남아 어느 원천의 어느 실행에서 왔는지 여기서만 볼 수 있었다. 나눠 보낸 조각도 같은 실행
    번호를 싣는다."""
    base = dict(pipeline.origin or {})
    if not base.get("system"):
        return None
    return {**base, "pipeline": pipeline.slug, "run": Path(str(send)).name}


@dataclass
class Proposed:
    """대상에 올린 계획 — 거부된 행을 뺐으면 뺀 뒤의 것이다."""

    plan: Plan
    cut: parts.Split
    digest: str
    """빼기 전 묶음 전체의 지문 — 다음 실행이 같은 것을 지었는지 견준다."""
    refused: list[refused.Refused] = field(default_factory=list)
    empty: bool = False
    """거부된 행을 빼니 보낼 것이 없다 — 올린 계획이 없다."""


def propose(
    submit: Submitter,
    send: Path,
    target: Target,
    *,
    origin: dict[str, str] | None = None,
    hold: bool = True,
) -> Proposed:
    """보낼 묶음을 대상에 올린다 — 조각 상한을 넘으면 나눠 **첫 조각만** 미리 본다. 대상이
    어떤 행을 거부하면 그 행만 빼고 다시 본다(`refused.ask`). 옛 관계를 끊은 뒤에야 맺을 수
    있는 관계는 마지막 조각으로 옮긴다(`parts.follow`) — 「적용」 이 차례로 잇는다. `hold` 가
    거짓이면 빼지 않는다 — 전부 되거나 전부 안 되어야 하는 계획(걷어내기)."""
    cut = parts.split(send, target.part_mb * MB)
    out: Proposed | None = None

    def move(_found: Sequence[refused.Refused], later: Sequence[refused.Refused]) -> None:
        if later:
            cut.parts = parts.follow(send, cut.parts or [send], 0, later)
            cut.after += len(later)

    while True:
        folder, *rest = cut.parts or [send]
        room = refused.MAX_ROWS - len(out.refused) if out else refused.MAX_ROWS
        asked = refused.ask(
            submit,
            folder,
            before_drop=move,
            rest=rest,
            origin=origin,
            room=room if hold else 0,
        )
        if out is None:
            out = Proposed(asked.plan, cut, cut.digest or asked.digest)
        out.plan, out.empty = asked.plan, asked.empty
        out.refused += asked.refused
        if not asked.empty or len(cut.parts) <= 1:
            return out
        cut.parts.pop(0)  # 이 조각은 통째로 거부됐다 — 다음 조각이 첫 조각이 된다


def pending_of(
    sent: Proposed,
    work: Workdir,
    *,
    run: str,
    send: str,
    origin: str = "run",
    part_mb: int = parts.DEFAULT_MB,
) -> Pending:
    plan, cut = sent.plan, sent.cut
    summary = plan.summary
    total = len(cut.parts)
    if total:
        why = (
            f"전체 {cut.size / 1e6:,.0f}MB, 번들당 {part_mb}MB, 관계 "
            f"{parts.MAX_EDGES:,}건 이하"
        )
        if cut.after:
            # 크기로도 나눴으면 둘 다 적는다 — 지문은 크기로 나눴을 때만 있다.
            moved = f"기존 관계를 해제한 후 연결하는 관계 {cut.after:,}건은 마지막 번들"
            why = f"{why}, {moved}" if cut.digest else moved
        summary = (
            f"분할 번들 {total}개로 전송합니다({why}). [적용]을 한 번 클릭하면 분할 번들을 "
            f"차례로 미리 보기 후 적용합니다.\n분할 번들 1/{total}: {plan.summary}"
        )
    return Pending(
        run=run,
        send=send,
        job_id=plan.job_id,
        ok=plan.ok,
        digest=sent.digest,
        summary=summary,
        at=_now(),
        origin=origin,
        parts=[one.relative_to(work.root).as_posix() for one in cut.parts],
    )


log = logging.getLogger(__name__)


def _totals(counts: dict[str, Any]) -> dict[str, int]:
    """계획의 건수 — 객체 · 관계를 합쳐 생성 · 변경 · 삭제."""
    out = {"created": 0, "changed": 0, "gone": 0}
    for group in counts.values():
        for one in (group or {}).values():
            for name in out:
                out[name] += int(one.get(name, 0))
    return out


def _record(work: Workdir, status: str, sheet: dict[str, Any], seconds: float) -> None:
    """실행 추이에 한 줄 — **실패해도 실행은 실패가 아니다**(할 일은 했다)."""
    entry = {"at": _now(), "status": status, "seconds": round(seconds, 1), **sheet}
    try:
        work.add_trend(entry)
    except (OSError, ValueError):
        log.warning("실행 추이를 쓰지 못했습니다: %s", work.root, exc_info=True)


def _enter(sheet: dict[str, Any], meter: memory.Meter, name: str) -> None:
    """다음 단계 — 실패하면 어디까지 갔는지(`stage`)와 그 단계의 최고 메모리를 남긴다."""
    sheet["stage"] = name
    meter.stage(name)


def run(
    pipeline: Pipeline,
    work: Workdir,
    submit: Submitter | None = None,
    *,
    options: dict[str, str] | None = None,
    accept: intake.Accept | None = None,
    full: bool = False,
    on_stage: Callable[[str], None] | None = None,
    incremental_plan: bool = True,
    recheck: bool = True,
) -> Outcome:
    """한 바퀴. `accept` 는 사람이 「확인 후 진행」 으로 지나가게 한 받기 점검의 멈춤이다 —
    그 건수 · 칸까지만 지나간다(`intake.Accept.covers`). `full` 이면 워터마크를 두고 **전량을
    다시 받는다** — 어댑터의 칸을 고친 뒤 이미 지나간 행까지 다시 읽을 때. 안 온 것은 삭제로
    읽히므로 받기 점검(대량 삭제)이 그대로 지킨다. `recheck` 가 거짓이면(타이머의 일정대로 도는
    실행) 대상이 거부한 행을 다시 묻지 않는 때가 있다: 방금 전부 거부한 내용이거나
    (`withheld.RECHECK_SECONDS`), 그 행을 뺀 같은 계획이 적용을 기다릴 때."""
    started = time.monotonic()
    sheet: dict[str, Any] = {}
    meter = memory.Meter(on_stage)
    _enter(sheet, meter, "준비")
    try:
        with contextlib.ExitStack() as cleanup:
            outcome = _run(
                pipeline,
                work,
                submit,
                options=options,
                accept=accept,
                full=full,
                sheet=sheet,
                meter=meter,
                cleanup=cleanup,
                incremental_plan=incremental_plan,
                recheck=recheck,
            )
    except Exception:
        _record(work, "failed", {**sheet, **meter.finish()}, time.monotonic() - started)
        raise
    sheet.pop("stage", None)  # 어디까지 갔나는 실패한 실행에만 뜻이 있다
    if outcome.counts:
        sheet["plan"] = _totals(outcome.counts)
    outcome.memory = meter.finish()
    _record(work, outcome.status, {**sheet, **outcome.memory}, time.monotonic() - started)
    return outcome


def _held(
    work: Workdir, state: State, found: intake.Findings, note: str, sheet: dict[str, Any]
) -> Outcome:
    """받기 점검이 멈춘다 — 미러 · 워터마크 · 증분 횟수는 그대로(다음 실행이 같은 것을 다시
    받는다). 까닭을 상태에 적어 화면이 「확인 후 진행」 을 낸다."""
    reasons = found.reasons()
    state.held = {"at": _now(), "findings": found.to_json(), "reasons": reasons}
    state.history.append({"at": _now(), "event": "held", "reasons": reasons})
    work.save_state(state)
    sheet["held"] = True
    return Outcome(
        "blocked",
        note
        + "수신 검증으로 실행을 중단했습니다. 미러와 워터마크에 반영하지 않았습니다. "
        + " ".join(reasons)
        + " 원천이나 어댑터를 수정하면 다음 실행에서 통과합니다. 정상적인 변경이면 화면에서 "
        "[확인 후 진행]을 클릭하세요.",
    )


def _compare(
    pipeline: Pipeline,
    work: Workdir,
    state: State,
    run_folder: Path,
    touched: incremental.Touched | None,
    unread: Unread | None,
    *,
    options: dict[str, str] | None,
    sheet: dict[str, Any],
) -> Delta:
    """지난번 적용된 출력과 견준다 — 증분 변환이 견줄 것을 적어 두었고 기준이 그때 그대로면
    그것만(`incremental.delta`), 아니면 출력 전체를(`diff.delta`). 만드는 폴더는 같다. 못 읽은
    것(`unread`)은 대상의 것을 두고, 둔 것까지 담은 기준을 출력 옆에 짓는다(`<때>-kept`)."""
    when = run_folder.name
    out, scratch = work.path(f"sends/{when}"), work.path(f"work/{when}.send.spill")
    standing = work.path(f"runs/{when}{KEPT}")
    if touched is not None and touched.baseline == state.applied_run:
        try:
            found = incremental.delta(
                touched,
                out,
                source=pipeline.source,
                options=options,
                scratch=scratch,
                unread=unread,
                was=recall(work.path(state.applied_run) if state.applied_run else None),
                baseline=standing,
            )
            sheet["compared"] = "incremental"
            return found
        except Exception:
            log.warning("증분 비교 실패 — 출력 전체를 다시 비교합니다", exc_info=True)
            shutil.rmtree(out, ignore_errors=True)
            shutil.rmtree(standing, ignore_errors=True)
    sheet["compared"] = "full"
    return delta(
        work.path(state.applied_run) if state.applied_run else None,
        run_folder,
        out,
        source=pipeline.source,
        options=options,
        scratch=scratch,
        unread=unread,
        baseline=standing,
    )


def _run(
    pipeline: Pipeline,
    work: Workdir,
    submit: Submitter | None,
    *,
    options: dict[str, str] | None,
    accept: intake.Accept | None,
    full: bool,
    sheet: dict[str, Any],
    meter: memory.Meter,
    cleanup: contextlib.ExitStack[Any],
    incremental_plan: bool,
    recheck: bool,
) -> Outcome:
    submit = submit or Submitter(pipeline.target)
    state = work.load_state()
    note = baseline.rebase(work, state, pipeline.target.server)
    note += settle_pending(work, state, submit)
    if state.stopped:
        # 보낸 것을 걷어내고 멈췄다(`retract`) — 원천을 받지 않는다(받으면 원천에 남은 그
        # 행을 다음 계획이 다시 만든다). 걷어내기 계획이 적용됐으면 위에서 기준으로 올렸다.
        if note:
            work.save_state(state)
        from relay_core.retract import stopped_message

        return Outcome("stopped", note + stopped_message(state.stopped))
    pending = state.pending
    if pending is not None and pending.job_id and submit.applying(pending.job_id):
        # **대상이 대기 계획을 적용하는 중이다**(SP 화면에서 누름) — 새 계획으로 바꾸거나
        # 거두면 그 적용이 끝나 들어간 것을 relay 가 모른다. 원천은 받지 않는다(워터마크
        # 그대로).
        if note:
            work.save_state(state)
        return Outcome(
            "waiting",
            note + f"대상 SP에서 대기 계획({pending.job_id[:8]})을 적용하고 있어 실행을 "
            "연기했습니다. 적용이 끝나면 다음 실행에서 변경 사항을 반영합니다.",
        )
    note += baseline.release(work, state, pipeline.others, submit)

    since = None if full else state.watermark
    if full:
        note += "워터마크를 무시하고 원천 전체를 다시 수신합니다(전체 재수신). "
    # **삭제 표시가 없는 원천은 전량 날에 사라진 것을 안다**(부재 대조) — 증분 `full_every`
    # 번마다 한 번.
    source = pipeline.adapter.source
    full_every = int(getattr(source, "full_every", 0) or 0)
    due = full_every and state.incrementals + 1 >= full_every
    if since and due and not getattr(source, "deleted", None):
        since = None
    _enter(sheet, meter, "수신")
    # 받은 행이 많으면 키 차례로 정렬해 디스크로 넘긴다(`records.Records`) — 첫 적재 100만 행에
    # 받은 행 목록만 1.2GB 였다. 미러에 넣은 뒤 지운다.
    with records.spill_to(work.path(f"work/{stamp()}.fetch.spill")):
        fetched = pipeline.adapter.fetch(since)
    full, complete, watermark = fetched.full, fetched.complete, fetched.watermark
    consumed = fetched.done
    received = len(fetched.records)
    # 미러는 파일에서 흘려 이어 쓴다 — 메모리에는 받은 것만 든다(원천이 수십만 행이면 미러
    # 한 벌이 GB 다). 먼저 임시 파일에만 쓰고 받기 점검을 본다.
    _enter(sheet, meter, "미러")
    when = stamp()
    # 증분 계획의 재료 — 미러에 반영되는 변경(이어 쓸 색인이 있을 때만).
    changes = (
        incremental.record_changes(work, pipeline, work.path(f"work/{when}.changes"))
        if incremental_plan
        else None
    )
    if changes is not None:
        cleanup.callback(changes.drop)
    # 증분 변환의 부분 행 · 견줄 줄 — 비교까지 쓰고 지운다.
    cleanup.callback(shutil.rmtree, work.path(f"work/{when}.spill"), ignore_errors=True)
    try:
        staged = work.stage_mirror(fetched, changes)
    finally:
        if isinstance(fetched.records, records.Records):
            fetched.records.close()
    took, size = staged.applied, staged.size
    sheet.update(
        received=received,
        full=full,
        mirror=size,
        added=took.added,
        changed=took.changed,
        removed=took.removed,
    )
    note += (
        f"수신 {received}건(추가 {took.added} · 변경 {took.changed} · 변경 없음 "
        f"{took.unchanged} · 삭제 {took.removed}) · 미러 {size}건. "
    )
    note += "".join(f"{one} " for one in fetched.notes)
    del fetched
    checked = intake.inspect(pipeline.intake, staged.tally, state.blank_watch)
    if checked.held and not (accept is not None and accept.covers(checked)):
        staged.discard()
        sheet["mirror"] = staged.tally.before  # 반영하지 않았다 — 미러는 그대로다
        return _held(work, state, checked, note, sheet)
    staged.commit()
    if checked.held and accept is not None:
        state.history.append(
            {
                "at": _now(),
                "event": "held_accepted",
                "by": accept.by,
                "reasons": checked.reasons(),
            }
        )
        note += "수신 검증의 중단 사유를 확인하고 진행했습니다. "
    state.blank_watch = intake.carry(state.blank_watch, staged.tally)
    if checked.held and accept is not None:
        for column in accept.columns:  # 사람이 맞다고 했다 — 그 칸은 다시 처음부터 센다
            state.blank_watch.pop(column, None)
    state.held = None
    state.incrementals = 0 if full else state.incrementals + 1
    if complete:
        state.watermark = watermark
    work.save_state(state)
    if consumed is not None:
        consumed()  # 미러에 들어갔다 — 보내 준 묶음을 지운다(push)
    if size == 0:
        return Outcome("nothing", note + "미러가 비어 있습니다.")
    _enter(sheet, meter, "변환")
    run_folder = work.path(f"runs/{when}")
    # 계산 칸은 변환할 때 미러 전체에 얹는다 — 규칙을 바꾼 날 옛 행도 같이 바뀐다.
    rows = compute.wrap(MirrorFile(work, size), pipeline.computed)
    source = write_source(rows, pipeline.recipe, run_folder, work=work.path("work"))
    # 참조 대조(`match`)는 대상 SP 의 식별자 · 별칭으로 푼다 — 보낼 곳과 같은 주소 · 토큰. 이어
    # 쓸 색인이 있으면 바뀐 행이 닿는 객체만 다시 모은다(`incremental`) — 못 하면 까닭과 함께
    # 전체로.
    converted = incremental.run_conversion(
        work,
        pipeline,
        source,
        run_folder,
        changes,
        server=pipeline.target.server,
        token=pipeline.target.token,
        enabled=incremental_plan,
        transform=transform,
        baseline=state.applied_run,
        look=Look.of(rows),
    )
    made, touched = converted.made, converted.touched
    sheet["mode"] = converted.mode
    if converted.mode == "full":
        sheet["full_reason"] = converted.reason
        if converted.reason and incremental_plan:
            note += f"전체 변환: {converted.reason}. "
    else:
        note += "증분 변환. "
    if made.unknown:
        # 미해결이 어느 객체의 어느 칸인지 모른다 — 보내면 그 칸의 대상 값이 지워질 수 있다.
        state.history.append({"at": _now(), "event": "blocked", "run": f"runs/{when}"})
        work.save_state(state)
        return Outcome(
            "blocked",
            note
            + f"레시피 변환의 미해결을 해석하지 못해 실행을 중단했습니다({made.unknown}). "
            f"{made.run}/unresolved.json과 table-report.txt를 확인하세요.",
        )

    _enter(sheet, meter, "비교")
    pending = state.pending
    if pending is not None and pending.origin == "run" and pending.part > 0:
        # **나눠 보내는 계획이 일부 들어가 있다.** 원천이 그대로면 그 계획을 잇는다 —
        # 바뀌었으면 들어간 조각을 기준에 접고 거기서 다시 견준다(들어간 것을 모른 채
        # 견주면 무덤이 빠진다).
        if digest_of(made.run) == digest_of(work.path(pending.raw)):
            work.save_state(state)
            return Outcome(
                "waiting",
                note + f"분할 번들 {pending.part}/{pending.total}까지 적용되었습니다. "
                "[적용]을 클릭하면 나머지를 전송합니다.",
            )
        baseline.fold(work, state)
        superseded = True
    else:
        superseded = False

    found = _compare(
        pipeline, work, state, made.run, touched, made.unread, options=options, sheet=sheet
    )
    # 대상에 그대로 둔 것이 있으면 이 출력은 기준과 **같지 않다**(그 칸이 비어 있다) — 다음
    # 실행이 이 출력에서 이어 견주면 원천이 정말 비운 날을 놓친다.
    same = found.empty and not found.kept
    incremental.compared(work, made.run, state.applied_run, empty=same)
    return _send(
        pipeline,
        work,
        state,
        submit,
        made.unread,
        found,
        note,
        when=when,
        superseded=superseded,
        recheck=recheck,
        sheet=sheet,
        meter=meter,
    )


def _send(
    pipeline: Pipeline,
    work: Workdir,
    state: State,
    submit: Submitter,
    unread: Unread | None,
    found: Delta,
    note: str,
    *,
    when: str,
    superseded: bool,
    recheck: bool,
    sheet: dict[str, Any],
    meter: memory.Meter,
) -> Outcome:
    """비교 다음 — 바뀐 것을 대상에 올린다. `superseded` 는 일부만 들어간 옛 계획을 기준에
    접었다는 뜻이다(그 계획의 나머지는 이제 보낼 것이 아니다)."""
    run = f"runs/{when}"
    before = work.path(state.applied_run) if state.applied_run else None
    counts = counts_of(found)
    last = work.read_json(withheld.FILE)
    report = withheld.build(_now(), run, unread, found.kept, before=withheld.count_in(before))

    def done(status: str, message: str, link: str = "") -> Outcome:
        if report.count:
            sheet["withheld"] = report.count
        return Outcome(
            status,
            note + withheld.sentence(report.to_json()) + message,
            link=link,
            counts=counts,
            withheld=report.to_json(),
        )

    def held_back() -> dict[str, int]:
        """이력의 줄에 붙일 전송 보류 건수 — 없으면 붙이지 않는다."""
        return {"withheld": report.count} if report.count else {}

    def settle(event: str, why: str) -> str:
        """보낼 것이 없다 — 남아 있는 옛 계획을 거두고 이력에 적는다."""
        if superseded:
            # 들어간 조각까지로 이미 원천과 같다 — 남은 조각은 보낼 것이 아니다.
            state.pending, dropped = None, ""
        else:
            dropped = _drop_stale(state, submit, why)
        state.history.append(
            {"at": _now(), "event": event, "run": run, "counts": counts, **held_back()}
        )
        work.save_state(state)
        return dropped

    if found.empty:
        withheld.write(work, report)
        note += settle("nothing", "원천이 마지막 적용 상태로 돌아와")
        return done("nothing", "마지막 적용 이후 변경 사항이 없습니다.")

    # 걷어낸 적이 있는 것을 다시 보내면 되살린다(`retract.revive`) — 대상에 사용 중지로 남아
    # 있다.
    from relay_core.retract import revive

    revive(work, found.run)
    digest = digest_of(found.run)
    report.carry(last, digest)
    withheld.write(work, report)

    # 오류가 난 계획은 기다리게 두지 않는다 — 대상 쪽 원인(정의 · 권한)을 고친 뒤 「다시 실행」
    # 이 새로 미리 본다.
    same = state.pending is not None and state.pending.ok and state.pending.digest == digest
    if state.pending and same and not (recheck and report.refused):
        # 그 계획이 뺀 행이 있으면 다시 물을 때(`recheck`)는 새로 미리 본다 — 그 사이 대상에
        # 생긴 것을 가리키던 행이 그 계획에 함께 들어간다.
        return done(
            "waiting",
            f"같은 계획({state.pending.job_id[:8]})이 적용 대기 중입니다. 새 계획을 생성하지 "
            "않았습니다.",
            link=f"{pipeline.target.server}/jobs?job={state.pending.job_id}",
        )

    link, sent = "", None
    if recheck or not report.refused_lately():
        _enter(sheet, meter, "미리 보기")
        sent = propose(
            submit, found.run, pipeline.target, origin=origin_for(pipeline, found.run)
        )
        link = sent.plan.link
        report.refuse(sent.refused, digest, at=_now(), whole=sent.empty)
    if sent is None or sent.empty:
        # 바뀐 것을 대상이 모두 거부했다 — 올린 계획이 없고 기준도 그대로다. 다음 실행이 다시
        # 견줘 다시 보낸다. 아직 한 번도 적용한 적이 없으면 「변경 없음」 이 아니라 멈춤이다.
        for kind in counts.values():
            for one in kind.values():
                one.update(created=0, changed=0, gone=0)
        withheld.write(work, report)
        status = "nothing" if before is not None else "blocked"
        note += settle(status, "변경 사항을 대상이 모두 거부하여")
        return done(status, "거부된 행을 제외하면 전송할 변경 사항이 없습니다.", link)

    # 적용되면 기준이 될 출력 — 대상에 그대로 둔 것 · 거부된 행이 있으면 그것을 옛 것으로 둔
    # 사본이다(적용한 뒤 대상에 있을 것).
    standing = found.baseline
    if sent.refused:
        standing = work.path(f"{run}{KEPT}")
        less = refused.put_back(work.path(run), standing, before, sent.refused)
        refused.lessen(counts, less)
    withheld.write(work, report, standing)
    plan = sent.plan
    state.pending = pending_of(
        sent,
        work,
        run=run if standing is None else f"{run}{KEPT}",
        send=f"sends/{when}",
        part_mb=pipeline.target.part_mb,
    )
    event: dict[str, Any] = {
        "at": _now(),
        "event": "planned",
        "job_id": plan.job_id,
        "ok": plan.ok,
        "counts": counts,
        **held_back(),
    }
    if sent.cut.parts:
        event["parts"] = len(sent.cut.parts)
    state.history.append(event)
    work.save_state(state)
    return done("planned" if plan.ok else "blocked", state.pending.summary, plan.link)


def _hold_back(
    work: Workdir,
    state: State,
    pending: Pending,
    rows: Sequence[refused.Refused],
    later: Sequence[refused.Refused],
) -> None:
    """적용하다가 거부된 행 — 조각에서 빼기 **전에** 기준이 될 출력을 옛 것으로 되돌리고
    적는다. 뺀 다음에 죽으면 대상에 없는 행이 기준에 남아 다시 보내지 않는다. 보정 계획은 기준
    그대로를 다시 보내는 것이라 되돌릴 것이 없다 — 다음 대조가 또 말한다. 옛 관계를 끊은 뒤에
    맺을 것(`later`)은 마지막 조각으로 옮긴다."""
    if later:
        now = [work.path(one) for one in pending.parts]
        now = parts.follow(work.path(pending.send), now, pending.part, later)
        pending.parts = [one.relative_to(work.root).as_posix() for one in now]
    if rows and pending.origin == "run":
        standing = work.path(f"{pending.raw}{KEPT}")
        before = work.path(state.applied_run) if state.applied_run else None
        refused.put_back(work.path(pending.raw), standing, before, rows)
        withheld.add(work, standing, rows)
        pending.run = f"{pending.raw}{KEPT}"
    work.save_state(state)


def apply(
    pipeline: Pipeline,
    work: Workdir,
    submit: Submitter | None = None,
    *,
    by: str | None = None,
    progress: Callable[[int, int], None] | None = None,
    expect: str | None = None,
    room: int = refused.MAX_ROWS,
) -> Outcome:
    """대기 중인 계획을 적용한다 — 사람이 계획을 본 뒤에 부른다(또는 자동 적용 기준을 넘었을
    때 — `by="auto"`, 이력에 남는다. `autoapply`).

    `expect` 는 **사람이 보고 승인한 계획의 번호**다 — 적용 작업을 넣은 뒤 실행(사람 ·
    타이머)이 대기 계획을 바꿨으면 아무도 보지 않은 계획을 적용하게 된다(2026-11-27 점검).
    다르면 적용하지 않는다. 나눠 보내는 계획은 첫 조각의 번호로 견준다(뒤 조각은 이어서 미리
    본다).

    나눠 보내는 계획이면 **조각마다 미리 보기 → 적용**을 차례로 잇는다(`progress(조각, 전체)`).
    조각이 들어갈 때마다 상태를 적어 두어, 도중에 멈춰도 다음 「적용」 이 거기서 잇는다. 뒤
    조각에서 대상이 거부한 행은 그 행만 뺀다(모두 합쳐 `room` 행까지 — 걷어내기는 빼지 않는다).
    그래도 오류가 나면 멈추고 그 조각의 계획을 보인다 — 앞 조각들은 들어가 있다.

    계획을 만든 뒤에 정의의 대상을 바꿨거나 다른 파이프라인이 그 타입을 보냈으면 적용하지 않고
    거둔다(`baseline`)."""
    submit = submit or Submitter(pipeline.target)
    state = work.load_state()
    changed = baseline.rebase(work, state, pipeline.target.server)
    pending = state.pending
    if pending is None:
        return Outcome("nothing", changed + "적용 대기 중인 계획이 없습니다.")
    if expect and pending.job_id != expect:
        now = pending.job_id[:8] or "없음"
        return Outcome(
            "blocked",
            f"승인한 계획({expect[:8]})이 지금 적용 대기 계획({now})과 다릅니다. 그 사이 "
            "실행이 계획을 새로 생성했습니다. 새 계획을 확인한 후 다시 적용하세요.",
        )
    if not pending.ok and pending.part == 0:
        return Outcome(
            "blocked", "계획에 오류가 있어 적용하지 않습니다. 파이프라인을 다시 실행하세요."
        )
    if baseline.clashes(work, state, pipeline.others):
        settled = settle_pending(work, state, submit)
        if settled:
            work.save_state(state)
        if state.pending is None:
            return Outcome("applied", settled.strip())
        dropped = baseline.release(work, state, pipeline.others, submit)
        if dropped:
            again = "다시 [회수]" if state.stopped else "파이프라인을 다시 실행"
            return Outcome("blocked", f"{settled}{dropped}필요하면 {again}하세요.")
    note = ""
    left_out: list[refused.Refused] = []
    while True:
        number, total = pending.part + 1, pending.total
        if progress is not None:
            progress(number, total)
        nothing = False
        if not pending.job_id or not pending.ok:
            # 이 조각은 아직 미리 보지 않았다(또는 오류였다) — 앞 조각이 들어간 지금 본다.
            folder, *rest = [work.path(one) for one in pending.parts[pending.part :]]
            asked = refused.ask(
                submit,
                folder,
                before_drop=partial(_hold_back, work, state, pending),
                rest=rest,
                origin=origin_for(pipeline, pending.send),
                room=0 if pending.origin == "retract" else room - len(left_out),
            )
            left_out += asked.refused
            total = pending.total  # 끊은 뒤에 맺을 관계를 마지막 조각으로 옮겼을 수 있다
            plan, nothing = asked.plan, asked.empty
            pending.job_id, pending.ok, pending.at = plan.job_id, plan.ok, _now()
            pending.summary = f"분할 번들 {number}/{total}: {plan.summary}"
            if nothing:
                # 이 조각의 행은 대상이 모두 거부했다 — 넣을 것이 없으니 다음 조각으로.
                pending.job_id, pending.ok = "", True
            elif not plan.ok:
                state.history.append(
                    {
                        "at": _now(),
                        "event": "blocked",
                        "job_id": plan.job_id,
                        "part": number,
                        "parts": total,
                    }
                )
                work.save_state(state)
                return Outcome(
                    "blocked",
                    f"분할 번들 {number}/{total}의 미리 보기에 오류가 있어 적용을 "
                    f"중단했습니다. 앞의 분할 번들 {number - 1}개는 적용되었습니다. 원인을 "
                    "수정한 후 [적용]을 클릭하면 이 분할 번들부터 다시 전송합니다. "
                    f"{plan.summary}",
                    link=plan.link,
                )
            work.save_state(state)
        if nothing:
            note = "적용할 행이 없습니다. "
        elif submit.landed(pending.job_id):
            note = "이미 적용된 계획입니다. "
        elif submit.applying(pending.job_id):
            # 다른 곳(SP 화면 · 앞서 기다리다 멈춘 적용)이 이 계획을 적용하는 중이다 — 다시
            # 넣지 않고, 끝나 들어간 것을 다음 실행 · 상태 확인이 기준으로 올린다.
            return Outcome(
                "waiting",
                f"대상 SP에서 계획({pending.job_id[:8]})을 적용하고 있습니다. 적용이 끝나면 "
                "다음 상태 확인에서 기준 출력으로 반영합니다.",
            )
        else:
            try:
                result = submit.apply(pending.job_id)
            except NotApplied as failure:
                # 미리 본 뒤 대상이 바뀌었다 — 기준을 올리지 않고, 다음 실행이 다시 미리 본다.
                pending.ok = False
                state.history.append(
                    {"at": _now(), "event": "blocked", "job_id": pending.job_id}
                )
                work.save_state(state)
                return Outcome(
                    "blocked",
                    f"{failure} 미리 보기 이후 대상이 변경되었습니다. 파이프라인을 다시 "
                    "실행하면 지금 대상으로 계획을 다시 생성합니다.",
                )
            note = f"적용했습니다. {result.get('summary') or summarize(result)} "
        if not nothing:
            baseline.land(work, state, pending.sending)
        if number >= total:
            break
        event: dict[str, Any] = {
            "at": _now(),
            "event": "part_applied",
            "job_id": pending.job_id,
            "part": number,
            "parts": total,
        }
        if by:
            event["by"] = by
        state.history.append(event)
        pending.part, pending.job_id = number, ""
        work.save_state(state)
    baseline.advance(work, state, pending.run)
    state.applied_at = _now()
    done: dict[str, Any] = {"at": _now(), "event": "applied", "job_id": pending.job_id}
    if by:
        done["by"] = by
    if left_out:
        done["refused"] = len(left_out)
    if total > 1:
        done["parts"] = total
        note = (
            f"분할 번들 {total}개를 차례로 미리 보기 후 적용했습니다. 마지막 분할 번들: {note}"
        )
    state.history.append(done)
    state.pending = None
    work.save_state(state)
    note += withheld.refused_text(left_out)
    reported = left_out and pending.origin == "run"
    return Outcome(
        "applied",
        note.strip(),
        withheld=(work.read_json(withheld.FILE) or {}) if reported else {},
    )
