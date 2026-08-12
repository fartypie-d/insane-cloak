"""MCP와 독립적으로 브라우저 연결 수명을 관리하는 비동기 세션 레지스트리."""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Protocol
from urllib.parse import urlsplit

from cloak_executor import _endpoint


LOG = logging.getLogger(__name__)


DEFAULT_CDP_URL = "http://127.0.0.1:9222"
DEFAULT_MAX_SESSIONS = 8
# cloakserve의 기본 유휴 시간(1800초)보다 짧아야 브라우저가 먼저 사라져
# 레지스트리에 유령 세션이 남지 않는다.
DEFAULT_IDLE_TIMEOUT = 600.0
REAPED_SID_LIMIT = 1024


class BrowserConnection(Protocol):
    """레지스트리가 소유한 CDP 브라우저 연결의 최소 인터페이스."""

    def close(self) -> Awaitable[None] | None: ...


BrowserFactory = Callable[[str], BrowserConnection | Awaitable[BrowserConnection]]


class SessionRegistryError(Exception):
    """세션 레지스트리 오류의 기반 타입."""


class MaxSessionsExceededError(SessionRegistryError):
    """새 세션이 허용된 동시 세션 상한을 넘을 때 발생한다."""


class SessionNotFoundError(SessionRegistryError):
    """조회 대상 sid가 활성 세션이 아닐 때 발생한다."""


class InvalidSessionConfigurationError(SessionRegistryError):
    """숫자 환경변수 또는 CDP 엔드포인트가 유효하지 않을 때 발생한다."""


class SessionEndResult(str, Enum):
    """종료 요청의 결과를 명시적으로 구분한다."""

    CLOSED = "closed"
    REAPED = "reaped"
    NOT_FOUND = "not_found"


@dataclass(frozen=True, slots=True)
class BrowserSession:
    """호출자에게 노출할 수 있는 불변 세션 메타데이터."""

    sid: str
    profile_dir: str
    endpoint: str
    created_at: float
    last_used_at: float


@dataclass(frozen=True, slots=True)
class _StoredSession:
    metadata: BrowserSession
    browser: BrowserConnection
    resource: Any | None = None


def _positive_number(value: str, name: str) -> float:
    """단위 접미사 없이 양의 숫자만 허용한다."""
    try:
        result = float(value)
    except ValueError as error:
        raise InvalidSessionConfigurationError(f"{name}은 초 단위 숫자여야 합니다") from error
    if result <= 0:
        raise InvalidSessionConfigurationError(f"{name}은 0보다 커야 합니다")
    return result


def _environment_positive_number(name: str, default: float) -> float:
    return _positive_number(os.environ.get(name, str(default)), name)


def _validate_cdp_url(base_url: str) -> str:
    """무인증 CDP는 컨테이너 로컬 엔드포인트로만 연결한다."""
    parts = urlsplit(base_url)
    if (
        parts.scheme not in {"http", "https"}
        or parts.hostname not in {"127.0.0.1", "::1", "localhost"}
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
    ):
        raise InvalidSessionConfigurationError("CDP 엔드포인트는 로컬 HTTP(S) 주소여야 합니다")
    return base_url.rstrip("/")


async def _default_browser_factory(endpoint: str) -> BrowserConnection:
    """필요할 때만 Playwright를 불러와 모듈 임포트를 가볍게 유지한다."""
    try:
        from playwright.async_api import async_playwright
    except ImportError as error:  # pragma: no cover - 이미지 런타임 의존성
        raise SessionRegistryError("Playwright 비동기 런타임을 불러올 수 없습니다") from error

    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.connect_over_cdp(endpoint)
    except BaseException:
        await playwright.stop()
        raise
    return _PlaywrightBrowser(browser, playwright)


class _PlaywrightBrowser:
    """브라우저 종료와 Playwright 종료를 함께 보장하는 내부 어댑터."""

    def __init__(self, browser: Any, playwright: Any) -> None:
        self._browser = browser
        self._playwright = playwright

    @property
    def browser(self) -> Any:
        """세션 수명 가드를 설치할 실제 Playwright 브라우저 핸들이다."""
        return self._browser

    async def close(self) -> None:
        try:
            await self._browser.close()
        finally:
            await self._playwright.stop()


class SessionRegistry:
    """명시적으로 수명주기를 제어하는 동시성 안전 세션 레지스트리."""

    def __init__(
        self,
        browser_factory: BrowserFactory | None = None,
        *,
        cdp_url: str = DEFAULT_CDP_URL,
        max_sessions: int | None = None,
        idle_timeout: float | None = None,
        reaper_interval: float | None = None,
    ) -> None:
        configured_max = _environment_positive_number("INSANE_MCP_MAX_SESSIONS", DEFAULT_MAX_SESSIONS)
        self._max_sessions = self._validate_max_sessions(max_sessions if max_sessions is not None else configured_max)
        self._idle_timeout = self._validate_idle_timeout(
            idle_timeout
            if idle_timeout is not None
            else _environment_positive_number("INSANE_MCP_SESSION_IDLE", DEFAULT_IDLE_TIMEOUT)
        )
        self._reaper_interval = _positive_number(
            str(reaper_interval if reaper_interval is not None else min(self._idle_timeout / 2, 30)),
            "reaper_interval",
        )
        self._cdp_url = _validate_cdp_url(cdp_url)
        self._browser_factory = browser_factory or _default_browser_factory
        self._sessions: dict[str, _StoredSession] = {}
        self._reserved_creations: set[str] = set()
        self._reaped_sids: OrderedDict[str, None] = OrderedDict()
        self._lock = asyncio.Lock()
        self._reaper_task: asyncio.Task[None] | None = None

    @staticmethod
    def _validate_max_sessions(value: int | float) -> int:
        if isinstance(value, bool) or int(value) != value or value <= 0:
            raise InvalidSessionConfigurationError("INSANE_MCP_MAX_SESSIONS는 양의 정수여야 합니다")
        return int(value)

    @staticmethod
    def _validate_idle_timeout(value: float) -> float:
        timeout = _positive_number(str(value), "INSANE_MCP_SESSION_IDLE")
        if timeout >= 1800:
            raise InvalidSessionConfigurationError(
                "INSANE_MCP_SESSION_IDLE은 CLOAKSERVE_IDLE_TIMEOUT(1800)보다 짧아야 합니다"
            )
        return timeout

    async def start(self) -> None:
        """유휴 리퍼를 시작한다. 중복 시작은 같은 task를 유지한다."""
        async with self._lock:
            if self._reaper_task is None or self._reaper_task.done():
                self._reaper_task = asyncio.create_task(self._run_reaper(), name="insane-session-reaper")

    async def stop(self) -> None:
        """리퍼를 정지하고 남은 모든 세션을 명시적으로 종료한다."""
        async with self._lock:
            task, self._reaper_task = self._reaper_task, None
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._reaped_sids.clear()
            self._reserved_creations.clear()
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                LOG.exception("세션 리퍼 종료 대기 중 예외가 발생했습니다")
        for stored in sessions:
            await self._close_resource(stored.resource, "레지스트리 종료")
            await self._close_safely(stored.browser, "레지스트리 종료")

    async def create(self, profile_dir: str) -> BrowserSession:
        """프로필 기반 fingerprint로 CDP 연결을 만들고 sid를 발급한다."""
        if not isinstance(profile_dir, str) or not profile_dir:
            raise InvalidSessionConfigurationError("profile_dir는 비어 있지 않은 문자열이어야 합니다")
        endpoint = _endpoint(self._cdp_url, profile_dir)
        reservation = uuid.uuid4().hex
        async with self._lock:
            if len(self._sessions) + len(self._reserved_creations) >= self._max_sessions:
                raise MaxSessionsExceededError(f"동시 세션 상한({self._max_sessions})에 도달했습니다")
            self._reserved_creations.add(reservation)

        browser: BrowserConnection | None = None
        try:
            browser = await self._make_browser(endpoint)
            now = time.monotonic()
            session = BrowserSession(uuid.uuid4().hex, profile_dir, endpoint, now, now)
            async with self._lock:
                if reservation not in self._reserved_creations:
                    registered = False
                else:
                    self._reserved_creations.remove(reservation)
                    self._sessions[session.sid] = _StoredSession(session, browser)
                    registered = True
            if not registered:
                raise SessionRegistryError("정지된 레지스트리에 세션을 등록할 수 없습니다")
            return session
        except BaseException:
            async with self._lock:
                self._reserved_creations.discard(reservation)
            if browser is not None:
                await self._close_safely(browser, "세션 생성 롤백")
            raise

    async def get(self, sid: str) -> BrowserSession:
        """활성 세션을 조회하고 마지막 사용 시각을 갱신한다."""
        async with self._lock:
            stored = self._sessions.get(sid)
            if stored is None:
                raise SessionNotFoundError(f"활성 세션이 없습니다: {sid}")
            metadata = replace(stored.metadata, last_used_at=time.monotonic())
            self._sessions[sid] = replace(stored, metadata=metadata)
            return metadata

    async def get_connection(self, sid: str) -> BrowserConnection:
        """가드가 설치된 장기 CDP 연결을 반환하고 유휴 시각을 갱신한다."""
        async with self._lock:
            stored = self._sessions.get(sid)
            if stored is None:
                raise SessionNotFoundError(f"활성 세션이 없습니다: {sid}")
            metadata = replace(stored.metadata, last_used_at=time.monotonic())
            self._sessions[sid] = replace(stored, metadata=metadata)
            return stored.browser

    async def attach_resource(self, sid: str, resource: Any) -> None:
        """세션 종료·유휴 회수 시 함께 정리할 가드를 연결한다."""
        async with self._lock:
            stored = self._sessions.get(sid)
            if stored is None:
                raise SessionNotFoundError(f"활성 세션이 없습니다: {sid}")
            if stored.resource is not None:
                raise SessionRegistryError("세션 탐색 가드가 이미 연결되어 있습니다")
            self._sessions[sid] = replace(stored, resource=resource)

    async def get_resource(self, sid: str) -> Any:
        """가드 없는 세션은 탐색을 fail-closed로 거부한다."""
        async with self._lock:
            stored = self._sessions.get(sid)
            if stored is None:
                raise SessionNotFoundError(f"활성 세션이 없습니다: {sid}")
            if stored.resource is None:
                raise SessionRegistryError("세션 탐색 가드가 준비되지 않았습니다")
            metadata = replace(stored.metadata, last_used_at=time.monotonic())
            self._sessions[sid] = replace(stored, metadata=metadata)
            return stored.resource

    async def end(self, sid: str) -> SessionEndResult:
        """종료는 멱등적이며, 회수됨과 미존재를 결과값으로 구분한다."""
        async with self._lock:
            stored = self._sessions.pop(sid, None)
            if stored is None:
                return SessionEndResult.REAPED if sid in self._reaped_sids else SessionEndResult.NOT_FOUND
        await self._close_resource(stored.resource, "세션 종료")
        await self._close(stored.browser)
        return SessionEndResult.CLOSED

    async def _run_reaper(self) -> None:
        try:
            while True:
                try:
                    await asyncio.sleep(self._reaper_interval)
                    await self.reap_idle()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOG.exception("세션 리퍼 실행 중 예외가 발생했습니다")
        except asyncio.CancelledError:
            raise

    async def reap_idle(self) -> tuple[str, ...]:
        """유휴 세션을 회수하고 회수한 sid를 반환한다."""
        now = time.monotonic()
        async with self._lock:
            expired = [
                sid
                for sid, stored in self._sessions.items()
                if now - stored.metadata.last_used_at >= self._idle_timeout
            ]
            sessions = [self._sessions.pop(sid) for sid in expired]
            for sid in expired:
                self._reaped_sids[sid] = None
                self._reaped_sids.move_to_end(sid)
            while len(self._reaped_sids) > REAPED_SID_LIMIT:
                self._reaped_sids.popitem(last=False)
        for stored in sessions:
            await self._close_resource(stored.resource, "유휴 세션 회수")
            await self._close_safely(stored.browser, "유휴 세션 회수")
        return tuple(expired)

    async def _make_browser(self, endpoint: str) -> BrowserConnection:
        result = self._browser_factory(endpoint)
        return await result if inspect.isawaitable(result) else result

    @staticmethod
    async def _close(browser: BrowserConnection) -> None:
        result = browser.close()
        if inspect.isawaitable(result):
            await result

    @classmethod
    async def _close_safely(cls, browser: BrowserConnection, operation: str) -> None:
        """브라우저 종료 실패를 기록하고 같은 배치의 다음 정리를 계속한다."""
        try:
            await cls._close(browser)
        except Exception:
            LOG.exception("%s 중 브라우저 연결 종료에 실패했습니다", operation)

    @classmethod
    async def _close_resource(cls, resource: Any | None, operation: str) -> None:
        if resource is None:
            return
        try:
            result = resource.close()
            if inspect.isawaitable(result):
                await result
        except Exception:
            LOG.exception("%s 중 세션 탐색 가드 종료에 실패했습니다", operation)
