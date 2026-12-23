"""타입 겹침(`relay/overlap.py`)과 파이프라인의 사용 종료(`definitions.end`).

한 타입은 한 길로만 채운다(ADR 0001) — 새로 겹치게 하는 버전은 사용할 수 없고, 옛 파이프라인을
새것으로 바꾸는 길은 [사용 종료]다(레시피에서 타입을 빼면 대상의 객체를 모두 사용 중지한다).
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.modules.jobs.models import Job
from app.modules.relay import alerts, expiry, guard, overlap, secrets, services
from relay_core import baseline, runner
from relay_core.runner import Outcome
from relay_core.state import Workdir
from tests.api.conftest import Signed, maintenance_counts
from tests.api.test_relay import NOWHERE, _definition, _slug
from tests.api.test_relay_alerts import _bell, _scripted, _timer
from tests.api.test_relay_approval import _approvals, _approver
from tests.api.test_relay_definitions import _body, _code, _save, drop  # noqa: F401
from tests.api.test_relay_overview import _scripted_many, _titles
from tests.api.test_relay_push import PUSH
from tests.api.test_relay_recipes import _draft, _pat
from tests.api.test_relay_reconcile import _baseline, _Submitter
from tests.unit.test_relay_core import RECIPE


def _recipe(*types: str) -> dict[str, Any]:
    """그 타입들을 채우는 레시피 — 관계 없이."""
    one = RECIPE["types"][0]
    return {
        **copy.deepcopy(RECIPE),
        "types": [{**copy.deepcopy(one), "type_slug": slug} for slug in types],
        "relations": [],
    }


def _use(client: TestClient, who: dict[str, str], slug: str, kind: str, version: int) -> Any:
    path = f"/api/relay/pipelines/{slug}/{kind}/{version}/activate"
    return client.post(path, headers=who)


def _end(client: TestClient, who: dict[str, str], slug: str, **body: Any) -> Any:
    version = next(
        one["version"]
        for one in client.get(f"/api/relay/pipelines/{slug}/definitions", headers=who).json()
        if one["status"] == "active"
    )
    path = f"/api/relay/pipelines/{slug}/definitions/{version}/end"
    return client.post(path, json=body or None, headers=who)


def _running(client: TestClient, admin: Signed, folder: Path, *types: str, **over: Any) -> str:
    """화면에서 지은 파이프라인 하나를 사용 중으로 — 그 타입들을 NOWHERE 로 보낸다."""
    slug = _slug()
    saved = _save(client, admin.headers, slug, _body(slug, folder, **over))
    assert saved.status_code == 201, saved.text
    assert _draft(client, admin.headers, slug, _recipe(*types)).status_code == 201
    for kind in ("recipes", "definitions"):
        used = _use(client, admin.headers, slug, kind, 1)
        assert used.status_code == 200, used.text
    return slug


def _node(client: TestClient, who: Signed, slug: str) -> dict[str, Any]:
    nodes = client.get("/api/relay/map", headers=who.headers).json()["nodes"]
    return next(one for one in nodes if one["kind"] == "pipeline" and one["label"] == slug)


def _detail(client: TestClient, who: Signed, slug: str) -> Any:
    return client.get(f"/api/relay/pipelines/{slug}", headers=who.headers).json()


def test_다른_파이프라인이_보내는_타입을_또_보내는_버전은_사용할_수_없다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
) -> None:
    """정의를 먼저 쓰든 레시피를 먼저 쓰든, 둘째 버전에서 걸린다."""
    first = _running(client, admin, drop, "mes_lot")
    slug = _slug()
    _save(client, admin.headers, slug, _body(slug, drop))
    _draft(client, admin.headers, slug, _recipe("mes_lot", "mes_line"))

    tried = client.post(
        f"/api/relay/pipelines/{slug}/definitions/1/test",
        json={"recipe_version": 1},
        headers=admin.headers,
    ).json()
    assert any(first in one and "mes_lot" in one for one in tried["problems"]), tried

    assert _use(client, admin.headers, slug, "recipes", 1).status_code == 200  # 아직 안 돈다
    refused = _use(client, admin.headers, slug, "definitions", 1)
    assert refused.status_code == 409 and _code(refused).endswith("RELAY-0053"), refused.text
    said = refused.json()["error"]
    assert first in said["message"] and "[사용 종료]" in said["message"]
    assert "mes_line" not in said["message"]  # 겹치지 않는 타입은 말하지 않는다
    assert said["details"]["overlaps"] == [
        {"pipeline": first, "types": ["mes_lot"], "leaving": []}
    ]
    assert _node(client, admin, slug)["status"] == "draft"  # 아무것도 바뀌지 않았다

    # 겹치지 않는 레시피면 된다 — 그 뒤 겹치는 레시피로 바꾸는 것은 레시피에서 걸린다.
    _draft(client, admin.headers, slug, _recipe("mes_line"))
    assert _use(client, admin.headers, slug, "recipes", 2).status_code == 200
    assert _use(client, admin.headers, slug, "definitions", 1).status_code == 200
    again = _use(client, admin.headers, slug, "recipes", 1)
    assert again.status_code == 409 and _code(again).endswith("RELAY-0053"), again.text

    # 대상이 다르면 겹침이 아니다.
    other = {"name": "다른 허브", "server": "http://127.0.0.1:2", "token_env": "T2"}
    _running(client, admin, drop, "mes_lot", target=other)


def test_이미_겹쳐_도는_파이프라인은_고칠_수_있고_지도와_상세가_말한다(
    client: TestClient,
    admin: Signed,
    registry: Path,
    drop: Path,  # noqa: F811
) -> None:
    """정의 파일은 서버의 운영자가 두는 것이라 막을 수 없고, 옛 설치에 이미 겹친 것이 있을 수
    있다 — 막으면 그것을 고치는 버전도 사용할 수 없다."""
    a, b = _slug(), _slug()
    _definition(registry, a)
    _definition(registry, b)
    lines = client.get("/api/relay/map", headers=admin.headers).json()["problems"]
    (line,) = [one for one in lines if one.startswith("타입 겹침")]
    assert a in line and b in line and "plm_model" in line
    (said,) = _detail(client, admin, a)["overlaps"]
    assert b in said and "plm_model" in said

    body = json.loads((registry / f"{b}.json").read_text(encoding="utf-8"))
    del body["recipe"]
    assert _save(client, admin.headers, b, {**body, "note": "주기 변경"}).status_code == 201
    assert _use(client, admin.headers, b, "definitions", 1).status_code == 200
    _draft(client, admin.headers, b, _recipe("plm_model"))
    assert _use(client, admin.headers, b, "recipes", 1).status_code == 200

    # 겹치지 않게 고치면 말이 없어진다.
    _draft(client, admin.headers, b, _recipe("plm_other"))
    assert _use(client, admin.headers, b, "recipes", 2).status_code == 200
    lines = client.get("/api/relay/map", headers=admin.headers).json()["problems"]
    assert not [one for one in lines if one.startswith("타입 겹침")]
    assert _detail(client, admin, a)["overlaps"] == []


def test_레시피에서_뺀_타입도_그_계획을_적용하기_전에는_그_파이프라인의_것이다(
    client: TestClient,
    admin: Signed,
    registry: Path,
    drop: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    """먼저 사용하면, 나중에 적용하는 「그 타입을 모두 사용 중지」 계획이 새로 보낸 것을
    끈다."""
    old, new = _slug(), _slug()
    _definition(registry, old)
    work = _baseline(tmp_path, old)  # plm_model 을 적용했다
    assert _draft(client, admin.headers, old, _recipe("plm_other")).status_code == 201
    assert _use(client, admin.headers, old, "recipes", 1).status_code == 200
    _save(client, admin.headers, new, _body(new, drop))
    _draft(client, admin.headers, new, _recipe("plm_model"))
    assert _use(client, admin.headers, new, "recipes", 1).status_code == 200

    refused = _use(client, admin.headers, new, "definitions", 1)
    assert refused.status_code == 409, refused.text
    said = refused.json()["error"]
    assert said["details"]["overlaps"] == [
        {"pipeline": old, "types": [], "leaving": ["plm_model"]}
    ]
    assert "아직 적용되지 않았습니다" in said["message"]

    # 그 계획을 적용해 기준 출력에서 그 타입이 사라지면 된다.
    state = work.load_state()
    assert state.applied_run
    for file in work.path(state.applied_run).glob("*s/*.json"):  # 객체 · 관계
        file.unlink()
    assert _use(client, admin.headers, new, "definitions", 1).status_code == 200


def test_파일의_레시피가_깨졌어도_정의_버전을_사용할_수_있다(
    client: TestClient,
    admin: Signed,
    registry: Path,
    drop: Path,  # noqa: F811
) -> None:
    """겹침을 보려고 레시피를 읽다 예외가 나면, 고치는 버전조차 사용할 수 없다."""
    slug = _slug()
    _definition(registry, slug)
    (registry / "recipe.table.json").write_text("{", encoding="utf-8")
    assert _save(client, admin.headers, slug, _body(slug, drop)).status_code == 201
    assert _use(client, admin.headers, slug, "definitions", 1).status_code == 200


def test_출력_파일의_타입은_머리에서_읽는다(tmp_path: Path) -> None:
    """이름만으로는 모른다 — 5,000줄이 넘으면 `<타입>-001.json` 으로 나뉜다."""
    cut = tmp_path / "plm-lot-001.json"
    cut.write_text(json.dumps({"type_slug": "plm-lot", "rows": []}, indent=2), "utf-8")
    assert baseline.type_of(cut) == "plm-lot"
    late = tmp_path / "x.json"
    late.write_text(json.dumps({"rows": [{"type_slug": "no"}], "type_slug": "yes"}), "utf-8")
    assert baseline.type_of(late) == "yes"


def test_사용을_종료하면_멈추고_다시_사용하면_이어서_돈다(
    client: TestClient,
    admin: Signed,
    registry: Path,
    drop: Path,  # noqa: F811
    db: Session,
) -> None:
    schedule = {"every_minutes": 60}
    slug = _running(client, admin, drop, "mes_lot", schedule=schedule)
    # 서버에 옛 정의 파일이 남아 있어도 — 그것이 대신 돌면 멈춘 것이 아니다.
    _definition(registry, slug, schedule=schedule)
    work = Workdir(get_settings().relay_work_dir, slug)
    work.save_state(work.load_state())

    ended = _end(client, admin.headers, slug)
    assert ended.status_code == 200 and ended.json()["status"] == "retired", ended.text
    detail = _detail(client, admin, slug)
    assert (detail["status"], detail["status_label"]) == ("ended", "사용 종료")
    assert detail["ended"] and not detail["draft"]
    assert detail["definition_label"] == "버전 1(사용 종료)"
    assert _node(client, admin, slug)["status"] == "ended"
    assert slug not in services.enqueue_due(db)
    for path in ("run", "apply", "reconcile"):
        no = client.post(f"/api/relay/pipelines/{slug}/{path}", json={}, headers=admin.headers)
        assert no.status_code == 409 and _code(no).endswith("RELAY-0015"), no.text
        assert "사용을 종료한 파이프라인" in no.json()["error"]["message"]
    assert (work.root / "state.json").is_file()  # 이어 돌 것은 그대로다

    # 확인할 일도 아니고 요약의 수에도 들지 않는다.
    summary = client.get("/api/relay/overview", headers=admin.headers).json()
    assert summary["counts"]["ended"] == 1 and summary["total"] == 0
    assert not summary["attention"]
    target = next(
        one
        for one in client.get("/api/relay/map", headers=admin.headers).json()["nodes"]
        if one["kind"] == "target"
    )
    assert (target["status"], target["status_label"]) == ("ended", "미확인(사용 종료)")

    # 그 타입을 다른 파이프라인이 이어받을 수 있고, 그러면 옛 것은 다시 사용할 수 없다.
    heir = _running(client, admin, drop, "mes_lot")
    back = _use(client, admin.headers, slug, "definitions", 1)
    assert back.status_code == 409 and heir in back.json()["error"]["message"]
    assert _end(client, admin.headers, heir).status_code == 200
    assert _use(client, admin.headers, slug, "definitions", 1).status_code == 200
    assert _detail(client, admin, slug)["status"] == "ok"
    assert slug in services.enqueue_due(db)


def test_작업이_도는_동안에는_종료하지_않고_종료한_뒤의_초안도_종료다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    db: Session,
) -> None:
    from app.modules.jobs import services as job_services

    slug = _running(client, admin, drop, "mes_lot")
    job = job_services.enqueue(
        db, kind=services.RUN_KIND, params={"slug": slug}, user=None, workspace_id=None
    )
    db.commit()
    busy = _end(client, admin.headers, slug)
    assert busy.status_code == 409 and _code(busy).endswith("RELAY-0043"), busy.text
    job.status = "done"
    db.commit()
    assert _end(client, admin.headers, slug).status_code == 200

    # 사용 중이 아닌 버전은 종료할 것이 없다.
    path = f"/api/relay/pipelines/{slug}/definitions/1/end"
    again = client.post(path, headers=admin.headers)
    assert again.status_code == 409 and _code(again).endswith("RELAY-0017")

    # 그 뒤에 지은 초안이 있어도 '종료' 다 — 새 파이프라인처럼 보이면 보낸 것이 있는 줄 모른다.
    assert _save(client, admin.headers, slug, _body(slug, drop)).status_code == 201
    assert _node(client, admin, slug)["status"] == "ended"
    assert _use(client, admin.headers, slug, "definitions", 2).status_code == 200
    assert _detail(client, admin, slug)["definition_label"] == "버전 2"


def test_사용_종료도_사람의_결정이다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    db: Session,
) -> None:
    slug = _running(client, admin, drop, "mes_lot")
    path = f"/api/relay/pipelines/{slug}/definitions/1/end"
    plain = client.post(path, json={"approval": "종료해줘"}, headers=_pat(client, admin))
    assert plain.status_code == 403 and _code(plain).endswith("RELAY-0054"), plain.text
    approver = _approver(client, admin)
    silent = client.post(path, headers=approver)
    assert silent.status_code == 422 and _code(silent).endswith("RELAY-0047"), silent.text
    done = client.post(path, json={"approval": "그 파이프라인 종료해줘"}, headers=approver)
    assert done.status_code == 200, done.text
    said = _approvals(db, "definition.end")
    assert {"approval": "그 파이프라인 종료해줘", "version": 1} in said


def test_종료한_푸시_원천은_더_받지_않는다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MES_PUSH_TOKEN", "push-s3cret-value")
    slug = _running(client, admin, drop, "mes_lot", adapter=PUSH)
    head = {"X-Relay-Token": "push-s3cret-value"}
    lots = [{"LotId": "L1", "Name": "로트 1", "Kind": "A", "Base": ""}]
    url = f"/api/relay/inbound/{slug}"
    assert client.post(url, json=lots, headers=head).status_code in (200, 202)
    assert _end(client, admin.headers, slug).status_code == 200
    assert client.post(url, json=lots, headers=head).status_code == 404


def test_종료한_정의의_토큰은_쓰던_곳에_묶인_채고_만료는_알리지_않는다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """값은 아직 서버에 있다 — 풀어 주면 AI 가 지은 초안이 그 토큰을 다른 시스템으로 보낸다."""
    monkeypatch.setenv("RELAY_T_TOKEN", "hub-token")
    slug = _running(client, admin, drop, "mes_lot")
    host = NOWHERE.removeprefix("http://")
    assert host in guard.fence(services.catalog(db)).hosts
    assert _end(client, admin.headers, slug).status_code == 200

    db.expire_all()
    fenced = guard.fence(services.catalog(db))
    assert host not in fenced.hosts
    assert fenced.bound["RELAY_T_TOKEN"] == {("대상", host)}
    (use,) = secrets.uses(db)["RELAY_T_TOKEN"]
    assert use["state"] == "사용 종료"

    asked: list[str] = []

    def probe(server: str, *_: Any) -> tuple[int, Any]:
        asked.append(server)
        return 0, None

    monkeypatch.setattr(services, "probe_http", probe)
    assert expiry.check(db) == [] and not asked


def test_늦던_파이프라인을_종료하면_재개라고_말하지_않는다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    db: Session,
) -> None:
    from app.modules.jobs import services as job_services

    slug = _running(client, admin, drop, "mes_lot", schedule={"every_minutes": 60})
    job = job_services.enqueue(
        db, kind=services.RUN_KIND, params={"slug": slug}, user=None, workspace_id=None
    )
    job.created_at = datetime.now(UTC) - timedelta(days=1)
    db.commit()
    assert alerts.watch_late(db) == [slug]
    db.commit()
    assert [title for _kind, title in _bell(db, admin.email, slug)] == [f"{slug} 실행 지연"]
    assert maintenance_counts(client, admin)["relay_trouble"] == 1

    job.status = "cancelled"
    db.commit()
    assert _end(client, admin.headers, slug).status_code == 200
    assert alerts.watch_late(db) == []
    db.commit()
    assert [title for _kind, title in _bell(db, admin.email, slug)] == [f"{slug} 실행 지연"]
    assert "relay_trouble" not in maintenance_counts(client, admin)


def test_실패한_채_종료한_파이프라인이_원천_묶음의_복구를_막지_않는다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import select

    from app.modules.notifications.models import Notification

    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    system = f"MES-{_slug()}"
    slugs = [
        _running(client, admin, drop, f"mes_{at}", system=system) for at in ("a", "b", "c")
    ]
    for slug in slugs:
        _scripted(monkeypatch, slug, [RuntimeError("원천이 안 닿습니다")])
        _timer(db, services.RUN_KIND, slug)
    assert _end(client, admin.headers, slugs[2]).status_code == 200
    for slug in slugs[:2]:
        _scripted(monkeypatch, slug, [Outcome("nothing", "보낼 것이 없습니다")])
        _timer(db, services.RUN_KIND, slug)
    db.expire_all()
    titles = set(
        db.scalars(select(Notification.title).where(Notification.title.contains(system)))
    )
    assert titles == {
        f"{system} 실행 실패 — 파이프라인 3개",
        f"{system} 실행 복구 — 파이프라인 3개",
    }


# --- 기준 출력을 믿어도 되나(`relay_core.baseline`) — 작업까지 돌려 본다 ------------------


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> None:
    """받아 주는 대상 — 계획은 늘 괜찮고, 적용은 늘 된다."""
    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    monkeypatch.setattr(runner, "Submitter", _Submitter)


def _go(db: Session, slug: str, kind: str = services.RUN_KIND) -> dict[str, Any]:
    """타이머의 작업 하나를 돌려 그 결과를."""
    _timer(db, kind, slug)
    db.expire_all()
    mine = select(Job).where(Job.params["slug"].as_string() == slug)
    job = db.scalars(mine.order_by(Job.created_at.desc())).first()
    assert job is not None and job.status == "done", job and job.error
    return dict(job.result or {})


def _load_in(db: Session, slug: str) -> None:
    assert _go(db, slug)["status"] == "planned"
    assert _go(db, slug, services.APPLY_KIND)["status"] == "applied"


def _objects(out: dict[str, Any], type_slug: str) -> dict[str, int]:
    return dict(((out["counts"] or {}).get("objects") or {}).get(type_slug) or {})


def test_다시_사용한_파이프라인은_그사이_다른_것이_이어받은_타입을_끄지_않는다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    db: Session,
    hub: None,
) -> None:
    """종료한 파이프라인을 그 타입을 뺀 레시피로 다시 쓴다 — 옛 기준 출력에는 남아 있어, 다음
    계획이 새 파이프라인의 객체를 모두 사용 중지로 보냈다."""
    old = _running(client, admin, drop, "mes_lot", "mes_line")
    _load_in(db, old)
    assert _end(client, admin.headers, old).status_code == 200
    heir = _running(client, admin, drop, "mes_lot")
    _load_in(db, heir)

    _draft(client, admin.headers, old, _recipe("mes_line"))
    assert _use(client, admin.headers, old, "recipes", 2).status_code == 200
    assert _use(client, admin.headers, old, "definitions", 1).status_code == 200
    out = _go(db, old)
    assert out["status"] == "nothing" and heir in out["summary"], out


def test_옛_파이프라인으로_되돌리면_전부_다시_보낸다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    db: Session,
    hub: None,
) -> None:
    """대상에는 새 파이프라인이 보낸 값이 있는데, 옛 기준 출력과 견주면 보낼 것이 없다."""
    old = _running(client, admin, drop, "mes_lot")
    _load_in(db, old)
    _end(client, admin.headers, old)
    heir = _running(client, admin, drop, "mes_lot")
    _load_in(db, heir)
    _end(client, admin.headers, heir)
    assert _use(client, admin.headers, old, "definitions", 1).status_code == 200
    out = _go(db, old)
    assert out["status"] == "planned" and _objects(out, "mes_lot")["created"] == 2, out
    assert _go(db, old, services.APPLY_KIND)["status"] == "applied"
    assert _go(db, old)["status"] == "nothing"


def test_이미_있던_겹침을_한쪽이_풀어도_다른_쪽의_객체를_끄지_않는다(
    client: TestClient,
    registry: Path,
    admin: Signed,
    db: Session,
    tmp_path: Path,
    drop: Path,  # noqa: F811
    hub: None,
) -> None:
    one, other = _slug(), _slug()
    for slug in (one, other):
        _definition(registry, slug)
        _baseline(tmp_path, slug)
    _draft(client, admin.headers, one, _recipe("plm_other"))
    assert _use(client, admin.headers, one, "recipes", 1).status_code == 200
    saved = _save(client, admin.headers, one, _body(one, drop, source="plm"))
    assert saved.status_code == 201, saved.text
    assert _use(client, admin.headers, one, "definitions", 1).status_code == 200
    out = _go(db, one)
    assert _objects(out, "plm_model").get("gone", 0) == 0, out


def test_대상을_바꾼_정의를_사용하면_새_대상에_전부_보낸다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    db: Session,
    hub: None,
) -> None:
    """시험 허브에서 운영 허브로 옮긴다 — 전에는 마지막 적용 뒤 바뀐 것만 새 대상에 갔다."""
    slug = _running(client, admin, drop, "mes_lot")
    _load_in(db, slug)
    target = {
        "name": "운영 허브",
        "server": "http://127.0.0.1:2",
        "token_env": "RELAY_T_TOKEN",
    }
    moved = _body(slug, drop, target=target)
    assert _save(client, admin.headers, slug, moved).status_code == 201
    assert _use(client, admin.headers, slug, "definitions", 2).status_code == 200
    # 옛 대상의 기준은 돌기 전부터 보이지 않는다.
    assert _detail(client, admin, slug)["state"]["applied_run"] is None
    out = _go(db, slug)
    assert out["status"] == "planned" and _objects(out, "mes_lot")["created"] == 2, out


def test_주소를_다르게_적어도_같은_대상의_겹침이다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
) -> None:
    def at(server: str) -> dict[str, str]:
        return {"name": "허브", "server": server, "token_env": "RELAY_T_TOKEN"}

    first = _running(client, admin, drop, "mes_lot", target=at("http://hub.example"))
    slug = _slug()
    body = _body(slug, drop, target=at("http://HUB.example:80/"))
    assert _save(client, admin.headers, slug, body).status_code == 201
    _draft(client, admin.headers, slug, _recipe("mes_lot"))
    assert _use(client, admin.headers, slug, "recipes", 1).status_code == 200
    got = _use(client, admin.headers, slug, "definitions", 1)
    assert got.status_code == 409 and first in got.text


def test_정의와_레시피를_함께_사용해도_겹침을_놓치지_않는다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """정의의 [사용]이 잠금을 기다리는 사이에 다른 사람이 레시피를 바꿨다 — 기다리기 전에 읽은
    레시피로 보면 겹치지 않는다."""
    first = _running(client, admin, drop, "mes_lot")
    slug = _slug()
    _save(client, admin.headers, slug, _body(slug, drop))
    _draft(client, admin.headers, slug, _recipe("mes_line"))
    _draft(client, admin.headers, slug, _recipe("mes_line", "mes_lot"))
    assert _use(client, admin.headers, slug, "recipes", 1).status_code == 200
    lock, waited = overlap.lock, [False]

    def slow(held: Session) -> None:
        if not waited[0]:
            waited[0] = True
            assert _use(client, admin.headers, slug, "recipes", 2).status_code == 200
        lock(held)

    monkeypatch.setattr(overlap, "lock", slow)
    got = _use(client, admin.headers, slug, "definitions", 1)
    assert got.status_code == 409 and first in got.text, got.text


def test_다른_파이프라인의_깨진_기준_출력이_이_실행을_멈추지_않는다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    db: Session,
    hub: None,
) -> None:
    """v0.2.25 까지의 상태는 무엇을 보냈는지 적지 않아 기준 출력의 파일을 읽는다."""
    other = _running(client, admin, drop, "mes_line")
    _load_in(db, other)
    work = Workdir(get_settings().relay_work_dir, other)
    state = work.load_state()
    state.server, state.landed = "", {}
    work.save_state(state)
    for file in work.path(str(state.applied_run)).glob("objects/*.json"):
        file.write_text("{", encoding="utf-8")
    slug = _running(client, admin, drop, "mes_lot")
    assert _go(db, slug)["status"] == "planned"


@pytest.mark.parametrize("watched", [True, False])
def test_마지막으로_실패하던_것을_종료하면_묶음이_풀린다(
    client: TestClient,
    admin: Signed,
    drop: Path,  # noqa: F811
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
    watched: bool,
) -> None:
    """끝나는 작업이 없어 묶음이 남았다 — 「모두 복구되면 알린다」 던 말은 지켜지지 않고, 그
    뒤에 새로 난 실패는 이미 알린 묶음의 것이 되어 아무도 듣지 못했다."""
    monkeypatch.setenv("RELAY_T_TOKEN", "x")
    system = f"MES-{_slug()}"
    slugs = [
        _running(client, admin, drop, f"mes_{at}", system=system) for at in ("a", "b", "c")
    ]
    down, fine = RuntimeError("원천이 안 닿습니다"), Outcome("nothing", "보낼 것이 없습니다")
    plans: dict[str, list[Any]] = {
        slugs[0]: [down, fine, down],
        slugs[1]: [down, fine],
        slugs[2]: [down],
    }
    _scripted_many(monkeypatch, plans)
    for slug in (*slugs, *slugs[:2]):
        _timer(db, services.RUN_KIND, slug)
    assert _end(client, admin.headers, slugs[2]).status_code == 200
    recovered = f"{system} 실행 복구 — 파이프라인 3개"
    if watched:  # 5분 타이머가 먼저 봤다
        assert alerts.watch_groups(db) == [system]
        assert alerts.watch_groups(db) == []
        db.commit()
    assert [one for _, one in _titles(db, admin.email, recovered)] == [recovered] * watched

    before = len(_titles(db, admin.email, "실행 실패"))
    _timer(db, services.RUN_KIND, slugs[0])
    said = [title for _kind, title in _titles(db, admin.email, "실행 실패")[before:]]
    assert said == [f"{slugs[0]} 실행 실패"]
