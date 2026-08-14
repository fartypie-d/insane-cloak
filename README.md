# insane-cloak

> **헤드리스 서버에 진짜 브라우저를 놓는다.** X 디스플레이·GPU·per-user Chrome 설치가 없는
> 개발 서버를 위한 단일 컨테이너다. 브라우저는 컨테이너 자체 Xvfb 위에서 **헤디드로** 돈다
> (헤드리스 아님 — 안티봇 시스템이 헤디드를 요구하기 때문). 한 컨테이너가 raw CDP·우회 fetch
> API·MCP 서버를 동시에 서빙하고, **어떤 사용자·도구든** 붙어 쓴다.

![license](https://img.shields.io/badge/license-MIT-green)
![platform](https://img.shields.io/badge/platform-Linux%20%7C%20Docker-blue)
![chromium](https://img.shields.io/badge/Chromium-146-orange)
![mcp](https://img.shields.io/badge/MCP-streamable%20HTTP-8A2BE2)
![bind](https://img.shields.io/badge/bind-127.0.0.1%20only-critical)

```bash
git clone https://github.com/fartypie-d/insane-cloak.git
cd insane-cloak

bash insane-api/vendor/sync-vendor.sh    # 업스트림 MIT 엔진을 핀 커밋에서 가져온다 (빌드 전 1회)
docker compose up -d
# 127.0.0.1:9222  raw CDP · :9223  우회 fetch API · :9224  MCP
```

**에이전트 하네스(Claude Code 등)를 쓴다면 이걸로 끝이다.** 저장소에 `.mcp.json` 이 들어 있어
클론 + `up -d` 만으로 `cloak` MCP 서버가 붙는다 — 설치할 것도, 등록할 것도 없다
([§4](#4-mcp--에이전트-하네스에서-바로-쓰기)).

**단독으로도, 서브모듈로도 쓴다.** 이 저장소는 그 자체로 완결적이다. 오케스트레이션
워크플로우([dev-orchestrate-kit](https://github.com/fartypie-d/dev-orchestrate-kit))는
이 저장소를 `containers/browser` 서브모듈로 참조하지만, 키트 없이 이 디렉터리에서 바로
`docker compose up -d` 해도 동작한다.

| 포트 (localhost 전용) | 내용 | 누구를 위한 것인가 |
|---|---|---|
| `127.0.0.1:9222` | CloakBrowser 스텔스 Chromium, 헤디드, raw CDP | 자체 Playwright/Puppeteer 자동화·계측 |
| `127.0.0.1:9223` | insane-search 우회 파이프라인의 HTTP 서비스 | CLI·스크립트·다른 컨테이너 |
| `127.0.0.1:9224` | MCP 서버 (streamable HTTP, 도구 10종) | 에이전트 하네스 — **기본 경로** |

## 빠른 사용법

컨테이너를 띄웠으면(위 3줄) 바로 이렇게 쓴다. **대부분의 경우 1번이 정답이다.**

```bash
# 0) 살아 있는지 확인
curl -s http://127.0.0.1:9223/health          # {"ok": true, ...}

# 1) CLI — 가장 쉬운 경로. 내용만 필요하면 이것으로 끝난다
bin/insane-fetch https://example.com
bin/insane-fetch https://example.com -s h1    # -s 셀렉터가 보이면 성공으로 친다

# 2) HTTP API — 스크립트·다른 컨테이너에서
curl -s "http://127.0.0.1:9223/fetch?url=https://example.com&selector=h1"

# 3) MCP — 에이전트 하네스. 커맨드가 아니라 도구로 붙는다 (§4)
#    cloak_fetch · cloak_goto/click/type/scroll · cloak_text/shot · 세션 3종
```

셀렉터(`-s`/`&selector=`)를 주는 걸 권한다. 그게 있어야 파이프라인이 "제대로 된 내용을
받았는지"를 판정하고, 실패 시 다음 단계로 에스컬레이션한다.

### 에이전트에게 시킬 때 (Claude Code·opencode 등)

에이전트는 기본적으로 **`:9222` 에 직접 붙으려 한다.** 그 경로는 warmup·재시도·검증이
빠져 있어 WAF 에 막힌다 — 실제로 그렇게 막힌 사례가 있다(§3 경고 참조).

**MCP 를 읽는 하네스라면 아무것도 할 필요가 없다** — 저장소에 `.mcp.json` 이 들어 있어
`git clone` + `docker compose up -d` 만으로 `cloak` 서버(`:9224`)가 붙고, 각 도구 설명이
"raw CDP 로 직접 navigate 하지 말 것" 규칙을 직접 싣는다([§4 MCP](#4-mcp--에이전트-하네스에서-바로-쓰기)).

MCP 를 안 쓰는 하네스·스크립트라면 아래를 프로젝트 `CLAUDE.md`/`AGENTS.md` 에 복붙해 둔다:

```markdown
## 브라우저·웹 접근 규칙

웹 페이지 내용이 필요하면 **`127.0.0.1:9223` 우회 API 를 최우선으로** 쓸 것:
  curl -s "http://127.0.0.1:9223/fetch?url=<URL>&selector=<CSS>"
또는 CLI: `bin/insane-fetch <URL> -s <CSS>`

**`127.0.0.1:9222` raw CDP 로 직접 navigate 하지 말 것** — warmup hop·재시도·
셀렉터 검증·인간형 입력이 빠져 안티봇(Akamai·Cloudflare)에 차단된다.
raw CDP 는 폼 조작·다단계 흐름·디버깅처럼 **직접 상호작용이 필요할 때만** 쓰고,
그때도 `cloakbrowser.human.patch_browser()` 를 반드시 함께 건다.

로그인 벽·페이월은 뚫지 말 것 — "authentication required" 로 보고하고 멈춘다.
```

브라우저를 **직접 조작**해야 하는 에이전트는 `:9224` 의 `cloak_goto`·`cloak_click` 계열을 쓴다.
성능 계측·네트워크 심층 디버깅이 목적이면 chrome-devtools-mcp 를 `:9222` 에 물린다
([§4 MCP](#4-mcp--에이전트-하네스에서-바로-쓰기)).

## 구성

```
  에이전트 하네스                    bin/insane-fetch · 스크립트
        │                                    │
        │ MCP over HTTP                      │
        ▼                                    │
  :9224  MCP 서버 (mcp_server.py)            │
        │   ├─ Host/Origin 가드 · 세션 수 상한 · 유휴 회수 (전송 계층)
        │   ├─ 세션 프로필은 서버가 파생한다 — 클라이언트가 못 고른다
        ▼                                    ▼
  :9223  우회 fetch API (server.py)  ◀────────┘
        │   ├─ SSRF 가드 1차 — 사설·loopback·link-local·메타데이터 대상을 403 으로 거부
        ▼
  cloak_executor  +  cdp_bridge (임포트 시점 몽키패치)
        │   ├─ SSRF 가드 2차 — 브라우저 경로가 가드를 건너뛰지 못하게 한 번 더
        ▼
  :9222  raw CDP — 스텔스 Chromium, 헤디드, 컨테이너 자체 Xvfb
        ▲       └─ MCP 세션 브라우저는 SSRF 가드 SOCKS5 프록시(ssrf_proxy.py) 뒤에 선다
        └── Playwright · Puppeteer · chrome-devtools MCP 는 여기에 직접 붙는다
```

가드가 **두 겹인 이유**는 아래 [보안](#보안--무엇이든-바꾸기-전에-읽을-것) 절에 있다. 둘 다 유지해야 한다.

`:9222` 에 붙은 브라우저가 실제로 무엇으로 보이는지 — 이 저장소의 컨테이너에서 직접 측정한 값이다:

![스텔스 지문 실측](docs/images/stealth-check.png)

호스트는 GPU 없는 리눅스 서버다. Win32·RTX 4090·Direct3D11 은 전부 위장값이며,
`navigator.webdriver` 는 false, `cdc_`·selenium 흔적은 0개다.

## 설치

**사전 준비**: Docker (Compose v2 포함) · git. 리눅스 호스트 기준이며 GPU·X 디스플레이·
per-user Chrome 설치는 필요 없다 — 그게 이 컨테이너의 존재 이유다.

### 단독으로 쓰는 경우

```bash
git clone https://github.com/fartypie-d/insane-cloak.git
cd insane-cloak

bash insane-api/vendor/sync-vendor.sh    # 업스트림 MIT 엔진을 핀 커밋에서 가져온다 (빌드 전 1회)
docker compose up -d
docker compose ps                        # 최초 기동은 Chromium(~200MB) 다운로드로 몇 분 걸린다
```

> **모든 명령은 저장소 루트에서 실행한다.** `sync-vendor.sh` 가
> `No such file or directory` 로 실패하면 대개 `cd insane-cloak` 을 빼먹은 것이다.
> `pwd` 로 확인하고, `ls insane-api/vendor/` 에 `sync-vendor.sh` 가 보이면 맞는 위치다.

### 서브모듈로 쓰는 경우

[dev-orchestrate-kit](https://github.com/fartypie-d/dev-orchestrate-kit) 등 상위 저장소에서
`containers/browser` 로 참조할 때:

```bash
git submodule update --init containers/browser
cd containers/browser

bash insane-api/vendor/sync-vendor.sh
docker compose up -d
```

`insane-fetch` CLI 를 PATH 에 두려면 (선택):

```bash
sudo ln -sf "$PWD/bin/insane-fetch" /usr/local/bin/insane-fetch
```

> `vendor/engine/` 은 커밋에 포함하지 않는다 — `sync-vendor.sh` 가 업스트림
> [insane-search](https://github.com/fivetaku/insane-search)(MIT)의 핀 고정 커밋
> (`insane-api/vendor/UPSTREAM_COMMIT.txt`)에서 가져온다. 출처가 명확하고 업스트림
> 갱신이 한 줄로 끝난다. **빌드 전에 반드시 한 번 실행할 것** — 빼먹으면 빌드는 성공하고
> 런타임에 ImportError 로 죽는다.

### compose project 명은 고정돼 있다

`docker-compose.yml` 최상위에 `name: chrome-cdp` 가 박혀 있다. compose 는 기본적으로
**디렉터리명**으로 project 를 정하는데, 그러면 이 저장소에서 올릴 때와 서브모듈
(`containers/browser`)로 올릴 때 project 명이 갈리고 **볼륨도 갈려서** Chromium(~200MB)을
매번 다시 받는다. 이 선언을 지우지 말 것.

## 화면 보기 (선택 — noVNC 오버레이)

Chrome 이 헤디드로 돌지만 평소엔 화면이 필요 없다(CDP 로 제어). 디버깅·수동 로그인·
CAPTCHA 확인이 필요하면 noVNC 오버레이로 실제 화면을 브라우저에서 볼 수 있다:

```bash
docker compose -f docker-compose.yml -f docker-compose.novnc.yml up -d
# http://127.0.0.1:6080/vnc.html  (원격 서버면 SSH 포트포워딩)
```

noVNC 포트도 127.0.0.1 전용이다 — 화면에 로그인 세션이 그대로 보이므로 LAN 에 열지 말 것.
기본은 뷰어 전용이며, 수동 제어가 필요하면 `novnc/start-novnc.sh` 의 `x11vnc` 에서
`-viewonly` 를 빼면 된다.

## 보안 — 무엇이든 바꾸기 전에 읽을 것

**CDP 는 인증이 없다.** 포트 9222 에 닿을 수 있는 사람은 로컬 파일을 읽고, 임의
JavaScript 를 실행하고, 이 호스트를 경유해 요청을 보낼 수 있다. 그래서 세 포트 모두
`127.0.0.1` 에만 게시한다. 이 바인딩을 `0.0.0.0` 으로 바꾸거나 tailnet·터널 뒤에 두지
말 것 — 공용 개발 서버가 원격 코드 실행 대상이 된다.

**`:9224` MCP 도 무인증이다** — `:9222`·`:9223` 과 같은 등급으로 다룬다. 전송 계층에
DNS 리바인딩·Origin 가드(위조 `Host` 는 `421`, 위조 `Origin` 은 `403`, **세션이 만들어지기
전에** 거부한다)와 세션 수 상한(초과 시 `503` + `Retry-After`)·유휴 회수가 걸려 있지만,
그것은 가용성 방어이지 인증이 아니다. 세션 브라우저 프로필은 **서버가 파생한다** — 클라이언트가
지정할 수 있으면 무인증 포트에서 타인 세션 탈취가 되기 때문이다. 세션 Chrome 의 트래픽은
SSRF 가드 SOCKS5 프록시(`ssrf_proxy.py`)를 지난다. 브라우저는 루프백을 프록시 우회하므로
`--proxy-bypass-list=<-loopback>` 이 함께 걸려 있다 — **그 인자를 지우면 가드가 뚫린다.**

`insane-api` 는 private·loopback·link-local·클라우드 메타데이터 대상을
`403 blocked target` 으로 거부하며, 이는 의도적으로 요청 파라미터로 노출하지 **않는다**.

`vendor/` 재동기화 시 주의: 업스트림은 SSRF 가드를 curl 트랜스포트(`transport.py`)
안에서만 강제한다. 브라우저 실행기는 넘겨받은 URL 을 그대로 navigate 한다 — 실측:
`169.254.169.254` 요청이 빈 본문을 반환했지만 실제 Chrome 창은 이미 그 주소로 열려
있었다. 그래서 검사를 API 경계(`server.py`)에 두고, `cloak_executor.py` 에 두 번째를
둔다. **그 코드를 건드리면 둘 다 유지할 것** — `insane-api/tests/test_ssrf_guard.py` 가
둘을 각각 회귀 감지한다(아래 [테스트](#테스트) 참조).

가져온 페이지 콘텐츠는 공격자가 제어할 수 있다. LLM 에 넣을 때는 `--wrap` / `"wrap": true`
를 쓰면 엔진의 신뢰불가-콘텐츠 봉투와 `prompt_injection_risk` 판정을 함께 받는다.

## 1. `insane-fetch` — 쉬운 경로

```bash
insane-fetch https://example.com/article -s 'article'      # 콘텐츠를 stdout 으로
insane-fetch https://spa.example/page -s '.content' --trace # + 시도 로그를 stderr 로
insane-fetch https://example.com --json | jq .verdict
insane-fetch https://example.com -s h1 --wrap              # LLM-안전 봉투
```

`--selector` 를 넘겨라. 엔진이 실제 페이지와 챌린지 페이지를 구분하는 방법이다 — 없으면
WAF 인터스티셜이 성공으로 보고될 수 있다.

종료 코드: `0` 성공, `1` 모든 경로 실패, `2` 사용법/트랜스포트 오류.

## 2. HTTP API — 스크립트·에이전트용

```bash
curl -s 'http://127.0.0.1:9223/fetch?url=https://example.com&selector=h1' | jq .

curl -s -X POST http://127.0.0.1:9223/fetch \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com","selectors":["h1"],"device":"mobile"}' | jq .
```

`GET /usage` 가 모든 필드를 나열한다. `GET /health` 는 liveness 프로브다.

응답: `ok`, `verdict`(`strong_ok` | `weak_ok` | `challenge` | ...), `content`,
`final_url`, `trace[]`(각 시도의 실행기·판정), `summary`, `prompt_injection_risk` 등.

다른 컨테이너에서는 네트워크에 합류해 서비스 이름으로 부른다:

```bash
docker network connect chrome-cdp_default <your-container>
# 이후: http://chrome-cdp:9223/fetch  (http://insane-api:9223 도 별칭으로 해석된다)
```

## 3. Raw CDP — 자체 자동화

> **먼저 읽을 것 — 이 경로는 기본값이 아니다.** 페이지 *내용*이 필요할 뿐이라면
> [§1 `insane-fetch`](#1-insane-fetch--쉬운-경로) 나 [§2 HTTP API](#2-http-api--스크립트에이전트용) 를 쓸 것.
> raw CDP 로 직접 `goto()` 하면 warmup hop·재시도·셀렉터 검증·인간형 입력이 **전부 빠진다**.
> 브라우저 지문은 스텔스인데 **행동이 스텔스가 아니게** 되어, 실측상 그대로 WAF 에 막혔다
> (2026-08 쿠팡 접근 시 Akamai 차단 — 지문 위장은 정상 적용된 상태였다).
> 이 절은 **직접 상호작용이 필요한 경우**(폼 조작·다단계 흐름·디버깅)를 위한 것이다.

어떤 Playwright/Puppeteer 클라이언트든 공용 브라우저를 구동할 수 있다.
**스텔스 지문은 서버 쪽(컨테이너 안 CloakBrowser Chromium)에 이미 적용돼 있으므로
연결에 특별한 import 가 필요 없다.** 다만 **인간형 입력은 클라이언트측 패치**라,
클릭·타이핑을 할 거면 `patch_browser` 를 함께 걸어야 한다:

```python
from playwright.sync_api import sync_playwright
from cloakbrowser.human import resolve_config, patch_browser

with sync_playwright() as pw:
    # 지문·UA·webdriver 위장은 이 브라우저에 이미 걸려 있다 (서버측)
    browser = pw.chromium.connect_over_cdp("http://127.0.0.1:9222?fingerprint=123")

    # 인간형 입력은 클라이언트측 패치 — launch(humanize=True) 가 내부에서 하는 일
    patch_browser(browser, resolve_config("default", None))

    page = browser.contexts[0].new_page()
    page.goto("https://example.com")
    page.click("a")      # 이제 곡선 mousemove·isTrusted:true 를 탄다
```

`cloakbrowser` 는 컨테이너 이미지 안에 있다. 호스트에서 이 코드를 돌리려면
`pip install cloakbrowser` 가 필요하고, 그게 싫으면 §1·§2 를 쓰면 된다
(호스트에 런타임 의존성을 두지 않는 것이 이 프로젝트의 기본 방침이다).

`cloakserve` 는 fingerprint 로 멀티플렉싱한다: `http://127.0.0.1:9222?fingerprint=123`
은 다른 호출자와 격리된 브라우저 정체성을 준다. `&timezone=`·`&locale=` 도 받는다.

### 세션은 fingerprint seed 단위로 유지된다

각 seed 는 전용 Chrome 프로세스와 `--user-data-dir` 을 받고 그 프로세스가 연결 간에
**재사용**된다. 실측: 한 seed 로 쿠키·localStorage 를 쓰고 끊었다가 같은 seed 로
재접속하면 둘 다 남아 있다. 다른 seed 로 붙으면 둘 다 없다. 즉 seed 아래의 로그인은
접속을 끊어도 살아남는다.

수명 한계는 `CLOAKSERVE_IDLE_TIMEOUT`(`docker-compose.yml` 에서 1800초). seed 가 그만큼
유휴이면 Chrome 이 회수되고 프로필 디렉터리가 **삭제**된다 — 세션이 사라진다. 컨테이너
재시작 때도 사라진다. 더 오래 유지해야 하면 쿠키를 밖으로 내보내 `context.add_cookies()`
로 복원할 것. (초 단위 숫자만 유효하다 — `"30m"` 표기는 파싱 실패로 기동 자체가 안 된다.)

기본값(`0`, 비활성)이 더 나쁘다: 아무것도 회수되지 않는다. 실측: 2주 가동에 Chrome
프로세스 86개·8.4GB.

### 인간형 상호작용이 왜 별도 패치인가

**스텔스에는 두 층이 있고, 사는 곳이 다르다:**

| 층 | 어디에 있나 | 어떻게 얻나 |
|---|---|---|
| 지문 위장 (UA·WebGL·`navigator.webdriver`) | **서버측** — 컨테이너 안 Chromium | 그냥 `:9222` 에 붙으면 적용돼 있다 |
| 인간형 입력 (곡선 mousemove·타이핑 지터) | **클라이언트측** — Playwright 객체 패치 | `patch_browser()` 를 직접 걸어야 한다 |

그래서 위 예제가 `connect_over_cdp` 만으로 끝나지 않는다. 패치를 빠뜨리면 지문은 완벽한데
마우스가 순간이동하고 타이핑이 0ms 간격이 된다 — **이게 잡히는 지점이다.**

실측 (`patch_browser` 적용 후): 클릭 1회에 곡선 경로를 따르는 mousemove 285개,
정중앙 아닌 착지, `isTrusted: true`, 타이핑 간격 63–142ms.
비동기 API 를 쓴다면 `patch_browser_async` 가 같은 값을 낸다 (실측 mousemove 394개).

### 컨테이너 안에서 `cloakserve` 를 직접 실행하지 말 것

`--help` 가 없어 어떤 호출이든 두 번째 서버를 띄우려다 바인딩 실패하고
`All Chrome processes terminated` 를 남기며 죽는다. `/usr/local/bin/cloakserve` 소스를 읽을 것.

## 4. MCP — 에이전트 하네스에서 바로 쓰기

MCP 는 **두 갈래**다. 기본은 이 컨테이너가 직접 서빙하는 `cloak`(`:9224`)이고,
성능·네트워크 심층 디버깅이 필요할 때만 chrome-devtools-mcp 를 `:9222` 에 추가로 물린다.

### 4-1. `cloak` (`:9224`) — 기본. 설정할 것이 없다

저장소 루트의 `.mcp.json` 이 **커밋되어 있다.** `git clone` + `docker compose up -d` 만 하면
MCP 를 읽는 하네스(Claude Code 등)가 세션 시작 시 자동으로 붙는다 — node·npx·`claude mcp add`
가 전부 불필요하다. 컨테이너가 HTTP 로 직접 서빙하기 때문이다.

```json
{
  "mcpServers": {
    "cloak": { "type": "http", "url": "http://127.0.0.1:9224/mcp" }
  }
}
```

도구는 10종이다:

| 도구 | 용도 |
|---|---|
| `cloak_fetch` | **페이지 내용을 가져올 때 최우선.** 에스컬레이션 파이프라인을 그대로 탄다 |
| `cloak_session_new` · `cloak_session_end` · `cloak_sessions` | 다단계 흐름용 브라우저 세션 수명 관리 |
| `cloak_goto` · `cloak_click` · `cloak_type` · `cloak_scroll` | 인간형 입력이 걸린 페이지 조작 |
| `cloak_text` · `cloak_shot` | 현재 페이지에서 텍스트·스크린샷 추출 |

각 도구 설명이 **언제 쓰지 말아야 하는지까지** 싣는다 — 모델이 `:9222` raw CDP 로 새지 않도록
라우팅 규칙을 도구 자체에 박아 뒀다. 세션 프로필은 **서버가 파생한다**(클라이언트가 고를 수
없다) — 무인증 포트에서 프로필을 지정할 수 있으면 타인 세션 탈취가 되기 때문이다.

```bash
# 스모크 — 붙었는지 확인
curl -s -X POST http://127.0.0.1:9224/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
```

`:9224` 도 **무인증**이다. `:9222`·`:9223` 과 같은 등급으로 다루고 `127.0.0.1` 바인딩을 유지할 것.
전송 계층에는 Host/Origin 가드(DNS 리바인딩 방어)·세션 수 상한·유휴 회수가 걸려 있다.

### 4-2. chrome-devtools-mcp (`:9222`) — 계측·디버깅용 선택지

[chrome-devtools-mcp](https://github.com/ChromeDevTools/chrome-devtools-mcp) 를 이 컨테이너의
CDP 에 물리면 성능 트레이스·네트워크 로그·콘솔 같은 **심층 디버깅** 표면이 열린다.
node·npx 가 필요하므로 커밋된 `.mcp.json` 에는 넣지 않았다 — 쓰려면 직접 추가한다:

```bash
claude mcp add --scope local chrome-devtools -- \
  npx -y chrome-devtools-mcp@latest --browserUrl http://127.0.0.1:9222
```

`--browserUrl` 로 **이미 도는 스텔스 Chromium 에 붙는다** — MCP 서버가 자기 브라우저를 새로
띄우지 않으므로 지문·로그인 세션이 그대로 유지되고, 헤드리스 서버에 별도 Chrome 을 설치할
필요도 없다. 이후 에이전트는 페이지 열기·클릭·폼 입력·스크립트 실행·스크린샷·네트워크 로그·
성능 트레이스·콘솔 확인을 그대로 쓴다.

호출자별로 브라우저 정체성을 격리하려면 fingerprint 를 붙인다:

```
--browserUrl http://127.0.0.1:9222?fingerprint=agent1
```

> 위 [스텔스 지문 실측](#구성) 이미지도 이 경로로 측정·촬영한 것이다 — MCP 로 페이지를 열고,
> `navigator`·WebGL 값을 읽고, 스크린샷을 받았다.

MCP 서버는 원격 브라우저에 붙을 뿐 인증을 더해주지 않는다. `9222` 는 여전히 무인증이므로
`127.0.0.1` 바인딩을 유지할 것 (위 [보안](#보안--무엇이든-바꾸기-전에-읽을-것) 참조).

## 동작 원리

`insane-api` 는 업스트림의 에스컬레이션 파이프라인을 무수정으로 돌린다. 위에서부터
싼 경로를 시도하고, `--selector` 매칭에 실패하면 다음 단계로 내려간다:

```
Phase 0   플랫폼별 공개 엔드포인트 (yt-dlp, 공식 API)
Phase 1   경량 프로브 — RSS / AMP / mobile / JSON 변형
Phase 2   curl_cffi TLS 위장 (실제 브라우저의 JA3 지문)
Phase 3   실제 헤디드 브라우저  ← 이 컨테이너의 cloakserve 로 CDP 라우팅
```

각 단계는 `verdict` 와 `trace[]` 를 남긴다 — 어느 실행기가 무엇을 반환했는지 전부 보인다.

Phase 3 만 브라우저 비용이 든다. 대부분은 그 전에 끝난다.

**trace 의 `playwright_real_chrome` 는 평범한 Chrome 이 아니다.** 업스트림 실행기
*이름*이며 vendored 엔진이 이 문자열로 분기하므로 그대로 둔다. 실제로는
`cloak_executor.run_via_cdp` 가 스텔스 Chromium 에 붙는다 — 실측: `navigator.webdriver`
false, 리눅스 호스트에 윈도우 UA·D3D11 GPU 위장, `cdc_` 흔적 없음.

로그인 벽·페이월에서는 멈추고 "authentication required" 를 보고한다 — 인증을 뚫으려
시도하지 않는다.

## 테스트

SSRF 이중 가드·MCP 프로토콜·전송 계층 상한·스텔스 회귀 등 **126건**이 들어 있다.
런타임 의존성이 이미지에만 있으므로 **컨테이너 이미지 안에서** 돌린다. 일부 테스트가
`docker-compose.yml`·`Dockerfile`·`start-both.sh` 를 읽어 배선을 검증하므로
**저장소 루트를 통째로 마운트해야 한다:**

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

제외한 4개 파일은 **일회용 프로브 스택**(별도 CDP `:19222`, MCP `:19224`, UDP/TCP 리스너
`:19226`·`:19227`)을 요구한다. 라이브 컨테이너를 건드리지 않으려고 테스트가 의도적으로
`19xxx` 를 보게 돼 있다. 프로브가 없으면 그 19건은 **skip 이 아니라 fail 한다** — 조용한
거짓 초록보다 시끄러운 실패가 낫다는 선택이다. 프로브를 세웠다면 `PHASE2_CDP_URL`·
`MCP_PUBLIC_URL`·`UDP_PROBE_URL`·`TCP_PROBE_URL` 로 주소를 바꿔 끼우고 `--ignore` 를 뺀다.

> **주의 — 두 가지 거짓 신호가 있다.**
> - `docker exec chrome-cdp python3 -m pytest /srv/tests -q` 는 **21건이 실패한다.**
>   이미지 안에는 `Dockerfile`·`start-both.sh` 가 없어 배선 테스트가 `FileNotFoundError`
>   로 떨어지기 때문이다. 코드 결함이 아니라 **잘못된 실행 방법**이다.
> - 반대로 소스를 마운트하지 않고 이미지만으로 돌리면 **빌드 시점 사본**을 검사하게 되어,
>   저장소 코드를 고쳐도 통과하는 거짓 초록이 된다. `-v "$PWD:/repo:ro"` 를 빼지 말 것.

## 레이아웃

```
docker-compose.yml          단일 서비스 (세 포트), name: chrome-cdp 고정
docker-compose.novnc.yml    선택적 화면 뷰어 오버레이
.mcp.json                   cloak MCP 등록 — 클론하면 하네스가 자동으로 붙는다
bin/insane-fetch            CLI
novnc/                      noVNC 사이드카 (Dockerfile + start-novnc.sh)
insane-api/                 빌드 컨텍스트
  Dockerfile                베이스 이미지 + 엔진 의존성 + 세 역할
  requirements.txt          버전 핀 (전이 의존성 폐포까지 고정)
  start-both.sh             베이스 entrypoint 의 Xvfb 위에 cloakserve·:9223·:9224·
                            SSRF 프록시를 띄우고, 하나라도 죽으면 컨테이너를 내린다
  server.py                 stdlib HTTP 프런트엔드 (:9223, SSRF 가드 1차)
  cloak_executor.py         CDP 실행기 (SSRF 가드 2차, 업스트림 JS 템플릿과 같은 JSON 봉투)
  cdp_bridge.py             임포트 시점 몽키패치 — 엔진을 CDP 로 돌린다
  mcp_server.py             MCP 서버 (:9224) — 도구 10종, 전송 계층 가드
  session.py                MCP 브라우저 세션 레지스트리 (수명·상한·유휴 회수)
  ssrf_proxy.py             세션 Chrome 이 지나는 SSRF 가드 SOCKS5 프록시
  tests/                    pytest 126건 — SSRF·MCP·전송 상한·스텔스·WebRTC 회귀
  vendor/                   업스트림 MIT 엔진 (sync-vendor.sh 가 가져온다)
    LICENSE                 업스트림 MIT 라이선스
    UPSTREAM_COMMIT.txt     핀 고정 커밋
    sync-vendor.sh          핀 커밋에서 engine/ 을 가져온다
patches/                    insane-search 플러그인을 직접 쓰는 사람용 CDP 인식 Node 템플릿
```

## 감사의 글 (Acknowledgements)

이 컨테이너는 다음 오픈소스 위에 조합한 것이다:

| 프로젝트 | 역할 | 라이선스 |
|---|---|---|
| [insane-search](https://github.com/fivetaku/insane-search) | 우회 fetch 엔진 (`insane-api/vendor/` 에 vendored) | MIT |
| [CloakBrowser](https://github.com/CloakHQ/CloakBrowser) | 스텔스 Chromium 래퍼 (베이스 이미지) | MIT |
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) | `:9224` 서버 (`mcp==2.0.0`, streamable HTTP) | MIT |
| [noVNC](https://github.com/novnc/noVNC) | 선택적 화면 뷰어 오버레이 | MPL-2.0 |

고정된 Chromium v146 바이너리는 자유 재배포 빌드라 구독이 필요 없다.
업스트림 저작권·라이선스 고지는 vendored 트리(`insane-api/vendor/LICENSE`)에 그대로 보존된다.

## 라이선스

[MIT](./LICENSE)
