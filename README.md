# datarelay — 데이터 중계

**레거시 시스템(PLM · MES …)의 데이터를 매일 받아, 정해 둔 규칙(레시피)으로 Standard Platform
온톨로지 모양으로 바꿔, 맞는 데이터허브에 넣는다. 그리고 그 연결을 한눈에 보여 준다.**

    PLM (정본) ──┐                              ┌─▶ 자주검증 Datahub (SP) ──▶ 다른 SP 플랫폼들
                 ├─▶ datarelay ── sp-bundle/1 ──┤
    MES (정본) ──┘                              └─▶ 제조 데이터허브 (SP)

- **정본이 아니다** — 정본은 PLM · MES 다. **다른 플랫폼에 뿌리지 않는다** — 그것은 허브가 한다.
  **기준정보를 만들지 않는다** — SP 의 대표 플랫폼이 뿌린다.
- AI 는 매번 데이터를 가공하지 않는다. **AI 는 레시피를 짓고(MCP), 사람이 켜고, 규칙이 매일 돈다.**
  규칙이 못 푼 줄만 사내 LLM(GLM)이 본다.

결정과 그 까닭은 [ADR 0001](docs/adr/0001-허브-앞단의-중계-플랫폼.md), 순서와 남은 일은
[개발 계획](docs/개발계획.md).

## 구성

| 경로 | 내용 |
| --- | --- |
| `backend/relay_core/` | **엔진** — 어댑터 · 미러 · 변환 · 출력 비교. DB 도 웹도 모른다 |
| `backend/app/` | StandardPlatform 틀(v0.4.72 포크) — 로그인 · 권한 · 감사 · 알림 · 작업 워커 · 서버 상태 |
| `frontend/` | 화면 — React 19 · Vite · Tailwind 4 · shadcn. 첫 화면은 연결 지도(3단계) |
| `vendor/sp_pipeline/` | SP 정제 도구(`sp_pipeline.py` · `sp_table.py` · `sp_work.py`)의 **판을 고정한 사본**(판은 `VERSION`) — 고치지 않는다 |
| `scripts/sync_sp_pipeline.sh` | 그 사본을 SP 태그에서 다시 가져온다(`--check` 는 해시 대조) |
| `docs/adr/` | 이 저장소의 결정 |
| `docs/sp/` | 틀의 문서 · ADR(v0.4.72 시점) — **틀에서 온 코드 주석의 ADR 번호는 여기 것이다** |

## 포트

| | 운영 / 개발 / MCP | Vite |
| --- | --- | --- |
| datarelay | **8080 / 8081 / 8082** | 5250 |

옆 플랫폼: MatNexus 8010 · TestScope 8020 · CrossAXTF 8030 · StandardPlatform 8040 · CompCore 8060 ·
SimEngBay 8070.

## 개발 환경

준비물: Python 3.12 · Node 20 · PostgreSQL 16. (틀과 달리 pgvector · Ollama 는 필요 없다.)

```bash
cd backend
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt

# DB 두 개 — 이름은 APP_SLUG(datarelay) 그대로. 시험용(_test)까지.
createdb datarelay && createdb datarelay_test

# .env — BOM 없이 UTF-8. 최소: APP_ENV=development · DATABASE_URL · APP_SLUG=datarelay
cp .env.example .env

.venv/bin/alembic upgrade head
.venv/bin/python scripts/seed_install.py --email admin --name 관리자
.venv/bin/python run.py                  # 8081 (개발) — 작업 워커를 자식으로 함께 띄운다
```

```bash
cd frontend
npm ci
npm run dev                              # 5250 — /api 를 8081 로 넘긴다
```

## 검증 — 고칠 때마다

```bash
cd backend
.venv/bin/ruff format . && .venv/bin/ruff check .
.venv/bin/mypy                           # strict — app · relay_core · tests
.venv/bin/python -m pytest
.venv/bin/alembic check                  # 모델과 마이그레이션이 같은가

cd ../frontend
npm run lint && npm test && npm run build

cd ..
backend/.venv/bin/python devtools/e2e/run.py --no-build   # 진짜 브라우저로 화면을 끝까지
```

밀기 전에는 `scripts/before_push.sh` 하나로 위의 것을 CI 와 같은 조건에서 모두 돌린다.

API 스키마가 바뀌면: `backend/scripts/export_openapi.py` → `frontend` 에서 `npm run api:types`.

## relay 명령 · MCP

```bash
cd backend
.venv/bin/python -m relay_core.cli check  <정의.json>   # 이 서버에서 원천 · 대상에 닿나(아무것도 안 바꿈)
.venv/bin/python -m relay_core.cli run    <정의.json>   # 받기 → 변환 → 비교 → 대상에 미리보기
.venv/bin/python -m relay_core.cli apply  <정의.json>   # 대기 중인 계획 적용
.venv/bin/python -m relay_core.cli status <정의.json>
.venv/bin/python -m relay_core.cli reconcile <정의.json> [--plan]   # 대상과 대조 · 보정 계획(미리보기)
.venv/bin/python -m relay_core.cli trace <정의.json> --type T --key K   # 값의 출처(원천 행 · 규칙 · 대조)
```

화면의 [즉시 실행], [적용], [대조]와 타이머가 같은 함수를 작업으로 부른다. **대조**는 대상 SP에 지금 있는 것을
기준 출력(지난번 적용된 출력)과 비교한다. 객체는 누락, 사용 중지, 값 불일치, 대상에만 존재로, 관계는 누락, 값
불일치, 대상에만 존재로 센다(관계는 대상이 코어 API로 기간 전체를 줄 때, SP v0.4.78 이상). 타이머가 정의의
`reconcile`(요일, 며칠마다, 시각. 없으면 `RELAY_RECONCILE_DAYS`(기본 7)일마다 `RELAY_RECONCILE_AT`(03:00))대로 같은
파이프라인의 실행, 적용이 끝난 뒤에 넣고, 불일치가 있으면 홈의 '확인 필요'에 표시된다. 대상 목록은 커서로 2,000개씩
흘려 읽는다. 정의는 `RELAY_PIPELINES_DIR`(운영 `<DATA_DIR>/relay/pipelines`)에 두고, 인증 정보는 정의에 적지 않고
`token_env`의 환경 변수로 준다.

**전송 보류** — 레시피가 변환하지 못한 값, 같은 식별자인데 행마다 다른 값, 대상이 거부한 행은 그것만 빼고 나머지를
보낸다. 뺀 것은 대상의 기존 값을 그대로 두고, 파이프라인 상세의 [전송 보류]에 사유와 건수를 표시한다. 원인이 풀리면
다음 실행이 스스로 보낸다. 타이머가 넣은 실행, 대조가 실패하면 다음 날을 기다리지 않고 다시 실행한다(**자동 재시도**,
`RELAY_RETRY_MINUTES` 기본 10, 30, 60분). 다른 파이프라인이 보낼 객체를 가리켜 빠진 행은, 그 파이프라인의 계획이
적용되면 타이머가 한 번 더 실행해 보낸다(**후속 실행**, `RELAY_FOLLOW_MAX`).

**알림** — 실행 실패, 적용 대기, 전송 보류, 대상 불일치는 상태가 바뀔 때 한 번 알린다. 받는 사람은 파이프라인마다
지정한 **담당자**이고, 지정하지 않았으면 시스템 관리자 전원이다. 타이머나 작업 워커가 멈춘 것은 서로가 확인해 알리고,
둘 다 멈추면 `GET /api/relay/health`(503)를 사내 모니터링이 본다([운영 문서](deploy/README_OPERATOR.md)).

**MCP(8082)** — `mcp_server/`(별도 venv). AI(Claude Desktop)가 사용자의 PAT 로 붙어 **원천을 탐색하고**
(어댑터: REST, OData, 파일(CSV, Excel, JSON, Parquet. 서버 폴더, 공유 폴더 `smb://`, SFTP, URL), XML/SOAP, Kafka
토픽(구독), 푸시 원천(JSON, Parquet). 원천은 API, 파일, 토픽으로만 수신하고 DB에 직접 연결하지 않는다), 파이프라인 정의와
레시피를 **작성하고 테스트**한다. API 명세(OpenAPI, `$metadata`, WSDL)를 분석하고(`source_spec`) 주소, 원천 이름, 대상
타입만으로 정의, 레시피 초안과 테스트를 한 번에 만든다(`pipeline_scaffold`). 사람은 인증 정보(토큰, 비밀번호)를 화면
[중계] › [인증 정보]에서 입력하고, 사용, 적용을 화면에서 한다. 연결 방법은 화면 [내 정보] › [AI 도구 연결].

정의는 두 곳에 있을 수 있다. `RELAY_PIPELINES_DIR`의 파일, 그리고 DB의 **정의 버전**(MCP가 작성한 것)이다. 같은
slug면 사용 중인 버전이 우선한다. AI 요청이 닿을 수 있는 곳은 `RELAY_SOURCE_HOSTS`(주소) · `RELAY_FILE_ROOTS`(파일
폴더, 운영 `<DATA_DIR>/relay/drop`)로 막는다.

## SP 정제 도구의 버전 올리기

```bash
scripts/sync_sp_pipeline.sh v0.4.80      # SP 저장소(../StandardPlatform)의 그 태그에서
scripts/sync_sp_pipeline.sh --check      # 사본이 VERSION 의 해시와 같은가
```

사본은 고치지 않는다. 고칠 것은 SP 에서 고친다 — 거기서 백엔드 시험이 실제 API 와 함께 도구를
지킨다(ADR 0001 §5).

## 개발 규칙

[AGENTS.md](AGENTS.md) 가 정본이다 — 틀의 규칙을 이 저장소에 맞게 다듬은 것이다. 화면과 서버의 문구는
[docs/용어.md](docs/용어.md)를 따른다. 설치와 운영은 [deploy/README_OPERATOR.md](deploy/README_OPERATOR.md)가, 설계의
까닭과 남은 일은 [docs/개발계획.md](docs/개발계획.md)와 [docs/adr/](docs/adr/)가 말한다.
