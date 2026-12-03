# DVC/SRAM2 LLM for SPICE (webh)

폐쇄망 환경에서 **단일 중앙 웹 서버**로 사내 LLM과 공용 Skill Hub를 제공하되, **모든 파일 작업과 명령 실행은 사용자 본인의 계정 공간과 지정 Workspace 경로**에서 수행하는 3단 브라우저 릴레이 플랫폼입니다.

## 아키텍처 요약

```text
[사용자 로컬 (/user/<계정>)]                           [중앙 사내 서버]
  브라우저 (순수 HTML/CSS/JS, npm/CDN 0%)  ◀═HTTP/SSE═▶  FastAPI (PyPy) + SQLite (WAL + FTS5)
            │ ws://127.0.0.1:<동적포트>                        │ OpenAI API + Custom Headers (KNOX ID)
            ▼ (Origin + 1회성 토큰 인증)                       ▼
  Go 단일 바이너리 로컬 에이전트 (외부 모듈 0%)            사내 LLM 추론 서버
```

## 주요 기능

- **첫 사용 설정 안내 & 개인 Config (`~/.agent-harness/config.json`)**: 최초 접속 시 설정 Notice 모달이 자동 표시되어 **KNOX ID**, 기본 Workspace, 1회 설치를 한 번에 완료할 수 있으며, KNOX ID는 개인 config(`chmod 600`)에 저장되어 LLM 요청 헤더로 전달됩니다.
- **Herdr 스타일 Workspace & Session 관리**: 좌측 사이드바에 여러 Workspace를 등록하고 각 Workspace별로 독립적인 대화 세션을 관리합니다.
- **No-sudo 1회 설치 → Seamless 연결**: `curl -s http://<서버>/install.sh | bash` 1줄로 `~/.agent-harness/`와 XDG 커스텀 URL 스킴 등록. 이후 웹 접속만으로 자동 기동, 백그라운드 Self-update, 30분 유휴 자동 종료.
- **다중 서버·다중 사용자 보안 격리**: 동적 포트(30000~55000), `ps -ef` 토큰 노출 최소화, 호스트별 런타임 격리(`~/.agent-harness/run/<hostname>/`), `realpath` + Dangling Symlink 탈출 차단, 실행 중 `tool.cancel` 프로세스 그룹 강제 중단.
- **하이브리드 스킬 호출 & Skill Hub**: 상단 `Skill` 팝업(로컬 스킬 + 인기 Top 5), 채팅 `/스킬명` 자동완성, `load_skill` 자율 로드, `install_hub_skill` 즉시 설치, `[현재 대화 Skill화]` 증류 및 민감정보 마스킹.

---

## 배포 가이드 (`pypy` 기준)

### 1. Go 로컬 에이전트 정적 바이너리 배치

GitHub Releases에서 빌드된 `agent-linux-amd64` 파일을 받아 `harness/agent-linux-amd64`에 두거나, Go 1.20+ 환경에서 직접 빌드합니다(외부 Go 모듈 0%).

```bash
cd harness
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -ldflags="-s -w" -o agent-linux-amd64 .
```

### 2. 중앙 FastAPI 웹 서버 실행 (`pypy`)

이미 패키지가 설치된 `pypy` 가상환경이 있다면 그대로 사용합니다:

```bash
cp .env.example .env
# .env 파일에 사내 LLM_BASE_URL, LLM_MODEL, LLM_CUSTOM_HEADERS, LLM_KNOX_ID_HEADER 설정

# 자동 탐색 (.venv/bin/pypy3 -> .venv/bin/pypy -> pypy3 -> pypy)
bash scripts/run_server.sh

# 특정 PyPy 가상환경 경로를 직접 지정하는 경우
PYTHON_BIN=/경로/to/venv/bin/pypy bash scripts/run_server.sh
```

신규 PyPy 가상환경을 만드는 경우:

```bash
pypy3 -m venv .venv
.venv/bin/pypy -m pip install -r requirements.txt
```

### 3. 사용자 PC 1회 설치 (`sudo` 불필요)

웹 UI 접속 시 표시되는 1줄 명령어를 터미널에서 1회 실행한 뒤 **[설치 후 클릭]** 버튼을 누릅니다.

```bash
curl -s http://<중앙서버>:8080/install.sh | bash
```

### 4. 테스트 실행

```bash
# 중앙 서버 통합 테스트 (pypy)
pypy -m unittest discover -s tests -v

# Go 로컬 에이전트 단위 테스트
cd harness && go test -v ./...
```
