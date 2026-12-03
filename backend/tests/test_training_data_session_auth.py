import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.training_data.router import router, session_router
from app.training_data.session_auth import ASSERTION_HEADERS, assertion_message
import hashlib
import hmac


def _headers(secret, *, timestamp=None, groups="geo-research"):
    timestamp = str(timestamp or int(time.time()))
    values = (timestamp, "researcher-1", "researcher@example.org", groups)
    signature = hmac.new(secret.encode(), assertion_message(*values), hashlib.sha256).hexdigest()
    return {ASSERTION_HEADERS[key]: value for key, value in zip(("timestamp", "user_id", "email", "groups", "signature"), (*values, signature))}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("GEO_IDENTITY_PROXY_SECRET", "server-only-test-secret-long-enough")
    app = FastAPI()
    app.include_router(router)
    app.include_router(session_router)
    return TestClient(app, base_url="https://testserver")


def test_proxy_assertion_mints_http_only_session_and_csrf(client):
    response = client.get("/api/v1/training-data/session", headers=_headers("server-only-test-secret-long-enough"))
    assert response.status_code == 200
    assert response.json()["sub"] == "researcher-1"
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=none" in cookie
    assert "server-only-test-secret" not in response.text
    assert client.post("/api/v1/training-data/preview", json={}, headers={"X-CSRF-Token": response.json()["csrf_token"]}).status_code == 422


def test_invalid_stale_unauthorized_assertions_and_csrf_fail_closed(client):
    secret = "server-only-test-secret-long-enough"
    assert client.get("/api/v1/training-data/session").status_code == 401
    assert client.get("/api/v1/training-data/session", headers=_headers(secret, groups="geo-viewer")).status_code == 403
    assert client.get("/api/v1/training-data/session", headers=_headers(secret, timestamp=int(time.time()) - 500)).status_code == 401
    bad = _headers(secret)
    bad[ASSERTION_HEADERS["signature"]] = "0" * 64
    assert client.get("/api/v1/training-data/session", headers=bad).status_code == 401
    client.get("/api/v1/training-data/session", headers=_headers(secret))
    assert client.post("/api/v1/training-data/preview", json={}).status_code == 403


def test_mutation_requires_csrf_token_and_browser_bearer_is_not_accepted(client):
    assert client.get("/api/v1/training-data/overview", headers={"Authorization": "Bearer server-only-test-secret-long-enough"}).status_code == 401
    response = client.get("/api/v1/training-data/session", headers=_headers("server-only-test-secret-long-enough"))
    csrf = response.json()["csrf_token"]
    assert client.post("/api/v1/training-data/preview", json={}, headers={"X-CSRF-Token": csrf}).status_code == 422
