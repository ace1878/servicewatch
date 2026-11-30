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

`pyproject.toml`은 실행용 FastAPI 0.165.0·Uvicorn 0.55.0과 테스트용 pytest 9.2.0·httpx2 2.16.2를 구분합니다. httpx2는 FastAPI TestClient에서 사용합니다. 빌드 백엔드는 setuptools 84.2.1입니다. `constraints.txt`는 Windows의 Python 3.14에서 확인한 전이 의존성 버전을 고정합니다. 서버만 실행할 때는 설치 명령의 `".[test]"`를 `.`으로 바꿉니다.

## 서버 실행과 확인

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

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
