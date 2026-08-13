"""SOCKS5 네트워크 SSRF 가드의 fail-closed 동작을 고정한다."""
from __future__ import annotations

import socket
import threading
import time

import pytest

import ssrf_proxy


@pytest.fixture
def socks_server(monkeypatch):
    """임의 포트의 실제 serve 루프에 순수 SOCKS5 바이트를 보낸다."""
    monkeypatch.setattr(ssrf_proxy, "MAX_CONNECTIONS", 4)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    port = listener.getsockname()[1]
    stop = threading.Event()
    thread = threading.Thread(target=ssrf_proxy.serve, args=(listener, stop), daemon=True)
    thread.start()
    try:
        yield port
    finally:
        stop.set()
        thread.join(timeout=2)
        listener.close()


def _socks_connect(port, request, chunks=None):
    with socket.create_connection(("127.0.0.1", port), timeout=2) as client:
        client.settimeout(2)
        greeting = b"\x05\x01\x00"
        if chunks:
            for chunk in chunks(greeting + request):
                client.sendall(chunk)
                time.sleep(0.01)
        else:
            client.sendall(greeting + request)
        assert client.recv(2) == b"\x05\x00"
        return client.recv(10)


@pytest.mark.parametrize(
    ("address", "blocked"),
    [
        ("100.64.0.5", True),
        ("100.100.100.100", True),
        ("100.127.196.114", True),
        ("127.0.0.1", True),
        ("10.0.0.1", True),
        ("169.254.169.254", True),
        ("fc00::1", True),
        ("::ffff:100.64.0.5", True),
        ("198.18.0.1", True),
        ("192.0.0.1", True),
        ("8.8.8.8", False),
    ],
)
def test_resolve_target_classifies_non_global_addresses(monkeypatch, address, blocked):
    """CGNAT·문서용·IPv4-mapped까지 공개 인터넷 외 주소는 모두 차단한다."""
    monkeypatch.setattr(ssrf_proxy.safety, "classify_url", lambda url, allow_private: (True, "public"))
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sockaddr = (address, 443, 0, 0) if family == socket.AF_INET6 else (address, 443)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)])

    if blocked:
        with pytest.raises(ssrf_proxy.TargetBlockedError, match="내부 주소"):
            ssrf_proxy.resolve_target("target.test", 443)
    else:
        assert ssrf_proxy.resolve_target("target.test", 443) == [(family, sockaddr)]


def test_resolve_target_fails_closed_when_dns_times_out(monkeypatch):
    """느린 libc DNS가 워커를 영구 점유하지 않고 유한 시간 안에 차단돼야 한다."""
    monkeypatch.setattr(ssrf_proxy.safety, "classify_url", lambda url, allow_private: (True, "public"))
    monkeypatch.setattr(ssrf_proxy, "DNS_RESOLUTION_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: (time.sleep(1), [])[1])

    started = time.monotonic()
    with pytest.raises(ssrf_proxy.TargetBlockedError, match="DNS 해석 시간 초과"):
        ssrf_proxy.resolve_target("slow.test", 443)
    assert time.monotonic() - started < 0.3


def test_socks5_wire_protocol_rejects_bad_idna_version_udp_and_cgnat(socks_server, monkeypatch):
    """실제 SOCKS5 경로도 잘못된 요청과 CGNAT를 fail-closed 한다."""
    monkeypatch.setattr(ssrf_proxy.safety, "classify_url", lambda url, allow_private: (True, "public"))
    invalid_idna = b"\x05\x01\x00\x03\x02\xff\xff\x01\xbb"
    assert _socks_connect(socks_server, invalid_idna)[1] == 2

    with socket.create_connection(("127.0.0.1", socks_server), timeout=2) as client:
        client.sendall(b"\x04\x01\x00")
        assert client.recv(2) == b"\x05\xff"

    udp = b"\x05\x03\x00\x01\x08\x08\x08\x08\x01\xbb"
    assert _socks_connect(socks_server, udp)[1] == 7
    cgnat = b"\x05\x01\x00\x01\x64\x40\x00\x05\x01\xbb"
    assert _socks_connect(socks_server, cgnat, lambda data: (data[:1], data[1:4], data[4:]))[1] == 2


def test_socks5_wire_protocol_allows_public_target(socks_server, monkeypatch):
    """공개 대상으로 검증된 연결은 SOCKS 성공 응답을 돌려야 한다."""
    upstream, peer = socket.socketpair()
    monkeypatch.setattr(ssrf_proxy, "resolve_target", lambda host, port: [(socket.AF_INET, ("8.8.8.8", 443))])
    monkeypatch.setattr(ssrf_proxy, "_connect_verified", lambda targets: upstream)
    try:
        request = b"\x05\x01\x00\x01\x08\x08\x08\x08\x01\xbb"
        assert _socks_connect(socks_server, request)[1] == 0
    finally:
        peer.close()


def test_serve_survives_accept_oserror(monkeypatch):
    """EMFILE 같은 accept 오류 하나가 프록시 프로세스를 끝내면 안 된다."""
    stop = threading.Event()

    class Listener:
        def settimeout(self, timeout):
            pass

        def accept(self):
            stop.set()
            raise OSError("EMFILE")

    ssrf_proxy.serve(Listener(), stop)


def test_rate_limited_logger_evicts_old_keys(monkeypatch):
    """사설 대역 스캔이 차단 로그 키 저장소를 무한히 키우면 안 된다."""
    logger = ssrf_proxy._RateLimitedLogger(0)
    monkeypatch.setattr(ssrf_proxy, "RATE_LIMIT_KEY_LIMIT", 2)
    for key in ("one", "two", "three"):
        logger.warning(key, "차단: %s", key)
    assert list(logger._last) == ["two", "three"]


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
    assert "source.count(anchor) == 1" in dockerfile
