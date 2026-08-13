"""CloakBrowser 이미지의 실제 CDP 스텔스 특성을 회귀 검증한다."""
import os
import sys
import json
import threading
import urllib.error
import urllib.request

import pytest
from starlette.testclient import TestClient
from cdp_test_support import guarded_registry


# 검증 명령은 최신 소스를 /srv에 읽기 전용 마운트한다.
if "/srv" not in sys.path:
    sys.path.insert(0, "/srv")


CDP_URL = os.environ.get("PHASE2_CDP_URL", "http://127.0.0.1:19222")


@pytest.fixture(scope="module")
def browser_page():
    """CDP 페이지를 제공하고 CDP 미도달 환경은 건너뛴다."""
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        pytest.skip("Playwright 런타임이 없어 CDP 스텔스 검증을 건너뜁니다")

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.connect_over_cdp(CDP_URL)
        except Error as error:
            pytest.skip(f"CDP 연결 자체에 실패해 스텔스 검증을 건너뜁니다: {error}")

        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
        # 검사 대상은 브라우저 컨텍스트 속성이므로 외부 페이지가 필요 없다.
        page.goto("about:blank")

        yield page, browser
        page.close()
        browser.close()


@pytest.fixture(scope="module")
def browser_version():
    """CDP 버전 엔드포인트의 브라우저 식별 정보를 제공한다."""
    try:
        with urllib.request.urlopen(f"{CDP_URL.rstrip('/')}/json/version", timeout=5) as response:
            return json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        pytest.skip(f"CDP 버전 정보를 읽을 수 없습니다: {error}")


def test_navigator_webdriver_is_false(browser_page):
    """false와 프로토타입 속성 존재는 정상이며 undefined는 삭제 흔적으로 탐지될 수 있다."""
    page, _ = browser_page
    assert page.evaluate("navigator.webdriver") is False
    assert page.evaluate(
        "Object.prototype.hasOwnProperty.call(Navigator.prototype, 'webdriver')"
    ) is True


def test_no_cdc_artifacts(browser_page):
    """window에 ChromeDriver cdc_ 접두 흔적이 없다."""
    page, _ = browser_page
    artifacts = page.evaluate(
        "Object.getOwnPropertyNames(window).filter((name) => name.startsWith('cdc_'))"
    )
    assert artifacts == []


def test_ua_is_windows(browser_version):
    """CDP가 보고한 User-Agent는 Windows 환경을 위장한다."""
    assert "Windows NT" in browser_version["User-Agent"]


def test_platform_matches_ua(browser_page, browser_version):
    """navigator.platform은 Windows User-Agent와 모순되지 않는다."""
    page, _ = browser_page
    user_agent = browser_version["User-Agent"]
    platform = page.evaluate("navigator.platform")

    assert "Windows NT" in user_agent
    assert platform.startswith("Win")


def test_guarded_session_preserves_browser_fingerprint():
    """Fetch 가드가 실제 cloak_session_new 경로의 지문을 바꾸지 않아야 한다."""
    import mcp_server
    registry = guarded_registry(CDP_URL, max_sessions=2, idle_timeout=60)
    app = mcp_server.create_server(registry).streamable_http_app(
        host=mcp_server.HOST,
        streamable_http_path="/mcp",
        json_response=True,
        transport_security=mcp_server.transport_security_settings(),
    )
    with TestClient(app, base_url=f"http://127.0.0.1:{mcp_server.PORT}") as client:
        initialized = client.post("/mcp", headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "stealth-test", "version": "1"}}})
        owner = initialized.headers["mcp-session-id"]
        created = client.post("/mcp", headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Mcp-Session-Id": owner}, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "cloak_session_new", "arguments": {}}}).json()["result"]
        sid = json.loads(created["content"][0]["text"])["sid"]
        endpoint = registry._sessions[sid].metadata.endpoint
        observed = []

        def inspect_guarded_page() -> None:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(endpoint)
                try:
                    page = browser.contexts[0].pages[-1]
                    observed.extend((
                        page.evaluate("navigator.webdriver"),
                        page.evaluate("Object.getOwnPropertyNames(window).filter((name) => name.startsWith('cdc_'))"),
                        page.evaluate("navigator.platform"),
                        page.evaluate("String(window.open)"),
                    ))
                finally:
                    browser.close()

        inspector = threading.Thread(target=inspect_guarded_page)
        inspector.start()
        inspector.join()
        assert observed[0] is False
        assert observed[1] == []
    assert observed[2].startswith("Win")
    assert "native code" in observed[3]
