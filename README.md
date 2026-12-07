# SPICEmate for DVC/SRAM2 (`webh`)

폐쇄망 환경에서 **단일 중앙 웹 서버**로 사내 다중 LLM과 공용 Skill Hub를 제공하되, **모든 파일 작업·명령 실행·로컬 MCP(`hspice-mcp`)는 사용자 본인의 OS 계정과 지정 Workspace 경로**에서 수행하는 3단 브라우저 릴레이 플랫폼입니다.

## 아키텍처 요약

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

---

## 주요 기능

- **다중 LLM 모델 라우팅 & 사용자별 KNOX ID 주입**: `.env`의 `LLM_MODELS`로 여러 사내 모델 엔드포인트를 등록하면 웹 UI에서 모델을 선택해 라우팅할 수 있으며, `{knox_id}` 플레이스홀더 헤더를 요청마다 사용자 KNOX ID로 치환 전송합니다.
- **좌측 Workspace · Session 관리 (숨기기 / 인라인 이름 변경)**: 여러 Workspace를 등록하고 별칭(alias) 및 세션 이름을 연필 버튼 또는 더블클릭으로 즉시 수정할 수 있으며, 좌측 메뉴바를 접어 넓은 채팅 화면을 확보할 수 있습니다. 좌상단 `SPICEmate` 로고 클릭 시 기존 세션을 유지한 채 첫 화면으로 이동합니다.
- **우측 메뉴바 — `파일` 탐색기 & `HSPICE` 상태 모니터 (기본 숨김)**:
  - **`파일` 탭**: 선택한 Workspace의 파일·하위 폴더 탐색, 확장자 필터(`.sp`, `.lis`, `.mt?`, `.csv`, `.tr?` + 사용자 직접 필터), 파일 내용 미리보기, **`gedit` 바로 열기**, 채팅창 경로 삽입 지원.
  - **`HSPICE` 탭**: 연결된 `hspice-mcp`의 read-only 툴(`get_managed_hspice_job`)만 안전하게 폴링(자동 재제출 없음)해 MCP/LSF Job 상태를 표시하며, `폴더 보기` 버튼으로 `run_directory`를 즉시 `파일` 탭에서 열어볼 수 있습니다.
- **Claude 스타일 파워 채팅 기능**:
  - **컨텍스트 관리 (`/context`, `/compact`, Auto-Compact)**: `256K` 컨텍스트 한도 / `200K` 도달 시 자동 압축(하드코딩) + 컨텍스트 초과 에러 시 자동 압축 재시도, 항목별 토큰 시각화 모달.
  - **Steer · 예약 큐 · 히스토리**: 응답 실행 중에도 입력창이 열려 있어 다음 step에 즉시 방향을 보정(**Steer**)하거나 완료 후 예약 실행(**Queue**) 가능, `↑`/`↓` 프롬프트 히스토리 지원.
  - **`/btw` 샛길 질문**: 메인 대화 기록과 Skill화 대상을 오염시키지 않고 툴 없이 즉시 오버레이 답변 확인.
  - **`@파일명` 자동완성 · 표 `[엑셀 복사]` · `/rewind` / 분기**: Workspace 파일 멘션, 결과 표 TSV 원클릭 복사, 과거 질문 시점 되감기 및 새 세션 분기.
  - **`/plan` 모드 & Diff/명령 승인 게이트**: 읽기 전용 계획 모드 전환, `write_file`(Diff 미리보기)·`run_cmd`·`submit_managed_hspice_job` 실행 전 승인 확인(세션 자동 허용 토글 지원).
- **대용량 `.lis` 스마트 읽기 (`read_file` 구간/tail + `grep_file` + 기본 스킬)**: 대용량 파일 전체 로드 시 앞/끝 일부(~32KB)만 반환해 컨텍스트 폭발을 차단하고, `grep_file` + `skills/Default/large-log-triage.md` 기본 스킬로 선검색·후확대 분석 수행.
- **카테고리별 서버 제공 스킬 (`SERVER_SKILLS_DIR`)**: `skills/Default/` 폴더의 스킬은 기본 ON, 그 외 Tech별 하위 폴더(예: `skills/<TECH_A>/`)는 폴더명이 곧 카테고리가 되어 기본 OFF로 노출되며, `Skill` 팝업에서 카테고리 단위·개별 단위로 즉시 ON/OFF 가능합니다(서버 재시작 불필요).
- **ZIP 패키지 멀티파일 스킬 & Skill Hub**:
  - 단일 `.md`뿐 아니라 예제 코드·스크립트가 포함된 **`.zip` 스킬 패키지** 업로드/다운로드/미리보기 지원 (기본 제한: ZIP 2MB, 해제 총 5MB, 단일 파일 1MB, 최대 50개).
  - 업로드/등록 시 `SKILL.md`와 모든 UTF-8 텍스트 부속 파일의 개인 경로·내부 IP·시크릿을 자동 마스킹.
  - 채팅창 하단의 **`현재 대화 Skill화`** 버튼으로 대화 내용을 바로 `SKILL.md`로 정제 가능.
- **로컬 에이전트 연결 안정성 & 보안 격리**:
  - `curl -s http://<서버>/install.sh | bash` 1회 설치(sudo 불필요) 후 자동 연결, 백그라운드 Self-update(`v1.4.0`), 25초 하트비트, `sessionStorage` 기반 새로고침 즉시 재연결, 끊김 시 자동 복구.
  - 동적 포트(30000~55000), 호스트별 런타임 격리(`~/.agent-harness/run/<hostname>/`), `realpath` + Dangling Symlink 탈출 차단, 실행 중 `tool.cancel` 프로세스 그룹 강제 중단.

---

## 배포 가이드

### 1. Go 로컬 에이전트 정적 바이너리 배치 (`v1.5.0`)

GitHub Actions(`.github/workflows/build-agent.yml`) 또는 Releases에서 빌드된 `agent-linux-amd64`를 받아 `harness/agent-linux-amd64`에 배치합니다. 직접 빌드 시(Go 1.22+, 외부 모듈 0%):

```bash
cd harness
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -ldflags="-s -w" -o agent-linux-amd64 .
```

> 기존 설치된 사용자 PC의 에이전트는 서버의 `AGENT_VERSION`과 비교해 백그라운드에서 자동 업데이트됩니다.

### 2. 중앙 서버 `.env` 설정 (커밋 금지)

`.env.example`을 복사해 배포 환경 전용 `.env`를 작성합니다. 사내 주소·모델명·키·NFS 경로 등 환경값은 **`.env`에만** 저장합니다.

```bash
cp .env.example .env
```

> **주의**: `scripts/run_server.sh`가 `source .env`를 수행하므로, JSON 문자열 환경변수(`LLM_MODELS`, `LLM_CUSTOM_HEADERS`, `LOCAL_MCP_SERVERS`)는 **반드시 작은따옴표(`'...'`)** 로 감싸야 합니다.

| 변수명 | 기본값 / 형식 | 설명 |
|---|---|---|
| `APP_TITLE` | `SPICEmate for DVC/SRAM2` | 웹 페이지 `<title>` |
| `SERVER_SKILLS_DIR` | `./skills` | 서버 제공 스킬 루트 폴더 (`Default/` 기본 ON + Tech 폴더별 선택 활성화, `DEFAULT_SKILLS_DIR` 하위 호환) |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | 단일 모델 폴백 | `LLM_MODELS` 미설정 시 사용 |
| `LLM_MODELS` | `'[{"id":...,"name":...,"base_url":...,"model":...}]'` | 다중 모델 레지스트리 (설정 시 웹 UI 모델 선택기 표시) |
| `LLM_DEFAULT_MODEL` | 첫 번째 모델 `id` | 기본 선택 모델 `id` |
| `LLM_CUSTOM_HEADERS` | `'{"X-Custom-Auth":"{knox_id}"}'` | 커스텀 헤더 (`{knox_id}` 치환 지원) |
| `LLM_KNOX_ID_HEADER` | 빈 값 또는 헤더명 | 별도 KNOX ID 헤더명 (비우면 미전송) |
| `AGENT_SCHEME` / `AGENT_VERSION` | `myagent` / `1.5.0` | 로컬 에이전트 URL 스킴 및 자동업데이트 기준 버전 |
| `SKILL_ZIP_MAX_BYTES` | `2097152` (2MB) | 스킬 ZIP 업로드 최대 크기 |
| `SKILL_ZIP_MAX_UNCOMPRESSED_BYTES` | `5242880` (5MB) | 압축 해제 후 전체 용량 제한 (ZIP 폭탄 방지) |
| `SKILL_ZIP_MAX_FILE_BYTES` | `1048576` (1MB) | 스킬 부속 파일 1개 최대 크기 |
| `SKILL_ZIP_MAX_FILES` | `50` | 스킬당 부속 파일 최대 개수 |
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
3. 연동 시 Go 로컬 에이전트가 `tools/list`를 동적으로 조회해 `hspice-mcp`의 모든 툴을 LLM에 자동 노출하며, 우측 `HSPICE` 탭에서 `get_managed_hspice_job(job_id)`로 Job 상태를 안전하게 조회합니다.

### 4. 중앙 FastAPI 웹 서버 실행

Python 3.9+ (또는 PyPy 3.9+, `fastapi`/`uvicorn`/`httpx`/`pydantic` 설치 필요) 환경에서 실행합니다:

```bash
# 자동 탐색 (.venv/bin/pypy3 -> .venv/bin/pypy -> .venv/bin/python -> pypy3 -> pypy)
bash scripts/run_server.sh

# csh/tcsh 환경에서는 HOST 셸 변수 간섭 방지를 위해 아래 권장
env -u HOST bash scripts/run_server.sh

# 특정 Python/PyPy 인터프리터를 직접 지정하는 경우
PYTHON_BIN=/경로/to/python3.11 bash scripts/run_server.sh

# Linux csh/tcsh 환경 (HOST 변수 간섭 자동 방지 + .env 자동 로드)
./run_server.csh
# 백그라운드 실행 / 중지: ./run_server.csh bg  |  ./run_server.csh stop
```

### 5. 사용자 PC 1회 설치 (`sudo` 불필요)

웹 UI 접속 시 안내되는 1줄 명령어를 터미널에서 1회 실행한 뒤 **[설치 후 클릭]** 버튼을 누릅니다.

```bash
curl -s http://<중앙서버>:8080/install.sh | bash
```

---

## 검증 및 테스트

```bash
# 중앙 서버 통합 테스트 (11개 통과)
python3.11 -m unittest discover -s tests -v

# Go 로컬 에이전트 단위 테스트
cd harness && go test -v ./...

# 기동 후 확인
curl -s http://127.0.0.1:8080/api/config
```
