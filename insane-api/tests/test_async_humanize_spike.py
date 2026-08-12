"""async와 sync Playwright 인간형 입력의 실측 동등성을 검증한다."""
import asyncio
import inspect
import os
import statistics
import sys
from urllib.parse import quote

import pytest


if "/srv" not in sys.path:
    sys.path.insert(0, "/srv")


from cloak_executor import _endpoint as _cloak_endpoint


CDP_URL = os.environ.get("PHASE2_CDP_URL", "http://127.0.0.1:19222")
PROFILE_DIR = "/tmp/.insane_pw_profile/phase2-async-spike"
# 원시 이동 2회와 인간형 이동 25회 이상을 실측했다. 20은 원시값의 10배이면서
# 모든 인간형 실행값보다 낮은 보수적 하한이다.
# CloakBrowser HumanConfig.mouse_min_steps의 기본값 25와 관련되지만, 회귀 경계값 20은 독립적으로 고정한다.
MIN_HUMAN_MOUSEMOVES = 20
MAX_RAW_KEY_INTERVAL_STDEV_MS = 10.0
LONG_PAUSE_MS = 500.0
TYPING_DISTRIBUTION_TEXT = "human typing distribution sample requires forty three keys"


def _connect_or_skip(connect, error_type, label: str):
    """sync·async CDP 연결 실패를 동일한 선택 실행 사유로 처리한다."""
    try:
        browser = connect()
    except error_type as error:
        pytest.skip(f"CDP 연결 자체에 실패해 {label} 스파이크를 건너뜁니다: {error}")

    if not inspect.isawaitable(browser):
        return browser

    async def await_browser():
        try:
            return await browser
        except error_type as error:
            pytest.skip(f"CDP 연결 자체에 실패해 {label} 스파이크를 건너뜁니다: {error}")

    return await_browser()


def _html() -> str:
    return (
        "<button id='target'>클릭</button><input id='text'>"
        "<script>window.events={moves:[],trusted:[],keys:[]};"
        "addEventListener('mousemove',e=>events.moves.push(performance.now()));"
        "document.querySelector('#target').addEventListener('click',e=>events.trusted.push(e.isTrusted));"
        "document.querySelector('#text').addEventListener('keydown',e=>events.keys.push(performance.now()));"
        "</script>"
    )


def _typing_stdev(measurement: dict) -> float:
    intervals = [b - a for a, b in zip(measurement["keys"], measurement["keys"][1:])]
    assert len(intervals) >= 2, "표준편차 계산에 필요한 키 입력이 부족합니다"
    return statistics.stdev(intervals)


async def _measure_async(humanized: bool, text: str = "spike") -> dict:
    from playwright.async_api import Error, async_playwright

    async with async_playwright() as playwright:
        browser = await _connect_or_skip(
            lambda: playwright.chromium.connect_over_cdp(_cloak_endpoint(CDP_URL, PROFILE_DIR)),
            Error,
            "async",
        )
        try:
            if humanized:
                from cloakbrowser.human import HumanConfig, patch_browser_async

                patch_browser_async(browser, HumanConfig())
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await context.new_page()
            await page.goto(f"data:text/html,{quote(_html())}", wait_until="commit", timeout=5_000)
            await page.wait_for_selector("#target", timeout=5_000)
            if humanized:
                await page.click("#target")
                await page.type("#text", text)
            else:
                await page.mouse.move(50, 50)
                await page.click("#target")
                await page.type("#text", text, delay=50)
            return await page.evaluate("window.events")
        finally:
            await browser.close()


def _measure_sync(text: str = "spike") -> dict:
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as playwright:
        browser = _connect_or_skip(
            lambda: playwright.chromium.connect_over_cdp(_cloak_endpoint(CDP_URL, PROFILE_DIR)),
            Error,
            "sync",
        )
        try:
            from cloakbrowser.human import HumanConfig, patch_browser

            patch_browser(browser, HumanConfig())
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.new_page()
            page.goto(f"data:text/html,{quote(_html())}", wait_until="commit", timeout=5_000)
            page.wait_for_selector("#target", timeout=5_000)
            page.click("#target")
            page.type("#text", text)
            return page.evaluate("window.events")
        finally:
            browser.close()


def _assert_human_measurement(label: str, measurement: dict) -> None:
    mousemoves = len(measurement["moves"])
    typing_stdev = _typing_stdev(measurement)
    print(
        f"{label} 측정값: mousemove={mousemoves}, "
        f"isTrusted={measurement['trusted']}, typing_stdev_ms={typing_stdev:.3f}"
    )
    assert mousemoves >= MIN_HUMAN_MOUSEMOVES
    assert measurement["trusted"] and all(measurement["trusted"])
    assert typing_stdev > 0


def test_red_raw_async_playwright_fails_human_movement_and_jitter_baseline():
    """RED 증거를 보존한다: 원시 async 입력은 인간형 기준에 도달하지 못한다."""
    measurement = asyncio.run(_measure_async(humanized=False))
    mousemoves = len(measurement["moves"])
    typing_stdev = _typing_stdev(measurement)
    print(
        f"RED raw 측정값: mousemove={mousemoves}, "
        f"isTrusted={measurement['trusted']}, typing_stdev_ms={typing_stdev:.3f}"
    )
    assert mousemoves < MIN_HUMAN_MOUSEMOVES
    assert typing_stdev < MAX_RAW_KEY_INTERVAL_STDEV_MS


def test_async_humanized_input_has_human_movement_trusted_click_and_jitter():
    _assert_human_measurement("async", asyncio.run(_measure_async(humanized=True)))


def test_sync_humanized_input_has_human_movement_trusted_click_and_jitter():
    """sync API는 asyncio 루프 밖에서 별도로 실행한다."""
    _assert_human_measurement("sync", _measure_sync())


def _typing_summary(intervals: list[float]) -> dict[str, float | int]:
    return {
        "n": len(intervals),
        "mean": statistics.mean(intervals),
        "median": statistics.median(intervals),
        "stdev": statistics.stdev(intervals),
        "long_pauses": sum(interval > LONG_PAUSE_MS for interval in intervals),
    }


def _format_typing_summary(label: str, summary: dict[str, float | int]) -> str:
    return (
        f"{label}: n={summary['n']}, mean_ms={summary['mean']:.3f}, "
        f"median_ms={summary['median']:.3f}, stdev_ms={summary['stdev']:.3f}, "
        f"long_pauses_over_{LONG_PAUSE_MS:.0f}ms={summary['long_pauses']}"
    )


def _assert_typing_distributions_equivalent(trials: int) -> None:
    if trials < 1:
        pytest.fail("PHASE2_JITTER_TRIALS는 1 이상의 정수여야 합니다")
    assert len(TYPING_DISTRIBUTION_TEXT) >= 43, "분포 비교 입력은 43자 이상이어야 합니다"

    async_intervals = []
    sync_intervals = []
    for _ in range(trials):
        async_measurement = asyncio.run(_measure_async(humanized=True, text=TYPING_DISTRIBUTION_TEXT))
        sync_measurement = _measure_sync(text=TYPING_DISTRIBUTION_TEXT)
        async_intervals.extend(
            b - a for a, b in zip(async_measurement["keys"], async_measurement["keys"][1:])
        )
        sync_intervals.extend(
            b - a for a, b in zip(sync_measurement["keys"], sync_measurement["keys"][1:])
        )

    assert len(async_intervals) >= 100, "async 표본이 100개보다 적습니다"
    assert len(sync_intervals) >= 100, "sync 표본이 100개보다 적습니다"
    async_summary = _typing_summary(async_intervals)
    sync_summary = _typing_summary(sync_intervals)
    diagnostic = "\n".join(
        (_format_typing_summary("async", async_summary), _format_typing_summary("sync", sync_summary))
    )
    print(f"async·sync 타이핑 분포 요약\n{diagnostic}")

    stdev_ratio = async_summary["stdev"] / sync_summary["stdev"]
    median_ratio = async_summary["median"] / sync_summary["median"]
    # 독립 실측의 표준편차 비율은 0.92·0.99였다. 실행별 무작위 긴 멈춤을 허용하되,
    # 한쪽 분산·전형적 간격이 다른 쪽의 절반/두 배를 넘는 명확한 회귀는 잡는다.
    assert 0.5 <= stdev_ratio <= 2.0, f"표준편차 비율={stdev_ratio:.3f}\n{diagnostic}"
    assert 0.5 <= median_ratio <= 2.0, f"중앙값 비율={median_ratio:.3f}\n{diagnostic}"


def test_async_sync_typing_distribution_equivalent():
    """선택 실행으로 async와 sync의 긴 입력 간격 분포를 비교한다."""
    trials = os.environ.get("PHASE2_JITTER_TRIALS")
    if trials is None:
        pytest.skip("PHASE2_JITTER_TRIALS가 설정되지 않아 분포 비교를 건너뜁니다")

    try:
        parsed_trials = int(trials)
    except ValueError:
        pytest.fail("PHASE2_JITTER_TRIALS는 정수여야 합니다")
    _assert_typing_distributions_equivalent(parsed_trials)
