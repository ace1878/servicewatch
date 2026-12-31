# ServiceWatch

A web service and API monitoring platform for tracking availability, response times, and incidents.

## 현재 개발 상태

v1.0.0을 향한 초기 개발 단계입니다. FastAPI에서 생존 상태 API와 개발·테스트용 관리자 모니터링 API를 제공합니다. 생존 상태 API는 프로세스가 HTTP 요청에 응답할 수 있는지만 확인합니다. FastAPI에서 반복 검사를 명시적으로 켤 수 있습니다. 기본값은 꺼짐입니다.

## 설치

Python 3.14 계열에서 개발합니다. 버그 수정 지원을 받는 버전이고, 이 프로젝트는 Windows의 Python 3.14.7에서 검증했습니다. [Python 버전별 지원 상태](https://devguide.python.org/versions/)

저장소 최상위 폴더에서 PowerShell 또는 CMD로 실행합니다. 가상환경을 활성화하지 않아도 아래 명령은 프로젝트 전용 Python을 사용합니다.

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -c constraints.txt -e ".[test]"
.\.venv\Scripts\python.exe -m pip check
```

`pyproject.toml`은 실행용 FastAPI 0.165.0·Uvicorn 0.55.0·pydantic-settings 2.16.3과 테스트용 pytest 9.2.0·httpx2 2.16.2를 구분합니다. httpx2는 FastAPI TestClient에서 사용합니다. 빌드 백엔드는 setuptools 84.2.1입니다. `constraints.txt`는 Windows의 Python 3.14에서 확인한 전이 의존성 버전을 고정합니다. 서버만 실행할 때는 설치 명령의 `".[test]"`를 `.`으로 바꿉니다.

위 설치 명령으로 데이터베이스 의존성도 함께 설치합니다. SQLAlchemy는 데이터 모델과 쿼리, Alembic은 스키마 마이그레이션, psycopg는 PostgreSQL 연결에 사용할 예정입니다. `psycopg[binary]`는 Windows용 바이너리를 함께 설치합니다.

## 환경 설정

| 환경 변수 | 기본값 | 허용값 |
| --- | --- | --- |
| `SERVICEWATCH_ENV` | `development` | `development`, `test`, `production` |
| `SERVICEWATCH_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `SERVICEWATCH_DATABASE_URL` | `None` | 호스트와 데이터베이스 이름이 있는 PostgreSQL URL |
| `SERVICEWATCH_ADMIN_TOKEN` | 미설정 | 관리자 전용 비밀값. 미설정 시 접근 거부 |
| `SERVICEWATCH_MONITORING_ENABLED` | `false` | 지정한 단일 프로세스에서만 `true`로 설정 |
| `SERVICEWATCH_MONITORING_POLL_SECONDS` | `5` | 한 묶음 처리 후 대기할 초, 1~300 사이의 유한한 수 |

FastAPI는 시작할 때 설정을 검증합니다. 우선순위는 **운영체제 환경 변수 → `.env` → 기본값**입니다. `.env`는 서버를 실행한 현재 디렉터리에서만 찾으므로 아래 명령은 저장소 루트에서 실행합니다.

로컬 파일을 쓰려면 환경에 맞는 명령으로 [.env.example](.env.example)을 복사하세요. 기존 `.env`는 보존됩니다.

```powershell
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
```

```bat
if not exist .env copy .env.example .env
```

현재 PowerShell 세션에서 환경 변수를 지정하는 예입니다.

```powershell
$env:SERVICEWATCH_ENV = 'production'
$env:SERVICEWATCH_LOG_LEVEL = 'WARNING'
```

Windows CMD에서는 다음과 같이 지정합니다.

```bat
set "SERVICEWATCH_ENV=production"
set "SERVICEWATCH_LOG_LEVEL=WARNING"
```

설정값은 표의 철자와 대소문자를 그대로 사용합니다. 빈 문자열이나 허용되지 않은 값이 우선 적용되는 입력에 있으면 검증 오류를 출력하고 서버 시작이 실패합니다. 설정을 바꾼 뒤에는 서버를 다시 시작합니다. `SERVICEWATCH_LOG_LEVEL`은 `servicewatch` 애플리케이션 로거에 적용됩니다. 기본값은 `INFO`이고 위 표의 다섯 수준을 지원합니다. 예를 들어 위 명령처럼 `WARNING`을 지정하면 시작·종료의 `INFO` 로그는 표시되지 않습니다. Uvicorn의 서버·접근 로그는 Uvicorn의 자체 설정을 따릅니다.

애플리케이션 로그는 표준 오류로 출력되며 UTC 시각, 수준, 로거 이름, 메시지를 담습니다.

```text
2026-12-02T09:15:00Z INFO servicewatch Application started (env=development)
2026-12-02T09:15:10Z INFO servicewatch Application stopped
```

### 데이터베이스 URL

`SERVICEWATCH_DATABASE_URL`은 선택 사항이며 미설정 시 기본값은 `None`입니다. 호스트와 데이터베이스 이름이 있는 `postgresql://`, `postgresql+psycopg://`, `postgresql+asyncpg://` URL을 사용할 수 있습니다. 포트를 명시하면 1~65535 범위를 사용하세요. 빈 값이나 잘못된 값은 우선순위가 낮은 설정으로 대체되지 않고 서버 시작이 실패합니다.

PowerShell에서 가상의 인증정보를 사용하는 예입니다. 로컬 `.env`에도 같은 변수 이름을 사용할 수 있으며, `.env.example`의 예시는 기본값 동작을 보존하도록 주석 처리되어 있습니다.

```powershell
$env:SERVICEWATCH_DATABASE_URL = 'postgresql://demo_user:demo_password@db.example.invalid:5432/servicewatch'
```

인증정보에 `@`, `#` 같은 예약 문자가 있으면 percent-encoding을 사용하세요. 실제 인증정보는 Git에 커밋하지 마세요.

`backend.app.database.create_database_engine(settings)`는 `postgresql://`과 `postgresql+psycopg://`를 비동기 psycopg 엔진으로 구성합니다. `postgresql+asyncpg://`는 설정 검증을 통과할 수 있지만 엔진 생성 단계에서는 지원하지 않습니다. URL의 호스트 위치에 여러 호스트를 직접 나열하거나 엔진 플러그인 옵션을 지정하는 형식도 지원하지 않습니다.

설치 명령은 SQLAlchemy의 `asyncio` extra와 동기 코드 및 비동기 코드 사이를 연결하는 `greenlet`을 함께 설치합니다. FastAPI는 시작 시 URL이 설정된 경우에만 엔진과 세션 팩토리를 만들고, 종료 시 엔진을 정리합니다. 첫 DB 요청 전까지는 연결하지 않습니다. 워커가 꺼져 있으면 URL 미설정 상태에서도 `/health/live`는 기존대로 응답하며, DB 세션이 필요한 요청은 HTTP 503을 반환합니다.

라우트의 매개변수에 `session: DatabaseSession`을 선언하면 요청마다 독립적인 세션을 받습니다. 세션은 응답을 보내기 전에 닫히고, 열린 트랜잭션은 롤백됩니다. 의존성은 자동으로 커밋하지 않습니다. 쓰기 작업은 `async with session.begin():` 안에서 실행하거나 호출 코드에서 `await session.commit()`과 필요한 롤백을 명시합니다.

### ORM과 마이그레이션

`backend/app/models.py`의 `Base.metadata`를 모델과 Alembic이 공유합니다. CHECK 제약조건에는 짧은 이름을 지정하면 공통 규칙이 테이블 이름을 앞에 붙입니다. `alembic.ini`는 `migrations/`를 사용합니다.

초기 리비전 `0001`은 애플리케이션 테이블이 없는 기준점입니다. `0002`에서 대상·검사·장애 테이블을 만들고 `0003`에서 URL 버전 이력을 추가합니다. `alembic_version`이 적용 리비전을 기록합니다.

- `monitors`는 대상 URL과 검사 설정, 현재 상태를 저장합니다. 관리 상태는 `active`, `paused`, `archived`이고 서비스 판정은 `unknown`, `up`, `down`입니다. 초기값은 `active`와 `unknown`입니다. 기본 검사 주기 60초와 최소 30초는 초기 제안값이며, 변경 시 기본값과 제약을 마이그레이션으로 조정합니다.
- `check_results`는 검사 당시 URL·버전·설정 세대와 예정·시작·완료 시각을 기록합니다. 결과는 `success`(헤더를 받은 2xx), `failure`, `blocked`, `missed`로 구분합니다. 실패 코드는 `http_status`, `dns_error`, `connection_error`, `tls_error`, `timeout`, `header_limit`입니다. 응답 시간은 검사 시작부터 전체 응답 헤더 수신까지의 시간입니다. 2xx 성공과 HTTP 비성공 응답은 상태 코드·응답 시간·전체 경과 시간·시작 시각을 기록합니다. DNS·연결·TLS 오류의 HTTP 상태 코드와 응답 시간은 NULL이어야 합니다. 타임아웃과 헤더 제한 오류는 응답 시간을 NULL로 두고, 상태 정보를 일부 확인했다면 유효한 HTTP 상태 코드(100~599)를 기록할 수 있습니다. 모든 실패에는 시작 시각과 전체 경과 시간이 필요합니다. 차단과 누락에는 HTTP 상태 코드와 응답 시간이 없으며, 이미 시작한 검사가 누락된 경우 기존 시작 시각을 보존할 수 있습니다. 집계에는 `success` 또는 `failure`이면서 제외 사유가 NULL인 행만 사용합니다. 기록자는 중지·보관·URL 변경·설정 세대 변경으로 무효화된 결과의 제외 사유를 남겨야 합니다.
- `incidents`는 발생 당시 URL·시각·원인과 종료 시각·사유를 독립적으로 보관합니다. 종료 시각이 NULL이면 열린 장애이며, PostgreSQL 부분 고유 인덱스가 대상당 최대 한 건을 보장합니다. 종료 사유는 `recovered`, `monitor_archived`, `url_changed`입니다. 검사 결과를 정리해도 장애 이력은 유지됩니다.

- `monitor_url_versions`는 대상별 URL 이력입니다. 기본키는 `(monitor_id, version)`입니다. 현재 대상과 과거 검사·장애가 주소까지 일치하는 버전을 참조하도록 `(monitor_id, version, url)`에도 UNIQUE를 둡니다. 같은 URL은 다른 버전에서 다시 쓸 수 있습니다. DB 트리거가 버전 이력의 UPDATE·DELETE·TRUNCATE를 거부합니다. 정리 정책은 별도 마이그레이션에서 다룹니다.

한 대상에 검사와 장애 이력이 각각 여러 건 연결됩니다. 이력이 연결된 대상은 외래키로 직접 삭제를 제한합니다. 보관 후에는 복원하거나 영구 삭제할 수 없습니다. 시간은 UTC 기준의 시간대 포함 값으로 전달합니다. PostgreSQL `timestamptz`는 절대 시점을 보존하며 표시 오프셋은 세션 시간대에 따라 달라질 수 있습니다. `updated_at`은 SQLAlchemy UPDATE에서 갱신되며 직접 SQL 작성자는 값을 명시해야 합니다.

URL 버전은 대상 주소의 버전을, 설정 세대는 검사 유효 범위를 구분합니다. `(monitor_id, config_generation, scheduled_at)`은 동일 예약의 중복 결과를 막습니다. 활성 대상 등록 수 제한과 보존 배치는 후속 범위입니다. 진단 로그에 URL·인증정보·응답 본문·전체 헤더를 남기지 마세요.

| 인덱스 키 | 목적 |
| --- | --- |
| 활성 대상 `next_check_at, id` | 예약 시각 탐색 및 동일 시각 정렬 |
| 검사 `monitor_id, completed_at, id` / `completed_at, id` | 대상별 기간 조회 / 보존 기간 정리 |
| 장애 `monitor_id, opened_at, id` / 종료 장애 `closed_at, id` | 대상별 기간 조회 / 종료 시각 기준 정리 |
| 열린 장애 `monitor_id` 고유 인덱스 | 열린 장애 조회 및 중복 방지 |
| 기본키 및 검사 예약 고유 키 | 행 식별 및 중복 결과 방지 |

### 저장소와 대상 서비스

`MonitorService`는 대상 생성·조회·목록과 URL 변경을 담당합니다. 호출자가 승인한 주소와 같은 트랜잭션의 `AsyncSession`을 넘깁니다. 저장소는 조회·저장·잠금과 flush를 수행합니다. 호출자가 커밋과 롤백을 책임지므로 예외는 `session.begin()` 밖에서 처리하세요.

```python
from backend.app.services.monitors import MonitorService

async with session.begin():
    monitor = await MonitorService(session).create("Status", approved_url)

async with session.begin():
    changed = await MonitorService(session).change_url(monitor.id, new_approved_url)
```

- `MonitorRepository`는 대상과 첫 URL 버전을 함께 저장합니다. 현재 주소 참조는 커밋 시 검사합니다. ID로는 보관 대상도 조회하며, ID 오름차순 목록은 `include_archived=True`일 때만 보관 대상을 포함합니다. 버전 이력은 번호 오름차순입니다.
- `CheckResultRepository`는 검사 결과를 저장하고 ID·예약 키로 조회합니다. 중복은 DB 오류로 전달합니다. 차단·누락·집계 제외 결과도 조회되며 저장만으로 대상 판정이 바뀌지 않습니다.
- `IncidentRepository`는 장애를 저장하고 ID·열린 장애를 조회하며 열린 장애만 한 번 종료합니다. 장애 쓰기 전 대상 행부터 잠급니다.
- 두 이력의 `list_for_monitor`는 대상별로 URL 버전과 시간대가 지정된 기간 `[start, end)`을 선택할 수 있습니다. 검사 완료 시각과 장애 시작 시각을 각각 기준으로 최신순, 동률이면 ID 내림차순입니다. 기간과 겹치는 장애 구간 집계는 지원하지 않습니다. 모든 목록은 기본 50건, 최대 100건이며 offset은 0부터입니다.

URL 변경은 대상 행을 잠근 뒤 최신 상태를 읽습니다. 보관 대상은 거부하고 동일 문자열이면 그대로 반환합니다. 실제 변경 시 현재 번호와 저장된 최대 번호 중 큰 값에 1을 더해 새 버전을 추가합니다. 설정 세대는 별도로 1 증가합니다. 판정은 `unknown`, 연속 횟수는 0, 최근 유효 검사 시각은 NULL로 초기화합니다. 관리 상태는 유지하며 다음 예약은 활성 대상이면 변경 시각, 중지 대상이면 NULL입니다. 같은 UTC 시각에 열린 장애를 `url_changed`로 종료하고 복구 알림은 보내지 않습니다. 과거 URL·검사·종료 장애는 보존합니다.

### 예약 검사의 목적지 승인

등록과 URL 변경은 검사 권한을 부여하지 않습니다. `0005`의 `destination_approvals`는 대상 ID와 URL 버전별로 한 행을 두며 저장된 URL까지 일치해야 이력 테이블을 참조할 수 있습니다. A → B → A도 새 버전에 별도 승인이 필요합니다. 기존 대상도 승인 없이 시작합니다.

관리자 인증과 권한 검사를 마친 신뢰할 수 있는 내부 코드에서 검토한 대상 ID와 버전을 지정합니다. 아래 두 트랜잭션은 서로 다른 시점의 독립 작업입니다. 오류는 트랜잭션 밖에서 처리하세요.

```python
from backend.app.services.approvals import ApprovalService

async with sessions.begin() as session:
    changed = await ApprovalService(session).approve(monitor_id, url_version)

# 나중에 철회할 때
async with sessions.begin() as session:
    changed = await ApprovalService(session).revoke(monitor_id, url_version)
```

- 현재 활성 버전만 승인합니다. URL 구문과 IP 리터럴 정책을 확인하며 승인 시 DNS 조회는 없습니다. 실제 DNS 대상 검사는 매번 전체 응답을 검증합니다. 없는 대상과 이전 버전의 변경 요청은 거부합니다. 중지·보관 중에는 승인 조회가 거부되지만 철회할 수 있습니다. 같은 버전을 재개하면 철회하지 않은 승인은 다시 유효합니다.
- 실제 변경 시에만 `True`를 반환합니다. 중복 승인·철회 및 미승인 대상의 철회는 시각을 바꾸지 않고 `False`를 반환합니다. 재승인은 승인 시각을 갱신하고 철회 시각을 지웁니다. 두 시각은 시간대가 포함된 값이며 전체 감사 이력은 보관하지 않습니다.
- 승인 변경과 URL 변경, 결과 기록은 같은 대상 행부터 잠급니다. 기본 READ COMMITTED에서 먼저 잠금을 획득한 작업의 커밋 이후 다음 작업이 최신 상태를 확인합니다. 최초 승인 전에 철회되면 송신하지 않습니다. 이미 허용된 통신은 계속될 수 있습니다. 결과 반영 전에 철회가 확인되면 현재 유효한 검사를 `blocked`로 기록하고 감지 상태와 장애를 유지합니다. 기록이 먼저 완료되면 이후 철회로 해당 결과를 취소하지 않습니다. 두 조회 사이 같은 버전이 철회 후 재승인되면 결과가 적용될 수 있습니다. 연속 승인 여부는 검증하지 않습니다.
- `alembic upgrade 0005` 후 `alembic check`로 확인합니다. `alembic downgrade 0004`는 **승인 테이블과 모든 승인 정보를 삭제**합니다. 대상·URL 이력·검사 결과·장애는 유지되며 재업그레이드 후 다시 승인해야 합니다.

### 리비전 적용과 복구

`0003`은 기존 세 테이블의 쓰기를 잠그고 현재 주소와 검사·장애 스냅샷에서 확인된 버전만 옮깁니다. 누락된 번호는 비워 두며, 이관한 행의 생성 시각은 이관 시각입니다. 같은 대상·버전에 다른 주소가 있거나 과거 버전이 현재보다 높으면 전체 이관을 중단합니다. **`downgrade 0002`는 기존 세 테이블과 데이터를 유지하지만 URL 버전 테이블에만 있던 이력과 생성 시각은 사라집니다.**

복합 인덱스를 고려해 URL 저장 한도를 **UTF-8 기준 2048바이트**로 정했습니다. PostgreSQL UTF8과 8 KiB 페이지 기준의 초기 정책입니다. `0004`는 버전 테이블 쓰기를 잠그고 기존 값을 검사합니다. 한도 초과 시 데이터 수정 없이 중단하며, 통과하면 DB에 길이 제약을 추가합니다. `downgrade 0003`은 이 제약만 제거하고 버전 데이터·외래키·보호 트리거를 유지합니다.

저장소 루트에서 `SERVICEWATCH_DATABASE_URL`을 마이그레이션 대상 PostgreSQL에 설정합니다. PowerShell이면 `$env:SERVICEWATCH_DATABASE_URL = $env:SERVICEWATCH_TEST_DATABASE_URL`처럼 이미 설정한 전용 테스트 URL을 사용할 수 있습니다. 일반 `postgresql://`과 `postgresql+psycopg://`을 지원합니다. Alembic은 앱의 URL 검증과 Windows Selector 루프를 사용합니다.

```powershell
.\.venv\Scripts\python.exe -m alembic heads
.\.venv\Scripts\python.exe -m alembic current
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic check
.\.venv\Scripts\python.exe -m alembic downgrade 0003
.\.venv\Scripts\python.exe -m alembic downgrade 0002
.\.venv\Scripts\python.exe -m alembic downgrade 0001
.\.venv\Scripts\python.exe -m alembic downgrade base
.\.venv\Scripts\python.exe -m alembic upgrade head --sql
.\.venv\Scripts\python.exe -m alembic downgrade 0004:0003 --sql
.\.venv\Scripts\python.exe -m alembic downgrade 0004:0002 --sql
.\.venv\Scripts\python.exe -m alembic downgrade 0004:base --sql
```

온라인 명령은 마이그레이션 대상 DB를 변경합니다. **`0002`를 다운그레이드하면 세 테이블과 그 데이터가 삭제됩니다.** 검증에는 아래 전용 PostgreSQL 테스트 환경을 사용하세요. `--sql`은 DB 연결 없이 SQL을 표준 출력에 쓰며, URL 검증은 온라인과 동일하게 먼저 수행합니다. 오프라인 downgrade는 `시작:종료` 리비전을 지정합니다.

## 서버 실행과 확인

Windows PowerShell 또는 CMD에서는 아래 명령으로 Uvicorn에 Selector 루프를 전달합니다. psycopg는 Windows 기본 Proactor 루프에서 비동기 연결을 지원하지 않습니다.

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.app.main:app --loop backend.app.main:create_server_loop --host 127.0.0.1 --port 8000
```

Linux에서는 기존 실행 방식인 `python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000`을 사용합니다.

다른 터미널에서 생존 상태 API를 호출합니다.

```powershell
curl.exe -i http://127.0.0.1:8000/health/live
```

응답은 HTTP 200, `Content-Type: application/json`, 본문 `{"status":"ok"}`입니다. OpenAPI 명세는 `http://127.0.0.1:8000/openapi.json`, 대화형 문서는 `http://127.0.0.1:8000/docs`에서 확인합니다. 서버 터미널에서 Ctrl+C를 누르면 종료됩니다.

## 모니터링 대시보드 (Day 29)

Node.js 26.x와 npm 11.x를 사용합니다(검증 환경 26.13.1, 11.20.0). 저장소 루트에서 `cd frontend`, `npm ci`, `npm run dev` 순으로 실행하고 표시된 로컬 주소를 엽니다. `npm run test`는 한 번만 실행하며, `npm run typecheck`는 엄격한 타입 검사, `npm run build`는 dist 빌드입니다.

- **Demo data**는 고정된 로컬 예시입니다. 이름과 URL 검색, 상태 필터, 모니터 선택, 최근 응답 시간과 검사·장애 이력을 제공합니다. 시각은 UTC(월-일 시:분:초)입니다. 그래프는 완료 시각 기준이며 누락·차단·제외 구간을 연결하지 않습니다. 표시 범위는 불러온 이력에 한정됩니다.
- 전체 수에는 보관된 항목도 포함합니다. 현재 버전 승인이 유효한 active 모니터만 up 또는 down으로 집계하며 나머지는 미확인/비활성으로 분류합니다. 필터는 집계를 바꾸지 않습니다. 마지막 유효 검사에 대응하는 응답 시간이 없으면 —로 표시합니다.
- `src/demo.ts`가 `src/domain.ts`의 Source 계약에 맞춰 모니터와 현재 버전 승인, 최신순 검사·장애 이력을 묶습니다. Day 30에 인증된 데이터 공급자로 교체할 경계입니다. 현재 API 호출, 토큰 저장, 관리 기능 및 공개 배포 설정은 없습니다.

## 프론트엔드 연동 기준 (Day 29–30)

- 공개 GET `/health/live`는 프로세스 응답만 확인합니다. GET `/health/ready`는 준비되면 200 `{"status":"ready"}`, 아니면 503 `{"status":"unavailable"}`입니다. DB 설정과 연결이 필수입니다. 조회 중 DNS를 피하려면 DB 호스트에 숫자 IP를 쓰거나 연결 옵션에 숫자 `hostaddr`를 지정하세요. 둘 다 없으면 503입니다.
- 준비 확인은 기존 풀에서 `SELECT 1`을 실행합니다. 연결 획득과 쿼리의 협력적 제한은 합계 2초이고 정리가 늦어지면 성공을 반환하지 않습니다. 워커를 켰다면 조회 전후에 반복 태스크가 실행 중이어야 합니다. 워커가 꺼져 있어도 DB가 정상이면 준비 상태입니다. 검사 진행 속도나 외부 대상 상태를 보장하지 않습니다.
- 아래 관리 API는 **development/test에서만** 사용합니다. 요청마다 `Authorization: Bearer <관리자 토큰>` 헤더 하나가 필요합니다. 브라우저 번들이나 영구 저장소에 토큰을 넣지 마세요. JSON 요청·응답의 정확한 타입과 선택 필드는 `/openapi.json`을 기준으로 합니다.
- 아래 GET 목록은 공통 페이지 형식이며 단건 조회·등록·설정·주소·관리 상태 변경은 `MonitorResponse`를 반환합니다. ID, 이름, URL, 주기, 관리 상태, 서비스 판정, URL 버전, 설정 세대, 성공·실패 횟수, 최근 유효 검사·다음 예약·등록·수정 시각을 포함합니다. `lifecycle`과 `status`를 구분하세요.
- 검사 이력은 `CheckResultResponse`의 결과, HTTP 코드, 응답·경과 시간(ms), 실패·제외 사유를 구분하세요. 장애 이력은 `IncidentResponse`의 시작·종료 시각, 원인과 종료 사유를 사용합니다. 미확정 값은 null입니다. 승인 GET/PUT은 `ApprovalState`입니다. 관리 오류는 `{"detail":"…"}` 형식이며 내부 오류 원문은 제공하지 않습니다. 허용하지 않는 메서드는 405입니다.

## 관리자 모니터링 API

**development와 test 전용입니다.** `production` 또는 신뢰할 수 있는 앱 설정이 없는 경우 기존과 같이 404로 차단합니다. 조회와 변경 모두 DB 접근 전에 단일 관리자 토큰을 검사합니다. `/health/live`와 문서 경로는 공개되며 운영 환경에서는 프록시에서 문서 접근도 제한하세요.

서버 시작 전 신뢰하는 로컬 PowerShell에서 32바이트(256비트)의 난수를 생성합니다. 토큰을 화면에 출력하지 마세요.

```powershell
$env:SERVICEWATCH_ADMIN_TOKEN = & .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
```

- 소문자 16진수 64자만 허용합니다. 서로 다른 문자가 12개 미만이거나 앞뒤 절반이 같으면 시작을 거부합니다. 형식 검사는 난수 품질을 증명하지 않습니다. 미설정 시 모든 관리 요청을 거부합니다.
- HTTPS 또는 신뢰하는 루프백에서만 사용하세요. 서버와 신뢰하는 관리 클라이언트에만 비밀 관리 도구로 전달하고 Git, URL, 브라우저 번들, 요청 본문, 쿠키, 명령줄 인자, 공개 파일에 넣지 마세요. 프록시는 중복 인증 헤더를 거부하고 인증 헤더·쿼리·본문과 민감한 응답을 접근 기록과 추적에서 제외해야 합니다.
- 공유 토큰 하나로 모든 관리 기능을 허용합니다. 개인별 감사·역할 분리가 없습니다. 교체 시 새 난수를 안전하게 배포하고 모든 서버를 재시작한 뒤 이전 값을 폐기합니다. 기존 프로세스는 종료 전까지 이전 값을 인정합니다.

| GET 경로 | 조회 기준과 정렬 |
| --- | --- |
| `/api/v1/monitors` | ID 오름차순. 기본 active·paused, `include_archived=true`로 보관 대상도 포함 |
| `/api/v1/monitors/{monitor_id}` | 보관 대상 포함 단건 |
| `/api/v1/monitors/{monitor_id}/url-versions` | 버전 번호 오름차순. 누락된 번호가 있을 수 있음 |
| `/api/v1/monitors/{monitor_id}/check-results` | 완료 시각, ID 내림차순. 차단·누락·집계 제외 결과 포함 |
| `/api/v1/monitors/{monitor_id}/incidents` | 발생 시각, ID 내림차순. 열린 장애와 종료 장애 모두 포함 |

목록은 `{"items":[],"limit":50,"offset":0}` 형태입니다. limit은 1~100, offset은 0~9223372036854775807입니다. 범위를 벗어난 페이지나 일치하는 기록이 없는 경우 200과 빈 배열을 반환합니다. 동시 삽입 시 페이지 사이에 중복·누락이 생길 수 있습니다. ID는 JSON 정수이며 양의 signed bigint 범위입니다. JavaScript Number에서 큰 ID의 정밀도가 손실될 수 있어 프론트엔드 연동 전에 표현 방식을 재검토합니다.

검사·장애 이력은 기본적으로 모든 URL 버전을 포함합니다. 선택 필터는 `url_version`(1~2147483647), `start`, `end`입니다. 시간대를 명시한 ISO 8601 시각으로 시작 포함·종료 제외 `[start, end)`를 조회하며 각 경계는 생략할 수 있습니다. 양쪽을 지정하면 시작이 더 빨라야 합니다. 응답은 UTC(`Z`)이며 미확정 시각은 null입니다. 장애 구간 겹침·통계는 계산하지 않습니다.

전용 DB에 리비전 `0005`를 적용한 뒤 위 서버를 실행하세요. 다음 예시는 같은 신뢰 환경에서 합성 대상을 등록하고 반환된 ID를 사용합니다.

```powershell
$h = @{Authorization = "Bearer $env:SERVICEWATCH_ADMIN_TOKEN"}
$base = 'http://127.0.0.1:8000/api/v1/monitors'
Invoke-RestMethod -Headers $h -Uri $base
$m = Invoke-RestMethod -Headers $h -Method Post -Uri $base -ContentType application/json -Body '{"name":"Example","url":"https://monitor.example.invalid/"}'
$uri = "$base/$($m.id)"
Invoke-RestMethod -Headers $h -Uri "$uri/url-versions"
Invoke-RestMethod -Headers $h -Uri "$uri/approval"
# 저장된 전체 URL과 버전을 독립적으로 확인한 후에만 승인하세요.
$grant = @{url_version=$m.url_version; approved=$true}
Invoke-RestMethod -Headers $h -Method Put -Uri "$uri/approval" -ContentType application/json -Body ($grant | ConvertTo-Json)
$grant.approved = $false
Invoke-RestMethod -Headers $h -Method Put -Uri "$uri/approval" -ContentType application/json -Body ($grant | ConvertTo-Json)
```

- 등록 POST는 201을 반환합니다. 이름은 공백만으로 구성되지 않은 출력 가능 문자 1~200자, 검사 간격은 정수 30~2147483647초(기본 60)입니다. 등록과 URL 변경에는 기존 구문·IP 정책을 적용하며 DNS 조회나 자동 승인은 없습니다.
- 대상별 PUT 예시로 `/configuration`은 `{"name":"Example","interval_seconds":120}`, `/url`은 `{"url":"https://status.example.invalid/"}`, `/lifecycle`은 `{"lifecycle":"paused"}`를 받습니다. 추가 필드는 거부합니다. 실제 변경마다 세대를 올립니다. 간격 변경과 재개(`active`) 시 활성 대상을 즉시 예약하며 중지는 예약을 비웁니다. 보관(`archived`)은 최종 상태이며 열린 장애를 닫습니다. 중지와 재개는 기존 판정과 장애를 유지합니다.
- `/approval` GET과 PUT은 현재 `url_version`, 저장된 승인 `approved`, 실제 적용 여부 `effective`를 반환합니다. 중지·보관 중에는 승인할 수 없지만 철회할 수 있습니다. 같은 버전에서 철회 후 재승인하면 진행 중이던 결과가 반영될 수 있습니다. A→B→A도 새 승인 대상입니다.
- 변경은 대상 행을 먼저 잠그고 성공 응답 전에 커밋합니다. 입력 오류 400, 인증 누락·실패 401(Bearer), 대상 없음 404, 상태·버전 충돌 409, DB 장애 503, 내부 오류 500입니다. 워커는 기본 비활성이며 한 프로세스에서만 켜세요. 배포 전 송신 통제와 로그 보호를 별도로 검증하세요.

## HTTP 검사 엔진 코어

`backend.app.checks.engine.check_http(request, transport)`는 검사할 URL을 담은 `CheckRequest`와 필수 전송 객체를 받습니다. 비동기 GET 한 번만 요청하고 리디렉션과 재시도는 하지 않습니다. 전체 헤더를 받은 2xx는 성공, 나머지 유효한 응답(100~599)은 `http_status` 실패입니다. 전송 계층은 헤더가 완성되기 전의 실패를 `TransportFailure`로 구분합니다. 잘못된 상태 코드와 예상 밖 오류는 호출자에게 전파합니다.

- 기본 전체 기한 5초를 DNS·연결·TLS·헤더 수신과 정리에 한 번만 적용합니다. 기한이 지나면 `timeout`이며, 외부 취소는 전송 계층이 자원을 정리한 뒤 호출자에게 전파합니다.
- 요청과 전송 계층은 1~32768바이트의 정수만 허용합니다. 기본값과 최댓값은 32 KiB이며 잘못된 값은 조회 전에 거부합니다. 상태 줄, 중복 필드를 포함한 모든 헤더 줄, 줄 구분자와 마지막 빈 줄까지 원시 바이트로 셉니다. 초과는 `header_limit`입니다. 본문은 읽지 않습니다.
- 불변 `CheckOutcome`은 UTC 시작·완료 시각과 단조 시계로 잰 밀리초(소수점 버림)를 반환합니다. `response_time_ms`는 전체 헤더 수신까지, `elapsed_ms`는 정리 완료까지입니다. 벽시계 역행 시 완료 시각의 하한은 시작 시각입니다. 헤더 미완료 또는 기한 초과 시 응답 시간은 비웁니다. HTTP 상태는 DNS·연결·TLS 오류에서 비우고, 기한·헤더 제한 오류에서는 확인된 값만 남깁니다.

### 모니터별 보안 전송

`backend.app.checks.secure_transport.SecureTransport`를 기존 `check_http`에 주입합니다. 다음은 신뢰할 수 있는 호출자가 같은 루프에서 여러 검사에 쓸 리졸버와 승인 조회 함수를 제공하는 예입니다.

```python
from backend.app.checks.contracts import CheckRequest
from backend.app.checks.engine import check_http
from backend.app.checks.secure_transport import SecureTransport

transport = SecureTransport(monitor_id, url_version, approved_url, resolver)
outcome = await check_http(CheckRequest(url), transport)
```

- 비동기 `approved_url(monitor_id, url_version)`은 매번 해당 모니터의 **현재 버전에 별도로 승인된 URL**을 조회합니다. 승인 누락·철회·버전 교체 시 `None`을 반환해야 합니다. 모니터 등록 여부나 요청 URL만으로 승인할 수 없습니다. 호출자가 신뢰할 ID·버전을 전달하고 승인 저장소와 철회 정책을 연결해야 합니다. 앱에는 기본 승인 제공자가 없습니다.
- 요청과 승인 URL의 정규 스킴·호스트·적용 포트 및 경로가 모두 일치해야 합니다. 승인 후 기존 목적지 검증과 단일 IP 고정, 피어·TLS 검증, HTTP 헤더 파서를 사용합니다. 철회는 다음 조회부터 적용하며 이미 승인된 교환을 자동 중단하지 않습니다.
- 엔진은 `InvalidURL`, `UnapprovedOrigin`, `ForbiddenAddress`를 일반 장애 결과로 변환하지 않습니다. 승인 조회 오류는 세부 정보를 숨긴 `RuntimeError`로 전파합니다.
- 엔진의 절대 기한은 승인 조회부터 정리까지 한 번만 적용합니다. 중간 응답을 지나 최종 헤더 검증이 끝나는 즉시 엔진이 응답 시간을 기록합니다. 스트림을 닫은 뒤에만 결과를 반환하며, 정리 중 기한을 넘기면 상태 코드는 유지하고 응답 시간은 비운 채 `timeout`으로 처리합니다. 외부 취소는 전파합니다.
- 루프 소유자는 `SystemResolver` 하나를 공유하고 개별 검사가 끝났을 때 닫지 않습니다. 종료 시 새 검사 접수를 막고 진행 중인 검사를 완료하거나 취소한 뒤 루프를 닫기 전에 `resolver.close()`를 호출하세요. 먼저 닫으면 새 검사는 거부되고 대기 중인 DNS 호출자는 깨어나 실패합니다. 이미 시작한 교환을 일괄 취소하지는 않습니다. 닫힌 리졸버를 자동 교체하지 않습니다.

`.\.venv\Scripts\python.exe -m pytest -W error tests/test_monitoring_transport.py`는 합성 DNS, 제어한 단조 시계, 격리된 루프백 TLS로 엔진을 검증합니다.

### 반복 검사 워커

전용 DB를 `0005`까지 업그레이드하고 위의 DB URL을 설정한 다음 지정한 **한 프로세스**의 PowerShell에서만 다음을 적용하고 서버를 실행합니다.

```powershell
$env:SERVICEWATCH_MONITORING_ENABLED = 'true'
$env:SERVICEWATCH_MONITORING_POLL_SECONDS = '5'
```

- 기본값은 비활성입니다. 활성화하면 DB 설정이 필수입니다. FastAPI lifespan에서 세션 팩토리 생성 후 같은 루프에 일회용 `MonitoringWorker`와 DB 승인 기반 디스패처를 만듭니다. 시작 시 DB 연결 성공을 보장하지 않습니다. 가져오기만 해서는 실행되지 않습니다.
- 첫 조회는 시작 직후 예약합니다. 한 번의 조회와 접수한 검사 전체가 끝난 뒤 이벤트 루프의 단조 시계로 설정한 시간을 기다립니다. 검사별 주기는 기존 예약으로 정합니다. 느린 묶음은 다음 조회를 늦추며 밀린 조회를 몰아서 실행하지 않습니다.
- 매 검사마다 현재 URL 버전의 명시적 승인을 확인합니다. 미승인 대상은 송신하지 않습니다. 결과 반영 전 재검증과 같은 버전 내 철회 후 재승인의 한계는 그대로입니다.
- 조회 중 DB 연결·풀 대기 등 일시적 운영 오류는 정해진 간격 후 다시 조회합니다. 개별 검사 내부 오류는 민감한 내용 없이 기록하고 다음 묶음을 계속합니다. 예상 밖 조회 오류는 로그를 남기고 워커를 종료하며 lifespan 종료 때 오류를 전달합니다. 생존 API는 워커 상태를 보증하지 않습니다.
- 소유 루프에서만 시작과 종료가 가능합니다. 중복 시작과 재시작을 거부합니다. 종료 시 대기를 깨우고 새 주기를 막은 뒤 이미 시작한 조회와 그 묶음의 대기·실행 작업을 마칩니다. 종료 호출자 취소는 정리 후 전파합니다. DNS 실행기를 루프 밖에서 합류시키고 남은 TLS 작업을 기다린 뒤 DB 엔진을 정리합니다. 기본 실행기는 루프 소유입니다.
- 30초 후에도 종료 중이면 경고하고 계속 기다립니다. DB 잠금과 네이티브 DNS·TLS 작업을 강제로 끝낼 수 없습니다. 정리가 실패하면 같은 앱의 교체 실행을 차단합니다. 강제 종료 시 예약 공백이 생길 수 있습니다.
- Uvicorn 워커 여러 개, 복제본, 독립 프로세스에서 동시에 켜면 각각 검사할 수 있습니다. 프로세스 간 리더 선출이나 중복 방지를 보장하지 않습니다. 별도 수동 루프와 병행하지 마세요.

### 예약 검사와 원자적 기록

수동 실행 시 지정된 이벤트 루프에서 `backend.app.services.dispatcher.Dispatcher.from_database(sessions)` 하나를 유지합니다. 이 팩토리는 `backend.app.services.approvals.approved_url`을 연결합니다. 테스트나 별도 신뢰 제공자는 기존 `Dispatcher(sessions, approval)`로 주입할 수 있습니다. `sessions`는 비동기 세션 팩토리입니다. 소유자는 예약 시각에 맞춰 `await dispatcher.dispatch_due()`를 호출하고 반환된 대상 ID별 태스크의 결과와 예외를 확인합니다. 수동 소유자도 종료 시 디스패처를 정리하세요.

- 한 번에 진행 중인 조회는 하나입니다. 실행 최대 5건, 대기 최대 25건으로 설정을 낮출 수 있습니다. 조회부터 남은 자리만큼 제한하고 대상별 대기·실행을 합쳐 한 건만 허용합니다. 포화 시 새 태스크를 만들지 않고 다음 조회로 미룹니다.
- 워커가 대상 행을 잠그고 활성 여부와 예정 시각을 다시 확인합니다. 첫 예정 시각이 비어 있으면 등록 시각을 씁니다. ID·버전·원본 URL·세대·예정 시각·주기·다음 예약·검사 설정을 불변 값으로 캡처하고 다음 예약을 획득 시각에서 한 주기 뒤로 옮깁니다. 밀린 주기를 반복하지 않습니다. 다음 예약 값은 더 새 실행이 이전 실행을 대체했는지 확인하는 데 씁니다.
- 필수 비동기 함수 `approval(session, monitor_id, url_version)`은 주어진 트랜잭션 안에서 별도로 승인된 현재 URL 또는 `None`을 반환해야 합니다. 등록만으로 승인하지 않습니다. 외부 통신과 자체 커밋을 금지하며 승인 변경자도 같은 대상 행부터 잠가야 합니다. 전송 직전 승인과 결과 반영 직전 승인을 각각 검사합니다. 철회가 이미 시작된 통신을 중단하지는 않습니다.
- `check_http`와 `SecureTransport`가 승인 조회부터 스트림 정리까지 기존 5초 기한을 공유합니다. DNS·TCP·TLS·HTTP 수행 중에는 DB 세션과 잠금을 보유하지 않습니다. 예약 획득과 결과 기록은 각각 별도 단기 트랜잭션입니다.
- 예약 검사는 승인 조회 트랜잭션을 마치고 취소를 확인한 뒤, 요청과 승인 URL의 정규 스킴·호스트·포트·경로가 모두 일치하고 기한이 남아 있을 때만 승인을 완료합니다. 그 전에 기한이 끝나면 `missed`를 기록하고 재조회로 실패 판정을 바꾸지 않습니다. 승인 완료 후 전송 중 기한이 끝나면 결과 반영 전 승인을 다시 확인하고, 여전히 유효하면 `timeout` 실패로 처리합니다.
- 결과 기록은 대상을 잠가 새로 읽고 예약 키 중복과 실행권을 확인합니다. 삭제·중복·동일 세대 내 대체된 실행은 추가 기록하지 않습니다. 중지·보관·URL 변경·세대 변경 후 도착한 결과에는 원래 URL 버전과 집계 제외 사유를 남깁니다. A→B→A도 다른 버전입니다. 현재 유효한 결과만 상태와 장애에 반영하며 기록·상태·장애 변경은 한 트랜잭션으로 커밋하거나 함께 롤백합니다.
- 첫 성공으로 정상, 3회 연속 실패로 장애를 열고 2회 연속 성공으로 복구합니다. 반대 횟수는 초기화합니다. 정책 거부·승인 누락·철회·불일치는 `blocked`로 처리합니다. `blocked`와 `missed`는 연속 횟수와 마지막 유효 검사 시각, 장애 상태를 바꾸지 않습니다.
- 잘못된 모니터 URL은 `invalid`로 반환합니다. 최초 조회와 결과 반영 전 재조회에서 승인 제공자가 잘못된 형식의 값이나 URL을 반환하면 민감한 값을 제외한 내부 오류를 전파합니다. 두 경우 모두 결과를 기록하지 않습니다. 외부 취소도 전파합니다. 취소·오류·비정상 종료 시 이미 획득한 예약을 자동 재실행하지 않으므로 기록 공백이 남을 수 있습니다.
- 종료 시 `await dispatcher.aclose()`로 접수를 멈추고 대기 작업을 취소한 뒤 진행 중인 작업을 기다리고 리졸버를 닫습니다. DNS 실행기는 미완료 4건, 예약 검사 전용 TLS 신뢰 저장소 로딩은 실행 한도만큼만 제출합니다. 호출자 취소로 실행 중인 작업의 자리가 반환되지 않습니다. 네이티브 호출은 강제 종료할 수 없으므로 실행기 종료가 지연될 수 있습니다.
- 출시 전 개인별 권한 검사와 승인 변경 감사, 단일 소유자 운영·장애 복구, 누락 구간 기록, 알림, 배포망 송신 통제와 플랫폼별 리졸버 검증이 필요합니다. 실행기를 자동 교체하지 마세요. 여러 프로세스의 중복 송신 방지나 종단 간 SSRF 방어를 보장하지 않습니다.

`tests/test_dispatcher.py`는 합성 DNS와 격리된 TLS로 검증합니다. 아래 PostgreSQL 명령은 두 URL 형식에서 각각 실행해 별도 임시 DB의 행 잠금 경쟁, 중복 방지, URL 변경과 롤백을 확인합니다.

## 목적지 검증 정책

`backend.app.security`는 실제 송신과 분리된 정책 모듈입니다. `parse_target`은 문법만 검사합니다. `validate_destination`은 승인과 IP 정책까지 통과한 경우에만 불변 스냅샷을 반환합니다. 저장소의 `validate_url`은 기존처럼 저장 형식과 길이만 검사합니다.

- 절대 HTTP(S) URL은 UTF-8 기준 최대 2048바이트입니다. 사용자 정보, 빈 구분자를 포함한 쿼리·프래그먼트, 공백·제어 문자, 역슬래시, authority의 퍼센트 인코딩을 거부합니다. 빈 경로는 `/`로 표현하고 `//`로 시작하는 경로는 거부합니다. 경로의 `%HH`는 ASCII 비예약 문자와 정상 UTF-8 비ASCII 문자만 허용합니다. 검사용으로만 디코딩하며 공백·제어 문자와 인코딩된 구분자·퍼센트는 거부하고 원래 경로를 보존합니다.
- DNS 이름은 ASCII 소문자로 비교합니다. 2개 이상 레이블(각 1~63자, 전체 최대 253자)을 요구하며 끝의 점, 원시 Unicode와 `xn--` 레이블을 거부합니다. 숫자·16진수 형태로 끝나는 이름은 정규 점 십진 IPv4만 허용합니다. IPv6 리터럴은 대괄호가 필요하며 승인 키에는 괄호 없는 압축 주소를 씁니다.
- 호출자는 관리자가 별도로 승인한 **스킴·호스트·적용 포트** 튜플을 `frozenset`으로 전달합니다. 포트는 1~65535의 선행 0 없는 십진수이며 생략 시 HTTP 80, HTTPS 443입니다. 기본은 거부입니다. 하위 도메인, 다른 스킴과 포트는 각각 승인해야 합니다. 요청 URL에서 승인 목록을 만들지 마세요.
- IP 리터럴은 DNS를 건너뜁니다. 모든 주소는 전역 유니캐스트 여부와 특수 대역을 검사합니다. 사설·루프백·링크 로컬·공유 주소·멀티캐스트·메타데이터 주소 및 특수 목적 대역을 차단합니다. IPv6는 `2000::/3` 안에서 추가 제한하며 scope, 공개 IPv4를 포함한 mapped 주소, 6to4, Teredo, 표준 NAT64 두 대역과 ISATAP 형식을 거부합니다.

```python
from backend.app.security.destination import validate_destination

# 호출자가 승인 목록과 비동기 resolver를 제공하는 예시
approved = frozenset({("https", "monitor.example.invalid", 443)})
snapshot = await validate_destination(
    "https://monitor.example.invalid/health", approved=approved, resolver=resolver,
)
```

승인된 DNS 이름만 매번 새로 조회합니다. 주입된 `resolve(hostname)`은 A와 AAAA 전체를 각각 문자열 튜플로 담은 `DNSAnswer(a, aaaa)`를 반환해야 합니다. 빈 튜플은 정상 NODATA입니다. 한쪽이라도 미확인(`None`), 실패, 잘못된 주소, 금지 IP가 있거나 양쪽 모두 비면 전체를 거부합니다. 모든 주소 검증 후 A, AAAA 순으로 첫 등장만 남깁니다. 조회 실패는 `ResolverFailure` 또는 `TimeoutError`로 신호하고 취소 시 정리 후 전파합니다.

`snapshot.target`은 원래 호스트와 경로를, `snapshot.addresses`는 검증 시점의 숫자 IP를 보존합니다. 스냅샷을 승인 토큰으로 재사용하지 마세요. 기본 resolver는 자동 등록하지 않습니다. 아래의 독립 전송 함수에서 조회와 검증을 연결합니다. 연결 어댑터는 아래의 숫자 IP 고정 및 피어 검증을 담당합니다.

가짜 resolver로만 검증하려면 `.\.venv\Scripts\python.exe -m pytest -W error tests/test_destination.py`를 실행합니다. 설계 참고 문서는 [OWASP SSRF 지침](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html), Python 3.14의 [URL 파싱](https://docs.python.org/3.14/library/urllib.parse.html) 및 [IP 주소 분류](https://docs.python.org/3.14/library/ipaddress.html)입니다.

## 보안 연결 코어

`backend.app.checks.connection.open_pinned`는 호출자가 연결 직전에 승인·검증한 `Destination`과 그 안에서 선택한 IP 하나를 받습니다. 주입한 커넥터에는 숫자 IP와 대상 포트, 절대 기한만 전달합니다. DNS 재조회·재시도·다른 주소로의 전환은 없습니다. 실제 피어의 숫자 IP와 포트가 둘 다 일치해야 연결을 반환합니다. IPv6 표기 차이는 주소 값으로 비교하며 scope와 IPv4 매핑 주소는 계속 거부합니다.

- HTTPS에서는 원래 DNS 이름을 인증서 검증과 SNI에 사용합니다. IP 리터럴은 SNI 없이 인증서의 IP 주소와 대조합니다. 인증서 체인과 대상 신원 검증은 필수입니다. HTTP에는 TLS 설정이 없습니다. 핸드셰이크는 아래 어댑터가 담당합니다.
- 커넥터가 반환할 때까지 자원 정리는 커넥터가 맡습니다. 이후 검증 실패·기한 초과·취소 시 코어가 즉시 닫고, 성공 시 호출자가 `finally`에서 `result.connection.close()`를 한 번 호출합니다. 닫기는 대기 없이 자원을 해제해야 합니다. 정리 오류는 원래 예외에 메모로 남기며 외부 취소는 전파합니다.
- `check_http` 안에서는 검사 전체의 절대 기한(기본 5초)을 공유합니다. 별도로 넘긴 기한은 남은 시간을 늘릴 수 없습니다. 검사 밖에서는 이벤트 루프의 `loop.time()` 기준 절대 기한을 지정해야 합니다.

### TCP 및 TLS 어댑터

`backend.app.checks.adapters.open_connection(snapshot, address, deadline=...)`은 연결 직전에 검증한 스냅샷과 그 안의 숫자 IP 하나를 받습니다. 다음 순서로 연결하며 HTTP 요청은 보내지 않습니다.

1. IPv4 또는 IPv6에 맞는 비차단 소켓을 만들고 `inet_pton`으로 확인한 숫자 주소와 지정 포트에만 한 번 연결합니다. Windows Selector 루프에서 DNS 재조회, 프록시, 재시도나 대체 주소를 사용하지 않습니다.
2. `getpeername()`의 실제 IP·포트를 커넥터와 연결 코어가 각각 대조합니다. 피어를 확인할 수 없거나 범위 식별자·매핑 주소 등 정책 위반이 있으면 TLS 시작 전에 닫습니다. HTTP는 여기서 검증된 TCP 연결만 반환합니다.
3. HTTPS는 같은 소켓에서 `SSLObject`와 메모리 BIO로 핸드셰이크하고 피어를 다시 확인합니다. 시스템 기본 신뢰 저장소로 인증서 체인과 원래 대상의 SAN을 검증합니다. DNS 이름은 SNI에도 사용합니다. IP 리터럴도 `server_hostname`에 넘겨 IP SAN을 검증하며 DNS SNI는 보내지 않습니다.
4. TCP·피어 확인·TLS·인계는 같은 절대 기한을 사용합니다. 실패나 취소 시 현재 소유자가 닫고, 성공 후에는 호출자가 `finally`에서 `result.connection.close()`를 호출합니다. 즉시 소켓을 해제하며 TLS 종료 응답을 기다리지 않습니다.

테스트는 `.\.venv\Scripts\python.exe -m pytest -W error tests/test_connection.py tests/test_adapters.py`로 실행합니다. 실제 소켓은 루프백의 임시 포트만 사용합니다. 해당 테스트에서만 공개 IP 판정을 지정한 루프백 주소로 한정해 교체하고, 서버에서 실제 SNI를 확인합니다. 운영 주소 정책은 루프백을 계속 거부합니다.

`tests/fixtures/loopback-*.pem`은 .NET CertificateRequest로 만든 테스트 전용 CA 인증서와 서버 인증서·공개된 테스트 키입니다. 테스트 클라이언트의 개별 컨텍스트에서만 CA를 신뢰합니다. 시스템에 설치하거나 운영에 사용하지 마세요. 서버 인증서 만료일(2040-01-01 UTC) 전에 새 테스트 CA와 키로 같은 DNS·IP SAN을 발급해 두 파일을 함께 교체하고 검증합니다.

배포망 송신 통제는 후속 범위입니다. 이 테스트만으로 운영 환경의 DNS rebinding 방어를 보장할 수 없습니다.

### 애플리케이션 데이터 입출력

`backend.app.checks.streams.open_stream(snapshot, address, deadline=...)`은 위 어댑터로 한 번 연결합니다. 호출자는 연결 직전에 승인·검증한 목적지와 그 안의 IP 하나를 지정하고, 반환된 스트림을 `finally`에서 닫습니다. HTTP 메시지를 만들거나 해석하지 않습니다.

- `await stream.read(limit)`은 정수 1~16384만 받습니다. 최대 지정한 바이트 수까지 반환하며 더 짧을 수 있습니다. TCP의 정상 EOF 또는 TLS의 인증된 `close_notify` 이후에는 `b""`를 반환하고 쓰기를 거부합니다. TLS 종료 통지 없이 끊기거나 레코드가 손상되면 `tls_error`로 실패합니다. 앞서 받은 정상 데이터만으로 전체 응답이 완성됐다고 판단할 수 없습니다.
- `await stream.write_all(data)`는 `bytes`를 16 KiB 이하의 뷰로 나누어 로컬 소켓에 전부 넘깁니다. 빈 바이트열은 송신하지 않습니다. 성공해도 상대 애플리케이션의 수신 여부는 알 수 없습니다. 실패하면 일부가 송신됐을 수 있어 재전송하지 않습니다.
- 평문 TCP는 검증된 소켓을 그대로 사용합니다. HTTPS는 같은 `SSLObject`와 양쪽 메모리 BIO를 유지하며, 이미 복호화된 데이터와 제어 레코드를 먼저 처리합니다. 입력이 더 필요하면 송신 대기 중인 암호문을 비우고 입력 BIO의 남은 16 KiB 범위만 채웁니다. 읽기 중 생성된 제어 응답도 전송합니다. SSL 호출 직후 출력이 64 KiB를 넘거나 처리할 수 없는 쓰기 대기가 발생하면 연결을 폐기합니다. 이 한도는 OpenSSL 내부의 순간 메모리 사용량이나 HTTP 메시지 전체 크기를 제한하지 않습니다.
- 같은 이벤트 루프에서 한 번에 한 작업만 허용합니다. 작업 중 추가 읽기·쓰기·닫기는 `RuntimeError`로 거부합니다. 중단하려면 실행 중인 작업을 취소하고 종료를 기다리세요. 유휴 상태의 `stream.close()`는 즉시 해제하며 반복 호출해도 됩니다.
- 연결 시점의 절대 기한과 현재 검사 기한 중 더 이른 값을 적용합니다. TCP 오류(`connection_error`), TLS 오류, 시간 초과(`timeout`) 또는 취소 시 연결을 닫고 재사용을 차단합니다. 외부 취소는 전파합니다. 동기 SSL 호출이나 이미 실행 중인 신뢰 저장소 로딩 스레드를 즉시 중단할 수는 없습니다. 예약 검사는 위 제출 한도를 적용하며 독립 호출에는 적용되지 않습니다.

`.\.venv\Scripts\python.exe -m pytest -W error tests/test_streams.py`로 루프백 TCP·TLS 1.2/1.3, 메모리 TLS 세션 티켓·잘린 레코드, 모의 부분 입출력·취소·경합을 검증합니다. 모든 TLS 제어 메시지와 운영 환경의 SSRF 방어를 검증한 것은 아닙니다.

### HTTP/1.1 GET과 응답 헤더

`backend.app.checks.http_transport.get_response_head(snapshot, address, deadline=...)`는 연결 직전에 승인·검증한 스냅샷과 그 안의 IP 하나를 받습니다. `open_stream`으로 한 번 연결해 GET 한 건과 `Connection: close`를 보냅니다. HTTPS는 기존 검증된 TLS 스트림을 사용합니다.

- 요청 대상은 경로만 사용합니다. 빈 경로는 `/`이고 허용된 퍼센트 표기는 그대로 두며 비ASCII 문자만 UTF-8 바이트로 인코딩합니다. 기존 정책상 쿼리·프래그먼트·사용자 정보는 빈 구분자도 거부합니다. `Host`에는 원래의 정규 호스트를 쓰고 IPv6는 대괄호로 감싸며 비기본 포트만 붙입니다.
- HTTP/1.0과 HTTP/1.1 응답을 바이트 단위로 해석합니다. 상태 줄은 CRLF 포함 4096바이트, 필드 줄은 CRLF 포함 8192바이트까지입니다. 중간 응답은 최대 5개이며 101은 거부합니다. 중간 응답을 포함해 필드 합계 100개, 모든 상태 줄·필드 줄·마지막 빈 줄의 합계 32768바이트까지 허용합니다. `max_header_bytes`로 한도를 낮출 수 있습니다.
- `HTTPHead`는 최종 상태, 누적 바이트 수, 최종 필드의 이름·값 바이트 쌍을 반환합니다. 순서·중복·대소문자를 유지하고 값 양끝의 공백과 탭만 제거합니다. 헤더에는 민감정보가 있을 수 있으므로 기록하지 마세요. 잘못된 문법이나 미완성 응답은 `HTTPProtocolError`(`connection_error`), 한도 위반은 `header_limit`입니다.
- `Content-Length`와 `Transfer-Encoding`은 일반 필드 문법만 검사합니다. 잘못된 값이나 상충하는 값도 그대로 두며 본문 경계를 결정하지 않습니다. 최종 빈 줄과 함께 들어온 본문 바이트는 버리고 더 읽지 않습니다. 리디렉션도 그대로 반환하며 재시도·연결 재사용은 없습니다.
- 한 이벤트 루프에서 순차 실행하고 연결·송신·파싱에 같은 절대 기한을 적용합니다. 성공·실패·시간 초과·취소 모두 스트림을 닫고 외부 취소는 전파합니다. 배포망 SSRF 검증은 남아 있습니다.

`.\.venv\Scripts\python.exe -m pytest -W error tests/test_http_transport.py`로 가짜 스트림 경계 사례와 루프백 TCP·TLS 요청 및 분할 응답을 검증합니다.

### 시스템 이름 조회와 승인된 단일 요청

`backend.app.security.resolver.SystemResolver()`를 실행 중인 이벤트 루프에서 한 번 만들고 같은 루프의 검사들이 공유합니다. 호출자는 매번 원본 URL과 신뢰할 수 있는 최신 승인 목록을 `await backend.app.checks.secure_transport.get_secure_head(url, approved=approved, resolver=resolver, deadline=deadline)`에 전달합니다. 사용을 마치면 소유자가 루프를 닫기 전에 `finally`에서 `resolver.close()`를 호출합니다.

- 교환마다 기존 URL 정책과 정확한 출처 승인을 확인합니다. 단일 레이블·끝의 점·IDNA·쿼리는 허용하지 않습니다. IP 리터럴은 DNS를 건너뜁니다. 승인된 정규 이름과 유효 포트로 OS `getaddrinfo(AF_UNSPEC, SOCK_STREAM, IPPROTO_TCP)`를 한 번 호출합니다. 앱에는 DNS 캐시가 없습니다. hosts 파일, 검색 접미사, 캐시, 시스템 설정이 결과에 영향을 줍니다. OS가 노출한 전체 목록을 검사하며 권한 DNS의 최신 응답이나 주소군별 조회 성공을 보장하지 않습니다.
- 주소군·형식·프로토콜·포트가 다르거나 IPv6 흐름·범위 ID가 0이 아니면 거부합니다. 빈 결과와 잘못된 응답은 `dns_error`입니다. 금지 주소가 하나라도 있으면 전체를 정책 위반으로 거부합니다. 모든 주소 검증 후 중복을 제거하고 IPv4, IPv6 순으로 각 주소군의 반환 순서를 유지해 첫 주소 하나만 사용합니다. 실패 시 다른 주소로 연결하지 않습니다.
- 같은 스냅샷과 숫자 IP를 기존 HTTP 전송 계층에 넘깁니다. 재조회 없이 해당 IP와 포트로만 연결하고 실제 피어를 대조합니다. TLS 인증서 검증·DNS 이름 SNI와 HTTP Host에는 원래 대상의 신원을 유지합니다. URL 검증부터 조회 대기·연결·응답 헤더·닫기까지 하나의 `loop.time()` 절대 기한을 사용하며 활성 검사 기한이 더 이르면 이를 따릅니다. 시간 초과는 `timeout`, 외부 취소는 그대로 전파합니다. 예상 밖의 조회 오류는 진단 정보를 숨긴 `RuntimeError`로 구별합니다.
- 인스턴스별 전용 실행기의 스레드와 제출 후 미완료 작업은 각각 기본 4개(`capacity`)까지입니다. 제출 전에 자리를 확보하고 취소·만료 후에도 실제 작업 종료 또는 실행 전 취소 확인까지 유지합니다. 늦은 결과로 연결하지 않습니다. 닫으면 대기자를 깨우고 새 작업을 거부하며 대기열을 취소합니다. 실행 중인 OS 호출은 강제 종료할 수 없어 프로세스 종료가 지연될 수 있습니다.
- `.\.venv\Scripts\python.exe -m pytest -W error tests/test_resolver.py tests/test_secure_transport.py`는 합성 조회와 격리된 루프백 TLS로 검증합니다. 개인별 관리자 인증, 배포망 송신 통제 및 종단 간 SSRF 검증은 남아 있습니다.

## 테스트

```powershell
.\.venv\Scripts\python.exe -m pytest
```

조회 계약만 확인하려면 `.\.venv\Scripts\python.exe -m pytest -W error tests/test_monitor_api.py`를 실행하세요. 아래 PostgreSQL 통합 테스트는 임시 DB에서 ASGI 요청 전후 네 테이블과 실행 SQL도 확인합니다. 두 테스트 모두 실행 중인 웹 서버가 필요하지 않습니다.

### PostgreSQL 통합 테스트

Docker Desktop의 WSL 2 Linux 엔진과 공식 `postgres:18.7` 이미지를 사용합니다. 기존 컨테이너와 충돌하지 않는지 확인하고, `127.0.0.1:15432`를 테스트 전용으로 사용하세요. 아래 PowerShell 예시는 임의 비밀번호로 SCRAM 인증을 설정하고, Windows의 프로젝트 가상환경에서 테스트를 실행합니다.

```powershell
$previousPassword = $env:POSTGRES_PASSWORD
$previousUrl = $env:SERVICEWATCH_TEST_DATABASE_URL
$created = $false
try {
    $env:POSTGRES_PASSWORD = .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
    if ($LASTEXITCODE -ne 0 -or !$env:POSTGRES_PASSWORD) { throw 'Password generation failed.' }
    docker --context desktop-linux run -d --name servicewatch-postgres-test -p 127.0.0.1:15432:5432 `
      -e POSTGRES_DB=servicewatch_test -e POSTGRES_USER=servicewatch_test -e POSTGRES_PASSWORD `
      -e 'POSTGRES_INITDB_ARGS=--auth-local=scram-sha-256 --auth-host=scram-sha-256' `
      -e POSTGRES_HOST_AUTH_METHOD=scram-sha-256 postgres:18.7
    if ($LASTEXITCODE -ne 0) { throw 'Container creation failed.' }
    $created = $true
    $deadline = (Get-Date).AddSeconds(45)
    do {
        docker --context desktop-linux exec servicewatch-postgres-test pg_isready -h 127.0.0.1 -U servicewatch_test -d servicewatch_test -t 2
        $ready = $LASTEXITCODE -eq 0
        if (!$ready) { Start-Sleep -Seconds 1 }
    } until ($ready -or (Get-Date) -ge $deadline)
    if (!$ready) { throw 'PostgreSQL did not become ready.' }
    $env:SERVICEWATCH_TEST_DATABASE_URL = "postgresql+psycopg://servicewatch_test:$($env:POSTGRES_PASSWORD)@127.0.0.1:15432/servicewatch_test"
    .\.venv\Scripts\python.exe -m pytest -W error tests/test_database_integration.py tests/test_monitoring_persistence.py
    if ($LASTEXITCODE -ne 0) { throw 'Integration tests failed.' }
} finally {
    if ($created) { docker --context desktop-linux stop servicewatch-postgres-test }
    $env:POSTGRES_PASSWORD = $previousPassword
    $env:SERVICEWATCH_TEST_DATABASE_URL = $previousUrl
}
```

`SERVICEWATCH_TEST_DATABASE_URL`을 지정하지 않으면 통합 테스트만 건너뜁니다. 지정 시 위 로컬 주소와 테스트 계정 및 데이터베이스만 허용합니다. 테스트는 `SELECT 1`의 정수 결과, 인증 실패 및 엔진 정리를 확인합니다. 통합 테스트는 실제 세션과 트랜잭션 정리, DDL, DB 제약조건, `alembic check`도 확인합니다. 마이그레이션 검증은 정상 이관·충돌·미래 버전·길이 초과 사례마다 별도의 임시 DB를 생성하고 정리합니다. 두 URL 형식으로 각각 실행하여 행 잠금, 트랜잭션, 이력 보존과 충돌 시 롤백을 확인하세요. 테스트 사용자에게 DB 생성 권한이 필요합니다. Windows에서는 서버와 통합 테스트가 동일한 Selector 루프 팩토리를 사용합니다.

종료한 컨테이너는 재사용할 수 있습니다. 동일 이름으로 다시 생성하기 전에 기존 컨테이너를 확인하세요. 테스트용 인증정보는 Docker가 컨테이너 설정에 보관하므로, 컨테이너 설정을 출력하거나 공유하지 마세요.
