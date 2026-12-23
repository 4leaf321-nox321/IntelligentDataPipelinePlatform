"""대상 SP 에 올리기 — 미리보기 · 적용 · 「적용됐나」.

미리보기는 틀의 `sp_pipeline.cmd_preview` 와 같은 길이다(검증 → `POST /api/bundles/import`
apply=false → 작업 결과 · 지문을 `preview.json` 에). 그 계획은 대상 SP 의 「작업」 · 검토함
「적용 대기 계획」 에 뜬다. 하나만 다르다 — **무덤만 든 묶음**(원천에서 지워진 것만 있는 날,
나눠 보낸 마지막 조각)을 틀의 검증은 「묶음이 비어 있습니다」 로 거절하지만 SP 는 받는다
(`source` 묶음의 tombstones). 그 한 오류만 넘긴다.

**적용은 묶음을 다시 보내지 않고 그 계획을 적용한다**(`POST /api/jobs/{id}/apply`) — 같은 파일
· 같은 지문으로 SP 가 다시 돌리고, 계획의 `applied_by` 가 채워져 검토함에서 내려간다. 사람이 SP
화면에서 누르든 relay 가 누르든 같은 길이다.

SP 의 묶음은 **전부 아니면 무**다 — 오류인 행이 하나라도 있으면 아무것도 넣지 않는다. 그 행이
무엇인지는 답에 다 있어 계획에 싣는다(`Plan.refused`) — 그 행만 빼고 다시 묻는 것은
`relay_core.refused` 다.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from relay_core import bundle, sp
from relay_core.definition import Target
from relay_core.refused import Refused, refused_in, unfit


class SubmitError(RuntimeError):
    expected = True
    """원인을 문장으로 아는 실패 — 작업 틀이 예외 이름 · 스택 없이 그 문장만 보인다."""


#: 틀의 검증이 정의 · 객체 · 관계가 없는 묶음에 내는 오류의 앞머리.
EMPTY = "묶음이 비어 있습니다"


def graves_only(run: Any) -> bool:
    """무덤만 든 묶음인가 — 정의 · 객체 · 관계 없이 tombstones 만."""
    empty = run.ontology is None and not run.objects and not run.relations
    return empty and bool(run.tombstones)


@dataclass(frozen=True)
class Plan:
    job_id: str
    ok: bool
    summary: str
    link: str
    digest: str
    refused: tuple[Refused, ...] = ()
    """오류가 **행에만** 있으면 그 행들 — 빼고 다시 물으면(`refused.ask`) 나머지로 계획이
    선다. 비었는데 `ok` 가 거짓이면 행을 빼서 될 일이 아니다."""


def digest_of(run: Path) -> str:
    """보낼 몸통의 지문 — 대기 중인 계획과 같은 것을 또 올리지 않으려고 견준다. 흘려서 잰다
    (`bundle.payload` — 틀의 지문과 바이트까지 같고, 실행 폴더를 메모리에 들지 않는다)."""
    return bundle.payload(run).digest


class NotApplied(SubmitError):
    """적용 작업이 끝났지만 대상 SP 가 아무것도 쓰지 않았다 — 적용 시점의 검사에 오류."""


#: 계획의 적용 상태(`apply_status`) — 적용 작업 없음 · 대기 또는 실행 중 · 끝나 들어감.
NOT_APPLIED, APPLYING, LANDED = "none", "applying", "done"


def apply_status(
    plan: Mapping[str, Any] | None, child: Callable[[str], Mapping[str, Any] | None]
) -> str | None:
    """계획 작업의 응답(`GET /api/jobs/<계획>`)으로 적용 상태를 읽는다. 모르면 None.

    **`applied_by` 만으로는 「들어갔다」 가 아니다.** SP 는 적용을 *시작하면* 그 칸을 채운다
    (적용 작업이 대기 · 실행 중이어도 — 같은 계획을 두 번 넣지 않게). 그것만 보고 기준을
    올리면, 그 적용이 실패하거나 `applied: false` 로 끝났을 때 대상에 없는 변경을 기준이 들고
    있어 다시 보내지 않는다(2026-11-27 점검). SP 0.4.108 부터 같은 응답에 그 작업의 상태
    (`applied_status`)가 오고, 그 전 판은 적용 작업(`child`)을 한 번 더 묻는다."""
    if plan is None:
        return None
    child_id = str(plan.get("applied_by") or "")
    if not child_id:
        return NOT_APPLIED
    given = plan.get("applied_status")
    if given:
        status = str(given)
    else:
        job = child(child_id)
        if job is None:
            return None
        status = str(job.get("status") or "")
        result = job.get("result")
        if status == "done" and isinstance(result, Mapping) and result.get("applied") is False:
            return NOT_APPLIED
    if status in ("queued", "running"):
        return APPLYING
    if status == "done":
        return LANDED
    # 묻는 사이에 실패 · 취소로 끝났다 — SP 는 그 적용을 셈하지 않는다(다시 적용할 수 있다).
    return NOT_APPLIED if status in ("failed", "cancelled") else None


def errors_of(result: Mapping[str, Any]) -> list[str]:
    """SP 계획 결과의 오류 — 번들 · 정의 · 줄마다 있는 것을 모은다."""
    out: list[str] = []

    def walk(found: Any, depth: int = 0) -> None:
        if isinstance(found, dict):
            for name, value in found.items():
                if name in ("errors", "error") and value:
                    rows = value if isinstance(value, list) else [value]
                    out.extend(str(one) for one in rows)
                elif depth < 4:
                    walk(value, depth + 1)
        elif isinstance(found, list) and depth < 4:
            for one in found:
                walk(one, depth + 1)

    walk(dict(result))
    return list(dict.fromkeys(out))


def _remembered(
    known: Callable[[str, list[str]], set[str]],
) -> Callable[[str, list[str]], set[str]]:
    """같은 물음을 한 번만 — 이름이 빈 행을 먼저 가르고(`unfit`) 틀의 검사가 또 묻는다."""
    answers: dict[tuple[str, tuple[str, ...]], set[str]] = {}

    def ask(type_slug: str, keys: list[str]) -> set[str]:
        at = (type_slug, tuple(keys))
        if at not in answers:
            answers[at] = known(type_slug, keys)
        return answers[at]

    return ask


class Submitter:
    def __init__(self, target: Target) -> None:
        self.target = target

    def preview(self, run: Path, *, origin: dict[str, str] | None = None) -> Plan:
        """`origin` — 원천 기록(`runner.origin_for`). 대상 SP 가 묶음 판과 객체의 이력에 남긴다
        (SP ADR 0087). **지문에는 안 넣는다** — 실행마다 번호가 달라, 넣으면 같은 계획을 또
        올리지 않는 비교(`digest`)가 늘 「다르다」 가 된다. 옛 SP 는 모르는 칸이라 무시한다."""
        loaded = sp.pipeline.load(run)
        body = sp.pipeline.payload(loaded)
        digest = str(sp.pipeline.digest(body))
        # 이름(label)이 빈 행은 대상에 **이미 있는** 객체를 고치는 행이면 된다 — 틀의 미리
        # 보기와 같이 대상에 묻는다(`known_on`, 도구 v0.4.107). 안 물으면 늘 오류로 막힌다.
        known = _remembered(sp.pipeline.known_on(self.target.server, self.target.token))
        try:
            wrong = unfit(loaded, known)
            if wrong:
                shown = " / ".join(f"{one.text}: {one.message}" for one in wrong[:5])
                return Plan("", False, shown, "", digest, wrong)
            # 미해결은 막지 않는다 — 그 칸은 줄에서 뺐고(「안 보냄」) 전송 보류로 센다.
            checked = sp.pipeline.validate(loaded, allow_unresolved=True, known=known)
            errors = list(checked.errors)
            if graves_only(loaded):
                errors = [one for one in errors if not one.startswith(EMPTY)]
            if errors:
                raise SubmitError(
                    "번들 검증에 실패했습니다. 다음 오류를 수정하세요:\n"
                    + "\n".join(f"오류: {one}" for one in errors)
                )
            sent = {**body, "apply": False}
            if origin:
                sent["origin"] = dict(origin)
            result = sp.pipeline._post_bundle(self.target.server, self.target.token, sent)
        except sp.pipeline.Stop as stop:
            raise SubmitError(str(stop)) from None
        sp.pipeline._write(
            run / sp.pipeline.PREVIEW,
            {
                "at": sp.pipeline._stamp(),
                "server": self.target.server,
                "platform": self.target.name,
                "digest": digest,
                "result": result,
            },
        )
        job_id = str(result.get("job_id") or "")
        ok = bool(result.get("ok"))
        return Plan(
            job_id=job_id,
            ok=ok,
            summary=str(sp.pipeline.summarize(result)),
            link=str(sp.pipeline.jobs_link(self.target.server, job_id)),
            digest=digest,
            refused=() if ok else refused_in(loaded, result),
        )

    def applied(self, job_id: str) -> bool | None:
        """그 계획의 적용이 **시작됐나**(끝났거나 대기 · 실행 중) — 못 닿으면 None(모른다).
        기준을 올리는 데는 쓰지 않는다 — 그것은 `landed`. 계획 작업의 `applied_by` 로 본다(틀의
        `plan_applied` 와 같은 것 — 도구 v0.4.108 에서 없어졌다)."""
        plan = self._probe(f"/api/jobs/{job_id}")
        return None if plan is None else bool(plan.get("applied_by"))

    def apply_status(self, job_id: str) -> str | None:
        """그 계획의 적용 상태(`apply_status`) — 못 닿으면 None."""
        return apply_status(self._probe(f"/api/jobs/{job_id}"), self._child)

    def applying(self, job_id: str) -> bool | None:
        """그 계획을 **지금 적용하고 있나** — 적용 작업이 대기 · 실행 중. 못 닿으면 None.
        대조가 그 사이에 읽으면 반쯤 들어간 대상과 견줘 거짓 어긋남이 난다."""
        status = self.apply_status(job_id)
        return None if status is None else status == APPLYING

    def landed(self, job_id: str) -> bool | None:
        """그 계획의 적용이 **끝나 대상에 들어갔나** — 기준을 올려도 되나. 못 닿으면 None."""
        status = self.apply_status(job_id)
        return None if status is None else status == LANDED

    def _child(self, job_id: str) -> dict[str, Any] | None:
        return self._probe(f"/api/jobs/{job_id}")

    def cancel_apply(self, job_id: str) -> str:
        """그 계획의 **대상 쪽 적용 작업을 취소한다** — 중계의 적용 작업이 취소될 때(작업
        화면의 [취소]) 부른다. 중계는 기다리기만 멈추고 대상의 적용은 계속 돌아, 화면은
        「취소됨」 인데 변경이 들어갔다(2026-12-13 점검). SP 의 묶음 적용은 끝에서 한 번
        커밋하고 취소 요청을 묶음 사이에서 보아 롤백한다 — 대기 중이면 바로 끝난다.

        돌려주는 것: `cancelled`(대상이 취소함) · `requested`(실행 중 — 대상이 다음 묶음에서
        멈춘다) · `finished`(이미 끝남 — 들어갔으면 다음 확인이 기준으로 올린다) · `none`(적용
        작업이 없음) · `unknown`(못 닿음)."""
        plan = self._probe(f"/api/jobs/{job_id}")
        if plan is None:
            return "unknown"
        child = str(plan.get("applied_by") or "")
        if not child:
            return "none"
        status, answer = self._ask("POST", f"/api/jobs/{child}/cancel")
        if status == 200 and isinstance(answer, dict):
            return "cancelled" if answer.get("status") == "cancelled" else "requested"
        return "finished" if status == 409 else "unknown"

    def _probe(self, path: str) -> dict[str, Any] | None:
        """묻기만 하는 GET — 오래 매달리지 않는다(`PROBE_SECONDS`). 못 닿거나 200 이 아니면
        None."""
        status, answer = self._ask("GET", path)
        return answer if status == 200 and isinstance(answer, dict) else None

    def _ask(self, method: str, path: str) -> tuple[int, Any]:
        """짧은 요청 하나(`PROBE_SECONDS`) — 못 닿으면 (0, None). 2xx 인데 JSON 이 아닌
        답(포털의 로그인 화면)이나 다른 자리를 가리키는 주소면 틀의 전송이 `Stop` 을 던진다
        (도구 v0.4.108 · v0.4.110) — 그것도 「모른다」 다."""
        headers = {"Authorization": f"Bearer {self.target.token}", "X-Client": "datarelay"}
        url = f"{self.target.server.rstrip('/')}{path}"
        pipeline = sp.pipeline
        try:
            if pipeline.SEND is pipeline._urllib_send:
                status, answer = pipeline._urllib_send(
                    method, url, headers, None, timeout=pipeline.PROBE_SECONDS
                )
            else:
                status, answer = pipeline.SEND(method, url, headers, None)
        except (OSError, ValueError, pipeline.Stop):
            return 0, None
        return int(status), answer

    def apply(self, job_id: str) -> dict[str, Any]:
        """계획을 적용하고 끝날 때까지 본다 — 적용 작업의 결과. SP 의 적용 작업은 그 시점의
        대상으로 다시 검사해 **오류가 있으면 아무것도 쓰지 않고 「끝남」 으로 끝난다**
        (`applied: false`) — 그때는 `NotApplied`."""
        headers = {
            "Authorization": f"Bearer {self.target.token}",
            "X-Client": "datarelay",
        }
        url = f"{self.target.server}/api/jobs/{job_id}/apply"
        try:
            status, answer = sp.pipeline._send(
                self.target.server, "POST", url, headers, None, who="대상"
            )
            if status != 202:
                sp.pipeline._refused("대상", status, answer)
            job = sp.pipeline._wait_job(self.target.server, self.target.token, answer)
        except sp.pipeline.Stop as stop:
            raise SubmitError(str(stop)) from None
        result = job.get("result")
        found = dict(result) if isinstance(result, dict) else {}
        if found.get("applied") is False:
            raise NotApplied(
                "대상 SP가 계획을 적용하지 않았습니다(적용 시점의 검사에 오류가 있습니다). "
                + " / ".join(errors_of(found)[:5])
            )
        return found
