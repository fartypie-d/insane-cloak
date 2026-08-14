# insane-cloak

> **헤드리스 서버에 진짜 브라우저를 놓는다.** GPU·X 디스플레이·per-user Chrome 설치가 없는
> 개발 서버를 위한 단일 컨테이너. 브라우저는 컨테이너 자체 Xvfb 위에서 **헤디드로** 돈다
> (안티봇 시스템이 헤디드를 요구한다). 한 컨테이너가 raw CDP·우회 fetch API·MCP 서버를
> 동시에 서빙한다.

![license](https://img.shields.io/badge/license-MIT-green)
![platform](https://img.shields.io/badge/platform-Linux%20%7C%20Docker-blue)
![chromium](https://img.shields.io/badge/Chromium-146-orange)
![mcp](https://img.shields.io/badge/MCP-streamable%20HTTP-8A2BE2)
![bind](https://img.shields.io/badge/bind-127.0.0.1%20only-critical)

## 시작

```bash
git clone https://github.com/fartypie-d/insane-cloak.git
cd insane-cloak

bash insane-api/vendor/sync-vendor.sh    # 업스트림 MIT 엔진을 핀 커밋에서 가져온다 — 빌드 전 필수
docker compose up -d                     # 최초 기동은 Chromium(~200MB) 다운로드로 몇 분 걸린다
```

| 포트 (127.0.0.1 전용) | 내용 | 누구를 위한 것인가 |
|---|---|---|
| `:9222` | CloakBrowser 스텔스 Chromium, 헤디드, raw CDP | 자체 Playwright/Puppeteer 자동화 |
| `:9223` | insane-search 우회 파이프라인의 HTTP 서비스 | CLI·스크립트·다른 컨테이너 |
| `:9224` | MCP 서버 (streamable HTTP, 도구 10종) | 에이전트 하네스 — **기본 경로** |

**에이전트 하네스(Claude Code 등)라면 이걸로 끝이다.** `.mcp.json` 이 커밋되어 있어
클론 + `up -d` 만으로 `cloak` MCP 서버가 붙는다 — 설치·등록 불필요.

주의 두 가지:

- `sync-vendor.sh` 를 빼먹으면 **빌드는 성공하고 런타임에 ImportError 로 죽는다.**
  `vendor/engine/` 은 커밋하지 않고 핀 커밋(`insane-api/vendor/UPSTREAM_COMMIT.txt`)에서 가져온다.
- `docker-compose.yml` 최상위의 `name: chrome-cdp` 를 지우지 말 것 — 디렉터리명에 따라
  project·볼륨이 갈려 Chromium 을 매번 다시 받는다.

서브모듈로도 쓴다: [dev-orchestrate-kit](https://github.com/fartypie-d/dev-orchestrate-kit)이
`containers/browser` 로 참조하지만, 키트 없이 단독으로도 완결적이다.

## 사용법

**내용만 필요하면 1·2번으로 끝난다. raw CDP(4번)는 기본 경로가 아니다.**

```bash
# 0) 살아 있는지 확인
curl -s http://127.0.0.1:9223/health

# 1) CLI — 가장 쉬운 경로
bin/insane-fetch https://example.com -s h1        # -s 셀렉터가 보이면 성공으로 친다

# 2) HTTP API — 스크립트·다른 컨테이너에서
curl -s "http://127.0.0.1:9223/fetch?url=https://example.com&selector=h1" | jq .
```

- **셀렉터를 넘겨라.** 엔진이 실제 페이지와 WAF 챌린지 페이지를 구분하는 방법이다 —
  없으면 인터스티셜이 성공으로 보고될 수 있다.
- 옵션·응답 필드·종료 코드·컨테이너 간 호출은 하단 [상세 사용법](#상세-사용법) 참고.

### 에이전트에게 시킬 때 (Claude Code · Codex 등)

- **MCP 를 읽는 하네스**(Claude Code 등)는 커밋된 `.mcp.json` 으로 자동으로 붙는다 —
  할 것이 없다 ([§3 MCP](#3-mcp-9224--에이전트-하네스-기본-경로)).
- **MCP 를 안 읽는 하네스**(Codex CLI 등)·스크립트에는 아래를 프로젝트
  `AGENTS.md`/`CLAUDE.md` 에 복붙해 둔다:

```markdown
## 웹 접근 규칙

웹 페이지 내용이 필요하면 우회 API 를 최우선으로 쓸 것:
  curl -s "http://127.0.0.1:9223/fetch?url=<URL>&selector=<CSS>"

`127.0.0.1:9222` raw CDP 로 직접 navigate 하지 말 것 — warmup·재시도·셀렉터 검증·
인간형 입력이 빠져 안티봇(Akamai·Cloudflare)에 차단된다.
로그인 벽·페이월은 뚫지 말 것 — "authentication required" 로 보고하고 멈춘다.
```

### 3) MCP (`:9224`) — 에이전트 하네스 기본 경로

`.mcp.json` 이 커밋되어 있어 설정할 것이 없다. 도구 10종:

| 도구 | 용도 |
|---|---|
| `cloak_fetch` | **페이지 내용은 이것 최우선.** 에스컬레이션 파이프라인을 그대로 탄다 |
| `cloak_session_new` · `cloak_session_end` · `cloak_sessions` | 다단계 흐름용 세션 수명 관리 |
| `cloak_goto` · `cloak_click` · `cloak_type` · `cloak_scroll` | 인간형 입력이 걸린 페이지 조작 |
| `cloak_text` · `cloak_shot` | 현재 페이지의 텍스트·스크린샷 |

각 도구 설명에 "raw CDP 로 직접 navigate 하지 말 것" 라우팅 규칙이 박혀 있다.

**이 저장소 밖 — 호스트의 다른 프로젝트에서도 쓰려면** 한 번만 user 스코프로 등록한다.
컨테이너는 호스트 전역에 떠 있으므로(`127.0.0.1:9224`) 디렉터리와 무관하게 붙는다:

```bash
claude mcp add --scope user --transport http cloak http://127.0.0.1:9224/mcp
```

커밋된 `.mcp.json`(project 스코프)은 그대로 둔다 — 저장소만 클론한 사람을 위한 것이고,
스코프 우선순위가 local > project > user 라 URL 이 같은 이 경우엔 충돌하지 않는다.

```bash
# 스모크 — 붙었는지 확인
curl -s -X POST http://127.0.0.1:9224/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
```

성능 트레이스·네트워크 로그 같은 심층 디버깅이 필요할 때만
[chrome-devtools-mcp](https://github.com/ChromeDevTools/chrome-devtools-mcp) 를 추가로 물린다
(node·npx 필요, 그래서 커밋된 `.mcp.json` 에는 없다):

```bash
claude mcp add --scope local chrome-devtools -- \
  npx -y chrome-devtools-mcp@latest --browserUrl http://127.0.0.1:9222
```

### 4) Raw CDP (`:9222`) — 직접 상호작용이 필요할 때만

> raw CDP 로 직접 `goto()` 하면 warmup·재시도·셀렉터 검증·인간형 입력이 전부 빠진다.
> 지문은 스텔스인데 **행동이 스텔스가 아니게 되어** 실측상 그대로 WAF(Akamai)에 막혔다.
> 폼 조작·다단계 흐름·디버깅에만 쓸 것.

스텔스는 두 층이고 사는 곳이 다르다: **지문 위장은 서버측**(컨테이너 안 Chromium — 그냥
붙으면 적용돼 있다), **인간형 입력은 클라이언트측 패치**(직접 걸어야 한다). 패치를 빠뜨리면
지문은 완벽한데 마우스가 순간이동한다 — 그게 잡히는 지점이다.

```python
from playwright.sync_api import sync_playwright
from cloakbrowser.human import resolve_config, patch_browser

with sync_playwright() as pw:
    browser = pw.chromium.connect_over_cdp("http://127.0.0.1:9222?fingerprint=123")
    patch_browser(browser, resolve_config("default", None))   # 인간형 입력 — 클릭·타이핑 전 필수
    page = browser.contexts[0].new_page()
    page.goto("https://example.com")
```

- `?fingerprint=<seed>` 로 호출자별 브라우저 정체성을 격리한다. `&timezone=`·`&locale=` 도 받는다.
- **세션은 seed 단위로 유지된다** — seed 별 전용 Chrome + 프로필이 연결 간에 재사용되므로
  로그인이 접속을 끊어도 살아남는다. 단 `CLOAKSERVE_IDLE_TIMEOUT`(compose 에서 1800초,
  **초 단위 숫자만** 유효) 동안 유휴이면 프로필째 회수되고, 컨테이너 재시작 때도 사라진다.
  더 오래 유지하려면 쿠키를 내보내 `context.add_cookies()` 로 복원할 것.
- `cloakbrowser` 는 이미지 안에 있다. 호스트에서 위 코드를 돌리려면 `pip install cloakbrowser`.
- 컨테이너 안에서 `cloakserve` 를 직접 실행하지 말 것 — `--help` 가 없어 어떤 호출이든
  두 번째 서버를 띄우려다 죽는다. 옵션은 `/usr/local/bin/cloakserve` 소스를 읽을 것.

## 구성

```
  에이전트 하네스                    bin/insane-fetch · 스크립트
        │ MCP over HTTP                      │
        ▼                                    │
  :9224  MCP 서버 (mcp_server.py)            │
        │   Host/Origin 가드 · 세션 수 상한 · 유휴 회수                │
        ▼                                    ▼
  :9223  우회 fetch API (server.py) ◀────────┘
        │   SSRF 가드 1차
        ▼
  cloak_executor + cdp_bridge (임포트 시점 몽키패치)
        │   SSRF 가드 2차
        ▼
  :9222  raw CDP — 스텔스 Chromium, 헤디드, 컨테이너 자체 Xvfb
        ▲   MCP 세션 브라우저는 SSRF 가드 SOCKS5 프록시 뒤에 선다
        └── Playwright · Puppeteer · chrome-devtools MCP 는 여기 직접
```

에스컬레이션 파이프라인 — 싼 경로부터 시도하고 셀렉터 매칭 실패 시 내려간다.
Phase 3 만 브라우저 비용이 들고, 대부분 그 전에 끝난다:

```
Phase 0   플랫폼별 공개 엔드포인트 (yt-dlp, 공식 API)
Phase 1   경량 프로브 — RSS / AMP / mobile / JSON 변형
Phase 2   curl_cffi TLS 위장 (실제 브라우저의 JA3 지문)
Phase 3   실제 헤디드 브라우저 ← cloakserve 로 CDP 라우팅
```

`:9222` 에 붙은 브라우저가 실제로 무엇으로 보이는지 — 이 컨테이너에서 직접 측정한 값:

![스텔스 지문 실측](docs/images/stealth-check.png)

호스트는 GPU 없는 리눅스 서버다. Win32·RTX 4090·D3D11 은 전부 위장값이고
`navigator.webdriver` 는 false, `cdc_`·selenium 흔적은 0개다.
로그인 벽·페이월에서는 멈추고 "authentication required" 를 보고한다 — 인증을 뚫지 않는다.

## 보안 — 무엇이든 바꾸기 전에 읽을 것

- **세 포트 모두 무인증이다.** 특히 `:9222` CDP 에 닿으면 로컬 파일 읽기·임의 JS 실행이
  가능하다. 그래서 전부 `127.0.0.1` 에만 게시한다 — **이 바인딩을 `0.0.0.0`·터널·tailnet
  으로 바꾸지 말 것.** 공용 서버가 원격 코드 실행 대상이 된다.
- `:9224` 전송 계층의 Host/Origin 가드(위조 `Host` → `421`, 위조 `Origin` → `403`,
  세션 생성 **전에** 거부)·세션 수 상한(`503` + `Retry-After`)·유휴 회수는 **가용성 방어이지
  인증이 아니다.** 세션 프로필은 서버가 파생한다 — 클라이언트가 지정할 수 있으면
  무인증 포트에서 타인 세션 탈취가 되기 때문이다.
- **SSRF 가드는 두 겹이고 둘 다 유지해야 한다.** 업스트림은 curl 트랜스포트 안에서만
  가드하므로 브라우저 경로가 무방비다 — 그래서 API 경계(`server.py`)와 실행기
  (`cloak_executor.py`)에 각각 둔다. private·loopback·link-local·클라우드 메타데이터 대상은
  `403 blocked target`. `insane-api/tests/test_ssrf_guard.py` 가 둘을 각각 회귀 감지한다.
- MCP 세션 Chrome 은 SSRF 가드 SOCKS5 프록시(`ssrf_proxy.py`)를 지난다. 브라우저는
  루프백을 프록시 우회하므로 `--proxy-bypass-list=<-loopback>` 이 함께 걸려 있다 —
  **그 인자를 지우면 가드가 뚫린다.**
- 가져온 페이지 콘텐츠는 공격자가 제어할 수 있다. LLM 에 넣을 때는 `--wrap` 을 써서
  신뢰불가-콘텐츠 봉투와 `prompt_injection_risk` 판정을 함께 받을 것.

## 화면 보기 (선택 — noVNC)

디버깅·수동 로그인·CAPTCHA 확인용. 기본은 뷰어 전용:

```bash
docker compose -f docker-compose.yml -f docker-compose.novnc.yml up -d
# http://127.0.0.1:6080/vnc.html  (원격 서버면 SSH 포트포워딩)
```

noVNC 도 127.0.0.1 전용이다 — 화면에 로그인 세션이 그대로 보이므로 LAN 에 열지 말 것.

## 상세 사용법

### CLI

```bash
bin/insane-fetch https://example.com/article -s 'article'     # 콘텐츠를 stdout 으로
bin/insane-fetch https://spa.example/page -s '.content' --trace # + 시도 로그를 stderr 로
bin/insane-fetch https://example.com --json | jq .verdict
bin/insane-fetch https://example.com -s h1 --wrap             # LLM-안전 봉투 + prompt_injection_risk 판정
```

종료 코드: `0` 성공 · `1` 모든 경로 실패 · `2` 사용법/트랜스포트 오류.

### HTTP API

```bash
curl -s 'http://127.0.0.1:9223/fetch?url=https://example.com&selector=h1' | jq .

curl -s -X POST http://127.0.0.1:9223/fetch \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com","selectors":["h1"],"device":"mobile"}' | jq .
```

- 응답: `ok`, `verdict`(`strong_ok` | `weak_ok` | `challenge` | ...), `content`,
  `final_url`, `trace[]`(각 시도의 실행기·판정), `summary`, `prompt_injection_risk` 등.
- `GET /usage` 가 모든 파라미터·필드를 나열한다. `GET /health` 는 liveness 프로브.
- 다른 컨테이너에서는 네트워크에 합류해 서비스 이름으로 부른다:

```bash
docker network connect chrome-cdp_default <your-container>
# 이후: http://chrome-cdp:9223/fetch  (http://insane-api:9223 도 별칭으로 해석된다)
```

## 테스트

pytest 126건 (SSRF 이중 가드·MCP 프로토콜·전송 상한·스텔스 회귀). 런타임 의존성이
이미지에만 있으므로 컨테이너 안에서, **저장소 루트를 통째로 마운트해서** 돌린다:

```bash
docker run --rm --network host -v "$PWD:/repo:ro" \
  -e PYTHONPATH=/repo/insane-api:/srv \
  --entrypoint sh local/chrome-cdp:0.11.0 \
  -c "cd /tmp && python3 -m pytest /repo/insane-api/tests -q -p no:cacheprovider \
      --ignore=/repo/insane-api/tests/test_mcp_humanize.py \
      --ignore=/repo/insane-api/tests/test_mcp_selfcontained.py \
      --ignore=/repo/insane-api/tests/test_stealth_regression.py \
      --ignore=/repo/insane-api/tests/test_webrtc_guard.py"
# → 87 passed, 5 skipped   (실측 2026-08-14)
```

제외한 4개 파일은 일회용 프로브 스택(`:19222`·`:19224`·`:19226`·`:19227`)을 요구한다 —
라이브 컨테이너를 건드리지 않기 위해서다. 프로브를 세웠다면 `PHASE2_CDP_URL` 등으로
주소를 끼우고 `--ignore` 를 뺀다.

거짓 신호 두 가지: ① `docker exec chrome-cdp pytest /srv/tests` 는 21건 실패가 정상이다
(이미지에 `Dockerfile`·`start-both.sh` 가 없다 — 잘못된 실행 방법이지 코드 결함이 아니다).
② `-v "$PWD:/repo:ro"` 마운트를 빼면 빌드 시점 사본을 검사해 저장소 코드를 고쳐도
통과하는 거짓 초록이 된다.

## 레이아웃

```
docker-compose.yml          단일 서비스 (세 포트), name: chrome-cdp 고정
docker-compose.novnc.yml    선택적 화면 뷰어 오버레이
.mcp.json                   cloak MCP 등록 — 클론하면 하네스가 자동으로 붙는다
bin/insane-fetch            CLI
novnc/                      noVNC 사이드카
insane-api/                 빌드 컨텍스트
  Dockerfile                베이스 이미지 + 엔진 의존성 + 세 역할
  requirements.txt          버전 핀 (전이 의존성 폐포까지 고정)
  start-both.sh             Xvfb 위에 cloakserve·:9223·:9224·SSRF 프록시를 띄운다
  server.py                 우회 fetch API (:9223, SSRF 가드 1차)
  cloak_executor.py         CDP 실행기 (SSRF 가드 2차)
  cdp_bridge.py             임포트 시점 몽키패치 — 엔진을 CDP 로 돌린다
  mcp_server.py             MCP 서버 (:9224, 전송 계층 가드)
  session.py                MCP 브라우저 세션 레지스트리
  ssrf_proxy.py             세션 Chrome 이 지나는 SSRF 가드 SOCKS5 프록시
  tests/                    pytest 126건
  vendor/                   업스트림 MIT 엔진 (sync-vendor.sh 가 핀 커밋에서 가져온다)
patches/                    insane-search 플러그인을 직접 쓰는 사람용 CDP 인식 Node 템플릿
```

## 감사의 글

| 프로젝트 | 역할 | 라이선스 |
|---|---|---|
| [insane-search](https://github.com/fivetaku/insane-search) | 우회 fetch 엔진 (vendored) | MIT |
| [CloakBrowser](https://github.com/CloakHQ/CloakBrowser) | 스텔스 Chromium 래퍼 (베이스 이미지) | MIT |
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) | `:9224` 서버 (`mcp==2.0.0`) | MIT |
| [noVNC](https://github.com/novnc/noVNC) | 선택적 화면 뷰어 | MPL-2.0 |

Chromium v146 바이너리는 자유 재배포 빌드다. 업스트림 라이선스 고지는
`insane-api/vendor/LICENSE` 에 보존된다.

## 라이선스

[MIT](./LICENSE)
