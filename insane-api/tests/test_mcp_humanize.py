"""MCP 세션의 인간형 브라우저 상호작용을 실제 CDP로 검증한다."""
import json
import os
import statistics
import sys
import time
import asyncio
from urllib import request as urllib_request

import pytest
from starlette.testclient import TestClient


if "/srv" not in sys.path:
    sys.path.insert(0, "/srv")


import mcp_server
from cloak_executor import _endpoint as _cloak_endpoint
from cdp_test_support import guarded_registry


CDP_URL = os.environ.get("PHASE2_CDP_URL", "http://127.0.0.1:19222")
EXAMPLE_URL = "https://example.com/"
TCP_PROBE_URL = os.environ.get("TCP_PROBE_URL", "http://127.0.0.1:19227")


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
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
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
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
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
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        result = _call(client, owner, "cloak_scroll", {"sid": "missing", "delta_y": 100})
    assert result["isError"] is True


@pytest.mark.anyio
async def test_other_mcp_session_cannot_drive_sid():
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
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
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        for url in ("http://169.254.169.254/", "http://127.0.0.1/"):
            result = _call(client, owner, "cloak_goto", {"sid": "any", "url": url})
            assert result["isError"] is True
            assert "차단된 대상 URL" in result["content"][0]["text"]


@pytest.mark.anyio
async def test_click_cannot_pivot_to_private_target():
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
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
async def test_click_triggered_js_navigation_to_private_target_is_blocked():
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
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
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        result = _call(client, owner, "cloak_click", {"sid": sid, "selector": "#does-not-exist"})
    assert result["isError"] is True
    assert "셀렉터 또는 페이지 상태 확인 필요" in result["content"][0]["text"]


@pytest.mark.anyio
async def test_slow_dns_does_not_block_event_loop(monkeypatch):
    """느린 동기 DNS 분류가 실행 루프의 다른 코루틴을 멈추지 않아야 한다."""
    def slow_classify_url(url, allow_private):
        time.sleep(0.15)
        return True, "public"

    monkeypatch.setattr(mcp_server.safety, "classify_url", slow_classify_url)
    ticks = 0

    async def heartbeat():
        nonlocal ticks
        for _ in range(10):
            await __import__("asyncio").sleep(0.01)
            ticks += 1

    classification, _ = await __import__("asyncio").gather(
        mcp_server.classify_navigation_url("https://example.com/"), heartbeat()
    )

    assert classification == (True, "public")
    assert ticks == 10


@pytest.mark.anyio
async def test_navigation_classification_timeout_is_fail_closed(monkeypatch):
    """가드의 분류 시간 초과는 허용하지 않고 구분 가능한 사유로 차단한다."""
    def slow_classify_url(url, allow_private):
        time.sleep(0.1)
        return True, "public"

    monkeypatch.setattr(mcp_server.safety, "classify_url", slow_classify_url)
    monkeypatch.setattr(mcp_server, "NAVIGATION_CLASSIFY_TIMEOUT_SECONDS", 0.01)

    assert await mcp_server.classify_navigation_url("https://example.com/") == (False, "분류 시간 초과")


@pytest.mark.anyio
async def test_goto_precheck_does_not_block_event_loop(monkeypatch):
    """실제 cloak_goto의 사전 분류가 느려도 다른 코루틴을 멈추면 안 된다."""
    def slow_classify_url(url, allow_private):
        time.sleep(0.15)
        return True, "public"

    monkeypatch.setattr(mcp_server.safety, "classify_url", slow_classify_url)
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    ticks = 0

    async def heartbeat():
        nonlocal ticks
        for _ in range(10):
            await __import__("asyncio").sleep(0.01)
            ticks += 1

    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        result, _ = await __import__("asyncio").gather(
            __import__("asyncio").to_thread(_call, client, owner, "cloak_goto", {"sid": "missing", "url": EXAMPLE_URL}),
            heartbeat(),
        )
    assert result["isError"] is True
    assert ticks == 10


@pytest.mark.anyio
async def test_real_3xx_redirect_to_private_is_blocked(monkeypatch):
    """가짜 fulfill이 아닌 프로브 내부 실제 302의 다음 홉을 Fetch가 차단한다."""
    origin = "http://127.0.0.1:18081/redirect"
    private_url = "http://127.0.0.1:9222/json/version"

    def classify(url, allow_private):
        return (url != private_url, "사설 대상" if url == private_url else "probe origin")

    monkeypatch.setattr(mcp_server.safety, "classify_url", classify)
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        result = _call(client, owner, "cloak_goto", {"sid": sid, "url": origin})
    assert result["isError"] is True
    assert (
        private_url in result["content"][0]["text"]
        or "ERR_SOCKS_CONNECTION_FAILED" in result["content"][0]["text"]
    )


@pytest.mark.anyio
async def test_delayed_navigation_is_blocked():
    """도구 반환 뒤의 지연 탐색도 세션 수명 Fetch 가드가 차단해야 한다."""
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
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
                """url => { document.body.innerHTML = '<button id="delayed">delayed</button>'; document.querySelector('#delayed').onclick = () => setTimeout(() => location.href = url, 800); }""",
                private_url,
            )
            result = _call(client, owner, "cloak_click", {"sid": sid, "selector": "#delayed"})
            assert result.get("isError") is not True, result
            await page.wait_for_timeout(1200)
            assert private_url not in page.url
        finally:
            await browser.close()
            await playwright.stop()


@pytest.mark.anyio
async def test_click_rejects_popup_before_private_target_can_remain_open():
    """단일 페이지 도구에서 팝업은 호출자에게 오류를 알리고 즉시 제거해야 한다."""
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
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
                """url => { document.body.innerHTML = '<button id="popup">popup</button>'; document.querySelector('#popup').onclick = () => window.open(url); }""",
                private_url,
            )
            result = _call(client, owner, "cloak_click", {"sid": sid, "selector": "#popup"})
            await page.wait_for_timeout(300)
            assert result["isError"] is True, result
            assert "팝업" in result["content"][0]["text"]
            assert all(candidate.url != private_url for candidate in browser.contexts[0].pages)
        finally:
            await browser.close()
            await playwright.stop()


@pytest.mark.anyio
async def test_popup_does_not_connect_to_private_target_before_rejection():
    """팝업 target은 요청을 내보내기 전에 폐기되어야 한다."""
    private_url = "http://127.0.0.1:18099/"
    with urllib_request.urlopen(f"{TCP_PROBE_URL}/reset", timeout=5) as response:
        assert json.load(response) == {"ok": True}

    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        endpoint = (await registry.get(sid)).endpoint
        playwright, browser = await _connect_or_skip(endpoint)
        try:
            page = browser.contexts[0].pages[-1]
            await page.evaluate(
                """url => { document.body.innerHTML = '<button id="popup">popup</button>'; document.querySelector('#popup').onclick = () => window.open(url); }""",
                private_url,
            )
            result = await asyncio.to_thread(_call, client, owner, "cloak_click", {"sid": sid, "selector": "#popup"})
            assert result["isError"] is True, result
            await page.wait_for_timeout(300)
        finally:
            await browser.close()
            await playwright.stop()

    with urllib_request.urlopen(f"{TCP_PROBE_URL}/log", timeout=5) as response:
        log = json.load(response)
    assert log["connections"] == [], f"팝업이 사설 대상에 도달했습니다: {log}"


@pytest.mark.anyio
async def test_target_blank_does_not_connect_to_private_target():
    """target=_blank는 수명 Fetch 가드보다 먼저 SOCKS 프록시가 차단해야 한다."""
    private_url = "http://127.0.0.1:18099/"
    with urllib_request.urlopen(f"{TCP_PROBE_URL}/reset", timeout=5) as response:
        assert json.load(response) == {"ok": True}

    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        endpoint = (await registry.get(sid)).endpoint
        playwright, browser = await _connect_or_skip(endpoint)
        try:
            page = browser.contexts[0].pages[-1]
            await page.evaluate(
                """url => { document.body.innerHTML = `<a id="popup" target="_blank" href="${url}">popup</a>`; }""",
                private_url,
            )
            await asyncio.to_thread(_call, client, owner, "cloak_click", {"sid": sid, "selector": "#popup"})
            await page.wait_for_timeout(300)
        finally:
            await browser.close()
            await playwright.stop()

    with urllib_request.urlopen(f"{TCP_PROBE_URL}/log", timeout=5) as response:
        log = json.load(response)
    assert log["connections"] == [], f"target=_blank가 사설 대상에 도달했습니다: {log}"


@pytest.mark.anyio
async def test_guard_blocks_private_fetch_subresource():
    """문서 밖 fetch/XHR도 무인증 CDP로 나가지 않아야 한다."""
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    private_url = "http://127.0.0.1:9222/json/version"
    with TestClient(_app(registry), base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        owner = _initialize(client)
        sid = json.loads(_call(client, owner, "cloak_session_new", {})["content"][0]["text"])["sid"]
        assert _call(client, owner, "cloak_goto", {"sid": sid, "url": EXAMPLE_URL}).get("isError") is not True
        endpoint = (await registry.get(sid)).endpoint
        playwright, browser = await _connect_or_skip(endpoint)
        try:
            page = browser.contexts[0].pages[-1]
            outcome = await page.evaluate("""async url => {
                try { await fetch(url); return 'resolved'; }
                catch (error) { return 'rejected'; }
            }""", private_url)
            await page.wait_for_timeout(300)
            assert outcome == "rejected"
        finally:
            await browser.close()
            await playwright.stop()


@pytest.mark.anyio
async def test_concurrent_calls_do_not_lose_blocked_navigation_report():
    """같은 sid의 병렬 호출은 차단 기록 소비까지 직렬화해야 한다."""
    class Context:
        def on(self, name, callback):
            pass

    guard = mcp_server._HumanPageGuard(Context(), object(), object())
    started = __import__("asyncio").Event()
    release_first = __import__("asyncio").Event()
    observed = []

    async def first():
        async def operation():
            started.set()
            await release_first.wait()
            guard.blocked_navigations.append(("first", "차단"))
            observed.extend(guard.blocked_navigations)
            guard.blocked_navigations.clear()
        await guard.run_serialized(operation)

    async def second():
        async def operation():
            guard.blocked_navigations.append(("second", "차단"))
            observed.extend(guard.blocked_navigations)
            guard.blocked_navigations.clear()
        await guard.run_serialized(operation)

    first_task = __import__("asyncio").create_task(first())
    await started.wait()
    second_task = __import__("asyncio").create_task(second())
    await __import__("asyncio").sleep(0)
    assert guard.blocked_navigations == []
    release_first.set()
    await __import__("asyncio").gather(first_task, second_task)

    assert observed == [("first", "차단"), ("second", "차단")]
