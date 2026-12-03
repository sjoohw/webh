# webh — 폐쇄망 RHEL 8 사내 LLM Agent & 공용 Skill Hub 플랫폼

RHEL 8 폐쇄망(SSH 차단, `sudo` 불가, `npm` 불가, 계정별 Quota 존재) 환경에서 **단일 중앙 웹 서버**로 사내 LLM과 공용 Skill Hub를 제공하되, **모든 파일 작업과 명령 실행은 사용자 본인의 RHEL 8 계정 공간과 지정 Workspace 경로**에서 수행하는 3단 브라우저 릴레이 플랫폼입니다.

## 아키텍처 요약

```text
[사용자 RHEL 8 (/user/<계정>)]                      [중앙 사내 서버]
  브라우저 (순수 HTML/CSS/JS, npm/CDN 0%)  ◀═HTTP═▶  FastAPI + SQLite (WAL + FTS5)
            │ ws://127.0.0.1:<동적포트>                      │ OpenAI API + Custom Headers
            ▼ (Origin + 1회성 토큰 인증)                     ▼
  Go 단일 바이너리 로컬 하네스 (외부 모듈 0%)           사내 LLM 추론 서버
```

## 주요 기능

- **No-sudo 1회 설치 → Seamless 연결**: `curl -s http://<서버>/install.sh | bash` 1줄로 `~/.agent-harness/`와 XDG 커스텀 URL 스킴(`<AGENT_SCHEME>://`) 등록. 이후 웹 접속 시 자동 기동 및 30분 유휴 자동 종료.
- **다중 서버·다중 사용자 보안 격리**: 동적 포트(30000~55000), `ps -ef` 토큰 은닉(2단 런처 `umask 077` 파일 작성 → Go 바이너리 읽기 즉시 `unlink`), 호스트별 런타임 격리(`~/.agent-harness/run/<hostname>/`), `realpath` 워크스페이스 이탈 차단.
- **커스텀 헤더 지원 OpenAI 호환 LLM 연동**: `LLM_CUSTOM_HEADERS` 환경변수(JSON)로 사내 인증/라우팅 헤더 주입.
- **하이브리드 스킬 호출**: 채팅창 `/스킬명` 자동완성 명시적 주입 + `load_skill(slug)` Progressive Disclosure 자율 로드.
- **대화 Skill화 & 공용 Skill Hub**: `[현재 대화 Skill화]` 버튼으로 LLM 증류 + 개인 경로(`/user/<계정>/`) `<WORKSPACE_PATH>` 자동 마스킹, `.md` 드래그 앤 드롭 업로드, 원클릭 로컬 설치, 계정당 1회 좋아요 토글(SQLite 복합 PK), 인기 Top 5, LLM 직접 탐색(`search_skill_hub`, `get_hub_skill` FTS5).

## 빠른 시작 (폐쇄망 RHEL 8 배포)

### 1. Go 로컬 하네스 단일 바이너리 빌드 (오프라인 가능)
외부 Go 모듈 의존성이 전혀 없으므로 폐쇄망에서도 `go mod download` 없이 즉시 정적 바이너리를 빌드할 수 있습니다.

```bash
cd harness
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -ldflags="-s -w" -o agent-linux-amd64 .
```

빌드된 `harness/agent-linux-amd64` 파일이 존재하면 중앙 서버의 `GET /bin/agent`에서 자동으로 배포됩니다.

### 2. 중앙 FastAPI 웹 서버 실행

```bash
cp .env.example .env
# .env 파일에 사내 LLM_BASE_URL, LLM_MODEL, LLM_CUSTOM_HEADERS, AGENT_SCHEME 설정

set -a && source .env && set +a
uvicorn server.main:app --host 0.0.0.0 --port 8080
```

### 3. 사용자 PC 1회 설치 (sudo 불필요)

웹 UI 접속 후 우측 상단 **[로컬 하네스 미연결]** 배지를 눌러 표시되는 1줄 명령어를 RHEL 8 터미널에서 1회 실행합니다.

```bash
curl -s http://<중앙서버>:8080/install.sh | bash
```

### 4. 테스트 실행

```bash
python3 -m unittest discover -s tests -v
```
