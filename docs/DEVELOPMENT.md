# DVCmate 개발·운영 문서

> 사용자용 소개는 [README](../README.md)를 보세요. 이 문서는 저장소에서 작업하는 개발자와 AI 코딩 에이전트, 서버 운영자를 위한 참고 자료입니다.
>
> **현재 버전**: Web UI `v1.9.0` (`server/config.py:WEB_UI_VERSION`) · Go 로컬 에이전트 `v1.7.0` (`harness/main.go:agentVersion`)

---

## LLM / 개발자를 위한 빠른 컨텍스트 (AI Quick Reference)

이 저장소에서 작업하는 AI 코딩 에이전트 및 개발자는 아래 핵심 불변 규칙을 먼저 확인하세요.

| 항목 | 규칙 / 불변 조건 |
|---|---|
| **Zero External Build** | 프론트엔드(`web/static/`)는 순수 Vanilla HTML/CSS/JS(npm·번들러·CDN 0%). Go 에이전트(`harness/`)는 Go 표준 라이브러리만 사용(외부 모듈 0%). |
| **보안 / 민감정보 격리** | 사내 호스트명·IP·실제 NFS 경로·API 키·사내 큐/공정명은 **절대 코드/README에 하드코딩 금지** — 배포 환경의 `.env`에만 저장. |
| **컨텍스트 임계값** | `MAX_CONTEXT_TOKENS = 256000`, `AUTO_COMPACT_TOKENS = 200000` (`server/routers/chat.py`, `web/static/app.js`). |
| **로컬 경로 보안** | 모든 로컬 파일/명령 RPC는 `resolveSafePath` (`realpath` + Dangling Symlink 추적)로 Workspace 탈출 차단. |
| **멀티 세션 격리** | 프론트엔드는 전역 `sending` 대신 `state.sessionRuns` (`Map<sessionId, SessionRunState>`) 사용. `v1.6.0+` Go 에이전트는 요청별 `workspace_path`로 무락 병렬 실행, `v1.5.0`은 `relay.js` 뮤텍스로 자동 폴백. |
| **제품 범위** | DVCmate는 HSPICE · TEG · TCAD 세 Domain의 통합 워크벤치. 이 저장소(webh)는 HSPICE 전문 UI이자 통합 화면이며, TEGmate·TCADmate 전문 UI는 별도 프로젝트로 상단 링크 버튼(`.module-link-btn`, 현재 `disabled`)으로 연결 예정. 채팅 지침과 기본 하네스는 Domain에 맞게 붙임(SPICE 하네스는 HSPICE 요청이거나 Domain 미확정일 때만). |
| **스킬 Domain** | 값은 `hspice`·`teg`·`tcad`·`common` 4개(`server/db.py`의 `SKILL_DOMAINS`, 별칭은 `normalize_domain`). Hub 스킬은 DB `domain` 열(기본 `hspice`)과 frontmatter `domain:`에 저장. 서버 스킬은 frontmatter `domain:`, 없으면 `Default/`는 `common`, Tech 폴더는 `hspice`. 채팅·`/api/ext/find_skills`는 질문 키워드로 Domain을 추정(`server/skill_domains.py`)해 그 Domain과 `common` 스킬만 후보로 두며, Domain을 모르는(빈 값) 로컬 스킬은 거르지 않음. 키워드를 바꾸면 `tests/test_ext_api.py`의 `TestDomainDetection`도 함께 확인. |
| **스킬 사용 집계 · LLM 별점** | 요청 하나당 SQLite 한 줄 UPSERT 수준으로 유지. 사용 기록은 일별 합산 테이블에만 쓰고, LLM 별점은 본 대화가 아니라 턴이 끝난 뒤 브라우저가 한가할 때 따로 요청(샘플링·동시 실행 제한). 자세한 내용은 아래 [Skill 사용 집계와 LLM 별점](#skill-사용-집계와-llm-별점). |
| **버전 동기화 위치** | Web UI 버전 변경 시 `server/config.py`, `web/static/index.html`, `web/static/app.js`, `tests/test_server.py` 4곳을 함께 갱신. |

---

## 아키텍처 및 코드베이스 맵

```text
[사용자 로컬 (/user/<계정>)]                              [중앙 사내 서버]
  브라우저 (순수 HTML/CSS/JS, npm/CDN 0%)  ◀═HTTP/SSE═▶  FastAPI (Python 3.9+) + SQLite (WAL + FTS5)
            │ ws://127.0.0.1:<동적포트>                        │ 다중 모델 라우팅 + KNOX ID 커스텀 헤더
            ▼ (Origin + 1회성 토큰 + 25s 하트비트)              ▼
  Go 단일 바이너리 로컬 에이전트 (외부 모듈 0%)            사내 LLM 엔드포인트 (단일/다중)
            │ stdio (JSON-RPC 2.0, 사용자 OS 계정)
            ▼
  공용 NFS 로컬 MCP (예: hspice-mcp)
```

### 주요 파일 구조

```text
webh/
├── server/
│   ├── main.py                # FastAPI 앱, CSP 미들웨어, /api/health, /api/config, /install.sh, /bin/agent
│   ├── config.py              # .env 로더, WEB_UI_VERSION, 다중 LLM/MCP/Skill Hub/Hop 상한 설정
│   ├── chat_runs.py           # 사용자별 동시 백그라운드 LLM Run 관리 (F5 새로고침 SSE 재연결)
│   ├── llm.py                 # OpenAI 호환 SSE 스트리밍 클라이언트 (reasoning_content / tool_calls 지원)
│   ├── db.py                  # SQLite (WAL + FTS5) Skill Hub 스키마·마이그레이션, 사용 집계, LLM 별점·의견
│   ├── default_skills.py      # SERVER_SKILLS_DIR (skills/Default/ + Tech 카테고리) 동적 로더
│   ├── skill_domains.py       # 요청 Domain 추정(HSPICE/TEG/TCAD) · Domain 우선 스킬 거르기
│   ├── security.py            # 개인 경로·IP·시크릿 자동 마스킹, ZIP 폭탄/경로탈출 검증
│   ├── prompts/extract_skill.txt  # 대화 -> SKILL.md 추출 프롬프트 (skills/Default/skill-authoring 가이드를 덧붙여 사용)
│   └── routers/
│       ├── chat.py            # /api/chat/* (runs, stream, compact, context, btw, rate_skills), 서버/브라우저/로컬 툴 스키마
│       ├── ext.py             # /api/ext/* 외부 에이전트(opencode/Hermes)용: 지침 번들, 스킬 자동 선택, 서버 도구
│       └── skills.py          # /api/skills/* (CRUD, 버전, Co-Author, ZIP 업로드/다운로드, 좋아요, 사용 집계, 추출)
├── web/static/
│   ├── index.html             # 단일 페이지 UI 마크업 (좌측 Workspace 트리, 채팅, 우측 파일/Jobs, 모달)
│   ├── styles.css             # 14종 테마(순수 CSS) 및 컴포넌트 스타일
│   ├── relay.js               # HarnessRelay: 로컬 WS 릴레이, per-call workspace_path, cancelBucket, 이미지 로드
│   └── app.js                 # 메인 SPA 상태(state.sessionRuns), SSE 소비, 마크다운/플롯/CoT/Q&A/마일스톤 UI
├── harness/                   # Go 로컬 에이전트 (외부 의존성 0%)
│   ├── main.go                # WS/HTTP 루프백 서버, agentVersion="1.7.0", resolveCallWorkspace, desktop.notify, launcher.sh 동기화, 세션/AGENTS.md RPC
│   ├── tools.go               # read_file(스마트 구간/tail), grep_file, write_file, list_dir, run_cmd, open_gedit
│   ├── mcp.go                 # 로컬 stdio MCP 프로세스 풀 & JSON-RPC 2.0 브리지
│   ├── extmcp.go              # `agent mcp`(opencode/Hermes용 stdio MCP 서버) · `agent sync`(스킬·지침 파일 내보내기)
│   ├── skills.go              # ~/.agent-harness/skills 로컬 스킬 CRUD
│   ├── config.go              # ~/.agent-harness/config.json 개인 설정 동기화
│   ├── ws.go                  # 표준 라이브러리 기반 RFC 6455 WebSocket (wmu 동시 쓰기 보호)
│   ├── harness_test.go        # Go 단위 테스트
│   └── scripts/               # install.sh, launcher.sh
├── skills/Default/            # 서버 기본 제공 스킬 (large-log-triage.md, skill-authoring/ = Skill 작성 기준)
├── scripts/                   # run_server.sh, run_hspice_mcp.sh.example
├── tests/                     # 서버 통합(test_server), 외부 에이전트 API(test_ext_api), 에이전트 키, watchdog 테스트
└── run_server.csh             # csh/tcsh 환경 실행/백그라운드/중지 스크립트
```

---

## API 및 RPC 레퍼런스

### 중앙 서버 REST / SSE 엔드포인트

| 영역 | 메서드 & 경로 | 용도 |
|---|---|---|
| **시스템** | `GET /api/health`, `GET /api/config`, `GET /api/agent/version` | 헬스체크, UI/모델/MCP/버전 설정, 에이전트 버전 |
| **배포** | `GET /install.sh`, `GET /launcher.sh`, `GET /bin/agent` | 로컬 에이전트 1줄 설치 및 자동 업데이트 바이너리 |
| **채팅** | `POST /api/chat/runs`, `GET /api/chat/runs/{run_id}/events`, `POST /api/chat/runs/{run_id}/cancel` | 재연결 가능한 백그라운드 SSE 스트림 생성/구독/취소 |
| **채팅 보조** | `POST /api/chat/context`, `POST /api/chat/compact`, `POST /api/chat/btw` | 토큰 점유율 분석, 대화 요약 압축, 샛길 질문 |
| **스킬** | `GET/POST /api/skills`, `GET/PUT/DELETE /api/skills/{id}`, `POST /api/skills/{id}/like` | Skill Hub CRUD, Co-Authors, 좋아요. 목록은 `?domain=hspice\|teg\|tcad\|common` 으로 거를 수 있음 |
| **Domain** | `GET /api/skills/domains`, `GET /api/skills/categories?domain=` | Domain 4개와 스킬 수(고정 순서), Domain별 카테고리 |
| **사용 집계** | `POST /api/skills/{id}/use` (`{action, actor, channel}`), `GET /api/skills/{id}/usage?days=`, `GET /api/skills/usage/top?days=&action=&actor=` | 스킬별 사용 기록(일별 합산)과 기간별 Top. `usage` 응답에 LLM 별점(`llm_rating`)도 포함 |
| **LLM 별점** | `POST /api/chat/rate_skills` (`{skill_ids, messages, model, knox_id}`) | 턴이 끝난 뒤 브라우저가 보내는 평가 요청. 표본에 뽑히면 백그라운드에서 평가하고 즉시 응답 |
| **스킬 도구** | `GET /api/skills/defaults`, `POST /api/skills/extract`, `POST /api/skills/parse-md`, `POST /api/skills/parse-zip`, `GET /api/skills/{id}/download` | 서버 스킬 조회, 대화 Skill화, `.md`/`.zip` 파싱 및 다운로드 |
| **에이전트 키** | `POST /api/agent-key/issue`, `POST /api/agent-key/challenge`, `POST /api/agent-key/verify`, `POST /api/admin/agent-keys/reset` | OS 계정별 키(최대 10개). 키가 없으면 에이전트가 자기 홈 `~/.agent-harness/verify/`(711)에 서버가 준 일회용 이름의 파일을 만들고 경로를 알려 주면, 서버가 **파일 소유자 = whoami**와 내용을 확인하고 발급(관리자 불필요). 서버가 POSIX가 아니면 최초 사용자 신뢰(TOFU). 서버 계정이 사용자 홈을 지나갈 수 있어야(o+x) 함. 키가 있는 계정은 모든 `/api/*` 요청에 `X-Agent-Key` 필수 (`server/agent_keys.py`, `harness/agentkey.go`) |
| **외부 에이전트** | `GET /api/ext/bundle`, `POST /api/ext/find_skills`, `POST /api/ext/tool`, `GET /help/agents` (= `/api/help`) | opencode/Hermes용 지침·스킬 목록·자동 선택·서버 도구, 사용법 페이지. OS 계정(`X-Agent-User`)이 웹에서 KNOX ID를 1회 등록했어야 함 |

### Skill 사용 집계와 LLM 별점

**사용 집계** (`skill_use_daily`)
- 스킬·날짜·action·actor·channel 조합마다 한 행을 두고 UPSERT로 횟수만 올립니다. 400일 지난 행은 서버 시작 시 지웁니다.
- action: `install`(로컬 설치) · `read`(LLM이 `get_hub_skill`로 Hub 본문 읽기) · `load`(설치본을 실제로 적용). actor: `user` · `llm`. channel: `web` · `ext`(MCP).
- 설치본이 어느 Hub 스킬에서 왔는지는 브라우저 localStorage(`dvcmate_local_skill_hub_ids_v1`, slug → Hub id)에 기억합니다. 그 전에 설치한 스킬은 같은 slug의 Hub 스킬로 봅니다.
- `load`는 브라우저가 스킬·actor별 하루 1회만 보냅니다. `/use`는 사용자당 분당 60회로 제한합니다.
- 기존 `skills.use_count`(Hub의 "사용 N", 사용순 정렬)는 모든 action의 합계입니다.
- MCP에서는 Hub 조회·설치와 설치 원본이 확인된 로컬 본문 로드를 집계합니다. 로드는 MCP 프로세스별로 스킬당 하루 한 번만 보고합니다. 집계 실패는 설치·로드에 영향을 주지 않습니다.
- 서버 환경 변수 DVCMATE_DISABLED_DOMAINS에 제외할 도메인을 쉼표로 구분해 지정합니다(예: hspice,teg). 기본은 모두 활성화이며 공통 스킬은 유지합니다. 변경 후 서버와 MCP를 재시작하고 웹 화면을 새로 고칩니다. 이 설정은 스킬 탐색용이며 접근 권한을 대체하지 않습니다.

**LLM 별점 (1~5)**
- 본 대화에는 도구나 지침을 붙이지 않습니다. 턴이 끝나면 3초 뒤, 다른 채팅이 돌지 않고 브라우저가 한가할 때(`requestIdleCallback`) 그 턴에 쓴 Hub 스킬과 줄인 대화 기록을 `POST /api/chat/rate_skills`로 보냅니다. 새 요청이 실행 중이면 최대 1분 미루고, 그래도 바쁘면 버립니다.
- 대상 스킬: 설치본 `load_skill`(SKILL.md 본문), `get_hub_skill`, `install_hub_skill`, 사용자의 `/slug`.
- 서버는 먼저 표본을 뽑습니다. 평가가 `SKILL_RATING_WARMUP`건 미만이면 항상, 그 뒤로는 `SKILL_RATING_SAMPLE_RATE` 확률입니다. 뽑히지 않으면 LLM 호출 없이 끝납니다.
- 뽑히면 BackgroundTasks로 도구 없는 LLM 호출을 1번 합니다. 대화 기록은 8KB, 스킬 본문은 1.5KB로 줄이고, 결과는 JSON(`{"ratings":[{"skill_id","stars","reason","same_as"}]}`)으로 받습니다.
- 건너뛰는 경우: 서버 전체에서 평가가 `SKILL_RATING_MAX_CONCURRENCY`개 돌고 있을 때(대기하지 않음), 그 사용자의 최근 1분 LLM 호출이 RPM 한도의 절반 이상일 때, 사용자당 분당 10회를 넘을 때.
- 저장: 합계는 `skills.llm_rating_count/sum`, 분포는 `skill_llm_rating_hist`, 의견은 `skill_llm_rating_notes`에 둡니다.
- 의견은 스킬당 서로 다른 것 20개만 남기고, 같은 의견이 다시 나오면 `count`를 올립니다. 같은 의견으로 보는 경우는 평가 LLM이 기존 의견 번호를 `same_as`로 지목했을 때, 또는 글자 bigram 유사도 0.55 이상이면서 별점 평균 차이가 1 이하일 때입니다. 20개를 넘으면 가장 적게 나온 의견부터 지웁니다.
- 화면: Hub 카드의 ★ 배지(마우스를 올리면 "LLM이 남긴 별점" 안내), 미리보기의 점수 분포와 많이 나온 순 의견 Top 3. 평가가 5건 이상이면 추천 순위에 조금 반영합니다.

- **SSE 이벤트 종류** (`/api/chat/runs/{run_id}/events`): `status`, `reasoning`, `delta`, `step_end`, `usage`, `server_tool_result`, `tool_calls`, `done`, `error`.

### Go 로컬 에이전트 WebSocket JSON-RPC (`ws://127.0.0.1:<port>/ws`)

| 메서드 | 주요 파라미터 | 비고 |
|---|---|---|
| `ping` / `session.set_workspace` / `config.get` / `config.set` | `workspace_path`, `knox_id`, `default_workspace` | 하트비트 및 기본 경로/설정 동기화 |
| `tool.read_file` / `tool.grep_file` / `tool.write_file` / `tool.list_dir` / `tool.open_gedit` | `path`, `workspace_path`(v1.6.0+ 선택 오버라이드) | 요청별 Workspace 격리, 대용량 파일 스마트 읽기 |
| `tool.run_cmd` / `tool.cancel` | `command`, `timeout_sec`, `workspace_path`, `id` | 고루틴 비동기 실행 및 요청 ID 단위 프로세스 그룹 취소 |
| `skills.list` / `skills.read` / `skills.save` / `skills.delete` | `slug`, `content`, `files` | 로컬 스킬 관리 |
| `mcp.configure` / `mcp.list_tools` / `mcp.call_tool` | `servers`, `tool_name`, `arguments` | 로컬 stdio MCP 동적 연동 |

- **외부 에이전트용 서브커맨드 (v1.7.0+)**: `agent-linux-amd64 mcp` 는 opencode/Hermes가 실행하는 stdio MCP 서버로, `/api/ext/*`를 OS 계정으로 호출해 지침(`instructions`)·`find_skills`·`load_skill`(내 PC 스킬 우선)·Skill Hub 도구와 서버 `LOCAL_MCP_SERVERS` 도구 프록시를 제공합니다. `agent-linux-amd64 sync --target opencode|hermes` 는 스킬을 각 도구의 skills 폴더에 쓰고(Hermes는 `SOUL.md`에 지침 구역도), sync가 만든 폴더(`.spicemate-managed`)만 덮어씁니다. 서버 주소는 `~/.agent-harness/server_url` 에 기억합니다.

---

## 배포 및 운영 가이드

### 1. Go 로컬 에이전트 정적 바이너리 빌드

빌드된 바이너리 `harness/agent-linux-amd64`는 **저장소에 포함**되어 배포와 함께 따라갑니다. 서버는 이 파일을 사용자에게 내려주기만 하고(설치 스크립트가 각 사용자 PC에서 실행 권한을 줌) 직접 실행하지 않습니다.
에이전트 코드를 바꾸면 공개 GitHub Actions(`.github/workflows/build-agent.yml`)가 빌드해 Release `latest`에 올리므로, 그 파일을 받아 `harness/agent-linux-amd64`에 덮어써 커밋합니다. Linux에서 직접 빌드해도 됩니다(Go 1.22+, 외부 모듈 0%):

```bash
cd harness
go test -v ./...
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -ldflags="-s -w" -o agent-linux-amd64 .
```

> 빌드 후 `.env`의 `AGENT_VERSION`을 새 버전(`harness/main.go:agentVersion`)으로 바꾸고 서버를 재시작하면, 사용자 PC의 로컬 에이전트가 백그라운드에서 자동 업데이트됩니다.

### 2. 중앙 서버 `.env` 설정 (커밋 금지)

`.env.example`을 복사해 배포 환경 전용 `.env`를 작성합니다.

```bash
cp .env.example .env
```

> **주의**: `scripts/run_server.sh`가 `source .env`를 수행하므로 JSON 문자열 환경변수(`LLM_MODELS`, `LLM_CUSTOM_HEADERS`, `LOCAL_MCP_SERVERS`)는 **반드시 작은따옴표(`'...'`)** 로 감싸세요.

| 변수명 | 기본값 / 형식 | 설명 |
|---|---|---|
| `APP_TITLE` | `DVCmate` | 웹 페이지 `<title>` |
| `SERVER_SKILLS_DIR` | `./skills` | 서버 제공 스킬 루트 (`Default/` 기본 ON + Tech 폴더별 선택 ON) |
| `SERVER_SKILLS_EXTRA_DIRS` | 빈 값 | 추가 서버 스킬 폴더(쉼표 구분, 구조 동일, 상대 경로는 저장소 루트 기준). 같은 이름이면 `SERVER_SKILLS_DIR` 우선 |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | 단일 모델 폴백 | `LLM_MODELS` 미설정 시 사용 |
| `LLM_MODELS` | `'[{"id":...,"name":...,"base_url":...,"model":...}]'` | 다중 모델 레지스트리 (설정 시 웹 UI 모델 선택기 표시) |
| `LLM_DEFAULT_MODEL` | 첫 번째 모델 `id` | 기본 선택 모델 `id` |
| `LLM_CUSTOM_HEADERS` | `'{"X-Custom-Auth":"{knox_id}"}'` | 커스텀 헤더 (`{knox_id}` 자동 치환) |
| `LLM_KNOX_ID_HEADER` | 빈 값 또는 헤더명 | 별도 KNOX ID 헤더명 |
| `AGENT_SCHEME` / `AGENT_VERSION` | `myagent` / `1.8.0` | 로컬 에이전트 URL 스킴 및 자동업데이트 기준 버전 |
| `MAX_LOCAL_TOOL_HOPS` / `MAX_SERVER_TOOL_HOPS` | `40` / `10` | 턴당 로컬/서버 툴 연속 호출 상한 (최대 500 / 200) |
| `JOB_MONITOR_FILTERS` | 빈 값 (전체) | 우측 Jobs 패널 모니터링 대상 큐/프로세스 필터 (쉼표·공백 구분) |
| `LOCAL_ENV_SCRIPT` | 빈 값 (자동 탐색) | 비로그인 로컬 에이전트·Jobs 폴링 시 `source`할 LSF/EDA 환경 스크립트 경로 (예: `/.../profile.lsf`) |
| `SKILL_HUB_ADMINS` | 빈 값 | Skill Hub 관리자 OS `whoami` 계정명 목록 (쉼표 구분) |
| `SKILL_ZIP_MAX_BYTES` / `UNCOMPRESSED` / `FILE` / `FILES` | `2MB` / `5MB` / `1MB` / `50` | ZIP 스킬 업로드 용량·개수 제한 |
| `SKILL_CONTENT_MAX_BYTES` / `MAX_TOTAL` / `MAX_DB_MB` / `UPLOAD_RATE_LIMIT` | `200KB` / `2000` / `500MB` / `10건(600s)` | Skill Hub 오용 방지 및 용량 상한 |
| `SKILL_RATING_SAMPLE_RATE` / `SKILL_RATING_WARMUP` / `SKILL_RATING_MAX_CONCURRENCY` | `0.2` / `10` / `2` | LLM 별점 표본 비율(0이면 끔), 항상 평가할 초기 건수, 서버 전체 동시 평가 수 |
| `LOCAL_MCP_SERVERS` | `'[]'` | Go 로컬 에이전트가 사용자 계정으로 `stdio` 실행할 로컬 MCP 목록 |

### 3. 공용 NFS HSPICE MCP 연동 (`LOCAL_MCP_SERVERS`)

1. [scripts/run_hspice_mcp.sh.example](../scripts/run_hspice_mcp.sh.example)을 참고해 공용 NFS 배포 디렉토리에 `run_hspice_mcp.sh`를 생성하고 `chmod +x` 합니다.
   - `PYTHONDONTWRITEBYTECODE=1` 필수 (공용 read-only NFS 충돌 방지)
   - `HSPICE_MCP_STORAGE_ROOT="${HOME}/.agent-harness/hspice-mcp"` (사용자별 쓰기 영역 격리)
   - 버전별 폴더 + `current` symlink(`ln -sfn releases/vX.Y.Z current`) 운영 권장
2. 중앙 서버 `.env`에 아래 항목을 추가합니다:
   ```bash
   LOCAL_MCP_SERVERS='[{"name":"hspice","command":"/실제NFS경로/current/run_hspice_mcp.sh","args":[]}]'
   ```

### 4. 중앙 FastAPI 웹 서버 실행

Python 3.9+ (`requirements.txt` 설치 필요) 환경에서 실행합니다. 실행 스크립트는 `.venv/bin/python3` → PATH의 `python3`/`python` 순서로 찾고, `PYTHON_BIN`으로 직접 지정할 수 있습니다:

```bash
# bash 환경
bash scripts/run_server.sh

# csh/tcsh 환경 (HOST 변수 간섭 자동 방지 + .env 자동 로드)
./run_server.csh
# 백그라운드 실행 / 중지: ./run_server.csh bg  |  ./run_server.csh stop
# 무중단 재시작 (백그라운드 실행 중일 때): ./run_server.csh restart
```

**FastAPI 배포 템플릿 (컨테이너/CI·CD)**: 앱은 루트 `main.py`의 `main:app`(내부적으로 `server.main:app`)이며
`.env`를 먼저 읽습니다. start command는 `uvicorn main:app --host 0.0.0.0 --port 8080` 또는 `python -m server.run` 중 하나를 씁니다.
재배포 때 컨테이너 파일시스템이 초기화되면 `./data/`의 DB가 사라지므로 `DB_PATH`를 영구 볼륨으로 지정하세요
(예: `DB_PATH=../sharedworkspace/skill_hub.db`, 상대 경로는 저장소 루트 기준, 백업은 같은 폴더 `backups/`).
`.env` 위치를 바꾸려면 운영 환경변수 `ENV_FILE`을 지정하세요(예: `ENV_FILE=../sharedworkspace/.env`, 상대 경로는 저장소 루트 기준).
지정하지 않으면 저장소 루트의 `.env`를 씁니다. 이미 설정된 환경변수는 `.env` 값보다 우선합니다.
로컬 에이전트 바이너리(`harness/agent-linux-amd64`)는 저장소에 포함되어 재배포 때 함께 배포됩니다. 다른 위치의 파일을 쓰려면 `AGENT_BIN_PATH`로 지정합니다(상대 경로는 저장소 루트 기준).
사내 GitHub Actions에서는 테스트·빌드 job이 자동으로 건너뜁니다(`github.com`에서만 실행).

**무중단 재시작 (`restart`, Linux)**: 새 서버 프로세스를 같은 포트로 먼저 띄운 뒤 기존 프로세스를 내립니다.
새 접속자는 끊김 없이 새 서버로 가고, 이미 답변을 받던 연결은 기존 프로세스에서 끝까지 마칩니다
(최대 `GRACEFUL_SHUTDOWN_SEC`초, 기본 600). 그래도 끊긴 답변은 브라우저가 서버 복귀를 기다렸다가
중단된 단계부터 자동으로 다시 진행합니다. 새 서버가 시작에 실패하면 기존 서버가 그대로 유지됩니다.

### 5. 사용자 PC 1회 설치 (`sudo` 불필요)

```bash
curl -s http://<중앙서버>:8080/install.sh | bash
```

---

## 검증 및 테스트

```bash
# 1. 중앙 서버 테스트
python -m pytest -q tests

# 2. 프론트엔드 JS 문법 검사
node --check web/static/relay.js && node --check web/static/app.js

# 3. Go 로컬 에이전트 단위 테스트
cd harness && go test -v ./...

# 4. 기동 후 상태 확인
curl -s http://127.0.0.1:8080/api/health
```
