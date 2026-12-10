# ServiceWatch

A web service and API monitoring platform for tracking availability, response times, and incidents.

## 현재 개발 상태

v1.0.0을 향한 초기 개발 단계입니다. 지금은 FastAPI 앱과 생존 상태 API를 실행할 수 있습니다. 생존 상태 API는 프로세스가 HTTP 요청에 응답할 수 있는지만 확인합니다. 준비 상태 API와 서비스 검사는 후속 단계입니다.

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

설치 명령은 SQLAlchemy의 `asyncio` extra와 동기 코드 및 비동기 코드 사이를 연결하는 `greenlet`을 함께 설치합니다. FastAPI는 시작 시 URL이 설정된 경우에만 엔진과 세션 팩토리를 만들고, 종료 시 엔진을 정리합니다. 첫 DB 요청 전까지는 연결하지 않습니다. URL 미설정 상태에서도 `/health/live`는 기존대로 응답하며, DB 세션이 필요한 요청은 HTTP 503을 반환합니다.

라우트의 매개변수에 `session: DatabaseSession`을 선언하면 요청마다 독립적인 세션을 받습니다. 세션은 응답을 보내기 전에 닫히고, 열린 트랜잭션은 롤백됩니다. 의존성은 자동으로 커밋하지 않습니다. 쓰기 작업은 `async with session.begin():` 안에서 실행하거나 호출 코드에서 `await session.commit()`과 필요한 롤백을 명시합니다.

### ORM과 마이그레이션

`backend/app/models.py`의 `Base.metadata`를 모델과 Alembic이 공유합니다. CHECK 제약조건에는 짧은 이름을 지정하면 공통 규칙이 테이블 이름을 앞에 붙입니다. `alembic.ini`는 `migrations/`를 사용합니다. 초기 리비전 `0001`은 빈 스키마의 기준점입니다. 추적용 `alembic_version`이 리비전을 기록하며 애플리케이션 테이블은 아직 없습니다.

저장소 루트에서 `SERVICEWATCH_DATABASE_URL`을 마이그레이션 대상 PostgreSQL에 설정합니다. PowerShell이면 `$env:SERVICEWATCH_DATABASE_URL = $env:SERVICEWATCH_TEST_DATABASE_URL`처럼 이미 설정한 전용 테스트 URL을 사용할 수 있습니다. 일반 `postgresql://`과 `postgresql+psycopg://`을 지원합니다. Alembic은 앱의 URL 검증과 Windows Selector 루프를 사용합니다.

```powershell
.\.venv\Scripts\python.exe -m alembic heads
.\.venv\Scripts\python.exe -m alembic current
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic downgrade base
.\.venv\Scripts\python.exe -m alembic upgrade head --sql
.\.venv\Scripts\python.exe -m alembic downgrade 0001:base --sql
```

온라인 명령은 마이그레이션 대상 DB를 변경합니다. 검증에는 아래 전용 PostgreSQL 테스트 환경을 사용하세요. `--sql`은 DB 연결 없이 SQL을 표준 출력에 쓰며, URL 검증은 온라인과 동일하게 먼저 수행합니다. 오프라인 downgrade는 `시작:종료` 리비전을 지정합니다.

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

## 테스트

```powershell
.\.venv\Scripts\python.exe -m pytest
```

테스트는 FastAPI TestClient를 사용하며 실행 중인 서버 없이 동작합니다.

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
    .\.venv\Scripts\python.exe -m pytest -W error tests/test_database_integration.py
    if ($LASTEXITCODE -ne 0) { throw 'Integration tests failed.' }
} finally {
    if ($created) { docker --context desktop-linux stop servicewatch-postgres-test }
    $env:POSTGRES_PASSWORD = $previousPassword
    $env:SERVICEWATCH_TEST_DATABASE_URL = $previousUrl
}
```

`SERVICEWATCH_TEST_DATABASE_URL`을 지정하지 않으면 통합 테스트만 건너뜁니다. 지정 시 위 로컬 주소와 테스트 계정 및 데이터베이스만 허용합니다. 테스트는 `SELECT 1`의 정수 결과, 인증 실패 및 엔진 정리를 확인합니다. 통합 테스트는 실제 PostgreSQL 세션과 트랜잭션 정리도 확인합니다. Windows에서는 서버와 통합 테스트가 동일한 Selector 루프 팩토리를 사용합니다.

종료한 컨테이너는 재사용할 수 있습니다. 동일 이름으로 다시 생성하기 전에 기존 컨테이너를 확인하세요. 테스트용 인증정보는 Docker가 컨테이너 설정에 보관하므로, 컨테이너 설정을 출력하거나 공유하지 마세요.
