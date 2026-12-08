# SPICEmate for DVC/SRAM2 (`webh`)

폐쇄망 환경에서 **단일 중앙 웹 서버**로 사내 다중 LLM과 Skill Hub를 제공하되, **모든 파일 작업·명령 실행·로컬 MCP(`hspice-mcp`)는 사용자 본인의 OS 계정과 지정 Workspace 경로**에서 수행하는 3단 브라우저 릴레이 플랫폼입니다.

> **현재 버전**: Web UI `v1.9.0` (`server/config.py:WEB_UI_VERSION`) · Go 로컬 에이전트 `v1.6.5` (`harness/main.go:agentVersion`)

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
| **버전 동기화 위치** | Web UI 버전 변경 시 `server/config.py`, `web/static/index.html`, `web/static/app.js`, `tests/test_server.py` 4곳을 함께 갱신. |

---

## 아키텍처 및 코드베이스 맵

```text
[사용자 로컬 (/user/<계정>)]                              [중앙 사내 서버]
  브라우저 (순수 HTML/CSS/JS, npm/CDN 0%)  ◀═HTTP/SSE═▶  FastAPI (Python 3.9+ / PyPy) + SQLite (WAL + FTS5)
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
│   ├── db.py                  # SQLite (WAL + FTS5) Skill Hub 스키마, 버전·Co-Author 마이그레이션
│   ├── default_skills.py      # SERVER_SKILLS_DIR (skills/Default/ + Tech 카테고리) 동적 로더
│   ├── security.py            # 개인 경로·IP·시크릿 자동 마스킹, ZIP 폭탄/경로탈출 검증
│   ├── prompts/extract_skill.txt  # 대화 -> SKILL.md 추출 프롬프트
│   └── routers/
│       ├── chat.py            # /api/chat/* (runs, stream, compact, context, btw), 서버/브라우저/로컬 툴 스키마
│       └── skills.py          # /api/skills/* (CRUD, 버전, Co-Author, ZIP 업로드/다운로드, 좋아요, 추출)
├── web/static/
│   ├── index.html             # 단일 페이지 UI 마크업 (좌측 Workspace 트리, 채팅, 우측 파일/Jobs, 모달)
│   ├── styles.css             # 다크/라이트 테마 및 컴포넌트 스타일
│   ├── relay.js               # HarnessRelay: 로컬 WS 릴레이, per-call workspace_path, cancelBucket, 이미지 로드
│   └── app.js                 # 메인 SPA 상태(state.sessionRuns), SSE 소비, 마크다운/플롯/CoT/Q&A/마일스톤 UI
├── harness/                   # Go 로컬 에이전트 (외부 의존성 0%)
│   ├── main.go                # WS/HTTP 루프백 서버, agentVersion="1.6.5", resolveCallWorkspace, desktop.notify, launcher.sh 동기화, 세션/AGENTS.md RPC
│   ├── tools.go               # read_file(스마트 구간/tail), grep_file, write_file, list_dir, run_cmd, open_gedit
│   ├── mcp.go                 # 로컬 stdio MCP 프로세스 풀 & JSON-RPC 2.0 브리지
│   ├── skills.go              # ~/.agent-harness/skills 로컬 스킬 CRUD
│   ├── config.go              # ~/.agent-harness/config.json 개인 설정 동기화
│   ├── ws.go                  # 표준 라이브러리 기반 RFC 6455 WebSocket (wmu 동시 쓰기 보호)
│   ├── harness_test.go        # Go 단위 테스트
│   └── scripts/               # install.sh, launcher.sh
├── skills/Default/            # 서버 기본 제공 스킬 (large-log-triage.md 등)
├── scripts/                   # run_server.sh, run_hspice_mcp.sh.example
├── tests/test_server.py       # 중앙 서버 통합 테스트 (21개)
└── run_server.csh             # csh/tcsh 환경 실행/백그라운드/중지 스크립트
```

---

## 주요 기능

### 1. 멀티 세션 동시 실행 & 워크스페이스 관리 (`v1.8.0`)
- **논블로킹 멀티 세션**: 한 세션에서 LLM이 응답 생성·로컬 툴 실행 중이어도 좌측 트리에서 다른 세션/Workspace 전환, 새 세션 생성, Workspace 등록, **여러 세션 동시 대화**가 가능합니다.
- **실시간 사이드바 배지**: 백그라운드 실행 세션에 `● 생성 중`, `승인 대기`, `응답 대기` 배지가 표시되며, 클릭 시 진행 중인 스트림·사고 흐름·마일스톤·승인/Q&A 카드가 즉시 복원됩니다.
- **세션별 완전 격리**: 입력창 드래프트, Steer/예약 큐, `중단` 버튼(현재 세션의 LLM/로컬 명령만 취소), `이번 세션 자동 허용`, F5 새로고침 시 진행 중인 모든 세션 자동 재연결.
- **12종 멀티 테마 스위처 (순수 CSS, `v1.9.0`)**: 상단 헤더 테마 팝오버에서 3그룹 원클릭 전환 — **Basic**(`라이트`, `다크`), **Office**(`공학노트`, `파형 뷰어`, `엑셀 시트`, `한글 문서`), **Retro**(`카카오톡`, `네이트온`, `버디버디`, `싸이월드`, `Win98`, `PC통신 블루`).
- **좌측 트리 편의 기능**: Workspace 별칭·세션명 인라인 수정(더블클릭/연필 버튼), 좌측 사이드바 접기, 좌상단 `SPICEmate` 로고 클릭 시 홈 이동.

### 2. AI 채팅 UX & 에이전트 도구
- **실행 옵션 팝오버 (컴포저 좌측 하단)**:
  - **`/plan` 모드**: 파일 수정·명령·시뮬레이션 툴을 잠그고 읽기 전용 계획 수립.
  - **승인 게이트**: `write_file`(Diff 미리보기)·`run_cmd`·`submit_managed_hspice_job` 실행 전 승인 확인 (`허용` / `이번 세션 자동 허용` / `거부`).
  - **`🌙 자율실행` (야간/다중 반복)**: 목표·종료 시각·최대 반복 횟수를 지정해 `[AUTONOMOUS_DONE]` 달성까지 자동 반복 실행.
- **사고 흐름(Chain of Thought) 표시 모드** (개인 설정): `생략` / `요약(기본)` / `전체` 전환 지원 (`event: reasoning`, `event: step_end` 및 `<think>` 태그 자동 처리).
- **구조화 UI 툴**:
  - `update_task_plan`: 작업 단계 마일스톤 체크리스트 및 진행률 바 렌더링.
  - `ask_user_question`: 선택지·다중선택·직접입력을 지원하는 인라인 Q&A 카드.
- **플롯·이미지 인라인 렌더링**: 마크다운 `![alt](path)` 및 툴 실행에서 생성된 `.png/.jpg/.svg/.webp/.gif` 자동 감지 갤러리, 확대 모달, 새로고침·다운로드 지원.
- **참조 증거 & 실시간 타이머**: 응답 하단에 읽은/수정한 파일·스킬 칩(`📄 참조 증거`, 클릭 시 즉시 미리보기) 및 경과·무응답 타이머 표시.
- **컨텍스트 관리 (`/context`, `/compact`, Auto-Compact)**: `256K` 한도 / `200K` 도달 시 자동 압축(입력 즉시 메시지·스피너·중단 버튼 표시로 중복 전송 방지) + 컨텍스트 초과 오류 시 자동 압축 후 재시도.
- **Steer · 예약 큐 · 파워 커맨드**: 실행 중 방향 보정(**Steer**) 및 완료 후 예약(**Queue**) 칩 인라인 수정/삭제, `/btw` 샛길 질문, `@파일명` 자동완성, 표 `[엑셀 복사]`(TSV), `/rewind` 되감기 및 세션 분기, 브라우저 작업 완료 알림(`🔔`).

### 3. 우측 사이드바 — `파일` 탐색기 & `Jobs` 모니터 (기본 숨김)
- **`파일` 탭**: Workspace 파일·하위 폴더 탐색, 확장자 필터(`.sp`, `.lis`, `.mt?`, `.csv`, `.tr?` + 사용자 필터), 텍스트·이미지 미리보기, **`gedit` 바로 열기**, 채팅창 경로 삽입.
- **`Jobs` / `HSPICE` 탭**: 연결된 `hspice-mcp` read-only 툴(`get_managed_hspice_job`) 및 스케줄러(`bjobs`/`jjobs`)를 안전하게 폴링(`JOB_MONITOR_FILTERS`로 큐/프로세스 필터링), `폴더 보기`로 `run_directory` 즉시 이동.

### 4. Skill Hub & 서버/로컬 스킬
- **3계층 스킬**: 서버 기본 스킬(`skills/Default/` 기본 ON), 서버 Tech별 카테고리 스킬(`skills/<Tech>/` 기본 OFF), 사용자 로컬 스킬(`~/.agent-harness/skills/`), **Skill Hub**(SQLite FTS5 검색·Top 5·좋아요).
- **버전 관리 & 공동 편집자(Co-Authors)**: 수정 시 자동 버전 업(`1.0` → `1.1`) 및 로컬 설치본과의 업데이트 동기화, OS `whoami` 검증 기반 작성자·공동편집자(`can_edit`) vs 삭제 권한(`can_delete`) 분리.
- **ZIP 멀티파일 패키지 & 자동 마스킹**: 예제 스크립트 포함 `.zip` 스킬 업로드/미리보기/다운로드, 개인 경로·IP·시크릿 자동 마스킹, 채팅창 **`현재 대화 Skill화`** 지원.

---

## API 및 RPC 레퍼런스

### 중앙 서버 REST / SSE 엔드포인트

| 영역 | 메서드 & 경로 | 용도 |
|---|---|---|
| **시스템** | `GET /api/health`, `GET /api/config`, `GET /api/agent/version` | 헬스체크, UI/모델/MCP/버전 설정, 에이전트 버전 |
| **배포** | `GET /install.sh`, `GET /launcher.sh`, `GET /bin/agent` | 로컬 에이전트 1줄 설치 및 자동 업데이트 바이너리 |
| **채팅** | `POST /api/chat/runs`, `GET /api/chat/runs/{run_id}/events`, `POST /api/chat/runs/{run_id}/cancel` | 재연결 가능한 백그라운드 SSE 스트림 생성/구독/취소 |
| **채팅 보조** | `POST /api/chat/context`, `POST /api/chat/compact`, `POST /api/chat/btw` | 토큰 점유율 분석, 대화 요약 압축, 샛길 질문 |
| **스킬** | `GET/POST /api/skills`, `GET/PUT/DELETE /api/skills/{id}`, `POST /api/skills/{id}/like` | Skill Hub CRUD, Co-Authors, 좋아요 |
| **스킬 도구** | `GET /api/skills/defaults`, `POST /api/skills/extract`, `POST /api/skills/parse-md`, `POST /api/skills/parse-zip`, `GET /api/skills/{id}/download` | 서버 스킬 조회, 대화 Skill화, `.md`/`.zip` 파싱 및 다운로드 |

- **SSE 이벤트 종류** (`/api/chat/runs/{run_id}/events`): `status`, `reasoning`, `delta`, `step_end`, `usage`, `server_tool_result`, `tool_calls`, `done`, `error`.

### Go 로컬 에이전트 WebSocket JSON-RPC (`ws://127.0.0.1:<port>/ws`)

| 메서드 | 주요 파라미터 | 비고 |
|---|---|---|
| `ping` / `session.set_workspace` / `config.get` / `config.set` | `workspace_path`, `knox_id`, `default_workspace` | 하트비트 및 기본 경로/설정 동기화 |
| `tool.read_file` / `tool.grep_file` / `tool.write_file` / `tool.list_dir` / `tool.open_gedit` | `path`, `workspace_path`(v1.6.0+ 선택 오버라이드) | 요청별 Workspace 격리, 대용량 파일 스마트 읽기 |
| `tool.run_cmd` / `tool.cancel` | `command`, `timeout_sec`, `workspace_path`, `id` | 고루틴 비동기 실행 및 요청 ID 단위 프로세스 그룹 취소 |
| `skills.list` / `skills.read` / `skills.save` / `skills.delete` | `slug`, `content`, `files` | 로컬 스킬 관리 |
| `mcp.configure` / `mcp.list_tools` / `mcp.call_tool` | `servers`, `tool_name`, `arguments` | 로컬 stdio MCP 동적 연동 |

---

## 배포 및 운영 가이드

### 1. Go 로컬 에이전트 정적 바이너리 빌드 (`v1.6.0`)

GitHub Actions(`.github/workflows/build-agent.yml`) 또는 Linux 서버에서 직접 빌드해 `harness/agent-linux-amd64`에 배치합니다(Go 1.22+, 외부 모듈 0%):

```bash
cd harness
go test -v ./...
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -ldflags="-s -w" -o agent-linux-amd64 .
```

> 빌드 완료 후 `.env`에 `AGENT_VERSION=1.6.0`을 설정하고 서버를 재시작하면 기존 사용자 PC의 로컬 에이전트가 백그라운드에서 자동 업데이트됩니다. (구버전 `v1.5.0` 바이너리에서도 Web UI 멀티 세션은 뮤텍스 폴백으로 정상 호환됩니다.)

### 2. 중앙 서버 `.env` 설정 (커밋 금지)

`.env.example`을 복사해 배포 환경 전용 `.env`를 작성합니다.

```bash
cp .env.example .env
```

> **주의**: `scripts/run_server.sh`가 `source .env`를 수행하므로 JSON 문자열 환경변수(`LLM_MODELS`, `LLM_CUSTOM_HEADERS`, `LOCAL_MCP_SERVERS`)는 **반드시 작은따옴표(`'...'`)** 로 감싸세요.

| 변수명 | 기본값 / 형식 | 설명 |
|---|---|---|
| `APP_TITLE` | `SPICEmate for DVC/SRAM2` | 웹 페이지 `<title>` |
| `SERVER_SKILLS_DIR` | `./skills` | 서버 제공 스킬 루트 (`Default/` 기본 ON + Tech 폴더별 선택 ON) |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | 단일 모델 폴백 | `LLM_MODELS` 미설정 시 사용 |
| `LLM_MODELS` | `'[{"id":...,"name":...,"base_url":...,"model":...}]'` | 다중 모델 레지스트리 (설정 시 웹 UI 모델 선택기 표시) |
| `LLM_DEFAULT_MODEL` | 첫 번째 모델 `id` | 기본 선택 모델 `id` |
| `LLM_CUSTOM_HEADERS` | `'{"X-Custom-Auth":"{knox_id}"}'` | 커스텀 헤더 (`{knox_id}` 자동 치환) |
| `LLM_KNOX_ID_HEADER` | 빈 값 또는 헤더명 | 별도 KNOX ID 헤더명 |
| `AGENT_SCHEME` / `AGENT_VERSION` | `myagent` / `1.5.0` (`1.6.0` 권장) | 로컬 에이전트 URL 스킴 및 자동업데이트 기준 버전 |
| `MAX_LOCAL_TOOL_HOPS` / `MAX_SERVER_TOOL_HOPS` | `40` / `10` | 턴당 로컬/서버 툴 연속 호출 상한 (최대 500 / 200) |
| `JOB_MONITOR_FILTERS` | 빈 값 (전체) | 우측 Jobs 패널 모니터링 대상 큐/프로세스 필터 (쉼표·공백 구분) |
| `LOCAL_ENV_SCRIPT` | 빈 값 (자동 탐색) | 비로그인 로컬 에이전트·Jobs 폴링 시 `source`할 LSF/EDA 환경 스크립트 경로 (예: `/.../profile.lsf`) |
| `SKILL_HUB_ADMINS` | 빈 값 | Skill Hub 관리자 OS `whoami` 계정명 목록 (쉼표 구분) |
| `SKILL_ZIP_MAX_BYTES` / `UNCOMPRESSED` / `FILE` / `FILES` | `2MB` / `5MB` / `1MB` / `50` | ZIP 스킬 업로드 용량·개수 제한 |
| `SKILL_CONTENT_MAX_BYTES` / `MAX_TOTAL` / `MAX_DB_MB` / `UPLOAD_RATE_LIMIT` | `200KB` / `2000` / `500MB` / `10건(600s)` | Skill Hub 오용 방지 및 용량 상한 |
| `LOCAL_MCP_SERVERS` | `'[]'` | Go 로컬 에이전트가 사용자 계정으로 `stdio` 실행할 로컬 MCP 목록 |

### 3. 공용 NFS HSPICE MCP 연동 (`LOCAL_MCP_SERVERS`)

1. [scripts/run_hspice_mcp.sh.example](scripts/run_hspice_mcp.sh.example)을 참고해 공용 NFS 배포 디렉토리에 `run_hspice_mcp.sh`를 생성하고 `chmod +x` 합니다.
   - `PYTHONDONTWRITEBYTECODE=1` 필수 (공용 read-only NFS 충돌 방지)
   - `HSPICE_MCP_STORAGE_ROOT="${HOME}/.agent-harness/hspice-mcp"` (사용자별 쓰기 영역 격리)
   - 버전별 폴더 + `current` symlink(`ln -sfn releases/vX.Y.Z current`) 운영 권장
2. 중앙 서버 `.env`에 아래 항목을 추가합니다:
   ```bash
   LOCAL_MCP_SERVERS='[{"name":"hspice","command":"/실제NFS경로/current/run_hspice_mcp.sh","args":[]}]'
   ```

### 4. 중앙 FastAPI 웹 서버 실행

Python 3.9+ (또는 PyPy 3.9+, `requirements.txt` 설치 필요) 환경에서 실행합니다:

```bash
# bash 환경
bash scripts/run_server.sh

# csh/tcsh 환경 (HOST 변수 간섭 자동 방지 + .env 자동 로드)
./run_server.csh
# 백그라운드 실행 / 중지: ./run_server.csh bg  |  ./run_server.csh stop
```

### 5. 사용자 PC 1회 설치 (`sudo` 불필요)

```bash
curl -s http://<중앙서버>:8080/install.sh | bash
```

---

## 검증 및 테스트

```bash
# 1. 중앙 서버 통합 테스트 (21개)
python -m unittest discover -s tests -v

# 2. 프론트엔드 JS 문법 검사
node --check web/static/relay.js && node --check web/static/app.js

# 3. Go 로컬 에이전트 단위 테스트
cd harness && go test -v ./...

# 4. 기동 후 상태 확인
curl -s http://127.0.0.1:8080/api/health
```
