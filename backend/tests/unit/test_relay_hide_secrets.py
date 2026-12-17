"""탐색 · 정의 시험의 보기 값에서 비밀을 가린다(`guard.hide_secrets`) — 결과가 AI(MCP)에게
간다.

가릴 것은 가리고, **보통 글은 그대로 둔다** — 「Basic configuration」 까지 가리면 AI 가 칸의
뜻을 잘못 읽는다.
"""

from __future__ import annotations

import pytest

from app.modules.relay.guard import MASK, hide_secrets


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ("Bearer abcdefghijklmnop", "Bearer ***"),
        ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "Authorization: Basic ***"),
        ("basic YWRtaW46YWRtaW4=", "basic ***"),
        ("https://u:pw123@host/x", "https://u:***@host/x"),
        ("https://x.test/a?api_key=k123456&page=2", "https://x.test/a?api_key=***&page=2"),
        ("tok eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.abcdefghijk end", "tok *** end"),
        # 보통 글
        ("Basic configuration for the line", "Basic configuration for the line"),
        ("Basic Configuration", "Basic Configuration"),
        ("bearer bonds outstanding", "bearer bonds outstanding"),
        ("https://x.test/a?page=2", "https://x.test/a?page=2"),
    ],
)
def test_값의_모양으로_가린다(given: str, shown: str) -> None:
    assert hide_secrets(given) == shown


def test_이름이_비밀_같은_칸과_되돌아온_비밀() -> None:
    found = {
        "paths": [
            {"path": "user.password", "sample": "pw-hash"},
            {"path": "items.apiKey", "sample": "k-1"},
            {"path": "id", "sample": "A1"},
        ],
        "columns": {"USER_PASSWORD": "user.password", "ID": "id"},
        "rows": [{"token": 12345678, "ok": True, "note": "echo my-own-secret!"}],
        "credentials": {"user": "a", "pass": "b"},
    }
    got = hide_secrets(found, ["my-own-secret!", None, "short"])
    samples = {one["path"]: one["sample"] for one in got["paths"]}
    assert samples == {"user.password": MASK, "items.apiKey": MASK, "id": "A1"}
    assert got["columns"] == found["columns"]  # 열 이름 → 자리 표는 그대로
    assert got["rows"] == [{"token": MASK, "ok": True, "note": "echo ***"}]
    assert got["credentials"] == {"user": MASK, "pass": MASK}
