"""MCP HTTP 경계와 도구 계약을 고정한다."""
import json
import os
import sys
import time
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.request import Request, urlopen

import pytest
from starlette.testclient import TestClient

if "/srv" not in sys.path:
    sys.path.insert(0, "/srv")

import mcp_server


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _app():
    return mcp_server.build_app()


def _app_with_registry(registry):
    """실제 HTTP 전송 경로에서 CDP 없이 세션 도구를 검증한다."""
    return mcp_server.create_server(registry).streamable_http_app(
        host=mcp_server.HOST,
        streamable_http_path="/mcp",
        json_response=True,
        transport_security=mcp_server.transport_security_settings(),
    )


def _base_url() -> str:
    return f"http://127.0.0.1:{mcp_server.PORT}"


def test_binding_host_follows_container_convention(monkeypatch: pytest.MonkeyPatch) -> None:
    """컨테이너는 포트 매핑을 위해 전체 인터페이스, 로컬은 루프백을 쓴다."""
    monkeypatch.setattr(mcp_server, "in_container", lambda: True)
    assert mcp_server.binding_host() == "0.0.0.0"

    monkeypatch.setattr(mcp_server, "in_container", lambda: False)
    assert mcp_server.binding_host() == "127.0.0.1"


def test_host_published_mcp_accepts_initialize() -> None:
    """호스트 포트 매핑을 거친 MCP 초기화가 세션 식별자를 발급한다."""
    public_url = os.environ.get("MCP_PUBLIC_URL", "http://127.0.0.1:19224")
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "reachability-test", "version": "1"},
            },
        }
    ).encode("utf-8")
    request = Request(
        f"{public_url.rstrip('/')}/mcp",
        data=payload,
        # 프로브가 19224→9224로 remap 해 Host 포트가 어긋나므로, 프로덕션(9224:9224)과 동일한 Host를 보낸다. 이 테스트가 보는 것은 컨테이너 밖에서 소켓에 닿는가이지 Host 가드가 아니다.
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Host": f"127.0.0.1:{mcp_server.PORT}",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=10) as response:
            assert response.status == 200
            assert response.headers.get("mcp-session-id")
    except HTTPError:
        raise
    except (OSError, URLError) as exc:
        pytest.skip(f"MCP_PUBLIC_URL({public_url}) 공개 포트가 없어 도달성 검증을 건너뜁니다: {exc}")


def _initialize(client: TestClient) -> str:
    response = client.post(
        "/mcp",
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        },
    )
    assert response.status_code == 200
    return response.headers["mcp-session-id"]


def _call_tool(client: TestClient, session_id: str, name: str, arguments: dict):
    response = client.post(
        "/mcp",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Mcp-Session-Id": session_id,
        },
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response.status_code == 200
    result = response.json()["result"]
    text = result["content"][0]["text"]
    return result, json.loads(text) if result.get("isError") is not True else text


def test_forged_origin_is_rejected() -> None:
    """무인증 HTTP 전송은 허가하지 않은 Origin을 반드시 거부한다."""
    with TestClient(_app(), base_url=_base_url()) as client:
        response = client.post(
            "/mcp",
            headers={"Origin": "https://attacker.invalid", "Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )

    assert response.status_code == 403


@pytest.mark.parametrize("host", ["127.0.0.1:19224", "evil.example"])
def test_forged_host_is_rejected(host: str) -> None:
    """DNS 리바인딩 가드는 허가하지 않은 Host를 반드시 거부한다."""
    with TestClient(_app(), base_url=_base_url()) as client:
        response = client.post(
            "/mcp",
            headers={"Host": host, "Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )

    assert response.status_code == 421


def test_create_server_default_registry_uses_proxy_attached_cdp_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """주입 레지스트리가 없으면 실제 세션 생성 경로에 SOCKS 가드 URL을 넘긴다."""
    captured = []

    class CapturingRegistry:
        def __init__(self, *, cdp_url: str) -> None:
            captured.append(cdp_url)

    monkeypatch.setattr(mcp_server, "SessionRegistry", CapturingRegistry)
    monkeypatch.setattr(
        mcp_server,
        "session_cdp_url",
        lambda: "http://127.0.0.1:9222?proxy=socks5://127.0.0.1:9225",
    )

    mcp_server.create_server()

    assert captured == ["http://127.0.0.1:9222?proxy=socks5://127.0.0.1:9225"]


@pytest.mark.anyio
async def test_run_enables_loopback_transport_security(monkeypatch: pytest.MonkeyPatch) -> None:
    """실제 기동 경로도 Origin/DNS 리바인딩 가드를 명시적으로 전달한다."""
    received = {}

    class FakeServer:
        async def run_streamable_http_async(self, **kwargs) -> None:
            received.update(kwargs)

    monkeypatch.setattr(mcp_server, "create_server", lambda: FakeServer())

    await mcp_server.run()

    # 바인딩 값 자체는 test_binding_host_follows_container_convention가 검증한다.
    # 여기서는 run()이 계산한 값을 SDK 기동 인자로 배선하는지만 확인한다.
    assert received["host"] == mcp_server.binding_host()
    assert received["port"] == mcp_server.PORT
    assert "transport_security" in received
    security = received["transport_security"]
    assert security is not None
    assert security.enable_dns_rebinding_protection is True


@pytest.mark.anyio
async def test_cloak_fetch_proxies_9223_and_blocks_private(monkeypatch: pytest.MonkeyPatch) -> None:
    """fetch 도구는 엔진을 직접 부르지 않고 HTTP 프록시의 SSRF 판정을 보존한다."""
    requested = []

    def blocked(request, timeout):
        requested.append((request.full_url, timeout))
        raise HTTPError(request.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(mcp_server.urllib_request, "urlopen", blocked)
    server = mcp_server.create_server()

    result = await server.call_tool("cloak_fetch", {"url": "http://169.254.169.254/"})

    assert requested[0][0] == "http://127.0.0.1:9223/fetch"
    assert result.is_error is True
    assert "9223 프록시가 대상 URL을 거부했습니다 (HTTP 403)" in result.content[0].text


@pytest.mark.anyio
async def test_tool_failure_returns_isError_not_jsonrpc_error() -> None:
    """도구 실행 실패는 모델이 읽을 수 있는 도구 결과여야 한다."""
    result = await mcp_server.create_server().call_tool("cloak_fetch", {"url": ""})

    assert result.is_error is True
    assert result.content[0].text


@pytest.mark.anyio
async def test_tool_descriptions_carry_routing_rule() -> None:
    tools = await mcp_server.create_server().list_tools()
    fetch_tool = next(tool for tool in tools if tool.name == "cloak_fetch")

    assert "웹 페이지 내용을 가져올 때 최우선 사용." in fetch_tool.description
    assert "raw CDP(:9222)로 직접 navigate 하면 warmup·재시도·검증이 빠져 WAF 에 막힌다." in fetch_tool.description


@pytest.mark.anyio
async def test_session_tools_do_not_accept_profile_dir() -> None:
    tools = await mcp_server.create_server().list_tools()
    new_tool = next(tool for tool in tools if tool.name == "cloak_session_new")

    properties = new_tool.input_schema.get("properties", {})
    assert not any("profile" in name.lower() or "dir" in name.lower() for name in properties)


@pytest.mark.anyio
async def test_tools_list_schema() -> None:
    tools = await mcp_server.create_server().list_tools()
    by_name = {tool.name: tool for tool in tools}

    assert {"cloak_fetch", "cloak_session_new", "cloak_session_end", "cloak_sessions"} <= set(by_name)
    assert "url" in by_name["cloak_fetch"].input_schema["properties"]


@pytest.mark.anyio
async def test_session_tools_execute_and_preserve_end_results() -> None:
    """실제 MCP 호출이 생성·조회·종료·미존재 결과를 모두 전달한다."""
    closed = []

    class FakeBrowser:
        async def close(self) -> None:
            closed.append(True)

    registry = mcp_server.SessionRegistry(
        browser_factory=lambda endpoint: FakeBrowser(), max_sessions=2, idle_timeout=1
    )
    with TestClient(_app_with_registry(registry), base_url=_base_url()) as client:
        session_id = _initialize(client)
        new_result, new_payload = _call_tool(client, session_id, "cloak_session_new", {})
        sid = new_payload["sid"]
        list_result, list_payload = _call_tool(client, session_id, "cloak_sessions", {})
        end_result, end_payload = _call_tool(client, session_id, "cloak_session_end", {"sid": sid})
        repeat_result, repeat_payload = _call_tool(client, session_id, "cloak_session_end", {"sid": sid})

    assert new_result.get("isError") is not True
    assert new_payload["status"] == "created"
    assert list_result.get("isError") is not True
    assert list_payload["sids"] == [sid]
    assert end_result.get("isError") is not True
    assert end_payload == {"sid": sid, "status": "closed"}
    assert repeat_result.get("isError") is not True
    assert repeat_payload == {"sid": sid, "status": "not_found"}
    assert closed == [True]


@pytest.mark.anyio
async def test_session_tools_isolate_mcp_connections() -> None:
    """다른 MCP 연결은 소유하지 않은 sid를 조회하거나 종료할 수 없다."""
    class FakeBrowser:
        async def close(self) -> None:
            pass

    registry = mcp_server.SessionRegistry(
        browser_factory=lambda endpoint: FakeBrowser(), max_sessions=2, idle_timeout=1
    )
    with TestClient(_app_with_registry(registry), base_url=_base_url()) as client:
        first_session_id = _initialize(client)
        second_session_id = _initialize(client)
        _, new_payload = _call_tool(client, first_session_id, "cloak_session_new", {})
        sid = new_payload["sid"]
        list_result, list_payload = _call_tool(client, second_session_id, "cloak_sessions", {})
        end_result, end_payload = _call_tool(client, second_session_id, "cloak_session_end", {"sid": sid})

    assert list_result.get("isError") is not True
    assert list_payload["sids"] == []
    assert end_result["isError"] is True
    assert "소유하지 않은 sid" in end_payload


def test_closed_sessions_do_not_consume_owner_sid_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """정상 종료한 sid는 같은 연결의 추적 상한을 즉시 되돌려야 한다."""
    monkeypatch.setattr(mcp_server, "MAX_SESSION_SIDS_PER_OWNER", 2)

    class FakeBrowser:
        async def close(self) -> None:
            pass

    registry = mcp_server.SessionRegistry(
        browser_factory=lambda endpoint: FakeBrowser(), max_sessions=1, idle_timeout=1
    )
    with TestClient(_app_with_registry(registry), base_url=_base_url()) as client:
        session_id = _initialize(client)
        for _ in range(mcp_server.MAX_SESSION_SIDS_PER_OWNER * 2):
            new_result, new_payload = _call_tool(client, session_id, "cloak_session_new", {})
            assert new_result.get("isError") is not True
            assert new_payload["status"] == "created"
            end_result, end_payload = _call_tool(
                client, session_id, "cloak_session_end", {"sid": new_payload["sid"]}
            )

            assert end_result.get("isError") is not True
            assert end_payload["status"] == "closed"


def test_closed_sessions_do_not_consume_owner_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """정상 종료한 연결은 전역 소유자 상한을 영구 점유하지 않아야 한다."""
    monkeypatch.setattr(mcp_server, "MAX_MCP_SESSION_OWNERS", 2)

    class FakeBrowser:
        async def close(self) -> None:
            pass

    registry = mcp_server.SessionRegistry(
        browser_factory=lambda endpoint: FakeBrowser(), max_sessions=1, idle_timeout=1
    )
    with TestClient(_app_with_registry(registry), base_url=_base_url()) as client:
        for _ in range(mcp_server.MAX_MCP_SESSION_OWNERS * 2):
            session_id = _initialize(client)
            new_result, new_payload = _call_tool(client, session_id, "cloak_session_new", {})
            assert new_result.get("isError") is not True
            assert new_payload["status"] == "created"
            end_result, end_payload = _call_tool(
                client, session_id, "cloak_session_end", {"sid": new_payload["sid"]}
            )

            assert end_result.get("isError") is not True
            assert end_payload["status"] == "closed"


def test_sessions_query_prunes_reaped_sid(monkeypatch: pytest.MonkeyPatch) -> None:
    """유휴 리퍼가 회수한 sid도 조회 시 소유권 장부에서 수렴해야 한다."""
    monkeypatch.setattr(mcp_server, "MAX_SESSION_SIDS_PER_OWNER", 1)

    class FakeBrowser:
        async def close(self) -> None:
            pass

    registry = mcp_server.SessionRegistry(
        browser_factory=lambda endpoint: FakeBrowser(), max_sessions=1, idle_timeout=0.01, reaper_interval=10
    )
    with TestClient(_app_with_registry(registry), base_url=_base_url()) as client:
        session_id = _initialize(client)
        _, created = _call_tool(client, session_id, "cloak_session_new", {})
        time.sleep(0.02)
        assert client.portal.call(registry.reap_idle) == (created["sid"],)

        list_result, list_payload = _call_tool(client, session_id, "cloak_sessions", {})
        new_result, new_payload = _call_tool(client, session_id, "cloak_session_new", {})

    assert list_result.get("isError") is not True
    assert list_payload["sids"] == []
    assert new_result.get("isError") is not True
    assert new_payload["status"] == "created"


def test_notification_has_no_body_and_unsupported_method_is_jsonrpc_error() -> None:
    """알림은 응답하지 않고, 프로토콜 오류만 JSON-RPC 오류로 보낸다."""
    with TestClient(_app(), base_url=_base_url()) as client:
        session_id = _initialize(client)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Mcp-Session-Id": session_id,
        }
        notification = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "method": "notifications/cancelled"},
        )
        unsupported = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 4, "method": "not/a/method"},
        )

    assert notification.status_code == 202
    assert notification.content == b""
    assert unsupported.status_code == 200
    assert unsupported.json()["error"]["code"] == -32601
