"""MCP만으로 현재 세션의 텍스트와 스크린샷을 얻는 경로를 검증한다."""
import json
import os
import sys

import pytest
from starlette.testclient import TestClient


if "/srv" not in sys.path:
    sys.path.insert(0, "/srv")


import mcp_server
from cdp_test_support import guarded_registry


CDP_URL = os.environ.get("PHASE2_CDP_URL", "http://127.0.0.1:19222")
EXAMPLE_URL = "https://example.com/"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _app(registry):
    return mcp_server.create_server(registry).streamable_http_app(
        host=mcp_server.HOST,
        streamable_http_path="/mcp",
        json_response=True,
        transport_security=mcp_server.transport_security_settings(),
    )


def _initialize(client: TestClient) -> str:
    response = client.post("/mcp", headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "selfcontained-test", "version": "1"}}})
    assert response.status_code == 200
    return response.headers["mcp-session-id"]


def _call(client: TestClient, session_id: str, name: str, arguments: dict):
    response = client.post("/mcp", headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Mcp-Session-Id": session_id}, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    assert response.status_code == 200
    return response.json()["result"]


async def _connect_or_skip(endpoint: str):
    from playwright.async_api import Error, async_playwright

    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.connect_over_cdp(endpoint)
    except Error as error:
        await playwright.stop()
        pytest.skip(f"CDP 연결 자체에 실패해 자립 도구 검증을 건너뜁니다: {error}")
    return playwright, browser


@pytest.mark.anyio
async def test_text_extracts_visible_text():
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        playwright, browser = await _connect_or_skip((await registry.get(sid)).endpoint)
        try:
            page = browser.contexts[0].pages[-1]
            await page.evaluate("document.body.innerHTML = '<main><p class=target>보이는 텍스트</p><p style=\"display:none\">숨김</p></main>'")
            result = _call(client, owner, "cloak_text", {"sid": sid, "selector": ".target"})
        finally:
            await browser.close()
            await playwright.stop()

    payload = json.loads(result["content"][0]["text"])
    assert result.get("isError") is not True
    assert payload["text"] == "보이는 텍스트"


@pytest.mark.anyio
async def test_text_unknown_selector_returns_isError():
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        result = _call(client, owner, "cloak_text", {"sid": sid, "selector": "#does-not-exist"})

    assert result["isError"] is True


@pytest.mark.anyio
async def test_shot_returns_declared_format():
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        result = _call(client, owner, "cloak_shot", {"sid": sid})

    payload = json.loads(result["content"][0]["text"])
    assert result.get("isError") is not True
    assert payload["format"] == "path"
    assert payload["path"].startswith(mcp_server.SCREENSHOT_DIRECTORY + "/")
    tools = {tool.name: tool for tool in await mcp_server.create_server().list_tools()}
    assert {"cloak_text", "cloak_shot"} <= set(tools)
    assert "cloak_fetch" in tools["cloak_text"].description
    assert "cloak_fetch" in tools["cloak_shot"].description


@pytest.mark.anyio
async def test_unknown_sid_returns_isError():
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        result = _call(client, owner, "cloak_text", {"sid": "missing"})

    assert result["isError"] is True
