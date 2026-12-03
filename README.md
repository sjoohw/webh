# webh — 폐쇄망 RHEL 8 사내 LLM Agent & 공용 Skill Hub 플랫폼

RHEL 8 폐쇄망(SSH 차단, `sudo` 불가, `npm` 불가, 계정별 Quota 존재) 환경에서 **단일 중앙 웹 서버**로 사내 LLM과 공용 Skill Hub를 제공하되, **모든 파일 작업과 명령 실행은 사용자 본인의 RHEL 8 계정 공간과 지정 Workspace 경로**에서 수행하는 3단 브라우저 릴레이 플랫폼입니다.

## 아키텍처 요약

```text
[사용자 RHEL 8 (/user/<계정>)]                      [중앙 사내 서버]
  브라우저 (순수 HTML/CSS/JS, npm/CDN 0%)  ◀═HTTP/SSE═▶  FastAPI (python3.11) + SQLite (WAL + FTS5)
            │ ws://127.0.0.1:<동적포트>                        │ OpenAI API + Custom Headers
            ▼ (Origin + 1회성 토큰 인증)                       ▼
  Go 단일 바이너리 로컬 하네스 (외부 모듈 0%)             사내 LLM 추론 서버
```

## 주요 기능

- **No-sudo 1회 설치 → Seamless 연결**: `curl -s http://<서버>/install.sh | bash` 1줄로 `~/.agent-harness/`와 XDG 커스텀 URL 스킴(`<AGENT_SCHEME>://`) 등록. 이후 웹 접속만으로 자동 기동, 백그라운드 Self-update, 30분 유휴 자동 종료.
- **다중 서버·다중 사용자 보안 격리**: 동적 포트(30000~55000), `ps -ef` 토큰 노출 최소화(즉시 종료 런처 `umask 077` 파일 작성 → Go 바이너리 읽기 즉시 `unlink`), 호스트별 런타임 격리(`~/.agent-harness/run/<hostname>/`), `realpath` + Dangling Symlink 탈출 차단, 실행 중 `tool.cancel` 프로세스 그룹 강제 중단.
- **실시간 SSE 스트리밍 & 커스텀 헤더 LLM 연동**: `POST /api/chat/stream` 스트리밍 + `LLM_CUSTOM_HEADERS` 환경변수(JSON)로 사내 인증/라우팅 헤더 주입.
- **하이브리드 스킬 호출**: 채팅창 `/스킬명` 키보드 자동완성 명시적 주입 + `load_skill(slug)` Progressive Disclosure 자율 로드 + `install_hub_skill(skill_id)` Hub 스킬 즉시 로컬 설치.
- **대화 Skill화 & 공용 Skill Hub**: `[현재 대화 Skill화]` 버튼으로 LLM 증류 + 개인 경로(`/user/<계정>/`)·내부 IP·시크릿 자동 마스킹, `.md` 드래그 앤 드롭 업로드, 원클릭 로컬 설치, 계정당 1회 좋아요 토글(SQLite `BEGIN IMMEDIATE` + 복합 PK), 인기 Top 5, 태그 필터, FTS5 전문 검색.

---

## RHEL 8 폐쇄망 배포 가이드 (`python3.11` 기준)

> **주의**: RHEL 8 기본 `python` / `python3`는 `3.6.8`이므로 실행되지 않습니다. 반드시 **`python3.11`**을 사용하세요. (RHEL 8 시스템 SQLite 3.26에서 `json_each` 확장이 빠져 있어도 `server/db.py`가 자동 폴백합니다.)

### 1. [외부망 사전 준비] Python 3.11 오프라인 wheel & Go 정적 바이너리

폐쇄망에 사내 PyPI 미러가 없다면, 인터넷이 되는 환경에서 RHEL 8(x86_64) `python3.11`용 wheel을 미리 받아 `wheelhouse/` 폴더로 함께 반입합니다.

```bash
mkdir -p wheelhouse
pip download -r requirements.txt \
  --dest ./wheelhouse \
  --platform manylinux2014_x86_64 \
  --python-version 3.11 \
  --only-binary=:all:
```

Go 로컬 하네스는 **외부 모듈 의존성이 0%**입니다. 폐쇄망에 Go 1.20+가 있으면 내부에서 바로 빌드하고, 없으면 외부에서 미리 크로스 컴파일해 `harness/agent-linux-amd64` 파일만 함께 반입하세요 (`CGO_ENABLED=0` 정적 바이너리라 RHEL 8 glibc 버전 무관).

```bash
cd harness
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -ldflags="-s -w" -o agent-linux-amd64 .
```

빌드된 `harness/agent-linux-amd64` 파일이 존재하면 중앙 서버의 `GET /bin/agent`에서 자동으로 배포됩니다.

### 2. [폐쇄망 RHEL 8] `python3.11` 가상환경 생성 및 오프라인 패키지 설치

```bash
python3.11 -m venv .venv
source .venv/bin/activate

# 오프라인 wheelhouse에서 설치 (사내 PyPI가 있다면 일반 pip install -r requirements.txt 사용)
python3.11 -m pip install --no-index --find-links=./wheelhouse -r requirements.txt
```

### 3. [폐쇄망 RHEL 8] 중앙 FastAPI 웹 서버 실행

```bash
cp .env.example .env
# .env 파일에 사내 LLM_BASE_URL, LLM_MODEL, LLM_CUSTOM_HEADERS, AGENT_SCHEME 설정

# 전용 실행 스크립트 사용 (자동으로 .venv 또는 python3.11 선택, 3.6.8 오실행 방지)
bash scripts/run_server.sh
```

또는 직접 실행:

```bash
set -a && source .env && set +a
.venv/bin/python -m uvicorn server.main:app --host 0.0.0.0 --port 8080
```

### 4. 사용자 PC 1회 설치 (RHEL 8, `sudo` 불필요)

웹 UI 접속 시 상단에 표시되는 1줄 명령어를 RHEL 8 터미널에서 1회 실행합니다 (`bash` + `curl`만 사용, Python 불필요).

```bash
curl -s http://<중앙서버>:8080/install.sh | bash
```

### 5. 테스트 실행

```bash
# 중앙 서버 통합 테스트 (python3.11)
.venv/bin/python -m unittest discover -s tests -v

# Go 로컬 하네스 단위 테스트 (Go 설치 환경)
cd harness && go test -v ./...
```
