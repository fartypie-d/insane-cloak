"""이미지 수준 WebRTC UDP 차단 가드를 검증한다."""
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.request import urlopen

import pytest


CDP_URL = os.environ.get("PHASE2_CDP_URL", "http://127.0.0.1:19222")
UDP_PROBE_URL = os.environ.get("UDP_PROBE_URL", "http://127.0.0.1:19226")
UDP_PROBE_HOST = os.environ.get("UDP_PROBE_HOST", "127.0.0.1")
WEBRTC_POLICY = "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"
WEBRTC_JS = """async stun => {
    const result = { candidates: [] };
    const pc = new RTCPeerConnection({iceServers: [{urls: 'stun:' + stun}]});
    pc.onicecandidate = event => { if (event.candidate) result.candidates.push(event.candidate.candidate); };
    pc.createDataChannel('probe');
    await pc.setLocalDescription(await pc.createOffer());
    await new Promise(resolve => setTimeout(resolve, 4000));
    pc.close();
    return result;
}"""


def _probe(path: str) -> dict:
    with urlopen(f"{UDP_PROBE_URL}/{path}", timeout=5) as response:
        return json.load(response)


def test_built_cloakserve_contains_webrtc_udp_guard() -> None:
    """Dockerfile 치환 뒤 실제 이미지의 cloakserve에도 UDP 차단 플래그가 있어야 한다."""
    source = Path("/usr/local/bin/cloakserve").read_text(encoding="utf-8")
    assert WEBRTC_POLICY in source


def test_webrtc_guard_blocks_ice_and_udp_after_probe_sensitivity_check() -> None:
    """계측기 민감도를 먼저 확인한 뒤 실제 WebRTC ICE·UDP가 모두 0건인지 검증한다."""
    pytest.importorskip("playwright.sync_api", reason="Playwright 런타임이 없습니다")
    from playwright.sync_api import Error, sync_playwright

    _probe("reset")
    assert _probe("selftest") == {"ok": True}, "UDP 계측기 자가진단 실패"

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(CDP_URL)
            try:
                context = browser.contexts[0] if browser.contexts else browser.new_context()
                page = context.new_page()
                result = page.evaluate(WEBRTC_JS, f"{UDP_PROBE_HOST}:18098")
                page.close()
            finally:
                browser.close()
    except Error as error:
        pytest.skip(f"CDP 연결에 실패해 WebRTC 가드 검증을 건너뜁니다: {error}")

    assert result["candidates"] == []
    assert _probe("log")["packets"] == []
