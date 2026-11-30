from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app.main import app


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


def test_app_imports_as_servicewatch() -> None:
    assert isinstance(app, FastAPI)
    assert app.title == "ServiceWatch"


def test_live_returns_http_200(client: TestClient) -> None:
    assert client.get("/health/live").status_code == 200


def test_live_returns_exact_status(client: TestClient) -> None:
    assert client.get("/health/live").json() == {"status": "ok"}


def test_live_returns_json_content_type(client: TestClient) -> None:
    assert client.get("/health/live").headers["content-type"] == "application/json"


def test_unknown_path_returns_http_404(client: TestClient) -> None:
    assert client.get("/does-not-exist").status_code == 404


def test_unsupported_method_returns_http_405(client: TestClient) -> None:
    assert client.post("/health/live").status_code == 405
