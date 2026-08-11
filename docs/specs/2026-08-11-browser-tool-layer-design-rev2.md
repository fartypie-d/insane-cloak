# 브라우저 툴 레이어 — 설계 개정판 (rev2)

- 날짜: 2026-08-11
- 상태: 설계 승인 대기 (사용자 검토용)
- 원본: dev-orchestrate-kit `docs/superpowers/specs/2026-08-10-browser-tool-layer-design.md` (rev1)
- 개정 사유: rev1 이후 **chrome-devtools-mcp attach** 방식(README 4절)이 들어와 Phase 1
  상호작용 표면의 상당 부분이 이미 커버됐다. 중복을 걷어내고 이 컨테이너에서만 할 수 있는
  차별 가치로 스코프를 좁힌다.

## rev1 → rev2 무엇이 바뀌었나

rev1은 `insane-api`(:9223)에 세션 보유 브라우저 제어 엔드포인트 전체(goto·click·type·scroll·
shot·pdf·eval·cookies…) + `bin/browser` CLI + 자체 stdio MCP 서버를 신설하는 큰 그림이었다.

그 사이 확정된 것: **chrome-devtools-mcp 를 `--browserUrl http://127.0.0.1:9222` 로 이 컨테이너의
CDP 에 붙이면**, MCP 지원 하네스(Claude Code·opencode)는 페이지 열기·클릭·폼 입력·스크립트 실행·
스크린샷·네트워크 로그·성능 트레이스·콘솔 확인을 **이미 그대로 쓴다** (README "4. MCP" 절, 서브모듈
포인터 2f99245 로 키트에 반영 완료).

따라서 rev1 Phase 1 의 상호작용/캡처/내비게이션 표면 대부분은 **재구현하면 중복**이다.
남는 진짜 차별 가치는 넷뿐이다:

| # | 차별 가치 | chrome-devtools-mcp 로 안 되는 이유 |
|---|---|---|
| A | **humanize** (인간형 클릭·타이핑) | chrome-devtools-mcp 는 순수 CDP 입력 — 곡선 mousemove·타이핑 지터·`isTrusted` 인간화가 없다. CloakBrowser 클라이언트측 패치(`patch_browser`)가 이 컨테이너만의 자산이다. |
| B | **세션·쿠키 지속 API** | MCP 는 단일 브라우저에 붙을 뿐 seed 프로필별 세션 수명·쿠키 export/import 를 관리하지 않는다. |
| C | **비-MCP 하네스용 bash CLI** | codex·hermes·openclaw 는 MCP 네이티브 표면이 없다 — bash `browser <verb>` 만이 보편 경로. |
| D | **Phase 0: 베이스 이미지 0.4.13 → 0.5.6** | MCP 와 무관한 컨테이너 위생. rev1 에서도 선행 과제. |

## 확정 유지 (rev1에서 계승)

- **HTTP 코어 + 얇은 래퍼**: 기존 `insane-api`(:9223, Python 3.12 stdlib HTTP)를 단일 소스로 삼고
  CLI 는 그 위 curl 래퍼. **MCP 서버 자체 구현은 rev2에서 제외** — chrome-devtools-mcp 로 충분.
- **저장소 2곳**: 툴 레이어(HTTP·CLI)는 insane-cloak, 스킬·온보딩 등록은 키트.
- **안전 경계**: :9222/:9223 은 127.0.0.1 전용·무인증 — 0.0.0.0·tailnet·터널 노출 금지, 원격은 SSH
  포워딩만. SSRF 이중 가드 유지(요청 파라미터로 끌 수 없음). 로그인/페이월 우회 시도 금지.

## 아키텍처 (rev2)

```
MCP 지원 하네스 (claude·opencode)          비-MCP 하네스 (codex·hermes·openclaw)
   │  chrome-devtools-mcp (attach)           │  bash: browser <verb> …
   │  → :9222 CDP 직접                        ▼
   │                                    browser CLI (curl 래퍼)
   │                                         │  HTTP 127.0.0.1:9223
   │                                         ▼
   │                              insane-api / server.py
   │                              ├── 기존: /fetch · /health (원샷 스텔스 fetch)
   │                              └── 신규: 세션·humanize·쿠키 제어 (A·B)
   ▼                                         │  CDP 127.0.0.1:9222
   └─────────────────────────────────────────┤
                                             ▼
                              cloakserve — 스텔스 Chromium (fingerprint seed별 프로세스)
```

핵심: **chrome-devtools-mcp 와 insane-api 세션 제어는 같은 :9222 Chromium 을 공유한다.**
MCP 는 범용 상호작용(무료로 얻음), insane-api 는 humanize·세션 수명·쿠키 등 MCP 가 못 하는 것만.

## Phase 0 — 베이스 이미지 0.4.13 → 0.5.6 + 재검증 (rev1과 동일, 선행 필수)

`Dockerfile:13 FROM cloakhq/cloakbrowser:0.4.13` → `0.5.6`. 아래를 **실측 재검증**하고 결과를
README/주석에 반영한다 (깨지면 코드/주석 갱신 또는 핀 되돌림 — 되돌림도 정상 결과):

- [ ] 이미지 빌드·기동, `/json/version`·`/health` 헬스.
- [ ] CDP: 연결당 새 Chrome 프로세스, `?fingerprint=` seed 재사용·프로필 지속·idle 회수.
- [ ] humanize preset(`default`/`careful`)·`human_config` 파라미터 유효성 (Phase 1-A 전제).
- [ ] 스텔스 회귀: `navigator.webdriver`·`cdc_` 흔적·UA/GPU 위장·JA3 (기존 실측 기준 대비).
- [ ] 엔진 파이프라인 회귀: `insane-fetch` verdict 5종이 0.4.13 과 동등.
- [ ] **chrome-devtools-mcp attach 회귀**: 0.5.6 에서도 `--browserUrl :9222` 로 붙어 페이지 열기·
      스크린샷이 되는지 (README 4절 사용법이 유지되는지).

## Phase 1 — insane-api 세션·humanize·쿠키 제어 (차별 가치 A·B만)

기존 `/fetch` 는 요청당 엔진을 돌리는 무상태 경로다. seed page 를 요청 간 유지하려면 서버에
**전용 Playwright 드라이버**(스레드 또는 asyncio 루프 + 명령 큐)가 필요하다 — stdlib HTTP 서버가
요청을 이 드라이버에 위임하고 결과만 반환한다. **이 경계가 최대 구현 리스크**이므로 구현 초기에
스파이크로 스레드+큐 vs asyncio 단일 루프를 결정한다.

| 그룹 | HTTP | CLI (예) | 비고 |
|---|---|---|---|
| 세션 (B) | `POST /session` → `{sid}` | `browser new --fp N --timezone TZ --locale L --proxy URL` | cloakserve 쿼리파라미터 전달 |
| | `DELETE /session/<sid>` · `GET /sessions` | `browser end <sid>` · `browser list` | idle 리퍼가 유휴 세션 회수 |
| humanize (A) | `POST /session/<sid>/click` `…/type` `…/scroll` (`human` 필드) | `browser click\|type\|scroll <sid> <sel> [--human]` | `patch_browser`+preset. **A가 rev2의 핵심** |
| 쿠키 (B) | `GET/POST /session/<sid>/cookies` | `browser cookies <sid> [--export f\|--import f]` | seed 프로필 재사용·세션 밖 지속 |
| 기존 유지 | `/fetch` · `/health` 변경 없음 | `insane-fetch <url> -s <sel>` | 원샷 스텔스 fetch |

> **범용 상호작용(goto·fill·press·eval·shot·pdf·text/html 추출·console·network)은 rev2에서
> 재구현하지 않는다** — chrome-devtools-mcp 로 쓴다. insane-api 세션 위에서 그것들이 필요하면
> MCP 를 같은 :9222 에 붙이거나, 정말 CLI 로 필요한 최소 verb 만 후속(Phase 2)에서 추가한다.

- **humanize:** `--human` = 서버가 `patch_browser`/preset 적용. 기본 비활성(속도), 옵트인.
  실측 기준선: 클릭 1회 곡선 mousemove ~285개·비중앙 착지·`isTrusted:true`·타이핑 63–142ms.
- **출력 규약:** 기본 JSON(`{ok, sid, …}`), `--json`/plain 선택. 종료코드 `insane-fetch` 계승
  (0 성공 / 1 실패 / 2 사용오류).
- **CLI 접근점:** `BROWSER_API`(기본 `http://127.0.0.1:9223`) 로 원격/타 컨테이너 지정.
- **세션 누수 방지:** 리퍼 상한·최대 세션 수 필수 (기존 실측 교훈: idle_timeout=0 방치 시 2주
  86프로세스·8.4GB). `CLOAKSERVE_IDLE_TIMEOUT` 과 정렬.

## Phase 2 — 선택 (후속)

- 정말 필요한 최소 CLI verb (`browser goto\|shot\|text`) — MCP 없는 하네스가 humanize 없이도
  기본 흐름을 bash 로 완주해야 할 때만. MCP 로 대체되면 만들지 않는다.
- `browser wait <sid> <sel>` 명시 대기, 확장 로딩, proxy 프로파일.

## 키트 쪽 후속 (별도 소형 페이즈 — 이 저장소 아님)

Phase 1 완료 후 dev-orchestrate-kit 에서:
- `core/browser/BROWSER-TOOLS.md`(단일 소스) + 하네스별 스킬 어댑터(claude skill·codex prompt) +
  `core/onboard/ONBOARD-PROCEDURE.md` 등록 한 줄 + 서브모듈 포인터 범프.
- 단일 소스는 **두 경로를 모두 안내**: MCP 하네스 → chrome-devtools-mcp attach(README 4절 재사용),
  비-MCP 하네스 → `browser` CLI. humanize 가 필요하면 어느 쪽이든 insane-api 세션 경로.

## 저장소별 변경 목록 (insane-cloak)

- `insane-api/Dockerfile`: 베이스 `0.5.6` (Phase 0).
- `insane-api/server.py`: 세션·humanize·쿠키 엔드포인트 (+ Playwright 드라이버 스레드/루프).
- `insane-api/session.py`(신규): 세션 레지스트리·idle 리퍼.
- `bin/browser`(신규): CLI 래퍼 (curl → :9223).
- `README.md`: 세션·humanize·쿠키 절 추가. chrome-devtools-mcp 절(4)은 유지 — 역할 분담 명시
  ("범용 상호작용은 MCP, humanize·세션은 insane-api").
- Phase 0 재검증 결과를 README/주석에 반영.
- `insane-api/tests/`: 세션 수명·humanize 적용·쿠키 왕복·SSRF 가드 유지 회귀.

## 검증 계획

- **컨테이너 (검수는 컨테이너 안 pytest):** `docker exec chrome-cdp python3 -m pytest /srv/tests -q`
  + 재빌드 없는 볼륨 마운트 테스트(CLAUDE.md 검증 절). Phase 0 체크리스트 + 세션 스모크
  (new→click --human→cookies export/import→end, idle 회수) + 스텔스 회귀(webdriver/cdc_/JA3).
- **CLI:** 종료코드·JSON 스키마 단위 테스트(모의 HTTP).
- **하네스 실사용:** claude(MCP attach + browser CLI)·codex(browser CLI) 각 1회 humanize 로그인 폼 흐름.

## 리스크 · 오픈 이슈

- **서버 동시성/드라이버 스레드**가 최대 난점 — Playwright sync API + stdlib HTTP 결합.
  구현 초기 스파이크로 스레드+큐 vs asyncio 단일 루프 결정.
- **0.5.6 동작 변화** — Phase 0 재검증에서 가정이 깨지면 코드 갱신 또는 핀 되돌림.
- **humanize 표면 최소화** — A 만으로 가치가 서는지, 아니면 세션 위 최소 verb 몇 개가 같이
  있어야 실용적인지 Phase 1 스파이크에서 확인 (Phase 2 승격 여부 판단).
- **vendor 무수정 원칙** — humanize/세션은 `cloak_executor`·`cdp_bridge` 계층에서만. `vendor/` 금지.

## 구현 경로

CLAUDE.md 상 소스 변경은 위임 대상이다. 이 문서는 설계 스펙까지다. 승인 후 `/orchestrate` 로
페이즈를 열어 **Phase 0(재검증) 를 첫 task 로**, 이어 Phase 1-A(humanize)·1-B(세션/쿠키)·CLI 로
분할한다. 키트 스킬 트랙은 Phase 1 완료 후 별도 소형 페이즈.
