"""阶段 6 接入层冒烟：SSE 协议与 mode 参数。"""
import json

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

# 路由前缀是 /api（见 app/main.py 的 include_router）
CHAT_URL = "/api/ai/manus/chat"


def test_chat_without_mode_defaults_to_single():
    """不传 mode -> 行为与改造前一致（不会产出 plan/agent 事件）。"""
    with client.stream("GET", CHAT_URL, params={"message": "你好"}) as resp:
        assert resp.status_code == 200
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    # single 模式不产出 plan/agent 事件
    assert "event: plan" not in body
    assert "event: agent" not in body


def test_chat_with_invalid_mode_returns_400():
    resp = client.get(CHAT_URL, params={"message": "你好", "mode": "bogus"})
    assert resp.status_code == 400
    assert "single" in resp.json()["detail"]


def test_chat_with_mode_single_is_accepted():
    with client.stream(
        "GET", CHAT_URL, params={"message": "你好", "mode": "single"}
    ) as resp:
        assert resp.status_code == 200
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body


def test_chat_with_mode_multi_emits_plan_event():
    """mode=multi -> 产出 plan 事件。"""
    with client.stream(
        "GET", CHAT_URL, params={"message": "你好", "mode": "multi"}
    ) as resp:
        assert resp.status_code == 200
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    # Multi 模式一定有 plan 事件（模型不可用时走规则兜底，plan 依然产出）
    assert "event: plan" in body


def test_plan_event_payload_shape():
    with client.stream(
        "GET", CHAT_URL, params={"message": "你好", "mode": "multi"}
    ) as resp:
        body = "".join(chunk for chunk in resp.iter_text())

    for line in body.splitlines():
        if line.startswith("data: ") and '"mode"' in line:
            payload = json.loads(line[len("data: "):])
            if "mode" in payload:
                assert "runId" in payload
                assert "steps" in payload
                return
    raise AssertionError("no plan event payload found")
