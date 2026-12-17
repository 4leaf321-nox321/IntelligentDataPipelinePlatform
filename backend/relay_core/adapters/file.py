"""파일 원천 — CSV · Excel(xlsx) · JSON · Parquet. 서버의 폴더, **사내 공유 폴더(SMB)**, URL
로 받는 파일.

    {"kind": "file", "location": "/data/relay/drop/mes/lots-*.csv", "key": "LOT_ID"}
    {"kind": "file", "location": "smb://mesfs01/export/daily/lots-*.csv", "key": "LOT_ID",
     "auth": {"kind": "basic", "user": "CORP\\svc_relay", "token_env": "MES_SHARE_PASSWORD"}}

- **SFTP** 는 `sftp://<서버>[:포트]/<폴더…>/<파일>` — 계정은 `auth.user`, 비밀번호는
  `auth.token_env`(`basic`), 또는 SSH 개인 키(`auth.cert` — 인증서 폴더 안의 파일 이름, 암호는
  `auth.cert_password_env`). **호스트 키의 지문(`host_key`, `SHA256:…`)을 적어야 읽는다** — 안
  적었으면 서버의 지문을 보여 주고 멈춘다(처음 보는 서버를 그냥 믿지 않는다). 다르면 멈춘다.
- 공유 폴더는 `smb://<서버>[:포트]/<공유>/<폴더…>/<파일>` — 서버에 마운트하지 않고 직접 읽는다
  (SMB2/3, NTLM). 계정은 `auth.user`, 비밀번호는 `auth.token_env` 의 환경 변수. `*` 는 마지막
  자리(파일 이름)에만 — 폴더 이름에는 못 쓴다.

- 파일은 **언제나 그때의 전부**다 — 증분이 없다. 그래서 늘 전량으로 읽고(`full`), 이번에 안 온
  행은 미러에서 빠져 다음 비교에서 무덤이 된다(지운 것). 삭제 칸(`deleted`)이 있으면 그것도
  본다.
- `location` 에 `*` 가 있으면 맞는 파일 중 **가장 늦게 바뀐 것** 하나를 읽는다(날짜가 붙는
  내보내기). **고른 파일이 `SETTLE_SECONDS` 동안 그대로여야**(바뀐 때 · 크기) 읽는다 —
  내보내기가 아직 쓰는 중인 파일을 반쯤 읽으면 나머지 행이 다 지운 것이 됐다(2026-12-13 점검).
- `columns: "*"` 면 머리글 그대로 열이 된다 — JSON 은 **모든 행의 칸을 모아**(첫 행에 없는
  칸도). 이름을 바꾸려면 `{"열": "머리글"}`(JSON 은 점 자리).
- 인코딩 `auto` 는 BOM 붙은 UTF-8 → UTF-8 → CP949 차례(사내 엑셀 CSV 가 흔히 CP949 다).
- Parquet(`*.parquet` · `*.pq`)은 묶음으로 흘려 읽어 받은 행이 크면 디스크로 넘긴다(`Records`).
  값의 꼴은 `adapters.parquet` — 십진수는 글 그대로, 시각은 ISO, 구조체는 점 자리로.
- 워터마크는 내용의 sha256 — 같은 파일이면 같은 값이다(상태 화면에서 「어느 파일을 읽었나」).
"""

from __future__ import annotations

import base64
import contextlib
import csv
import fnmatch
import functools
import glob
import hashlib
import hmac
import io
import json
import os
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit

import httpx

from relay_core.adapters import parquet
from relay_core.adapters.base import Fetched
from relay_core.adapters.explore import suggest
from relay_core.adapters.rest import (
    Auth,
    SourceError,
    as_text,
    check_shape,
    records_of,
    value_at,
)
from relay_core.records import Records, SourceRecord

#: 고른 파일이 이만큼(초) 그대로여야 읽는다 — 바뀐 때 · 크기를 두 번 견준다. 서버의 폴더는
#: 바뀐 지 이만큼 지났으면 기다리지 않는다(같은 시계). 공유 폴더 · SFTP 는 그쪽 시계를 믿지
#: 않고 늘 두 번 본다.
SETTLE_SECONDS = 5.0
#: 계속 바뀌면 이만큼(초) 기다린 뒤 멈춘다.
SETTLE_LIMIT = 300.0


@dataclass(frozen=True)
class FileSource:
    location: str
    """파일 경로(`*` 로 여럿 중 최신) · `smb://서버/공유/…/파일` · `sftp://서버/…/파일` ·
    `http(s)://` 주소."""
    key: str | Sequence[str]
    """식별자의 열(자리) — 여러 칸이면 목록(값을 `|` 로 잇는다)."""
    columns: Mapping[str, str] | str = "*"
    format: str = "auto"
    """csv · xlsx · json · parquet · auto(확장자로)."""
    encoding: str = "auto"
    delimiter: str = ","
    sheet: str = ""
    """xlsx 의 시트 이름 — 비우면 첫 시트."""
    header_row: int = 1
    rows_path: str = ""
    """json: 목록이 있는 자리(점으로). 비우면 문서 자체가 목록."""
    deleted: str | None = None
    updated_at: str | None = None
    auth: Auth = field(default_factory=Auth)
    timeout: float = 60.0
    retries: int = 3
    explode: str = ""
    """JSON: 행 안의 목록 — 원소마다 한 행. 식별자에 그 원소의 칸이 있어야 한다."""
    host_key: str = ""
    """sftp: 서버 호스트 키의 지문(`SHA256:…` — `ssh-keygen -lf` 의 그것). 적어야 읽는다."""


def _cell(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return as_text(value)


class SmbFiles(Protocol):
    """공유 폴더를 읽는 길 — 시험은 가짜를 끼운다."""

    def listdir(self, folder: str) -> list[tuple[str, float]]:
        """`\\\\서버\\공유\\폴더` 안의 **파일** `(이름, 바뀐 시각)`."""
        ...

    def read(self, path: str) -> bytes: ...


class _SmbClient:
    """`smbprotocol` 의 `smbclient` — 부를 때마다 계정을 넘기고, 세션은 그쪽이 묶어 둔다."""

    def __init__(self, server: str, port: int, source: FileSource) -> None:
        auth = source.auth
        self._kwargs: dict[str, Any] = {
            "port": port,
            "connection_timeout": int(source.timeout),
        }
        if auth.kind in ("basic", "ntlm"):  # 공유 폴더는 SMB 가 NTLM 으로 묻는다
            self._kwargs.update(username=auth.user, password=auth.token)
        elif auth.kind != "none":
            raise SourceError(
                "공유 폴더의 auth.kind는 basic(계정, 비밀번호) 또는 none이어야 합니다."
            )
        self._server = server

    def listdir(self, folder: str) -> list[tuple[str, float, int]]:
        import smbclient

        out: list[tuple[str, float, int]] = []
        for entry in smbclient.scandir(folder, **self._kwargs):
            if entry.is_file():
                info = entry.stat()
                out.append((entry.name, info.st_mtime, int(info.st_size)))
        return out

    def read(self, path: str) -> bytes:
        import smbclient

        with smbclient.open_file(path, mode="rb", **self._kwargs) as handle:
            body: bytes = handle.read()
        return body


class SftpFiles(Protocol):
    """SFTP 를 읽는 길 — 시험은 가짜를 끼운다."""

    def listdir(self, folder: str) -> list[tuple[str, float]]:
        """폴더 안의 **파일** `(이름, 바뀐 시각)`."""
        ...

    def read(self, path: str) -> bytes: ...


def fingerprint(blob: bytes) -> str:
    """호스트 키의 지문 — OpenSSH 와 같은 꼴(`SHA256:` + 패딩 없는 base64)."""
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return f"SHA256:{digest}"


class _SftpClient:
    """paramiko — 부를 때마다 이어 붙고 끊는다(밤에 한 번 읽는 원천이다). 호스트 키를 먼저
    견주고, 맞을 때만 계정을 싣는다."""

    def __init__(self, host: str, port: int, source: FileSource) -> None:
        self.host, self.port, self.source = host, port, source
        if source.auth.kind not in ("basic", "none") or (
            source.auth.kind == "none" and not source.auth.cert
        ):
            raise SourceError(
                "sftp의 auth는 basic(계정, 비밀번호) 또는 auth.cert(SSH 개인 키)여야 합니다."
            )

    def _open(self) -> Any:
        import socket

        import paramiko

        source = self.source
        sock = socket.create_connection((self.host, self.port), timeout=source.timeout)
        transport = paramiko.Transport(sock)
        try:
            transport.start_client(timeout=source.timeout)
            key = transport.get_remote_server_key()
            seen = fingerprint(key.asbytes())
            wanted = source.host_key.strip()
            if not wanted:
                raise SourceError(
                    f"sftp 서버({self.host})의 호스트 키 지문이 정의에 없어 연결하지 "
                    f"않았습니다. 이 서버의 지문: {seen} ({key.get_name()}). 서버 담당자에게 "
                    "지문을 확인한 후 adapter.host_key에 입력하세요."
                )
            if not hmac.compare_digest(seen, wanted):
                raise SourceError(
                    f"sftp 서버({self.host})의 호스트 키가 정의와 다릅니다(수신 지문 {seen}). "
                    "서버가 교체되었거나 중간에서 가로챈 연결일 수 있습니다. 서버 담당자에게 "
                    "확인하세요."
                )
            auth = source.auth
            if auth.cert:
                pkey = paramiko.PKey.from_path(
                    auth.cert, passphrase=auth.cert_password or None
                )
                transport.auth_publickey(auth.user, pkey)
            else:
                transport.auth_password(auth.user, auth.token)
            return transport, paramiko.SFTPClient.from_transport(transport)
        except SourceError:
            transport.close()
            raise
        except Exception as failure:  # paramiko 는 여러 갈래의 예외를 던진다
            transport.close()
            said = (
                str(failure).replace(source.auth.token, "***")
                if source.auth.token
                else str(failure)
            )
            raise SourceError(
                f"sftp에 연결할 수 없습니다({self.host}): {type(failure).__name__}: {said}"
            ) from None

    def listdir(self, folder: str) -> list[tuple[str, float, int]]:
        import stat

        transport, sftp = self._open()
        try:
            return [
                (one.filename, float(one.st_mtime or 0), int(one.st_size or 0))
                for one in sftp.listdir_attr(folder)
                if one.st_mode is not None and stat.S_ISREG(one.st_mode)
            ]
        finally:
            transport.close()

    def read(self, path: str) -> bytes:
        transport, sftp = self._open()
        try:
            with sftp.open(path, "rb") as handle:
                body: bytes = handle.read()
            return body
        finally:
            transport.close()


class FileAdapter:
    def __init__(
        self,
        source: FileSource,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        roots: Sequence[Path] | None = None,
        smb: SmbFiles | None = None,
        sftp: SftpFiles | None = None,
    ) -> None:
        self.source = source
        # HTTP 로 받을 때만 — sftp 의 `auth.cert` 는 SSH 키라 TLS 인증서로 읽으면 안 된다.
        web = source.location.startswith(("http://", "https://"))
        self._client = client or httpx.Client(
            timeout=source.timeout, **(source.auth.client_options() if web else {})
        )
        self._sleep = sleep
        self.roots = tuple(one.resolve() for one in roots) if roots is not None else None
        """읽어도 되는 폴더 — 주면 **실제로 고른 파일**(링크를 따라간 끝)이 그 안이어야 한다.
        `None` 이면 안 본다(CLI · 시험)."""
        self._smb = smb
        self._sftp = sftp

    def __reduce__(self) -> Any:
        """작업 프로세스로 넘길 때 — 설정만. 연결은 거기서 새로 연다(`relay_core.isolate`)."""
        return functools.partial(FileAdapter, roots=self.roots), (self.source,)

    # --- 읽기 ---------------------------------------------------------------------------

    def _resolve(self) -> tuple[str, bytes]:
        where = self.source.location
        if where.startswith(("http://", "https://")):
            last = ""
            for attempt in range(self.source.retries):
                try:
                    got = self._client.get(
                        where,
                        headers=self.source.auth.headers(),
                        params=self.source.auth.query(),
                        auth=self.source.auth.http_auth() or httpx.USE_CLIENT_DEFAULT,
                    )
                except httpx.HTTPError as failure:
                    last = f"연결할 수 없습니다: {failure}"
                else:
                    if got.status_code == 200:
                        return where.rsplit("/", 1)[-1].split("?")[0], got.content
                    last = f"{got.status_code}"
                    if got.status_code < 500:
                        raise SourceError(f"파일을 다운로드하지 못했습니다({where}): {last}")
                self._sleep(min(2**attempt, 10))
            raise SourceError(
                f"파일 다운로드가 {self.source.retries}회 모두 실패했습니다: {last}"
            )
        if where.startswith("smb://"):
            return self._from_share(where)
        if where.startswith("sftp://"):
            return self._from_sftp(where)
        pattern = any(c in where for c in "*?[")

        def look() -> tuple[Any, ...] | None:
            found: list[tuple[str, float, int]] = []
            for name in glob.glob(where) if pattern else [where]:
                with contextlib.suppress(OSError):  # 훑는 사이에 지워졌다
                    info = os.stat(name)
                    if stat.S_ISREG(info.st_mode):
                        found.append((name, info.st_mtime, info.st_size))
            return max(found, key=lambda one: one[1]) if found else None

        path = Path(self._steady(look, where, same_clock=True))
        if self.roots is not None:
            real = path.resolve()
            if not any(real.is_relative_to(root) for root in self.roots):
                raise SourceError(f"허용된 폴더(RELAY_FILE_ROOTS) 밖의 파일입니다: {path}")
        return path.name, path.read_bytes()

    def _from_share(self, where: str) -> tuple[str, bytes]:
        """공유 폴더에서 — 폴더를 훑어 이름이 맞는 것 중 가장 늦게 바뀐 것 하나."""
        parts = urlsplit(where)
        if parts.username or parts.password:
            raise SourceError(
                "smb 주소에는 계정을 입력하지 않습니다. auth.user와 auth.token_env를 "
                "사용하세요."
            )
        segments = [unquote(one) for one in parts.path.strip("/").split("/") if one]
        if not parts.hostname or len(segments) < 2:
            raise SourceError(f"smb://<서버>/<공유>/…/<파일> 형식이어야 합니다: {where}")
        folder, pattern = segments[:-1], segments[-1]
        if any(c in one for one in folder for c in "*?["):
            raise SourceError(
                f"폴더 이름에는 *를 사용할 수 없습니다. 파일 이름에만 사용합니다: {where}"
            )
        unc = "\\\\" + parts.hostname + "\\" + "\\".join(folder)
        files = self._smb or _SmbClient(parts.hostname, parts.port or 445, self.source)
        last = ""
        for attempt in range(max(1, self.source.retries)):
            try:
                name = self._steady(lambda: _newest(files.listdir(unc), pattern), where)
                return name, files.read(f"{unc}\\{name}")
            except SourceError:
                raise
            except Exception as failure:  # smbprotocol 은 여러 갈래의 예외를 던진다
                last = f"{type(failure).__name__}: {failure}"
            self._sleep(min(2**attempt, 10))
        raise SourceError(
            f"공유 폴더 읽기가 {self.source.retries}회 모두 실패했습니다: {last}"
        )

    def _from_sftp(self, where: str) -> tuple[str, bytes]:
        """SFTP 에서 — 폴더를 훑어 이름이 맞는 것 중 가장 늦게 바뀐 것 하나."""
        parts = urlsplit(where)
        if parts.username or parts.password:
            raise SourceError(
                "sftp 주소에는 계정을 입력하지 않습니다. auth.user와 auth.token_env를 "
                "사용하세요."
            )
        segments = [unquote(one) for one in parts.path.split("/") if one]
        if not parts.hostname or not segments:
            raise SourceError(f"sftp://<서버>/<폴더…>/<파일> 형식이어야 합니다: {where}")
        folder, pattern = "/" + "/".join(segments[:-1]), segments[-1]
        if any(c in folder for c in "*?["):
            raise SourceError(
                f"폴더 이름에는 *를 사용할 수 없습니다. 파일 이름에만 사용합니다: {where}"
            )
        files = self._sftp or _SftpClient(parts.hostname, parts.port or 22, self.source)
        name = self._steady(lambda: _newest(files.listdir(folder), pattern), where)
        return name, files.read(f"{folder.rstrip('/')}/{name}")

    def _format(self, name: str) -> str:
        if self.source.format != "auto":
            return self.source.format
        suffix = name.lower().rsplit(".", 1)[-1] if "." in name else ""
        if suffix in ("csv", "txt", "tsv"):
            return "csv"
        if suffix in ("xlsx", "xlsm"):
            return "xlsx"
        if suffix == "json":
            return "json"
        if suffix in ("parquet", "pq"):
            return "parquet"
        raise SourceError(
            f"파일 형식을 인식할 수 없습니다({name}). format을 csv, xlsx, json, parquet 중 "
            "하나로 지정하세요."
        )

    def _decode(self, raw: bytes) -> str:
        tries = (
            ("utf-8-sig", "utf-8", "cp949")
            if self.source.encoding == "auto"
            else (self.source.encoding,)
        )
        for one in tries:
            try:
                return raw.decode(one)
            except UnicodeDecodeError:
                continue
        raise SourceError(
            f"인코딩을 인식할 수 없습니다({', '.join(tries)}). encoding을 지정하세요."
        )

    def rows(self, limit: int | None = None) -> tuple[str, str, list[dict[str, Any]]]:
        """(파일 이름, sha256, 행들) — 행은 머리글 → 값(JSON 은 항목 그대로). `limit` 은
        Parquet 만 앞에서 멈춘다(나머지 형식은 파일을 통째로 편다)."""
        name, raw = self._resolve()
        digest = hashlib.sha256(raw).hexdigest()
        if self._format(name) == "parquet":
            return name, digest, list(parquet.rows(raw, limit=limit))
        return self._parsed(name, digest, raw)

    def _parsed(
        self, name: str, digest: str, raw: bytes
    ) -> tuple[str, str, list[dict[str, Any]]]:
        """읽은 파일 → 행들(CSV · xlsx · JSON — 통째로)."""
        kind = self._format(name)
        skip = max(self.source.header_row - 1, 0)
        if kind == "csv":
            lines = io.StringIO(self._decode(raw), newline="")
            for _ in range(skip):
                lines.readline()
            delimiter = "\t" if name.lower().endswith(".tsv") else self.source.delimiter
            reader = csv.DictReader(lines, delimiter=delimiter)
            return (
                name,
                digest,
                [
                    {str(k).strip(): v for k, v in row.items() if k is not None}
                    for row in reader
                ],
            )
        if kind == "xlsx":
            from openpyxl import load_workbook

            book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            sheet = book[self.source.sheet] if self.source.sheet else book.worksheets[0]
            values = list(sheet.iter_rows(values_only=True))[skip:]
            if not values:
                return name, digest, []
            header = [str(one).strip() if one is not None else "" for one in values[0]]
            out = [
                {
                    header[i]: _cell(cell)
                    for i, cell in enumerate(row)
                    if i < len(header) and header[i]
                }
                for row in values[1:]
                if any(cell not in (None, "") for cell in row)
            ]
            return name, digest, out
        if kind == "json":
            body = json.loads(self._decode(raw))
            items = value_at(body, self.source.rows_path) if self.source.rows_path else body
            if not isinstance(items, list):
                raise SourceError(
                    f"JSON의 행 위치({self.source.rows_path or '문서'})가 목록이 아닙니다."
                )
            return name, digest, items
        raise SourceError(f"지원하지 않는 형식입니다: {kind}")

    def _steady(
        self,
        look: Callable[[], tuple[Any, ...] | None],
        where: str,
        *,
        same_clock: bool = False,
    ) -> str:
        """가장 늦게 바뀐 파일의 이름 — **`SETTLE_SECONDS` 동안 그대로일 때**(바뀐 때 · 크기).
        `look()` 은 그 파일의 (이름, 바뀐 때[, 크기]), 없으면 None. 공유 폴더로 복사한 파일은
        바뀐 때를 원본 그대로 두기도 해서 크기도 견준다."""
        seen = look()
        if seen is None:
            raise SourceError(f"파일이 없습니다: {where}")
        if same_clock and time.time() - float(seen[1]) >= SETTLE_SECONDS:
            return str(seen[0])
        waited = 0.0
        while True:
            self._sleep(SETTLE_SECONDS)
            waited += SETTLE_SECONDS
            again = look()
            if again is None:
                raise SourceError(f"파일이 없습니다: {where}")
            if tuple(again) == tuple(seen):
                return str(again[0])
            if waited >= SETTLE_LIMIT:
                raise SourceError(
                    f"파일({again[0]})이 {int(waited)}초 동안 계속 바뀌어 읽지 않았습니다. "
                    "원천의 내보내기가 아직 쓰는 중일 수 있습니다. 끝난 후 다시 실행하세요."
                )
            seen = again

    def _columns(self, rows: Sequence[Any]) -> Mapping[str, str]:
        """`columns: "*"` 면 **모든 행의 칸을 모은다**(처음 본 차례로). 첫 행만 보면 JSON 의
        뒤 행에만 있는 칸이 빠졌다(2026-12-13 점검). 어느 행에서든 목록 · 객체인 칸은 뺀다."""
        if self.source.columns != "*":
            assert isinstance(self.source.columns, Mapping)
            return self.source.columns
        seen: dict[str, None] = {}
        nested: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key, value in row.items():
                if isinstance(value, (dict, list)):
                    nested.add(str(key))
                else:
                    seen.setdefault(str(key), None)
        return {key: key for key in seen if key not in nested}

    def _records(self, row: Any, columns: Mapping[str, str]) -> list[SourceRecord]:
        source = self.source
        return records_of(
            row,
            key=source.key,
            columns=columns,
            deleted=source.deleted,
            updated_at=source.updated_at,
            explode=source.explode,
            cell=_cell,
        )

    # --- 약속 ----------------------------------------------------------------------------

    def fetch(self, since: str | None, *, limit: int | None = None) -> Fetched:
        """늘 전량이다 — `since` 는 보지 않는다(파일에는 「그 뒤로 바뀐 것」 이 없다). `limit`
        이면 앞 그만큼만(시험용 — `complete=False`)."""
        check_shape(self.source.key, self.source.explode)
        name, raw = self._resolve()
        if self._format(name) == "parquet":
            return self._fetch_parquet(raw, limit)
        _name, digest, rows = self._parsed(name, hashlib.sha256(raw).hexdigest(), raw)
        columns = self._columns(rows)
        if limit and len(rows) > limit:
            records = [one for row in rows[:limit] for one in self._records(row, columns)]
            return Fetched(records=records, complete=False)
        records = [one for row in rows for one in self._records(row, columns)]
        return Fetched(
            records=records, watermark=f"sha256:{digest[:16]}", complete=True, full=True
        )

    def _fetch_parquet(self, raw: bytes, limit: int | None) -> Fetched:
        """흘려 읽어 `Records` 에 — 넘치면 디스크로(실행의 작업 폴더)."""
        digest = hashlib.sha256(raw).hexdigest()
        records = Records()
        columns: Mapping[str, str] | None = None
        for seen, row in enumerate(parquet.rows(raw, limit=limit + 1 if limit else None)):
            if limit and seen >= limit:
                return Fetched(records=records, complete=False)
            if columns is None:
                columns = self._columns([row])  # Parquet 은 칸이 스키마로 같다
            records.extend(self._records(row, columns))
        return Fetched(
            records=records, watermark=f"sha256:{digest[:16]}", complete=True, full=True
        )

    def probe(self) -> str:
        name, raw = self._resolve()
        if self._format(name) == "parquet":
            digest = hashlib.sha256(raw).hexdigest()
            heads = parquet.columns(raw)[:8]
            return (
                f"{name} · {parquet.count(raw)}행 · sha256 {digest[:12]} · 열 "
                f"{', '.join(heads)}"
            )
        name, digest, rows = self._parsed(name, hashlib.sha256(raw).hexdigest(), raw)
        heads = list(rows[0])[:8] if rows and isinstance(rows[0], dict) else []
        return f"{name} · {len(rows)}행 · sha256 {digest[:12]} · 열 {', '.join(heads)}"

    def discover(self) -> dict[str, Any]:
        name, raw = self._resolve()
        if self._format(name) == "parquet":
            digest = hashlib.sha256(raw).hexdigest()
            sample = list(parquet.rows(raw, limit=200))
            return {
                "file": name,
                "sha256": digest[:16],
                "rows": parquet.count(raw),
                **suggest(sample),
            }
        name, digest, rows = self._parsed(name, hashlib.sha256(raw).hexdigest(), raw)
        return {"file": name, "sha256": digest[:16], "rows": len(rows), **suggest(rows)}


def _newest(listing: Sequence[tuple[Any, ...]], pattern: str) -> tuple[Any, ...] | None:
    """폴더 목록에서 이름이 맞는 것 중 가장 늦게 바뀐 것 — 없으면 None."""
    found = [
        one for one in listing if fnmatch.fnmatchcase(str(one[0]).lower(), pattern.lower())
    ]
    return max(found, key=lambda one: one[1]) if found else None
