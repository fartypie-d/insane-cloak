"""MCP만으로 현재 세션의 텍스트와 스크린샷을 얻는 경로를 검증한다."""
import json
import os
import stat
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
async def test_text_truncates_large_visible_text(monkeypatch):
    """거대 DOM의 텍스트는 응답 상한과 생략 표시를 반드시 가진다."""
    monkeypatch.setattr(mcp_server, "MAX_TEXT_LENGTH", 32)
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        playwright, browser = await _connect_or_skip((await registry.get(sid)).endpoint)
        try:
            page = browser.contexts[0].pages[-1]
            await page.evaluate("document.body.textContent = 'x'.repeat(64)")
            result = _call(client, owner, "cloak_text", {"sid": sid})
        finally:
            await browser.close()
            await playwright.stop()

    payload = json.loads(result["content"][0]["text"])
    assert payload["text"] == "x" * 32 + "… (32자 생략)"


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
async def test_shot_returns_secure_png_path(monkeypatch, tmp_path):
    """경로 반환 스크린샷은 실제 PNG이며 소유자만 읽을 수 있어야 한다."""
    monkeypatch.setattr(mcp_server, "SCREENSHOT_DIRECTORY", str(tmp_path / "screenshots"))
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
    assert os.path.isfile(payload["path"])
    assert stat.S_IMODE(os.stat(payload["path"]).st_mode) == 0o600
    with open(payload["path"], "rb") as screenshot:
        assert screenshot.read(8) == b"\x89PNG\r\n\x1a\n"
    tools = {tool.name: tool for tool in await mcp_server.create_server().list_tools()}
    assert {"cloak_text", "cloak_shot"} <= set(tools)
    assert "cloak_fetch" in tools["cloak_text"].description
    assert "cloak_fetch" in tools["cloak_shot"].description


@pytest.mark.anyio
async def test_shot_inline_returns_valid_png():
    """명시적인 inline 요청은 경로 대신 유효한 PNG 데이터를 반환한다."""
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        result = _call(client, owner, "cloak_shot", {"sid": sid, "format": "inline"})

    payload = json.loads(result["content"][0]["text"])
    assert payload["format"] == "inline"
    assert __import__("base64").b64decode(payload["data"]).startswith(b"\x89PNG\r\n\x1a\n")


def test_screenshot_quota_is_per_session_and_evicts_oldest(monkeypatch, tmp_path):
    """한 세션의 쿼터 초과는 자기 파일만 축출하고 다른 세션 파일은 보존한다."""
    monkeypatch.setattr(mcp_server, "SCREENSHOT_DIRECTORY", str(tmp_path / "screenshots"))
    monkeypatch.setattr(mcp_server, "MAX_SCREENSHOT_FILES", 2)
    first_session = "a" * 32
    other_session = "b" * 32
    first = mcp_server._store_screenshot(b"first", first_session)
    second = mcp_server._store_screenshot(b"second", first_session)
    other = mcp_server._store_screenshot(b"other", other_session)
    third = mcp_server._store_screenshot(b"third", first_session)

    assert not os.path.exists(first)
    assert os.path.exists(second)
    assert os.path.exists(third)
    assert os.path.exists(other)


def test_screenshot_directory_rejects_symlink_and_insecure_existing_mode(monkeypatch, tmp_path):
    """예측 가능한 임시 경로의 심볼릭 링크와 느슨한 기존 권한은 거부한다."""
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    linked = tmp_path / "linked"
    linked.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(mcp_server, "SCREENSHOT_DIRECTORY", str(linked))
    with pytest.raises(RuntimeError, match="심볼릭 링크"):
        mcp_server._store_screenshot(b"image", "a" * 32)

    insecure = tmp_path / "insecure"
    insecure.mkdir(mode=0o755)
    monkeypatch.setattr(mcp_server, "SCREENSHOT_DIRECTORY", str(insecure))
    with pytest.raises(RuntimeError, match="권한"):
        mcp_server._store_screenshot(b"image", "a" * 32)


def test_session_screenshot_cleanup_removes_only_ended_session(monkeypatch, tmp_path):
    """세션 종료 정리는 해당 세션의 캡처 디렉터리만 제거한다."""
    monkeypatch.setattr(mcp_server, "SCREENSHOT_DIRECTORY", str(tmp_path / "screenshots"))
    ended_session = "a" * 32
    active_session = "b" * 32
    ended = mcp_server._store_screenshot(b"ended", ended_session)
    active = mcp_server._store_screenshot(b"active", active_session)

    mcp_server._remove_session_screenshots(ended_session)

    assert not os.path.exists(ended)
    assert os.path.exists(active)


@pytest.mark.anyio
async def test_unknown_sid_returns_isError():
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        result = _call(client, owner, "cloak_text", {"sid": "missing"})

    assert result["isError"] is True
