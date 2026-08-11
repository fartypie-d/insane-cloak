"""API 경계와 CDP 실행기의 SSRF 이중 가드를 고정한다."""
import sys
import types

import pytest

# 검증 명령은 최신 소스를 /srv에 읽기 전용 마운트한다.
if "/srv" not in sys.path:
    sys.path.insert(0, "/srv")

import cloak_executor
import server
from engine import safety


@pytest.fixture(autouse=True)
def _no_ambient_allow_private(monkeypatch):
    """주변 환경의 INSANE_ALLOW_PRIVATE 가 가드 동작을 바꾸지 못하게 한다.

    이 변수가 켜져 있으면 cloak_executor 쪽 가드가 실제로 풀린다 — 테스트는
    그 우연한 환경이 아니라 기본 동작을 고정해야 한다.
    """
    monkeypatch.delenv("INSANE_ALLOW_PRIVATE", raising=False)


PRIVATE_TARGETS = (
    "http://169.254.169.254/",
    "http://127.0.0.1/",
    "http://10.0.0.1/",
    "http://192.168.1.1/",
    "http://[::1]/",
    "http://0.0.0.0/",
)


def test_server_rejects_private_targets_and_non_http_schemes():
    """API 경계는 모든 사설 대상과 비 HTTP(S) 스킴을 먼저 거부한다."""
    for url in PRIVATE_TARGETS:
        status, payload = server._run_fetch({"url": url})

        assert status == 403
        assert payload["error"].startswith("blocked target: ")

    for url in ("file:///etc/passwd", "gopher://x/"):
        status, payload = server._run_fetch({"url": url})

        assert status == 400
        assert payload["error"].startswith("unsupported scheme: ")


def test_server_allows_public_target_after_guards_and_private_default_is_asymmetric(monkeypatch):
    """공개 URL은 fetch 단계로, 사설 허용 기본값은 executor 쪽에만 영향을 준다."""
    calls = []

    class FetchResult:
        ok = True
        content = "검증용 본문"

        def to_dict(self):
            return {"ok": self.ok}

    def fake_fetch(url, **kwargs):
        calls.append((url, kwargs))
        return FetchResult()

    monkeypatch.setattr(server, "fetch", fake_fetch)

    status, payload = server._run_fetch({"url": "https://8.8.8.8/"})

    assert status == 200
    assert payload["content"] == "검증용 본문"
    assert calls[0][0] == "https://8.8.8.8/"

    # 현재 기본값은 False다. True가 되면 executor의 두 번째 가드만
    # 환경변수로 약화될 수 있고, API는 allow_private=False 하드코딩이라 유지된다.
    assert safety.allow_private_default() is False
    allowed, reason = safety.classify_url("http://127.0.0.1/", allow_private=True)
    assert allowed is True, reason


def test_cdp_executor_blocks_private_target_before_connecting(monkeypatch):
    """실행기 가드는 차단 URL을 CDP 연결 전에 거부한다."""
    def fail_if_cdp_is_started():
        raise AssertionError("차단 URL에 대해 CDP 연결을 시도했습니다")

    fake_playwright = types.ModuleType("playwright")
    fake_sync_api = types.ModuleType("playwright.sync_api")
    fake_sync_api.sync_playwright = fail_if_cdp_is_started
    monkeypatch.setitem(sys.modules, "playwright", fake_playwright)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync_api)

    returncode, stdout, stderr = cloak_executor.run_via_cdp(
        "http://127.0.0.1:9222",
        "desktop.js",
        {"url": "http://169.254.169.254/"},
    )

    assert (returncode, stdout) == (1, "")
    assert stderr.startswith("blocked target: ")
