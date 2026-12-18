"""틀(StandardPlatform)의 정제 도구를 부르는 **자리 하나**.

`vendor/sp_pipeline/` 은 SP 의 `pipeline/` 의 `sp_pipeline.py` · `sp_table.py` · `sp_work.py`
를 판을 고정해 옮긴 사본이다(`VERSION` 에 태그 · 커밋 · 해시). **고치지 않는다** — 고칠 것은
SP 에서 고치고 `scripts/sync_sp_pipeline.sh` 로 다시 가져온다. 도구는 SP 의 백엔드 시험이 실제
API 와 함께 지킨다(ADR 0001 「흡수하지 않는다」).

`sp_table` 이 `import sp_pipeline` · `import sp_work` 로 짝을 찾으므로 그 폴더를 경로에 한 번
올린다. `sp_work` 는 사람이 손으로 도는 작업 폴더(키트)의 것이라 중계는 직접 부르지 않는다.
모두 표준 라이브러리만 쓰고 타입 표시가 없어 여기서는 `Any` 로 받는다.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

#: 저장소 루트의 `vendor/sp_pipeline`.
VENDOR = Path(__file__).resolve().parents[2] / "vendor" / "sp_pipeline"


def _modules() -> tuple[Any, Any]:
    if not (VENDOR / "sp_pipeline.py").exists():
        raise RuntimeError(
            f"SP 정제 도구가 없습니다: {VENDOR}. scripts/sync_sp_pipeline.sh로 가져오세요."
        )
    where = str(VENDOR)
    if where not in sys.path:
        sys.path.insert(0, where)
    return importlib.import_module("sp_pipeline"), importlib.import_module("sp_table")


pipeline, table = _modules()

#: 행의 근거(`_source` → 묶음의 `sources`, SP ADR 0110 · 도구 v0.4.112)는 **싣지 않는다** —
#: 틀의 `payload` 가 행마다 부르는 자리를 비운다. 중계의 `_source` 는 실행마다 이름이 다른 원천
#: 사본(`<때>.source.csv`)의 행 번호라 대상 SP 의 사람에게 뜻이 없고, 실으면 **같은 내용도
#: 실행마다 지문이 달라** 같은 계획을 또 올린다(대기 계획과 견주는 `digest`). 행 하나에 수십
#: 바이트라 60만 행이면 묶음이 수십 MB 는다. 어디서 왔는지는 원천 기록(`origin`, SP ADR 0087)이
#: 맡는다. 지문 · 크기를 흘려 재는 `bundle.payload` 도 근거를 싣지 않는 모양으로 잰다.
pipeline.row_evidence = lambda row, shas: None

#: 대상 SP 의 작업이 「대기」 로 이만큼 이어져야 「워커가 꺼졌다」 고 멈춘다(초). 틀의 도구는
#: 120초다 — 사람이 손으로 돌릴 때 맞춘 값이다. 대상 SP 의 워커는 자기 일도 한다: 큰 첫 적재가
#: 들어가면 그래프 지도를 처음부터 그린다(13.7만 객체에 56초, 2026-11-06 실측 — 100만이면 몇
#: 분). 나눠 보내면 다음 조각의 미리 보기가 그 뒤에 줄을 선다. 중계는 사람 없이 기다리는
#: 작업이라 넉넉히 둔다. **틀의 파일은 고치지 않고** 그 값만 바꾼다.
QUEUED_LIMIT_SECONDS = 1800.0
pipeline.QUEUED_LIMIT_SECONDS = max(float(pipeline.QUEUED_LIMIT_SECONDS), QUEUED_LIMIT_SECONDS)

#: 대상 SP 의 작업이 「실행 중」 인 채 **진행(단계 · 건수)이 이만큼 바뀌지 않으면** 기다리기를
#: 그만둔다(초). 틀의 도구는 실행 중이면 끝없이 본다 — 사람이 손으로 돌릴 때는 사람이 끊는다.
#: 중계는 사람 없이 기다리고, 그동안 그 파이프라인의 잠금을 쥐어 다음 실행 · 적용이 줄을 선다
#: (2026-12-13 점검). SP 의 작업은 묶음마다 진행을 적으므로 한 시간 동안 같으면 멎은 것이다.
STALL_SECONDS = 3600.0


def wait_job(server: str, token: str, job: Any, *, who: str = "플랫폼") -> dict[str, Any]:
    """틀의 `_wait_job` 과 같다 — 끝나면 그 작업, 실패 · 취소 · 오래 대기면 `Stop`. 하나를
    더한다: 실행 중인 채 진행이 `STALL_SECONDS` 동안 그대로면 `Stop`. **틀의 파일은 고치지
    않고** 그 함수 자리에 이것을 넣는다 — 틀의 `_post_bundle` 도 이 자리를 부른다.

    멈춰도 대상의 작업은 그대로 돈다. 적용 작업이면 대기 계획이 남아 다음 실행 · 상태 확인이
    「적용 중」 · 「들어감」 을 묻는다(`submit.apply_status`)."""
    tool = pipeline
    if not isinstance(job, dict) or not job.get("id"):
        raise tool.Stop(f"{who}이 작업을 돌려주지 않았습니다: {job!r}")
    headers = {"Authorization": f"Bearer {token}", "X-Client": tool.CLIENT}
    url = f"{server.rstrip('/')}/api/jobs/{job['id']}"
    queued_for = still_for = 0.0
    seen: tuple[Any, ...] = ()
    while True:
        status, current = tool._send(server, "GET", url, headers, None, who=who)
        if status != 200:
            tool._refused(who, status, current)
        if not isinstance(current, dict):
            raise tool.Stop(f"{who} 응답을 읽을 수 없습니다: {current!r}")
        state = str(current.get("status"))
        if state == "done":
            return current
        if state in ("failed", "cancelled"):
            raise tool.Stop(
                f"{who}의 작업이 {'실패했습니다' if state == 'failed' else '취소되었습니다'}: "
                f"{current.get('error') or ''}"
            )
        progress = current.get("progress") or {}
        mark = (state, progress.get("stage"), progress.get("done"), progress.get("total"))
        still_for = still_for + tool.POLL_SECONDS if mark == seen else 0.0
        seen = mark
        if state == "running" and still_for >= STALL_SECONDS:
            stage = str(progress.get("stage") or "").strip() or "진행"
            raise tool.Stop(
                f"{who}의 작업({job['id']})이 {int(still_for // 60)}분 동안 '{stage}' "
                "단계에서 진행이 없어 기다리기를 중단했습니다. 대상 SP의 [작업] 화면에서 그 "
                "작업의 상태를 확인하세요. 적용 작업이면 끝난 후 다음 실행이 결과를 "
                "반영합니다."
            )
        queued_for = queued_for + tool.POLL_SECONDS if state == "queued" else 0.0
        if queued_for >= tool.QUEUED_LIMIT_SECONDS:
            raise tool.Stop(
                f"{who}의 작업({job['id']})을 {int(queued_for)}초 동안 아무도 처리하지 "
                "않았습니다. 대상 SP의 작업 워커가 꺼져 있을 수 있습니다. 대상 SP 운영자에게 "
                "작업 워커 상태 확인을 요청하세요. 묶음은 대상에 남아 있어 워커가 살아나면 "
                "이어서 처리됩니다."
            )
        tool.WAIT(tool.POLL_SECONDS)


pipeline._wait_job = wait_job


def version() -> dict[str, str]:
    """고정한 판 — `VERSION` 의 `키=값` 줄들."""
    out: dict[str, str] = {}
    for line in (VENDOR / "VERSION").read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            out[key.strip()] = value.strip()
    return out
