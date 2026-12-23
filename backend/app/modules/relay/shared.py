"""**공용 상태 파일** — 타이머의 시각 · 무엇을 알렸나 · 대상에 물은 답 · 웹훅의 마지막 결과처럼
이중화의 두 서버가 함께 보는 작은 파일들. 중계 폴더(`relay_work_dir` 의 부모)에 둔다.

- **읽지 못하면 빈 것이다.** 모두 다시 쌓이는 것이라, 깨진 파일 하나로 타이머 · 워커 · 화면이
  멈추면 안 된다.
- **쓸 때는 옆에 지어 바꿔 끼운다.** 쓰다 죽어도 반쪽이 남지 않고, 누가 root 로 돌려 주인이
  바뀐 파일도 폴더에 쓸 수만 있으면 바뀐다.
- 두 프로세스가 같은 파일을 고치는 자리는 부르는 쪽이 자문 잠금을 잡는다.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.config import get_settings

log = logging.getLogger(__name__)


def path(name: str) -> Path:
    return get_settings().relay_work_dir.parent / name


def read(name: str) -> dict[str, Any]:
    file = path(name)
    if not file.is_file():
        return {}
    try:
        body = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as failure:
        log.warning("공용 상태 파일을 읽지 못했습니다(새로 적습니다): %s (%s)", file, failure)
        return {}
    return body if isinstance(body, dict) else {}


def write(name: str, body: Mapping[str, Any]) -> None:
    file = path(name)
    file.parent.mkdir(parents=True, exist_ok=True)
    scratch = file.with_name(f"{file.name}.{os.getpid()}.tmp")
    scratch.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(scratch, file)


def unwritable() -> str:
    """중계 폴더에 쓸 수 없는 까닭 — 쓸 수 있으면 빈 글. 디스크가 가득 차도 빈 파일은
    만들어지고 내용을 적을 때 실패하므로 조금 적어 본다."""
    work = get_settings().relay_work_dir
    for folder in (work.parent, work):
        probe = folder / f".write-check.{os.getpid()}.tmp"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            probe.write_text("0" * 4096, encoding="utf-8")
            probe.unlink()
        except OSError as failure:
            with suppress(OSError):
                probe.unlink(missing_ok=True)
            return f"{folder}: {failure.strerror or failure}"
    return ""
