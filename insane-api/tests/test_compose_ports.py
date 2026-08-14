"""컨테이너 포트 노출과 MCP 프로세스 감시 배선을 검증한다."""
import os
from pathlib import Path
import re
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

import yaml


REPOSITORY_ROOT = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
COMPOSE_PATH = REPOSITORY_ROOT / "docker-compose.yml"
START_BOTH_PATH = REPOSITORY_ROOT / "insane-api" / "start-both.sh"


def _compose() -> dict:
    if not COMPOSE_PATH.is_file():
        pytest.skip(f"REPO_ROOT의 compose 파일이 없어 인프라 배선 검증을 건너뜁니다: {COMPOSE_PATH}")
    return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))


def _start_both_source() -> str:
    if not START_BOTH_PATH.is_file():
        pytest.skip(f"REPO_ROOT의 부팅 스크립트가 없어 감시 배선 검증을 건너뜁니다: {START_BOTH_PATH}")
    return START_BOTH_PATH.read_text(encoding="utf-8")


def _mcp_ready_command(source: str) -> str:
    ready = re.search(r"mcp_ready\(\) \{(?P<body>.*?)^\}", source, re.MULTILINE | re.DOTALL)
    assert ready
    command = re.search(r'python3 -c "(?P<command>[^"]+)"', ready.group("body"))
    assert command
    return command.group("command")


def test_all_ports_bound_to_loopback() -> None:
    """모든 호스트 포트는 무인증 서비스 보호를 위해 루프백에만 묶인다."""
    services = _compose()["services"]
    ports = [port for service in services.values() for port in service.get("ports", [])]

    assert "127.0.0.1:9224:9224" in ports
    assert ports
    assert all(str(port).startswith("127.0.0.1:") for port in ports)


def test_start_both_supervises_mcp() -> None:
    """MCP가 종료되면 PID 1도 함께 종료하도록 기동·정리·wait 목록을 확인한다."""
    source = _start_both_source()

    assert re.search(r"python3 /srv/mcp_server\.py\s*&\s*\nMCP_PID=\$!", source)
    terminate = re.search(r"terminate\(\) \{(?P<body>.*?)^\}", source, re.MULTILINE | re.DOTALL)
    assert terminate and '"${MCP_PID:-}"' in terminate.group("body")
    wait = re.search(r"wait -n (?P<body>[^\n]+)", source)
    assert wait and '"$MCP_PID"' in wait.group("body")


def test_healthcheck_covers_9224() -> None:
    """MCP 헬스체크는 세션을 만들지 않는 TCP 리스닝만 확인한다."""
    healthcheck = _compose()["services"]["chrome-cdp"]["healthcheck"]["test"]
    command = " ".join(map(str, healthcheck))
    assert "socket.create_connection" in command
    assert "('127.0.0.1',9224)" in command
    assert "/mcp" not in command
    assert "9224" in command
    assert "\\ntry" not in command


def test_mcp_ready_command_accepts_any_http_response_but_rejects_missing_listener() -> None:
    """실제 준비 확인 명령은 상태 코드와 무관한 HTTP 응답을 성공으로 구분한다."""
    source = _start_both_source()
    command = _mcp_ready_command(source)

    class FiveHundredHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.send_response(500)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), FiveHundredHandler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        port = str(server.server_port)
        responded = subprocess.run(
            ["python3", "-c", command.replace("${MCP_PORT}", port)],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

    assert responded.returncode == 0
    unavailable = subprocess.run(
        ["python3", "-c", command.replace("${MCP_PORT}", str(server.server_port))],
        capture_output=True,
        text=True,
        check=False,
    )
    assert unavailable.returncode != 0


def test_terminate_keeps_cleaning_and_preserves_status() -> None:
    """죽은 PID 정리 뒤에도 모든 정리를 마치고 감시 작업의 종료 코드를 보존한다."""
    source = _start_both_source()
    terminate = re.search(r"terminate\(\) \{(?P<body>.*?)^\}", source, re.MULTILINE | re.DOTALL)
    shell_options = re.search(r"^set (?P<options>[^\n]+)$", source, re.MULTILINE)
    assert terminate
    assert shell_options
    script = (
        f"set {shell_options.group('options')}\n"
        f"terminate() {{{terminate.group('body')}}}\n"
        "kill() { printf 'kill %s\\n' \"$1\"; return 1; }\n"
        "CLOAK_PID=first API_PID=second PROXY_PID='' MCP_PID=third\n"
        "terminate\n"
        "printf '정리 완료\\n'\n"
        "exit 37\n"
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    assert result.returncode == 37
    assert result.stdout == "kill first\nkill second\nkill third\n정리 완료\n"
    assert shell_options.group("options") == "-uo pipefail"
