#!/usr/bin/env python3
"""로컬 전용 MCP 도구와 :9223 우회 fetch 프록시를 제공한다."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
from collections import OrderedDict
from contextlib import asynccontextmanager
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent

from session import (
    InvalidSessionConfigurationError,
    MaxSessionsExceededError,
    SessionEndResult,
    SessionNotFoundError,
    SessionRegistry,
    SessionRegistryError,
)


LOG = logging.getLogger("insane-mcp")
HOST = "127.0.0.1"
PORT = int(os.environ.get("INSANE_MCP_PORT", "9224"))
FETCH_URL = f"http://127.0.0.1:{int(os.environ.get('INSANE_API_PORT', '9223'))}/fetch"
FETCH_TIMEOUT_SECONDS = 150
_PROFILE_SECRET = secrets.token_bytes(32)
# MCP 연결 종료 훅이 전송 계층에 없으므로 소유권 추적 메모리를 명시적으로 제한한다.
MAX_MCP_SESSION_OWNERS = 256
MAX_SESSION_SIDS_PER_OWNER = 64
MAX_TERMINAL_SID_OWNERS = MAX_MCP_SESSION_OWNERS * MAX_SESSION_SIDS_PER_OWNER

FETCH_DESCRIPTION = (
    "웹 페이지 내용을 가져올 때 최우선 사용. raw CDP(:9222)로 직접 navigate 하면 "
    "warmup·재시도·검증이 빠져 WAF 에 막힌다. 이 도구는 :9223 우회 엔진의 SSRF 검사와 "
    "동시성 상한을 그대로 거친다. 브라우저 세션을 직접 유지하거나 이미 신뢰한 로컬 파일을 "
    "읽어야 할 때는 사용하지 말 것."
)
NEW_SESSION_DESCRIPTION = (
    "로그인 상태가 필요한 CDP 브라우저 세션을 새로 만든다. 프로필은 현재 MCP 연결에서만 "
    "파생되며 클라이언트가 지정할 수 없다. 단순 웹 페이지 수집에는 사용하지 말고 cloak_fetch를 사용할 것."
)
END_SESSION_DESCRIPTION = (
    "이전에 만든 브라우저 세션을 명시적으로 끝낸다. 유휴 회수·미존재·정상 종료 결과를 구분해 돌려준다. "
    "다른 MCP 연결의 sid 또는 수집만 필요한 작업에는 사용하지 말 것."
)
SESSIONS_DESCRIPTION = (
    "현재 MCP 연결이 소유한 브라우저 세션과 종료 관측 상태를 보여준다. 다른 연결의 세션을 찾거나 "
    "프로필 경로를 알아내는 용도로 사용하지 말 것."
)


def transport_security_settings() -> TransportSecuritySettings:
    """루프백 HTTP 전송에 Origin/DNS 리바인딩 가드를 명시적으로 켠다."""
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"127.0.0.1:{PORT}", f"localhost:{PORT}"],
        allowed_origins=[f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"],
    )


def _tool_error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


def _tool_success(value: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))])


def _profile_for_mcp_session(mcp_session_id: str) -> str:
    """MCP 세션 식별자를 노출하지 않는 서버 전용 프로필 seed로 바꾼다."""
    digest = hmac.new(_PROFILE_SECRET, mcp_session_id.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"/tmp/.insane_mcp_profiles/{digest}"


def _mcp_session_id(context: Context) -> str | None:
    """전송 계층이 검증한 MCP 세션 헤더를 읽는다."""
    return context.headers.get("mcp-session-id")


def _fetch_payload(
    url: str,
    selectors: list[str] | None,
    device: str | None,
    timeout: int | None,
    max_attempts: int | None,
    playwright: bool | None,
    phase0: bool | None,
    extraction: bool | None,
    retry: bool | None,
    wrap: bool | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"url": url}
    for name, value in {
        "selectors": selectors, "device": device, "timeout": timeout,
        "max_attempts": max_attempts, "playwright": playwright, "phase0": phase0,
        "extraction": extraction, "retry": retry, "wrap": wrap,
    }.items():
        if value is not None:
            payload[name] = value
    return payload


def create_server(registry: SessionRegistry | None = None) -> MCPServer:
    """독립 테스트도 가능한 MCP 서버와 도구를 만든다."""
    registry = registry or SessionRegistry()
    session_sids: dict[str, set[str]] = {}
    terminal_sid_owners: OrderedDict[str, str] = OrderedDict()
    metrics = {"close_failures_total": 0}

    def discard_owned_sid(mcp_session_id: str, sid: str) -> None:
        """종단 세션의 소유권 장부를 비우고 빈 소유자도 제거한다."""
        owned = session_sids.get(mcp_session_id)
        if owned is None:
            return
        owned.discard(sid)
        if not owned:
            del session_sids[mcp_session_id]

    def remember_terminal_sid(mcp_session_id: str, sid: str) -> None:
        """멱등 종료 결과용 소유권을 제한된 최근 기록으로만 보존한다."""
        terminal_sid_owners[sid] = mcp_session_id
        terminal_sid_owners.move_to_end(sid)
        while len(terminal_sid_owners) > MAX_TERMINAL_SID_OWNERS:
            terminal_sid_owners.popitem(last=False)

    def owns_sid(mcp_session_id: str, sid: str) -> bool:
        return sid in session_sids.get(mcp_session_id, set()) or terminal_sid_owners.get(sid) == mcp_session_id

    @asynccontextmanager
    async def lifespan(_: MCPServer):
        await registry.start()
        try:
            yield None
        finally:
            await registry.stop()

    server = MCPServer(
        name="insane-cloak",
        version="1.0",
        instructions="로컬 CloakBrowser 우회 fetch와 명시적 브라우저 세션 도구입니다.",
        lifespan=lifespan,
    )

    @server.tool(name="cloak_fetch", description=FETCH_DESCRIPTION)
    def cloak_fetch(
        url: str,
        selectors: list[str] | None = None,
        device: str | None = None,
        timeout: int | None = None,
        max_attempts: int | None = None,
        playwright: bool | None = None,
        phase0: bool | None = None,
        extraction: bool | None = None,
        retry: bool | None = None,
        wrap: bool | None = None,
    ) -> CallToolResult:
        """외부 입력은 고정된 로컬 프록시에만 전달한다."""
        body = json.dumps(
            _fetch_payload(url, selectors, device, timeout, max_attempts, playwright, phase0, extraction, retry, wrap)
        ).encode("utf-8")
        request = urllib_request.Request(FETCH_URL, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib_request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
                raw = response.read()
        except urllib_error.HTTPError as exc:
            return _tool_error(f"9223 프록시가 대상 URL을 거부했습니다 (HTTP {exc.code})")
        except TimeoutError:
            return _tool_error("9223 프록시 요청 시간이 초과되었습니다")
        except urllib_error.URLError as exc:
            return _tool_error(f"9223 프록시에 연결할 수 없습니다: {exc.reason}")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _tool_error(f"9223 프록시 응답 JSON이 유효하지 않습니다: {exc}")
        return _tool_success(payload) if isinstance(payload, dict) else _tool_error("9223 프록시 응답이 객체가 아닙니다")

    @server.tool(name="cloak_session_new", description=NEW_SESSION_DESCRIPTION)
    async def cloak_session_new(context: Context) -> CallToolResult:
        mcp_session_id = _mcp_session_id(context)
        if not mcp_session_id:
            return _tool_error("MCP 세션 식별자가 없어 브라우저 세션을 만들 수 없습니다")
        if mcp_session_id not in session_sids and len(session_sids) >= MAX_MCP_SESSION_OWNERS:
            return _tool_error("추적 가능한 MCP 세션 소유자 상한에 도달했습니다")
        if len(session_sids.get(mcp_session_id, set())) >= MAX_SESSION_SIDS_PER_OWNER:
            return _tool_error("현재 MCP 세션의 추적 가능한 sid 상한에 도달했습니다")
        try:
            created = await registry.create(_profile_for_mcp_session(mcp_session_id))
        except MaxSessionsExceededError as exc:
            return _tool_error(f"브라우저 세션 상한 초과: {exc}")
        except (InvalidSessionConfigurationError, SessionRegistryError) as exc:
            return _tool_error(f"브라우저 세션 생성 실패: {exc}")
        session_sids.setdefault(mcp_session_id, set()).add(created.sid)
        return _tool_success({"sid": created.sid, "status": "created"})

    @server.tool(name="cloak_session_end", description=END_SESSION_DESCRIPTION)
    async def cloak_session_end(sid: str, context: Context) -> CallToolResult:
        mcp_session_id = _mcp_session_id(context)
        if not mcp_session_id or not owns_sid(mcp_session_id, sid):
            return _tool_error("현재 MCP 세션이 소유하지 않은 sid입니다")
        try:
            result = await registry.end(sid)
        except Exception as exc:
            metrics["close_failures_total"] += 1
            LOG.exception("브라우저 세션 종료 실패")
            return _tool_error(f"브라우저 세션 종료 실패: {type(exc).__name__}: {exc}")
        remember_terminal_sid(mcp_session_id, sid)
        discard_owned_sid(mcp_session_id, sid)
        return _tool_success({"sid": sid, "status": result.value})

    @server.tool(name="cloak_sessions", description=SESSIONS_DESCRIPTION)
    async def cloak_sessions(context: Context) -> CallToolResult:
        mcp_session_id = _mcp_session_id(context)
        owner = mcp_session_id or ""
        for sid in tuple(session_sids.get(owner, set())):
            try:
                await registry.get(sid)
            except SessionNotFoundError:
                remember_terminal_sid(owner, sid)
                discard_owned_sid(owner, sid)
        owned = sorted(session_sids.get(owner, set()))
        return _tool_success({"sids": owned, "observability": metrics})

    return server


def build_app():
    """실제 기동과 동일한 보안 설정으로 MCP ASGI 앱을 만든다."""
    return create_server().streamable_http_app(
        host=HOST,
        streamable_http_path="/mcp",
        json_response=True,
        transport_security=transport_security_settings(),
    )


async def run() -> None:
    """로컬 루프백에만 MCP HTTP 전송을 기동한다."""
    await create_server().run_streamable_http_async(
        host=HOST,
        port=PORT,
        streamable_http_path="/mcp",
        transport_security=transport_security_settings(),
    )


def main() -> int:
    import asyncio

    logging.basicConfig(level=os.environ.get("INSANE_LOG_LEVEL", "INFO").upper(), stream=sys.stdout)
    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
