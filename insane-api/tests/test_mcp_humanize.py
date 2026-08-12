"""MCP 세션의 인간형 브라우저 상호작용을 실제 CDP로 검증한다."""
import json
import os
import statistics
import sys

import pytest
from starlette.testclient import TestClient


if "/srv" not in sys.path:
    sys.path.insert(0, "/srv")


import mcp_server
from cloak_executor import _endpoint as _cloak_endpoint
from session import SessionRegistry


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
    response = client.post("/mcp", headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "humanize-test", "version": "1"}}})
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
        pytest.skip(f"CDP 연결 자체에 실패해 humanize 검증을 건너뜁니다: {error}")
    return playwright, browser


@pytest.mark.anyio
async def test_goto_then_click_is_humanized():
    registry = SessionRegistry(cdp_url=CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        endpoint = (await registry.get(sid)).endpoint
        playwright, browser = await _connect_or_skip(endpoint)
        try:
            page = browser.contexts[0].pages[-1]
            await page.evaluate("window.measure={moves:[],trusted:[]}; addEventListener('mousemove', e=>measure.moves.push(performance.now())); document.querySelector('h1').addEventListener('click', e=>measure.trusted.push(e.isTrusted));")
            result = _call(client, owner, "cloak_click", {"sid": sid, "selector": "h1"})
            assert result.get("isError") is not True, result
            measured = await page.evaluate("window.measure")
        finally:
            await browser.close()
            await playwright.stop()

    print(f"humanize click 측정값: mousemove={len(measured['moves'])}, isTrusted={measured['trusted']}")
    assert len(measured["moves"]) >= 20
    assert measured["trusted"] and all(measured["trusted"])


@pytest.mark.anyio
async def test_type_jitter_distribution():
    registry = SessionRegistry(cdp_url=CDP_URL, max_sessions=2, idle_timeout=60)
    text = "a" * 110
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        endpoint = (await registry.get(sid)).endpoint
        playwright, browser = await _connect_or_skip(endpoint)
        try:
            page = browser.contexts[0].pages[-1]
            await page.evaluate("""() => {
                document.body.innerHTML = "<input id='text'>";
                window.keyTimes = [];
                document.querySelector('#text').addEventListener('keydown', e => keyTimes.push(performance.now()));
            }""")
            result = _call(client, owner, "cloak_type", {"sid": sid, "selector": "#text", "text": text})
            assert result.get("isError") is not True, result
            keys = await page.evaluate("window.keyTimes")
        finally:
            await browser.close()
            await playwright.stop()

    intervals = [right - left for left, right in zip(keys, keys[1:])]
    median = statistics.median(intervals)
    percentile_90 = sorted(intervals)[int(len(intervals) * .9)]
    long_pauses = sum(interval > 500 for interval in intervals)
    print(f"humanize type 측정값: n={len(intervals)}, median_ms={median:.3f}, p90_ms={percentile_90:.3f}, long_pauses_over_500ms={long_pauses}")
    assert len(intervals) >= 100
    assert 20 <= median <= 300
    assert percentile_90 > median * 1.15
    assert long_pauses >= 1


@pytest.mark.anyio
async def test_unknown_sid_returns_isError():
    registry = SessionRegistry(cdp_url=CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        result = _call(client, owner, "cloak_scroll", {"sid": "missing", "delta_y": 100})
    assert result["isError"] is True


@pytest.mark.anyio
async def test_other_mcp_session_cannot_drive_sid():
    registry = SessionRegistry(cdp_url=CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        other = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        for name, arguments in (("cloak_goto", {"url": EXAMPLE_URL}), ("cloak_click", {"selector": "h1"}), ("cloak_type", {"selector": "input", "text": "x"}), ("cloak_scroll", {"delta_y": 100})):
            result = _call(client, other, name, {"sid": sid, **arguments})
            assert result["isError"] is True
            assert "소유하지 않은 sid" in result["content"][0]["text"]


@pytest.mark.anyio
async def test_goto_blocks_private_targets():
    registry = SessionRegistry(cdp_url=CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        for url in ("http://169.254.169.254/", "http://127.0.0.1/"):
            result = _call(client, owner, "cloak_goto", {"sid": "any", "url": url})
            assert result["isError"] is True
            assert "차단된 대상 URL" in result["content"][0]["text"]


@pytest.mark.anyio
async def test_click_cannot_pivot_to_private_target():
    registry = SessionRegistry(cdp_url=CDP_URL, max_sessions=2, idle_timeout=60)
    private_url = "http://127.0.0.1:9222/json/version"
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        endpoint = (await registry.get(sid)).endpoint
        playwright, browser = await _connect_or_skip(endpoint)
        try:
            page = browser.contexts[0].pages[-1]
            await page.evaluate(
                """url => { document.body.innerHTML = `<a id="pivot" href="${url}">pivot</a>`; }""",
                private_url,
            )
            result = _call(client, owner, "cloak_click", {"sid": sid, "selector": "#pivot"})
            assert result["isError"] is True
            assert "차단된 대상 URL" in result["content"][0]["text"]
            assert private_url not in page.url
        finally:
            await browser.close()
            await playwright.stop()


@pytest.mark.anyio
async def test_goto_blocks_private_redirect():
    registry = SessionRegistry(cdp_url=CDP_URL, max_sessions=2, idle_timeout=60)
    private_url = "http://127.0.0.1:9222/json/version"
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        endpoint = (await registry.get(sid)).endpoint
        playwright, browser = await _connect_or_skip(endpoint)
        try:
            page = browser.contexts[0].pages[-1]
            await page.evaluate(
                """url => { document.body.innerHTML = '<button id="redirect">redirect</button>'; document.querySelector('#redirect').onclick = () => { location.href = url; }; }""",
                private_url,
            )
            result = _call(client, owner, "cloak_click", {"sid": sid, "selector": "#redirect"})
            assert result["isError"] is True, result
            assert private_url not in page.url
        finally:
            await browser.close()
            await playwright.stop()
        assert "차단된 대상 URL" in result["content"][0]["text"]


@pytest.mark.anyio
async def test_click_missing_selector_returns_distinct_error():
    registry = SessionRegistry(cdp_url=CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        result = _call(client, owner, "cloak_click", {"sid": sid, "selector": "#does-not-exist"})
    assert result["isError"] is True
    assert "셀렉터 또는 페이지 상태 확인 필요" in result["content"][0]["text"]
