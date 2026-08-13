#!/usr/bin/env python3
"""로컬 전용 MCP 도구와 :9223 우회 fetch 프록시를 제공한다."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from collections.abc import Awaitable, Callable
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import urlsplit

import cdp_bridge
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from mcp.types import CallToolResult, TextContent
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send
import uvicorn

from session import (
    InvalidSessionConfigurationError,
    MaxSessionsExceededError,
    SessionEndResult,
    SessionNotFoundError,
    SessionRegistry,
    SessionRegistryError,
    _environment_positive_number,
)


# browser navigate는 :9223 엔진 경계를 거치지 않으므로 같은 URL 분류기를 직접 사용한다.
cdp_bridge.install()
from engine import safety  # noqa: E402  (CDP 브리지를 먼저 설치해야 한다)
from cloak_executor import _endpoint as _cloak_endpoint  # noqa: E402


LOG = logging.getLogger("insane-mcp")
PORT = int(os.environ.get("INSANE_MCP_PORT", "9224"))
FETCH_URL = f"http://127.0.0.1:{int(os.environ.get('INSANE_API_PORT', '9223'))}/fetch"
FETCH_TIMEOUT_SECONDS = 150
NAVIGATION_TIMEOUT_MS = 30_000
INTERACTION_TIMEOUT_MS = 15_000
MAX_TYPE_TEXT_LENGTH = 8_192
MAX_TEXT_LENGTH = 16_384
MAX_SCROLL_DELTA_Y = 10_000
MAX_EXCEPTION_TEXT_LENGTH = 512
SCREENSHOT_DIRECTORY = "/tmp/insane_mcp_screenshots"
MAX_SCREENSHOT_BYTES = 10 * 1024 * 1024
MAX_SCREENSHOT_FILES = 32
MAX_SCREENSHOT_TOTAL_BYTES = 128 * 1024 * 1024
# DNS 해석은 libc 재시도에 따라 장시간 멈출 수 있으므로 가드의 판정 대기 시간을 제한한다.
NAVIGATION_CLASSIFY_TIMEOUT_SECONDS = 2.0
MAX_BLOCKED_NAVIGATIONS_REPORTED = 16
_PROFILE_SECRET = secrets.token_bytes(32)
# MCP 연결 종료 훅이 전송 계층에 없으므로 소유권 추적 메모리를 명시적으로 제한한다.
MAX_MCP_SESSION_OWNERS = 256
MAX_SESSION_SIDS_PER_OWNER = 64
MAX_TERMINAL_SID_OWNERS = MAX_MCP_SESSION_OWNERS * MAX_SESSION_SIDS_PER_OWNER
DEFAULT_TRANSPORT_MAX_SESSIONS = 128
DEFAULT_TRANSPORT_IDLE_TIMEOUT = 900.0


def in_container() -> bool:
    """Cloakserve와 같은 표식으로 컨테이너 실행 여부를 판별한다."""
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def binding_host() -> str:
    """컨테이너 포트 매핑에는 전체 인터페이스, 로컬 실행에는 루프백을 쓴다."""
    return "0.0.0.0" if in_container() else "127.0.0.1"


HOST = binding_host()


def session_cdp_url(base_url: str = "http://127.0.0.1:9222") -> str:
    """클라이언트 입력과 무관하게 세션 Chrome에 내부 SOCKS 가드를 부착한다."""
    proxy_port = int(os.environ.get("INSANE_SSRF_PROXY_PORT", "9225"))
    if not 1 <= proxy_port <= 65_535:
        raise InvalidSessionConfigurationError("INSANE_SSRF_PROXY_PORT는 유효한 포트여야 합니다")
    separator = "&" if "?" in base_url else "?"
    return f"{base_url}{separator}proxy=socks5://127.0.0.1:{proxy_port}"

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
GOTO_DESCRIPTION = (
    "현재 MCP 연결이 소유한 sid의 브라우저를 공개 HTTP(S) URL로 탐색하고 상태를 유지한다. "
    "단순히 URL 내용만 필요하면 cloak_fetch가 더 싸고 안전하다. chrome-devtools-mcp의 snapshot uid와 "
    "이 도구의 CSS selector는 좌표계가 호환되지 않으므로 섞어 쓰지 말 것. 상태 혼선을 막기 위해 "
    "한 흐름에는 한 MCP를 권장하며, 사설·루프백 주소 탐색에는 사용하지 말 것. 새 탭·팝업은 지원하지 않고 즉시 닫혀 "
    "도구 호출이 오류가 된다."
)
CLICK_DESCRIPTION = (
    "소유한 sid의 현재 페이지에서 CSS selector를 인간형 마우스 이동 뒤 클릭한다. snapshot uid가 아닌 "
    "CSS selector만 받으므로 chrome-devtools-mcp 셀렉터와 섞어 쓰지 말 것. 단순 내용 수집이나 다른 MCP "
    "세션의 페이지 조작에는 사용하지 말 것; 한 흐름에는 한 MCP를 권장한다. 새 탭·팝업은 지원하지 않고 즉시 닫혀 "
    "도구 호출이 오류가 된다."
)
TYPE_DESCRIPTION = (
    "소유한 sid의 현재 페이지 CSS selector에 인간형 타이핑 간격으로 텍스트를 입력한다. 비밀값을 불필요하게 "
    "입력하거나 chrome-devtools-mcp snapshot uid를 전달할 때는 사용하지 말 것. 한 흐름에는 한 MCP를 권장한다."
)
SCROLL_DESCRIPTION = (
    "소유한 sid의 현재 페이지를 인간형 마우스 휠로 스크롤한다. CSS selector나 snapshot uid가 필요한 요소 조작, "
    "다른 MCP 세션의 조작에는 사용하지 말 것; 한 흐름에는 한 MCP를 권장한다."
)
TEXT_DESCRIPTION = (
    "현재 세션에서 이미 연 페이지 또는 CSS selector 범위의 보이는 텍스트를 읽는다. 페이지를 이미 "
    "세션에서 열어둔 경우에만 사용하고, 단순히 URL 내용만 필요하면 cloak_fetch가 더 싸고 안전하다. "
    "chrome-devtools-mcp snapshot uid를 selector로 전달하거나 다른 MCP 세션을 읽으려 할 때는 사용하지 말 것."
)
SHOT_DESCRIPTION = (
    "현재 세션 페이지의 스크린샷을 기본적으로 컨테이너 내부의 제한된 임시 경로로 저장해 돌려준다. "
    "이미지를 모델 입력에 꼭 넣어야 할 때만 format=inline을 명시하고, 단순 URL 수집에는 cloak_fetch를 "
    "사용할 것. chrome-devtools-mcp snapshot uid, 임의 파일 경로, 다른 MCP 세션에는 사용하지 말 것."
)


def transport_security_settings() -> TransportSecuritySettings:
    """브라우저 JS의 Origin/DNS 리바인딩을 막는 루프백 전송 가드를 켠다.

    Host는 TCP 발신지가 아닌 클라이언트가 보낸 문자열이므로, Origin을 생략하고 허가된
    Host를 위조할 수 있는 비브라우저·같은 브리지 컨테이너 호출자에게는 방어선이 아니다.
    이 가드는 그 호출자를 인증하거나 격리하지 않으며, 해당 경계는 네트워크 구성에 맡긴다.
    """
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"127.0.0.1:{PORT}", f"localhost:{PORT}"],
        allowed_origins=[f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"],
    )


def _tool_error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


def _tool_success(value: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))])


def _exception_text(exc: BaseException) -> str:
    """외부 예외 메시지가 MCP 응답을 과도하게 키우지 않도록 제한한다."""
    return str(exc)[:MAX_EXCEPTION_TEXT_LENGTH]


def _screenshot_session_directory(sid: str) -> str:
    """서버가 발급한 sid만 세션별 캡처 디렉터리 이름으로 사용한다."""
    if not sid or sid != os.path.basename(sid) or any(character not in "0123456789abcdef-" for character in sid):
        raise ValueError("유효하지 않은 스크린샷 세션 식별자입니다")
    return os.path.join(SCREENSHOT_DIRECTORY, sid)


def _ensure_secure_screenshot_directory(path: str) -> None:
    """예측 가능한 임시 경로의 링크·느슨한 권한·소유자 불일치를 거부한다."""
    try:
        os.mkdir(path, mode=0o700)
    except FileExistsError:
        pass
    metadata = os.lstat(path)
    if os.path.islink(path):
        raise RuntimeError(f"스크린샷 디렉터리는 심볼릭 링크일 수 없습니다: {path}")
    if not os.path.isdir(path):
        raise RuntimeError(f"스크린샷 경로는 디렉터리여야 합니다: {path}")
    if metadata.st_uid != os.geteuid():
        raise RuntimeError(f"스크린샷 디렉터리 소유자가 현재 프로세스와 다릅니다: {path}")
    if metadata.st_mode & 0o777 != 0o700:
        raise RuntimeError(f"스크린샷 디렉터리 권한은 0700이어야 합니다: {path}")


def _cleanup_screenshots(directory: str, reserved_bytes: int = 0) -> None:
    """한 MCP 세션의 오래된 캡처만 파일·총용량 상한 안으로 정리한다."""
    entries = []
    with os.scandir(directory) as scanned:
        for entry in scanned:
            if not entry.is_file(follow_symlinks=False) or not entry.name.endswith(".png"):
                continue
            stat = entry.stat(follow_symlinks=False)
            entries.append((stat.st_mtime, stat.st_size, entry.path))
    entries.sort()
    total_bytes = sum(size for _, size, _ in entries)
    while (
        len(entries) >= MAX_SCREENSHOT_FILES
        or total_bytes + reserved_bytes > MAX_SCREENSHOT_TOTAL_BYTES
    ):
        _, size, path = entries.pop(0)
        try:
            os.unlink(path)
        except FileNotFoundError:
            LOG.info("스크린샷 정리 경합으로 이미 제거된 파일입니다: %s", path)
        else:
            total_bytes -= size


def _store_screenshot(image: bytes, sid: str) -> str:
    """생성한 PNG만 무작위 이름으로 저장하고, 호출자가 경로를 지정하지 못하게 한다."""
    if len(image) > MAX_SCREENSHOT_BYTES:
        raise ValueError(f"스크린샷 크기가 {MAX_SCREENSHOT_BYTES}바이트 상한을 초과했습니다")
    _ensure_secure_screenshot_directory(SCREENSHOT_DIRECTORY)
    directory = _screenshot_session_directory(sid)
    _ensure_secure_screenshot_directory(directory)
    _cleanup_screenshots(directory, len(image))
    path = os.path.join(directory, f"{time.time_ns()}-{uuid.uuid4().hex}.png")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(image)
    except BaseException:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        raise
    return path


def _remove_session_screenshots(sid: str) -> None:
    """명시적으로 끝난 세션의 캡처만 제거한다."""
    directory = _screenshot_session_directory(sid)
    if not os.path.lexists(directory):
        return
    _ensure_secure_screenshot_directory(directory)
    for entry in os.scandir(directory):
        if entry.is_file(follow_symlinks=False):
            try:
                os.unlink(entry.path)
            except FileNotFoundError:
                LOG.info("세션 스크린샷 정리 경합으로 이미 제거된 파일입니다: %s", entry.path)
    os.rmdir(directory)


async def classify_navigation_url(url: str) -> tuple[bool, str]:
    """탐색 URL 분류를 이벤트 루프 밖에서 제한 시간 안에 수행한다."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(safety.classify_url, url, allow_private=False),
            timeout=NAVIGATION_CLASSIFY_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        # 일반 fetch 분류기는 DNS 실패를 허용할 수 있지만, CDP 가드에서는 판정 불가를 차단한다.
        return False, "분류 시간 초과"


def _blocked_navigation_error(blocked_navigations: list[tuple[str, str]]) -> CallToolResult:
    """누적된 탐색 차단 내역을 제한된 크기로 호출자에게 돌려준다."""
    reported = blocked_navigations[:MAX_BLOCKED_NAVIGATIONS_REPORTED]
    details = "; ".join(f"{url} ({reason})" for url, reason in reported)
    omitted = len(blocked_navigations) - len(reported)
    suffix = f"; 추가 {omitted}건 생략" if omitted else ""
    return _tool_error(f"차단된 대상 URL: {details}{suffix}")


class _HumanPageGuard:
    """세션 수명 동안 CDP Fetch 요청과 팝업을 fail-closed 처리한다."""

    def __init__(self, context: Any, page: Any, cdp: Any) -> None:
        self.context = context
        self.page = page
        self.cdp = cdp
        self.blocked_navigations: list[tuple[str, str]] = []
        self._pending: set[asyncio.Task[None]] = set()
        self._closed = False
        self.operation_lock = asyncio.Lock()

    async def install(self) -> None:
        loop = asyncio.get_running_loop()

        def schedule(event: dict[str, Any]) -> None:
            if self._closed:
                return
            task = loop.create_task(self._handle_pause(event))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)

        def reject_popup(popup: Any) -> None:
            if self._closed:
                return
            task = loop.create_task(self._close_popup(popup))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)

        self.cdp.on("Fetch.requestPaused", schedule)
        # Fetch 패턴에 resourceType을 생략하면 모든 네트워크 리소스가 멈춘다.
        # 문서뿐 아니라 XHR/fetch/script/img 등의 사설 대상 접근도 같은 fail-closed 판정을 거친다.
        await self.cdp.send("Fetch.enable", {"patterns": [{"requestStage": "Request"}]})
        # CSS 단일 페이지 조작 계약상 새 target은 지원하지 않는다. Playwright가 page를
        # 알리는 즉시 닫고, 도구 호출은 성공으로 보이지 않게 차단 기록을 남긴다.
        self.context.on("page", reject_popup)

    async def _close_popup(self, popup: Any) -> None:
        self.blocked_navigations.append((getattr(popup, "url", "새 탭"), "팝업은 지원하지 않습니다"))
        try:
            await popup.close(run_before_unload=False)
        except Exception:
            LOG.exception("허용되지 않은 팝업 종료 실패")

    async def _handle_pause(self, event: dict[str, Any]) -> None:
        request_id = event["requestId"]
        url = event["request"]["url"]
        try:
            allowed, reason = await classify_navigation_url(url)
            if not allowed:
                self.blocked_navigations.append((url, reason))
                await self.cdp.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
                return
            await self.cdp.send("Fetch.continueRequest", {"requestId": request_id})
        except Exception:
            LOG.exception("CDP 탐색 가드 처리 실패: %s", url)
            self.blocked_navigations.append((url, "가드 처리 실패"))
            try:
                await self.cdp.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
            except Exception:
                LOG.exception("CDP 탐색 차단 요청도 실패했습니다: %s", url)

    async def run_serialized(self, operation: Callable[[], Awaitable[Any]]) -> Any:
        """같은 페이지를 조작하는 호출과 차단 기록 소비를 하나씩 처리한다."""
        async with self.operation_lock:
            return await operation()

    async def close(self) -> None:
        self._closed = True
        if self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=True)
        await self.cdp.send("Fetch.disable")


class _UnavailableHumanPageGuard:
    """CDP 핸들이 없는 레지스트리 단위 테스트 연결의 명시적 비탐색 가드다."""

    def __init__(self) -> None:
        self.page = None
        self.blocked_navigations: list[tuple[str, str]] = []
        self.operation_lock = asyncio.Lock()

    async def close(self) -> None:
        return None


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
    registry = registry or SessionRegistry(cdp_url=session_cdp_url())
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

    async def active_owned_session(sid: str, context: Context) -> tuple[Any | None, CallToolResult | None]:
        """소유권을 먼저 확인하고 조회로 유휴 회수를 미룬다."""
        mcp_session_id = _mcp_session_id(context)
        if not mcp_session_id or not owns_sid(mcp_session_id, sid):
            return None, _tool_error("현재 MCP 세션이 소유하지 않은 sid입니다")
        try:
            return await registry.get(sid), None
        except SessionNotFoundError as exc:
            discard_owned_sid(mcp_session_id, sid)
            remember_terminal_sid(mcp_session_id, sid)
            return None, _tool_error(f"브라우저 세션이 만료되었거나 존재하지 않습니다: {_exception_text(exc)}")

    async def with_human_page(
        session: Any,
        operation: Callable[[Any], Awaitable[dict[str, Any]]],
    ) -> CallToolResult:
        """세션 생성 시 설치한 인간형 페이지와 수명 가드를 재사용한다."""
        guard = None
        try:
            guard = await registry.get_resource(session.sid)
            async def run_operation() -> CallToolResult:
                if guard.page is None:
                    return _tool_error("세션 탐색 가드가 준비되지 않았습니다")
                result = await operation(guard.page)
                await guard.page.wait_for_timeout(250)
                if guard.blocked_navigations:
                    blocked = list(guard.blocked_navigations)
                    guard.blocked_navigations.clear()
                    return _blocked_navigation_error(blocked)
                return _tool_success(result)
            return await guard.run_serialized(run_operation)
        except Exception as exc:
            try:
                from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError
                from cloakbrowser.human import ActionabilityError
            except ImportError:
                return _tool_error(f"인간형 브라우저 런타임을 불러올 수 없습니다: {_exception_text(exc)}")
            if isinstance(exc, (PlaywrightTimeoutError, PlaywrightError)):
                try:
                    if guard is None:
                        guard = await registry.get_resource(session.sid)
                    if guard.blocked_navigations:
                        blocked = list(guard.blocked_navigations)
                        guard.blocked_navigations.clear()
                        return _blocked_navigation_error(blocked)
                except (SessionNotFoundError, SessionRegistryError):
                    pass
                return _tool_error(f"브라우저 작업 시간이 초과되었습니다: {_exception_text(exc)}")
            if isinstance(exc, ActionabilityError):
                return _tool_error(f"브라우저 상호작용 실패(셀렉터 또는 페이지 상태 확인 필요): {_exception_text(exc)}")
            if isinstance(exc, ValueError):
                LOG.info("사용자 입력 또는 페이지 상태 오류: %s", _exception_text(exc))
                return _tool_error(f"브라우저 작업 입력 오류: {_exception_text(exc)}")
            if isinstance(exc, SessionRegistryError):
                return _tool_error(f"세션 탐색 가드 오류: {_exception_text(exc)}")
            LOG.exception("세션 인간형 페이지 작업 실패")
            return _tool_error(f"브라우저 작업 실패: {_exception_text(exc)}")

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
            return _tool_error(f"9223 프록시 응답 JSON이 유효하지 않습니다: {_exception_text(exc)}")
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
        created = None
        try:
            created = await registry.create(_profile_for_mcp_session(mcp_session_id))
            connection = await registry.get_connection(created.sid)
            browser = getattr(connection, "browser", None)
            if browser is None:
                guard = _UnavailableHumanPageGuard()
            else:
                from cloakbrowser.human import HumanConfig, patch_browser_async
                patch_browser_async(browser, HumanConfig())
                browser_context = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = browser_context.pages[-1] if browser_context.pages else await browser_context.new_page()
                guard = _HumanPageGuard(browser_context, page, await browser_context.new_cdp_session(page))
                await guard.install()
            await registry.attach_resource(created.sid, guard)
        except MaxSessionsExceededError as exc:
            return _tool_error(f"브라우저 세션 상한 초과: {_exception_text(exc)}")
        except (InvalidSessionConfigurationError, SessionRegistryError) as exc:
            if created is not None:
                await registry.end(created.sid)
            return _tool_error(f"브라우저 세션 생성 실패: {_exception_text(exc)}")
        except Exception as exc:
            if created is not None:
                await registry.end(created.sid)
            LOG.exception("세션 탐색 가드 설치 실패")
            return _tool_error(f"브라우저 세션 생성 실패: {_exception_text(exc)}")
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
            return _tool_error(f"브라우저 세션 종료 실패: {type(exc).__name__}: {_exception_text(exc)}")
        try:
            _remove_session_screenshots(sid)
        except OSError as exc:
            LOG.warning("종료한 세션의 스크린샷 정리 실패: %s", _exception_text(exc))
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

    @server.tool(name="cloak_goto", description=GOTO_DESCRIPTION)
    async def cloak_goto(sid: str, url: str, context: Context) -> CallToolResult:
        """엔진 경계 밖 브라우저 탐색에도 SSRF 분류를 강제한다."""
        if not isinstance(url, str) or not url.strip():
            return _tool_error("url은 비어 있지 않은 문자열이어야 합니다")
        url = url.strip()
        if urlsplit(url).scheme.lower() not in {"http", "https"}:
            return _tool_error("지원하지 않는 URL 스킴입니다: http 또는 https만 허용됩니다")
        allowed, reason = await classify_navigation_url(url)
        if not allowed:
            return _tool_error(f"차단된 대상 URL: {reason}")
        session, failure = await active_owned_session(sid, context)
        if failure:
            return failure

        async def navigate(page):
            response = await page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
            return {"sid": sid, "url": page.url, "status": response.status if response else None}

        return await with_human_page(session, navigate)

    @server.tool(name="cloak_click", description=CLICK_DESCRIPTION)
    async def cloak_click(sid: str, selector: str, context: Context) -> CallToolResult:
        session, failure = await active_owned_session(sid, context)
        if failure:
            return failure
        if not isinstance(selector, str) or not selector.strip():
            return _tool_error("selector는 비어 있지 않은 CSS 문자열이어야 합니다")

        async def click(page):
            await page.click(selector, timeout=INTERACTION_TIMEOUT_MS)
            return {"sid": sid, "selector": selector, "status": "clicked", "url": page.url}

        return await with_human_page(session, click)

    @server.tool(name="cloak_type", description=TYPE_DESCRIPTION)
    async def cloak_type(sid: str, selector: str, text: str, context: Context) -> CallToolResult:
        session, failure = await active_owned_session(sid, context)
        if failure:
            return failure
        if not isinstance(selector, str) or not selector.strip() or not isinstance(text, str):
            return _tool_error("selector와 text는 유효한 문자열이어야 합니다")
        if len(text) > MAX_TYPE_TEXT_LENGTH:
            return _tool_error(f"text는 {MAX_TYPE_TEXT_LENGTH}자 이하여야 합니다")

        async def type_text(page):
            await page.type(selector, text, timeout=INTERACTION_TIMEOUT_MS)
            return {"sid": sid, "selector": selector, "characters": len(text), "status": "typed", "url": page.url}

        return await with_human_page(session, type_text)

    @server.tool(name="cloak_scroll", description=SCROLL_DESCRIPTION)
    async def cloak_scroll(sid: str, delta_y: float, context: Context) -> CallToolResult:
        session, failure = await active_owned_session(sid, context)
        if failure:
            return failure
        if isinstance(delta_y, bool) or not isinstance(delta_y, (int, float)) or not -MAX_SCROLL_DELTA_Y <= delta_y <= MAX_SCROLL_DELTA_Y:
            return _tool_error(f"delta_y는 -{MAX_SCROLL_DELTA_Y}~{MAX_SCROLL_DELTA_Y} 범위의 숫자여야 합니다")

        async def scroll(page):
            await page.mouse.wheel(0, delta_y)
            return {"sid": sid, "delta_y": delta_y, "status": "scrolled", "url": page.url}

        return await with_human_page(session, scroll)

    @server.tool(name="cloak_text", description=TEXT_DESCRIPTION)
    async def cloak_text(sid: str, context: Context, selector: str | None = None) -> CallToolResult:
        session, failure = await active_owned_session(sid, context)
        if failure:
            return failure
        if selector is not None and (not isinstance(selector, str) or not selector.strip()):
            return _tool_error("selector는 비어 있지 않은 CSS 문자열이어야 합니다")

        async def extract_text(page):
            target = page.locator(selector) if selector else page.locator("body")
            # Locator.count()는 Playwright API상 timeout 인자를 지원하지 않는다. 동일한
            # 존재 확인을 timeout 지원 wait_for로 먼저 제한한 뒤 즉시 count를 확인한다.
            from playwright.async_api import TimeoutError as PlaywrightTimeoutError

            try:
                await target.first.wait_for(state="attached", timeout=INTERACTION_TIMEOUT_MS)
            except PlaywrightTimeoutError:
                raise ValueError("요청한 selector와 일치하는 요소가 없습니다")
            if await target.count() == 0:
                raise ValueError("요청한 selector와 일치하는 요소가 없습니다")
            text = await target.first.inner_text(timeout=INTERACTION_TIMEOUT_MS)
            if len(text) > MAX_TEXT_LENGTH:
                omitted = len(text) - MAX_TEXT_LENGTH
                text = f"{text[:MAX_TEXT_LENGTH]}… ({omitted}자 생략)"
            return {"sid": sid, "selector": selector, "text": text}

        return await with_human_page(session, extract_text)

    @server.tool(name="cloak_shot", description=SHOT_DESCRIPTION)
    async def cloak_shot(sid: str, context: Context, format: str = "path") -> CallToolResult:
        session, failure = await active_owned_session(sid, context)
        if failure:
            return failure
        if format not in {"path", "inline"}:
            return _tool_error("format은 path 또는 inline이어야 합니다")

        async def capture(page):
            image = await page.screenshot(type="png", timeout=INTERACTION_TIMEOUT_MS)
            if len(image) > MAX_SCREENSHOT_BYTES:
                raise ValueError(f"스크린샷 크기가 {MAX_SCREENSHOT_BYTES}바이트 상한을 초과했습니다")
            if format == "inline":
                return {"sid": sid, "format": "inline", "media_type": "image/png", "data": base64.b64encode(image).decode("ascii")}
            return {"sid": sid, "format": "path", "path": _store_screenshot(image, sid), "media_type": "image/png"}

        return await with_human_page(session, capture)

    return server


def _transport_max_sessions() -> int:
    """전송 세션 상한은 양의 정수만 허용한다."""
    value = _environment_positive_number("INSANE_MCP_TRANSPORT_MAX_SESSIONS", DEFAULT_TRANSPORT_MAX_SESSIONS)
    if int(value) != value:
        raise InvalidSessionConfigurationError("INSANE_MCP_TRANSPORT_MAX_SESSIONS는 양의 정수여야 합니다")
    return int(value)


def _transport_idle_timeout() -> float:
    """전송 세션은 cloakserve보다 먼저 회수되어야 한다."""
    timeout = _environment_positive_number("INSANE_MCP_TRANSPORT_IDLE", DEFAULT_TRANSPORT_IDLE_TIMEOUT)
    if timeout >= 1800:
        raise InvalidSessionConfigurationError(
            "INSANE_MCP_TRANSPORT_IDLE은 CLOAKSERVE_IDLE_TIMEOUT(1800)보다 짧아야 합니다"
        )
    return timeout


def build_app(registry: SessionRegistry | None = None) -> Starlette:
    """보안 사전검증·상한·유휴 회수를 갖춘 MCP ASGI 앱을 만든다."""
    server = create_server(registry)
    settings = transport_security_settings()
    try:
        lowlevel_server = server._lowlevel_server
    except AttributeError as error:
        raise RuntimeError("MCP 서버에 _lowlevel_server가 없습니다") from error
    manager = StreamableHTTPSessionManager(
        app=lowlevel_server,
        json_response=True,
        stateless=False,
        security_settings=settings,
        session_idle_timeout=_transport_idle_timeout(),
    )
    try:
        instances = manager._server_instances
    except AttributeError as error:
        raise RuntimeError("MCP 전송 매니저에 _server_instances가 없습니다") from error
    if not isinstance(instances, dict):
        raise RuntimeError("MCP 전송 매니저의 _server_instances가 사전이 아닙니다")

    security = TransportSecurityMiddleware(settings)
    max_sessions = _transport_max_sessions()
    pending_new_sessions = 0

    class TransportEndpoint:
        """매니저에 위임하기 전에 전송 보안과 신규 세션 상한을 적용한다."""

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            nonlocal pending_new_sessions
            request = Request(scope)
            rejected = await security.validate_request(request, is_post=scope["method"] == "POST")
            if rejected is not None:
                await rejected(scope, receive, send)
                return
            session_id = request.headers.get("mcp-session-id")
            is_new_session = session_id not in manager._server_instances
            if is_new_session:
                # 검사와 증가 사이에 await가 없어 동시 initialize도 예약분까지 상한에 포함한다.
                if len(manager._server_instances) + pending_new_sessions >= max_sessions:
                    response = PlainTextResponse(
                        "MCP 전송 세션 상한에 도달했습니다. 잠시 뒤 다시 시도하세요.",
                        status_code=503,
                        # 유휴 회수 전 초당 재시도가 상한 상태의 부하를 증폭하지 않도록 5초를 안내한다.
                        headers={"Retry-After": "5"},
                    )
                    await response(scope, receive, send)
                    return
                pending_new_sessions += 1
            try:
                await manager.handle_request(scope, receive, send)
            finally:
                if is_new_session:
                    pending_new_sessions -= 1

    app = Starlette(
        routes=[Route("/mcp", endpoint=TransportEndpoint())],
        lifespan=lambda app: manager.run(),
    )
    app.state.transport_manager = manager
    return app


async def run() -> None:
    """컨테이너에서는 포트 매핑용 전체 인터페이스에 MCP HTTP 전송을 기동한다."""
    config = uvicorn.Config(build_app(), host=binding_host(), port=PORT)
    await uvicorn.Server(config).serve()


def main() -> int:
    import asyncio

    logging.basicConfig(level=os.environ.get("INSANE_LOG_LEVEL", "INFO").upper(), stream=sys.stdout)
    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
