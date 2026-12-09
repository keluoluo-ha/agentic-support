"""阶段 10：安全、指标和运行态存储的离线回归测试。"""
from __future__ import annotations

import json
import time

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import (
    Principal,
    assert_auth_enabled_for_production,
    authenticate,
    build_middleware,
    decode_jwt,
    parse_authorization_header,
)
from app.auth import get_principal
from app.controller import metrics_controller
from app.controller.metrics_controller import router as metrics_router
from app.controller.metrics_service import metrics_service
from app.agent.persistence import (
    get_checkpoint_store,
    get_run_state_store,
    get_runtime_confirmation_service,
    reset_storage_singletons,
)
from tests.conftest import TEST_TOKEN_ADMIN, TEST_TOKEN_CUSTOMER, auth_header


def test_static_auth_and_bearer_header(monkeypatch):
    monkeypatch.setenv("AUTH_STATIC_TOKENS", json.dumps({"secret": {"user_id": "u1", "role": "admin"}}))
    assert parse_authorization_header("Bearer secret") == "secret"
    assert parse_authorization_header("Basic secret") is None
    principal = authenticate("secret")
    assert principal.user_id == "u1"
    assert principal.role == "admin"


def test_jwt_signature_expiry_and_role_normalization(monkeypatch):
    monkeypatch.setenv("AUTH_JWT_SECRET", "test-secret")
    monkeypatch.setenv("AUTH_STATIC_TOKENS", "{}")
    token = jwt.encode({"sub": "u1", "role": "root", "exp": time.time() + 60}, "test-secret", algorithm="HS256")
    assert decode_jwt(token).role == "customer"
    bad_signature = jwt.encode({"sub": "u1", "exp": time.time() + 60}, "wrong-secret", algorithm="HS256")
    expired = jwt.encode({"sub": "u1", "exp": time.time() - 10}, "test-secret", algorithm="HS256")
    assert decode_jwt(bad_signature) is None
    assert decode_jwt(expired) is None


def test_middleware_returns_bearer_401(monkeypatch):
    monkeypatch.setenv("AUTH_DISABLED", "false")
    monkeypatch.setenv("AUTH_STATIC_TOKENS", "{}")
    app = FastAPI()
    build_middleware(app)
    app.get("/private")(lambda: {"ok": True})
    response = TestClient(app).get("/private")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["detail"]["code"] == "UNAUTHORIZED"


def test_production_rejects_disabled_auth(monkeypatch):
    monkeypatch.setenv("AUTH_DISABLED", "true")
    with pytest.raises(RuntimeError):
        assert_auth_enabled_for_production("production")


async def _test_auth_middleware(request, call_next):
    from fastapi.responses import JSONResponse

    principal = authenticate(parse_authorization_header(request.headers.get("Authorization")))
    if principal is None:
        return JSONResponse(status_code=401, content={"detail": {"code": "UNAUTHORIZED"}}, headers={"WWW-Authenticate": "Bearer"})
    request.state.principal = principal
    return await call_next(request)


def test_metrics_routes_admin_only_and_aggregate(monkeypatch):
    monkeypatch.setattr(metrics_service, "overview", lambda hours: {"windowHours": hours, "taskCount": 7})
    app = FastAPI()
    app.include_router(metrics_router, prefix="/api")
    app.middleware("http")(lambda request, call_next: _test_auth_middleware(request, call_next))
    client = TestClient(app)
    denied = client.get("/api/metrics/overview", headers=auth_header(TEST_TOKEN_CUSTOMER))
    assert denied.status_code == 403
    allowed = client.get("/api/metrics/overview?hours=12", headers=auth_header(TEST_TOKEN_ADMIN))
    assert allowed.status_code == 200
    assert allowed.json() == {"windowHours": 12, "taskCount": 7}
    assert client.get("/api/metrics/overview?hours=0", headers=auth_header(TEST_TOKEN_ADMIN)).status_code == 422


def test_all_metrics_routes_are_registered():
    paths = {route.path for route in metrics_router.routes}
    assert paths == {
        "/metrics/overview", "/metrics/tasks", "/metrics/latency",
        "/metrics/tools", "/metrics/errors",
    }


def test_storage_selectors_default_to_memory(monkeypatch):
    monkeypatch.setenv("STORAGE_BACKEND", "memory")
    reset_storage_singletons()
    from app.agent.checkpoint import checkpoint_store
    from app.agent.run_state_store import InMemoryAgentRunStateStore
    from app.ports.confirmation import ConfirmationService

    assert isinstance(get_run_state_store(), InMemoryAgentRunStateStore)
    assert get_checkpoint_store() is checkpoint_store
    assert isinstance(get_runtime_confirmation_service(), ConfirmationService)
    reset_storage_singletons()


def test_mysql_backend_selectors_are_explicit(monkeypatch):
    monkeypatch.setenv("STORAGE_BACKEND", "mysql")
    reset_storage_singletons()
    from app.agent.persistence import MySqlCheckpointStore, MySqlConfirmationStore
    from app.agent.run_state_store import MySqlAgentRunStateStore

    assert isinstance(get_run_state_store(), MySqlAgentRunStateStore)
    assert isinstance(get_checkpoint_store(), MySqlCheckpointStore)
    assert isinstance(get_runtime_confirmation_service()._store, MySqlConfirmationStore)
    monkeypatch.setenv("STORAGE_BACKEND", "memory")
    reset_storage_singletons()
