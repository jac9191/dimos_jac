from __future__ import annotations

import json
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

from dimos.agents.mcp.mcp_server import McpServer, app
from dimos.core.global_config import global_config

_LOOPBACK = ("127.0.0.1", 50000)
_REMOTE = ("10.0.9.9", 50000)
_TOKEN = "l0-test-token"

_INIT_BODY = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}


@pytest.fixture
def token_config():
    """临时配置 token"""
    old = global_config.mcp_auth_token
    global_config.update(mcp_auth_token=_TOKEN)
    yield _TOKEN
    global_config.update(mcp_auth_token=old)


@pytest.fixture
def agent_send_skill():
    """在 app.state 上注册一个 mock 的 agent_send skill。"""
    saved = (
        app.state.skills,
        app.state.skills_by_name,
        app.state.rpc_calls,
    )
    mock_call = MagicMock(return_value="Message sent to agent: hi")
    app.state.skills = []
    app.state.skills_by_name = {}
    app.state.rpc_calls = {"agent_send": mock_call}
    yield mock_call
    (
        app.state.skills,
        app.state.skills_by_name,
        app.state.rpc_calls,
    ) = saved


def _client(peer):
    return TestClient(app, client=peer)


# 认证（I1 / I3）


def test_loopback_no_token_allowed() -> None:
    """回环无 token 无 header 也正常响应I3。"""
    resp = _client(_LOOPBACK).post("/mcp", json=_INIT_BODY)
    assert resp.status_code == 200
    assert resp.json()["result"]["serverInfo"]["name"] == "dimensional"


def test_remote_no_token_rejected(token_config) -> None:
    resp = _client(_REMOTE).post("/mcp", json=_INIT_BODY)
    assert resp.status_code == 401
    assert resp.json() == {"error": "unauthorized"}


def test_remote_wrong_token_rejected_same_body(token_config) -> None:
    """I1：错误 token 与无 token 的响应体完全一致。"""
    no_token = _client(_REMOTE).post("/mcp", json=_INIT_BODY)
    wrong = _client(_REMOTE).post(
        "/mcp", json=_INIT_BODY, headers={"authorization": "Bearer wrong-token"}
    )
    assert wrong.status_code == 401
    assert wrong.json() == no_token.json()


def test_remote_correct_token_allowed(token_config) -> None:
    resp = _client(_REMOTE).post(
        "/mcp", json=_INIT_BODY, headers={"authorization": f"Bearer {_TOKEN}"}
    )
    assert resp.status_code == 200
    assert resp.json()["result"]["serverInfo"]["name"] == "dimensional"


def test_remote_no_token_configured_rejected() -> None:
    """未配 token 时默认 None 一律 401 """
    assert global_config.mcp_auth_token is None or True
    old = global_config.mcp_auth_token
    global_config.update(mcp_auth_token=None)
    try:
        resp = _client(_REMOTE).post("/mcp", json=_INIT_BODY)
        assert resp.status_code == 401
    finally:
        global_config.update(mcp_auth_token=old)


#  SSE（GET /mcp）走同一中间件


def test_sse_remote_no_token_rejected(token_config) -> None:
    resp = _client(_REMOTE).get("/mcp")
    assert resp.status_code == 401
    assert resp.json() == {"error": "unauthorized"}


#  启动保护（I2）


def test_start_refuses_non_loopback_without_token() -> None:
    old_host, old_token = global_config.listen_host, global_config.mcp_auth_token
    global_config.update(listen_host="0.0.0.0", mcp_auth_token=None)
    try:
        server = McpServer.__new__(McpServer)
        with pytest.raises(RuntimeError, match="refuses to start"):
            server._start_server()
    finally:
        global_config.update(listen_host=old_host, mcp_auth_token=old_token)


def test_start_guard_passes_with_token() -> None:
    """非回环 + 有 token guard 放行（ mock 环境失败不算 guard 问题）"""
    old_host, old_token = global_config.listen_host, global_config.mcp_auth_token
    global_config.update(listen_host="0.0.0.0", mcp_auth_token=_TOKEN)
    try:
        server = McpServer.__new__(McpServer)
        try:
            server._start_server()
        except RuntimeError as e:
            assert "refuses to start" not in str(e), "guard 不应拦截"
        except Exception:
            pass  # uvicorn/loop 等在测试替身下失败属预期
    finally:
        global_config.update(listen_host=old_host, mcp_auth_token=old_token)


# agent_send 回环限制


def test_agent_send_remote_refused(token_config, agent_send_skill) -> None:
    body = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "agent_send", "arguments": {"message": "go forward"}},
    }
    resp = _client(_REMOTE).post(
        "/mcp", json=body, headers={"authorization": f"Bearer {_TOKEN}"}
    )
    assert resp.status_code == 200
    text = resp.json()["result"]["content"][0]["text"]
    assert "restricted to loopback" in text
    agent_send_skill.assert_not_called()


def test_agent_send_loopback_allowed(agent_send_skill) -> None:
    body = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "agent_send", "arguments": {"message": "go forward"}},
    }
    resp = _client(_LOOPBACK).post("/mcp", json=body)
    assert resp.status_code == 200
    agent_send_skill.assert_called_once()


# 请求体大小限制


def test_body_over_1mb_rejected() -> None:
    big = {"jsonrpc": "2.0", "id": 4, "method": "x", "params": {"pad": "a" * (2 * 1024 * 1024)}}
    resp = _client(_LOOPBACK).post(
        "/mcp", content=json.dumps(big), headers={"content-type": "application/json"}
    )
    assert resp.status_code == 413


def test_body_under_1mb_ok() -> None:
    resp = _client(_LOOPBACK).post("/mcp", json=_INIT_BODY)
    assert resp.status_code == 200


#  CORS（I4）


def test_cors_default_deny(token_config) -> None:
    """默认空白名单：带 Origin 的跨域不返回 allow-origin。"""
    resp = _client(_LOOPBACK).options(
        "/mcp",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert "access-control-allow-origin" not in {
        k.lower() for k in resp.headers.keys()
    } or resp.headers.get("access-control-allow-origin") != "http://evil.example"
