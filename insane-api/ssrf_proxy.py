#!/usr/bin/env python3
"""세션 Chrome 전용의 제한된 SOCKS5 SSRF 가드 프록시다."""
from __future__ import annotations

import ipaddress
import logging
import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Final

from engine import safety


LOG = logging.getLogger("insane-ssrf-proxy")
HOST: Final = "127.0.0.1"
PORT: Final = int(os.environ.get("INSANE_SSRF_PROXY_PORT", "9225"))
CONNECT_TIMEOUT_SECONDS: Final = float(os.environ.get("INSANE_SSRF_PROXY_CONNECT_TIMEOUT", "5"))
RELAY_TIMEOUT_SECONDS: Final = float(os.environ.get("INSANE_SSRF_PROXY_RELAY_TIMEOUT", "30"))
MAX_CONNECTIONS: Final = int(os.environ.get("INSANE_SSRF_PROXY_MAX_CONNECTIONS", "32"))
LOG_INTERVAL_SECONDS: Final = float(os.environ.get("INSANE_SSRF_PROXY_LOG_INTERVAL", "5"))
BUFFER_SIZE: Final = 65_536


class TargetBlockedError(Exception):
    """대상 검증 또는 연결이 fail-closed로 거부됐음을 나타낸다."""


class _RateLimitedLogger:
    """Chrome 재시도 폭주가 차단 로그로 디스크를 채우지 않게 한다."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def warning(self, key: str, message: str, *args: object) -> None:
        now = time.monotonic()
        with self._lock:
            previous = self._last.get(key, 0.0)
            if now - previous < self.interval:
                return
            self._last[key] = now
        LOG.warning(message, *args)


BLOCK_LOG = _RateLimitedLogger(LOG_INTERVAL_SECONDS)


def _target_url(host: str, port: int) -> str:
    """공유 URL 정책에 전달할, IPv6를 포함한 정규화된 HTTP URL을 만든다."""
    bracketed_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"http://{bracketed_host}:{port}/"


def _validated_port(port: int) -> None:
    if not 1 <= port <= 65_535:
        raise TargetBlockedError("유효하지 않은 대상 포트")


def resolve_target(host: str, port: int) -> list[tuple[int, tuple[str, int] | tuple[str, int, int, int]]]:
    """공유 정책으로 판정하고, 판정한 공개 IP만 반환한다.

    호스트명 판정 후에도 모든 A/AAAA 결과를 다시 리터럴로 판정한다. 연결부는 이 반환값만
    사용하므로 DNS 재해석에 따른 rebinding TOCTOU가 없다.
    """
    _validated_port(port)
    if not host or "\x00" in host:
        raise TargetBlockedError("유효하지 않은 대상 호스트")
    allowed, reason = safety.classify_url(_target_url(host, port), allow_private=False)
    if not allowed:
        raise TargetBlockedError(f"공유 정책 차단: {reason}")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except (OSError, ValueError) as exc:
        raise TargetBlockedError(f"DNS 해석 실패: {type(exc).__name__}") from exc
    if not infos:
        raise TargetBlockedError("DNS 해석 결과가 없습니다")

    targets: list[tuple[int, tuple[str, int] | tuple[str, int, int, int]]] = []
    seen: set[tuple[int, str]] = set()
    for family, socktype, protocol, _, sockaddr in infos:
        if family not in {socket.AF_INET, socket.AF_INET6} or socktype != socket.SOCK_STREAM:
            raise TargetBlockedError("지원하지 않는 DNS 주소 패밀리")
        ip = sockaddr[0]
        try:
            parsed_ip = ipaddress.ip_address(ip)
        except ValueError as exc:
            raise TargetBlockedError("DNS 해석 결과가 IP 주소가 아닙니다") from exc
        if (
            parsed_ip.is_private
            or parsed_ip.is_loopback
            or parsed_ip.is_link_local
            or parsed_ip.is_reserved
            or parsed_ip.is_multicast
            or parsed_ip.is_unspecified
        ):
            raise TargetBlockedError(f"내부 주소 차단: {ip}")
        ip_allowed, ip_reason = safety.classify_url(_target_url(ip, port), allow_private=False)
        if not ip_allowed:
            raise TargetBlockedError(f"내부 주소 차단: {ip_reason}")
        key = (family, ip)
        if key not in seen:
            seen.add(key)
            targets.append((family, sockaddr))
    if not targets:
        raise TargetBlockedError("연결 가능한 공개 주소가 없습니다")
    return targets


def _recv_exact(client: socket.socket, count: int) -> bytes:
    data = bytearray()
    while len(data) < count:
        chunk = client.recv(count - len(data))
        if not chunk:
            raise ConnectionError("클라이언트가 SOCKS 요청 중 연결을 닫았습니다")
        data.extend(chunk)
    return bytes(data)


def _connect_verified(targets: list[tuple[int, tuple[str, int] | tuple[str, int, int, int]]]) -> socket.socket:
    error: OSError | None = None
    for family, sockaddr in targets:
        upstream = socket.socket(family, socket.SOCK_STREAM)
        upstream.settimeout(CONNECT_TIMEOUT_SECONDS)
        try:
            upstream.connect(sockaddr)
            upstream.settimeout(RELAY_TIMEOUT_SECONDS)
            return upstream
        except OSError as exc:
            error = exc
            upstream.close()
    raise TargetBlockedError(f"검증된 공개 대상 연결 실패: {type(error).__name__ if error else 'unknown'}")


def _relay(left: socket.socket, right: socket.socket) -> None:
    """양방향 전달은 socket timeout으로 유휴 연결을 회수한다."""
    import select

    sockets = (left, right)
    while True:
        readable, _, _ = select.select(sockets, (), (), RELAY_TIMEOUT_SECONDS)
        if not readable:
            raise TimeoutError("릴레이 유휴 시간 초과")
        for source in readable:
            payload = source.recv(BUFFER_SIZE)
            if not payload:
                return
            (right if source is left else left).sendall(payload)


def _handle_client(client: socket.socket) -> None:
    upstream: socket.socket | None = None
    client.settimeout(CONNECT_TIMEOUT_SECONDS)
    try:
        version, method_count = _recv_exact(client, 2)
        methods = _recv_exact(client, method_count)
        if version != 5 or 0 not in methods:
            client.sendall(b"\x05\xff")
            return
        client.sendall(b"\x05\x00")
        version, command, reserved, address_type = _recv_exact(client, 4)
        if version != 5 or command != 1 or reserved != 0:
            client.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
            return
        if address_type == 1:
            host = socket.inet_ntop(socket.AF_INET, _recv_exact(client, 4))
        elif address_type == 4:
            host = socket.inet_ntop(socket.AF_INET6, _recv_exact(client, 16))
        elif address_type == 3:
            length = _recv_exact(client, 1)[0]
            host = _recv_exact(client, length).decode("idna")
        else:
            client.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
            return
        port = int.from_bytes(_recv_exact(client, 2), "big")
        try:
            targets = resolve_target(host, port)
            upstream = _connect_verified(targets)
        except (TargetBlockedError, UnicodeError) as exc:
            BLOCK_LOG.warning(str(exc), "SOCKS 대상 차단: %s:%s (%s)", host, port, exc)
            client.sendall(b"\x05\x02\x00\x01\x00\x00\x00\x00\x00\x00")
            return
        client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        _relay(client, upstream)
    except (ConnectionError, OSError, TimeoutError):
        return
    finally:
        if upstream is not None:
            upstream.close()
        client.close()


def serve() -> None:
    """루프백 수신 소켓과 유한 워커 풀을 기동한다."""
    if MAX_CONNECTIONS <= 0:
        raise ValueError("INSANE_SSRF_PROXY_MAX_CONNECTIONS는 양의 정수여야 합니다")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener, ThreadPoolExecutor(max_workers=MAX_CONNECTIONS) as workers:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((HOST, PORT))
        listener.listen(MAX_CONNECTIONS)
        LOG.info("SSRF SOCKS5 가드 기동: %s:%s, 동시 연결 상한=%s", HOST, PORT, MAX_CONNECTIONS)
        slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        while True:
            client, address = listener.accept()
            if not slots.acquire(blocking=False):
                BLOCK_LOG.warning("capacity", "SOCKS 연결 상한 초과로 즉시 거부: %s", address)
                client.close()
                continue

            def run(connection: socket.socket = client) -> None:
                try:
                    _handle_client(connection)
                finally:
                    slots.release()

            workers.submit(run)


def main() -> int:
    logging.basicConfig(level=os.environ.get("INSANE_LOG_LEVEL", "INFO").upper(), stream=sys.stdout)
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
