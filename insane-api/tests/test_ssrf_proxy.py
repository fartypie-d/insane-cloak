"""SOCKS5 네트워크 SSRF 가드의 fail-closed 동작을 고정한다."""
from __future__ import annotations

import socket

import pytest

import ssrf_proxy


def test_resolve_target_rejects_dns_failure_even_when_shared_classifier_allows(monkeypatch):
    """공유 분류기의 DNS 실패 허용값은 프록시에서 절대 통과가 아니어야 한다."""
    monkeypatch.setattr(ssrf_proxy.safety, "classify_url", lambda url, allow_private: (True, "resolve_failed_allow"))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: (_ for _ in ()).throw(socket.gaierror("실패")))

    with pytest.raises(ssrf_proxy.TargetBlockedError, match="DNS 해석 실패"):
        ssrf_proxy.resolve_target("unresolved.example", 443)


def test_resolve_target_rejects_any_private_result(monkeypatch):
    """A/AAAA 중 하나라도 내부 주소면 재바인딩 여지를 남기지 않고 거부한다."""
    monkeypatch.setattr(ssrf_proxy.safety, "classify_url", lambda url, allow_private: (True, "public"))
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443)),
        ],
    )

    with pytest.raises(ssrf_proxy.TargetBlockedError, match="내부 주소"):
        ssrf_proxy.resolve_target("mixed.example", 443)


def test_resolve_target_connects_using_verified_ip_not_hostname(monkeypatch):
    """판정 뒤 연결 대상은 원래 호스트명이 아니라 검증한 IP여야 한다."""
    monkeypatch.setattr(ssrf_proxy.safety, "classify_url", lambda url, allow_private: (True, "public"))
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))],
    )

    assert ssrf_proxy.resolve_target("example.test", 443) == [(socket.AF_INET, ("93.184.216.34", 443))]


def test_proxy_endpoint_is_server_derived_and_not_client_configurable(monkeypatch):
    """세션 Chrome에는 고정 루프백 SOCKS 엔드포인트만 서버가 부착한다."""
    import mcp_server

    monkeypatch.setenv("INSANE_SSRF_PROXY_PORT", "19325")

    assert mcp_server.session_cdp_url() == "http://127.0.0.1:9222?proxy=socks5://127.0.0.1:19325"


def test_dockerfile_installs_loopback_proxy_bypass_guard():
    """Chrome이 루프백 요청도 가드 프록시로 보내도록 빌드 단계에서 강제한다."""
    from pathlib import Path

    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")
    assert "--proxy-bypass-list=<-loopback>" in dockerfile
    assert "ssrf_proxy.py" in dockerfile
    assert "EXPOSE 9222 9223 9224" in dockerfile
