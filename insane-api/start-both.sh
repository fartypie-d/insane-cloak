#!/bin/bash
# 한 컨테이너에서 브라우저(cloakserve), 우회 엔진 API(server.py), MCP를 함께 띄운다.
#
# 컨테이너에는 프로세스 관리자가 없다. 둘 중 하나라도 죽으면 나머지가 좀비로 남아
# "포트는 열려 있는데 기능은 죽은" 상태가 되므로, 어느 쪽이 먼저 끝나든 컨테이너를
# 통째로 내려 docker 의 restart 정책이 복구를 맡게 한다.
#
# 이 스크립트는 베이스 이미지의 /entrypoint.sh 가 Xvfb + openbox 를 띄운 뒤
# `exec "$@"` 로 실행한다. 따라서 X 서버는 이미 준비된 상태다.
# 백그라운드 작업의 실패는 wait와 명시적 분기로 수집한다. 정리 중 이미 종료한 PID의
# kill 실패가 이후 형제 프로세스 정리와 원래 종료 코드를 가로막지 않도록 -e는 쓰지 않는다.
set -uo pipefail

CDP_PORT="${CLOAKSERVE_PORT:-9222}"
API_PORT="${INSANE_API_PORT:-9223}"
PROXY_PORT="${INSANE_SSRF_PROXY_PORT:-9225}"
MCP_PORT="${INSANE_MCP_PORT:-9224}"
READY_TIMEOUT="${CLOAKSERVE_READY_TIMEOUT:-300}"

log() { printf '%s [start-both] %s\n' "$(date -u '+%H:%M:%S')" "$*" >&2; }

# HTTP 응답을 받으면 상태 코드와 무관하게 준비된 것으로 본다. MCP의 세션 없는 POST는
# 상태 코드와 무관하게 응답할 수 있다.
mcp_ready() {
  python3 -c "import urllib.request as u;p=type('P',(u.HTTPErrorProcessor,),{'http_response':lambda s,r,x:x,'https_response':lambda s,r,x:x})();u.build_opener(p).open(u.Request('http://127.0.0.1:${MCP_PORT}/mcp',data=b'{}',headers={'Content-Type':'application/json','Accept':'application/json, text/event-stream'}),timeout=1)" 2>"$MCP_READY_STDERR"
}

terminate() {
  local pid
  for pid in "${CLOAK_PID:-}" "${API_PID:-}" "${PROXY_PID:-}" "${MCP_PID:-}"; do
    if [[ -n "$pid" ]]; then
      kill "$pid" 2>/dev/null
    fi
  done
}

python3 /srv/ssrf_proxy.py &
PROXY_PID=$!
trap terminate TERM INT
for _ in $(seq 1 "$READY_TIMEOUT"); do
  if python3 -c "import socket; socket.create_connection(('127.0.0.1', ${PROXY_PORT}), timeout=1).close()" 2>/dev/null; then
    log "SSRF 가드 프록시 준비 완료 (127.0.0.1:$PROXY_PORT)"
    break
  fi
  if ! kill -0 "$PROXY_PID" 2>/dev/null; then
    log "SSRF 가드 프록시 기동 실패 — 컨테이너를 내린다"
    wait "$PROXY_PID"
    exit $?
  fi
  sleep 1
done
if ! python3 -c "import socket; socket.create_connection(('127.0.0.1', ${PROXY_PORT}), timeout=1).close()" 2>/dev/null; then
  log "SSRF 가드 프록시 준비 시간 초과 — 컨테이너를 내린다"
  kill "$PROXY_PID" 2>/dev/null
  wait "$PROXY_PID"
  exit $?
fi

cloakserve --port="$CDP_PORT" &
CLOAK_PID=$!

# 최초 실행은 Chromium(~200MB) 다운로드가 있어 오래 걸린다. 준비될 때까지 대기하되,
# 그 사이 cloakserve 가 죽으면 즉시 실패시킨다(무한 대기 방지).
for _ in $(seq 1 "$READY_TIMEOUT"); do
  if python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:${CDP_PORT}/json/version',timeout=2)" 2>/dev/null; then
    log "cloakserve 준비 완료 (:$CDP_PORT)"
    break
  fi
  if ! kill -0 "$CLOAK_PID" 2>/dev/null; then
    log "cloakserve 기동 실패 — 컨테이너를 내린다"
    wait "$CLOAK_PID"
    exit $?
  fi
  sleep 1
done
if ! python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:${CDP_PORT}/json/version',timeout=2)" 2>/dev/null; then
  log "cloakserve 준비 시간 초과 — 컨테이너를 내린다"
  kill "$CLOAK_PID" 2>/dev/null
  wait "$CLOAK_PID"
  exit $?
fi

python3 /srv/server.py &
API_PID=$!
log "insane-api 기동 (:$API_PORT)"

python3 /srv/mcp_server.py &
MCP_PID=$!
MCP_READY_STDERR=/tmp/mcp-ready.stderr
: > "$MCP_READY_STDERR"
for _ in $(seq 1 "$READY_TIMEOUT"); do
  if mcp_ready; then
    log "MCP 준비 완료 (127.0.0.1:$MCP_PORT)"
    break
  fi
  if ! kill -0 "$MCP_PID" 2>/dev/null; then
    log "MCP 기동 실패 — 컨테이너를 내린다"
    wait "$MCP_PID"
    exit $?
  fi
  sleep 1
done
if ! mcp_ready; then
  log "MCP 준비 시간 초과 — 컨테이너를 내린다"
  if [[ -s "$MCP_READY_STDERR" ]]; then
    log "MCP 준비 확인의 마지막 오류:"
    cat "$MCP_READY_STDERR" >&2
  fi
  kill "$MCP_PID" 2>/dev/null
  wait "$MCP_PID"
  exit $?
fi

if wait -n "$CLOAK_PID" "$API_PID" "$PROXY_PID" "$MCP_PID"; then
  STATUS=0
else
  STATUS=$?
fi
log "구성 프로세스 중 하나가 종료됨 (status=$STATUS) — 컨테이너를 내린다"
terminate
exit "$STATUS"
