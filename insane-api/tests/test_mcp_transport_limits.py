"""MCP HTTP 전송 세션의 사전 차단·상한 계약을 고정한다."""
from concurrent.futures import ThreadPoolExecutor
import sys
from threading import Barrier

import pytest
from starlette.testclient import TestClient


if "/srv" not in sys.path:
    sys.path.insert(0, "/srv")


import mcp_server


def _base_url() -> str:
    return f"http://127.0.0.1:{mcp_server.PORT}"


def _initialize(client: TestClient) -> str:
    response = client.post(
        "/mcp",
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "limits", "version": "1"}},
        },
    )
    assert response.status_code == 200
    return response.headers["mcp-session-id"]


def _manager(app):
    return app.state.transport_manager


def test_rejected_request_creates_no_session() -> None:
    """보안 거부는 SDK 매니저에 도달하기 전 끝나야 한다."""
    app = mcp_server.build_app()
    with TestClient(app, base_url=_base_url()) as client:
        for _ in range(10):
            response = client.post(
                "/mcp", headers={"Host": "evil.example", "Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.status_code == 421
        assert len(_manager(app)._server_instances) == 0


def test_new_session_over_capacity_returns_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """새 연결만 전송 세션 정원을 소비하며 초과 요청은 재시도를 안내한다."""
    monkeypatch.setenv("INSANE_MCP_TRANSPORT_MAX_SESSIONS", "2")
    app = mcp_server.build_app()
    with TestClient(app, base_url=_base_url()) as client:
        _initialize(client)
        _initialize(client)
        response = client.post(
            "/mcp", headers={"Content-Type": "application/json", "Accept": "application/json"},
            json={"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "limits", "version": "1"}}},
        )
        assert response.status_code == 503
        assert response.headers["retry-after"]
        assert response.content
        assert len(_manager(app)._server_instances) == 2


def test_concurrent_new_sessions_respect_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    """동시 initialize도 등록 전 대기 수까지 포함해 전송 세션 상한을 지킨다."""
    max_sessions = 5
    request_count = 60
    monkeypatch.setenv("INSANE_MCP_TRANSPORT_MAX_SESSIONS", str(max_sessions))
    app = mcp_server.build_app()
    barrier = Barrier(request_count)

    def initialize_concurrently(client: TestClient) -> int:
        barrier.wait()
        response = client.post(
            "/mcp",
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "limits", "version": "1"}},
            },
        )
        return response.status_code

    with TestClient(app, base_url=_base_url()) as client:
        with ThreadPoolExecutor(max_workers=request_count) as executor:
            statuses = list(executor.map(initialize_concurrently, [client] * request_count))
        assert sum(200 <= status < 300 for status in statuses) <= max_sessions
        assert len(_manager(app)._server_instances) <= max_sessions
        assert 503 in statuses


def test_existing_session_passes_at_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    """정원이 찬 뒤에도 기존 연결의 요청은 계속 처리한다."""
    monkeypatch.setenv("INSANE_MCP_TRANSPORT_MAX_SESSIONS", "2")
    app = mcp_server.build_app()
    with TestClient(app, base_url=_base_url()) as client:
        existing_session = _initialize(client)
        _initialize(client)
        response = client.post(
            "/mcp",
            headers={"Content-Type": "application/json", "Accept": "application/json", "Mcp-Session-Id": existing_session},
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        )
    assert response.status_code == 200


def test_missing_private_registry_fails_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """SDK private registry 계약이 깨지면 상한을 조용히 해제하지 않는다."""
    class MissingRegistryManager:
        def __init__(self, **kwargs) -> None:
            pass

    monkeypatch.setattr(mcp_server, "StreamableHTTPSessionManager", MissingRegistryManager)

    with pytest.raises(RuntimeError, match="_server_instances"):
        mcp_server.build_app()


def test_missing_private_lowlevel_server_fails_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """SDK 저수준 서버 계약이 깨지면 원인을 드러내고 시작을 거부한다."""
    class MissingLowlevelServer:
        pass

    monkeypatch.setattr(mcp_server, "create_server", lambda registry=None: MissingLowlevelServer())

    with pytest.raises(RuntimeError, match="_lowlevel_server"):
        mcp_server.build_app()


def test_rebuilt_app_matches_sdk_shape() -> None:
    """저수준 재구성이 SDK의 route/lifespan 표면을 보존한다."""
    rebuilt = mcp_server.build_app()
    sdk_app = mcp_server.create_server().streamable_http_app(
        host=mcp_server.binding_host(),
        streamable_http_path="/mcp",
        json_response=True,
        transport_security=mcp_server.transport_security_settings(),
    )

    def route_shape(app):
        return {(route.path, frozenset(route.methods or ())) for route in app.routes}

    assert route_shape(rebuilt) == route_shape(sdk_app)
    assert rebuilt.router.lifespan_context is not None
    assert sdk_app.router.lifespan_context is not None
