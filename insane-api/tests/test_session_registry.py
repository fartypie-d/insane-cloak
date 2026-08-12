import asyncio
import logging

import pytest

import session as session_module
from session import (
    MaxSessionsExceededError,
    REAPED_SID_LIMIT,
    SessionEndResult,
    SessionNotFoundError,
    SessionRegistry,
    SessionRegistryError,
)


class FakeBrowser:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FailingCloseBrowser(FakeBrowser):
    async def close(self) -> None:
        raise RuntimeError("close failed")


class FakeGuard:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FailingGuard(FakeGuard):
    async def close(self) -> None:
        self.closed = True
        raise RuntimeError("guard close failed")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_create_get_updates_last_used_and_end_closes_session() -> None:
    browser = FakeBrowser()
    registry = SessionRegistry(browser_factory=lambda endpoint: browser, max_sessions=1, idle_timeout=1)

    session = await registry.create("/tmp/profile-a")
    await asyncio.sleep(0.001)
    fetched = await registry.get(session.sid)

    assert fetched.sid == session.sid
    assert fetched.last_used_at > session.last_used_at
    assert await registry.end(session.sid) is SessionEndResult.CLOSED
    assert browser.closed is True


@pytest.mark.anyio
async def test_session_close_releases_connection() -> None:
    browser = FakeBrowser()
    guard = FakeGuard()
    registry = SessionRegistry(browser_factory=lambda endpoint: browser, max_sessions=1, idle_timeout=1)
    created = await registry.create("/tmp/profile-a")
    await registry.attach_resource(created.sid, guard)

    assert await registry.end(created.sid) is SessionEndResult.CLOSED
    assert guard.closed is True
    assert browser.closed is True


@pytest.mark.anyio
async def test_idle_reaper_releases_connection() -> None:
    browser = FakeBrowser()
    guard = FakeGuard()
    registry = SessionRegistry(browser_factory=lambda endpoint: browser, max_sessions=1, idle_timeout=0.001)
    created = await registry.create("/tmp/profile-a")
    await registry.attach_resource(created.sid, guard)
    await asyncio.sleep(0.01)

    assert created.sid in await registry.reap_idle()
    assert guard.closed is True
    assert browser.closed is True


@pytest.mark.anyio
async def test_guard_close_failure_does_not_prevent_connection_release() -> None:
    browser = FakeBrowser()
    guard = FailingGuard()
    registry = SessionRegistry(browser_factory=lambda endpoint: browser, max_sessions=1, idle_timeout=1)
    created = await registry.create("/tmp/profile-a")
    await registry.attach_resource(created.sid, guard)

    assert await registry.end(created.sid) is SessionEndResult.CLOSED
    assert guard.closed is True
    assert browser.closed is True


@pytest.mark.anyio
async def test_max_sessions_raises_instead_of_evicting_an_active_session() -> None:
    registry = SessionRegistry(
        browser_factory=lambda endpoint: FakeBrowser(),
        max_sessions=1,
        idle_timeout=1,
    )
    await registry.create("/tmp/profile-a")

    with pytest.raises(MaxSessionsExceededError):
        await registry.create("/tmp/profile-b")

    await registry.stop()


@pytest.mark.anyio
async def test_idle_reaper_removes_session_from_registry() -> None:
    browser = FakeBrowser()
    registry = SessionRegistry(
        browser_factory=lambda endpoint: browser,
        max_sessions=1,
        idle_timeout=0.01,
        reaper_interval=0.005,
    )
    await registry.start()
    session = await registry.create("/tmp/profile-a")

    await asyncio.sleep(0.04)

    with pytest.raises(SessionNotFoundError):
        await registry.get(session.sid)
    assert browser.closed is True
    await registry.stop()


@pytest.mark.anyio
async def test_end_distinguishes_closed_reaped_and_unknown_sessions() -> None:
    registry = SessionRegistry(
        browser_factory=lambda endpoint: FakeBrowser(),
        max_sessions=2,
        idle_timeout=0.001,
    )
    active = await registry.create("/tmp/profile-active")
    expired = await registry.create("/tmp/profile-expired")

    assert await registry.end(active.sid) is SessionEndResult.CLOSED
    await asyncio.sleep(0.01)
    assert expired.sid in await registry.reap_idle()
    assert await registry.end(expired.sid) is SessionEndResult.REAPED
    assert await registry.end("unknown") is SessionEndResult.NOT_FOUND


@pytest.mark.anyio
async def test_reaped_sid_history_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = 0.0
    monkeypatch.setattr(session_module.time, "monotonic", lambda: clock)
    registry = SessionRegistry(
        browser_factory=lambda endpoint: FakeBrowser(),
        max_sessions=REAPED_SID_LIMIT + 1,
        idle_timeout=0.01,
    )

    for number in range(REAPED_SID_LIMIT + 1):
        await registry.create(f"/tmp/profile-{number}")
    clock = 1.0
    await registry.reap_idle()

    assert len(registry._reaped_sids) == REAPED_SID_LIMIT
    await registry.stop()


@pytest.mark.anyio
async def test_failed_browser_connection_releases_reserved_session_slot() -> None:
    attempts = 0

    async def factory(endpoint: str) -> FakeBrowser:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("CDP 연결 실패")
        return FakeBrowser()

    registry = SessionRegistry(browser_factory=factory, max_sessions=1, idle_timeout=1)

    with pytest.raises(RuntimeError, match="CDP 연결 실패"):
        await registry.create("/tmp/profile-a")
    session = await registry.create("/tmp/profile-b")

    assert session.profile_dir == "/tmp/profile-b"
    await registry.stop()


@pytest.mark.anyio
async def test_slow_browser_connection_does_not_block_get() -> None:
    connection_started = asyncio.Event()
    allow_connection = asyncio.Event()
    factory_calls = 0

    async def factory(endpoint: str) -> FakeBrowser:
        nonlocal factory_calls
        factory_calls += 1
        if factory_calls == 2:
            connection_started.set()
            await allow_connection.wait()
        return FakeBrowser()

    registry = SessionRegistry(browser_factory=factory, max_sessions=2, idle_timeout=1)
    existing = await registry.create("/tmp/profile-existing")
    pending = asyncio.create_task(registry.create("/tmp/profile-slow"))
    await connection_started.wait()

    try:
        fetched = await asyncio.wait_for(registry.get(existing.sid), timeout=0.05)
        assert fetched.sid == existing.sid
    finally:
        allow_connection.set()
        await pending
        await registry.stop()


@pytest.mark.anyio
async def test_reap_idle_closes_remaining_sessions_and_logs_close_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    failing = FailingCloseBrowser()
    healthy = FakeBrowser()
    browsers = iter((failing, healthy))
    registry = SessionRegistry(
        browser_factory=lambda endpoint: next(browsers), max_sessions=2, idle_timeout=0.001
    )
    caplog.set_level(logging.ERROR, logger="session")
    await registry.create("/tmp/profile-failing")
    await registry.create("/tmp/profile-healthy")
    await asyncio.sleep(0.01)

    await registry.reap_idle()

    assert healthy.closed is True
    assert "close failed" in caplog.text


@pytest.mark.anyio
async def test_reaper_survives_close_failure_and_reaps_later_session() -> None:
    failing = FailingCloseBrowser()
    healthy = FakeBrowser()
    browsers = iter((failing, healthy))
    registry = SessionRegistry(
        browser_factory=lambda endpoint: next(browsers),
        max_sessions=2,
        idle_timeout=0.01,
        reaper_interval=0.005,
    )
    await registry.start()
    await registry.create("/tmp/profile-failing")
    await asyncio.sleep(0.04)

    await registry.create("/tmp/profile-healthy")
    await asyncio.sleep(0.04)

    assert registry._reaper_task is not None
    assert registry._reaper_task.done() is False
    assert healthy.closed is True
    await registry.stop()


@pytest.mark.anyio
async def test_stop_closes_remaining_sessions_when_one_close_fails() -> None:
    failing = FailingCloseBrowser()
    healthy = FakeBrowser()
    browsers = iter((failing, healthy))
    registry = SessionRegistry(browser_factory=lambda endpoint: next(browsers), max_sessions=2, idle_timeout=1)
    await registry.create("/tmp/profile-failing")
    await registry.create("/tmp/profile-healthy")

    await registry.stop()

    assert healthy.closed is True


@pytest.mark.anyio
async def test_stop_closes_active_session_after_reaper_close_failure() -> None:
    failing = FailingCloseBrowser()
    healthy = FakeBrowser()
    browsers = iter((failing, healthy))
    registry = SessionRegistry(
        browser_factory=lambda endpoint: next(browsers),
        max_sessions=2,
        idle_timeout=0.01,
        reaper_interval=0.005,
    )
    await registry.start()
    await registry.create("/tmp/profile-failing")
    await asyncio.sleep(0.04)
    await registry.create("/tmp/profile-healthy")

    await registry.stop()

    assert healthy.closed is True


@pytest.mark.anyio
async def test_create_rollback_preserves_original_error_when_close_fails() -> None:
    connection_started = asyncio.Event()
    allow_connection = asyncio.Event()
    browser = FailingCloseBrowser()

    async def factory(endpoint: str) -> FailingCloseBrowser:
        connection_started.set()
        await allow_connection.wait()
        return browser

    registry = SessionRegistry(browser_factory=factory, max_sessions=1, idle_timeout=1)
    pending = asyncio.create_task(registry.create("/tmp/profile-failing"))
    await connection_started.wait()
    await registry.stop()
    allow_connection.set()

    with pytest.raises(SessionRegistryError, match="정지된 레지스트리"):
        await pending


@pytest.mark.anyio
async def test_reaper_logs_unexpected_error_and_continues(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    browser = FakeBrowser()
    registry = SessionRegistry(
        browser_factory=lambda endpoint: browser,
        max_sessions=1,
        idle_timeout=0.01,
        reaper_interval=0.005,
    )
    original_reap_idle = registry.reap_idle
    calls = 0

    async def fail_once() -> tuple[str, ...]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("리퍼 실패")
        return await original_reap_idle()

    monkeypatch.setattr(registry, "reap_idle", fail_once)
    caplog.set_level(logging.ERROR, logger="session")
    await registry.start()
    await registry.create("/tmp/profile-healthy")
    await asyncio.sleep(0.04)

    assert registry._reaper_task is not None
    assert registry._reaper_task.done() is False
    assert browser.closed is True
    assert "리퍼 실패" in caplog.text
    await registry.stop()
