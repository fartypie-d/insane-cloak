"""컨테이너 포트 노출과 MCP 프로세스 감시 배선을 검증한다."""
from pathlib import Path
import re

import yaml


REPOSITORY_ROOT = Path(__file__).parents[2]
COMPOSE_PATH = REPOSITORY_ROOT / "docker-compose.yml"
START_BOTH_PATH = REPOSITORY_ROOT / "insane-api" / "start-both.sh"


def _compose() -> dict:
    assert COMPOSE_PATH.is_file(), f"compose 파일이 없습니다: {COMPOSE_PATH}"
    return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))


def test_all_ports_bound_to_loopback() -> None:
    """모든 호스트 포트는 무인증 서비스 보호를 위해 루프백에만 묶인다."""
    services = _compose()["services"]
    ports = [port for service in services.values() for port in service.get("ports", [])]

    assert "127.0.0.1:9224:9224" in ports
    assert ports
    assert all(str(port).startswith("127.0.0.1:") for port in ports)


def test_start_both_supervises_mcp() -> None:
    """MCP가 종료되면 PID 1도 함께 종료하도록 기동·정리·wait 목록을 확인한다."""
    assert START_BOTH_PATH.is_file(), f"부팅 스크립트가 없습니다: {START_BOTH_PATH}"
    source = START_BOTH_PATH.read_text(encoding="utf-8")

    assert re.search(r"python3 /srv/mcp_server\.py\s*&\s*\nMCP_PID=\$!", source)
    terminate = re.search(r"terminate\(\) \{(?P<body>.*?)^\}", source, re.MULTILINE | re.DOTALL)
    assert terminate and '"${MCP_PID:-}"' in terminate.group("body")
    wait = re.search(r"wait -n (?P<body>[^\n]+)", source)
    assert wait and '"$MCP_PID"' in wait.group("body")


def test_healthcheck_covers_9224() -> None:
    """MCP HTTP 엔드포인트가 없으므로 healthcheck는 TCP 연결 가능 여부를 확인한다."""
    healthcheck = _compose()["services"]["chrome-cdp"]["healthcheck"]["test"]
    command = " ".join(map(str, healthcheck))
    assert "socket.create_connection" in command
    assert "9224" in command
