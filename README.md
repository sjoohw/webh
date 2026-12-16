<div align="center">

<img src="web/static/logo.svg" width="84" alt="DVCmate logo" />

# DVCmate

**VWP에서도 LLM을 손쉽게. 여러분의 노하우를 LLM에게 알려주고 맘껏 시켜 보세요.**

폐쇄망에서 쓰는 DVC 엔지니어용 AI 에이전트 워크벤치.<br/>
LLM과 대화하면 내 계정, 내 작업 폴더에서 파일을 읽고 명령과 시뮬레이션을 실행해 결과를 정리해 줍니다.<br/>
HSPICE 회로 시뮬레이션, TEG 레이아웃, TCAD 소자·공정 시뮬레이션의 노하우를 **Skill**로 저장해 팀과 나눕니다.

![Web UI](https://img.shields.io/badge/Web_UI-v1.9.0-0f766e?style=flat-square) ![Agent](https://img.shields.io/badge/Local_Agent-v1.8.0-1e3a8a?style=flat-square) ![Python](https://img.shields.io/badge/FastAPI-Python_3.9+-3776ab?style=flat-square&logo=python&logoColor=white) ![Go](https://img.shields.io/badge/Go-stdlib_only-00add8?style=flat-square&logo=go&logoColor=white) ![Frontend](https://img.shields.io/badge/Frontend-Vanilla_JS_·_no_npm-f7df1e?style=flat-square&logo=javascript&logoColor=black) ![Themes](https://img.shields.io/badge/Themes-14-c2410c?style=flat-square)

[구성](#-dvcmate-구성) · [주요 기능](#-주요-기능) · [Skill Hub](#-skill-hub) · [테마](#-14가지-테마) · [동작 방식](#-동작-방식) · [시작하기](#-시작하기) · [개발 문서](docs/DEVELOPMENT.md)

<br/>

<img src="docs/images/chat.png" alt="DVCmate 채팅 화면: TEG 측정 데이터에서 DUT별 Vth·Ion을 뽑아 표로 정리" width="900" />

</div>

---

## 🧩 DVCmate 구성

DVCmate는 DVC 업무 세 Domain을 한곳에서 다루는 통합 워크벤치입니다. 각 Domain에는 전용 화면(전문 UI)이 있고, Skill은 Domain별로 나뉘어 Skill Hub에서 함께 관리합니다.

| Domain | 하는 일 | 전문 UI |
|---|---|---|
| **HSPICE** | 넷리스트 작성, 코너·PVT 시뮬레이션, `.lis`/`.mt0` 결과 정리 | 이 웹 화면 (채팅 · Skill Hub · Jobs 패널) |
| **TEG** | TEG 레이아웃(GDS) 작성·검증, DUT·pad 배치 | TEGmate (통합 준비 중) |
| **TCAD** | 소자·공정 시뮬레이션 셋업과 결과 분석 | TCADmate (통합 준비 중) |
| **공통** | 로그 분석, 측정 데이터 정리처럼 Domain에 매이지 않는 작업 | 모든 화면 |

상단의 TEGmate · TCADmate 버튼은 각 전문 UI로 가는 바로가기이며, 통합이 끝나면 활성화됩니다. 그 전에도 채팅은 일반 파일·명령 작업을 모두 수행하고, Domain별 Skill을 골라 씁니다.

---

## ✨ 주요 기능

<table>
<tr>
<td width="50%" valign="top">

### 🧠 진짜 일을 하는 에이전트
LLM이 **내 OS 계정과 내 Workspace 폴더**에서 직접 파일을 읽고 쓰고, 명령과 시뮬레이션(HSPICE 등)을 실행합니다. 결과는 표와 그래프로 정리합니다.
- 작업 단계 체크리스트와 사고 흐름 요약
- 코너·조건이 모호하면 선택지 카드로 되묻기
- 실행 결과 플롯과 이미지 바로 보기, LLM의 이미지 확인
- 표는 클릭 한 번으로 엑셀에 붙여넣기

</td>
<td width="50%" valign="top">

### 🛡️ 안심하고 맡기기
- **Plan 모드**: 읽기만 하며 계획부터 세우기
- **실행 전 승인**에서 수동 또는 스마트 승인을 선택합니다. 스마트 승인은 작업 폴더 내 일반 파일 신규 생성과 허용 목록에 있는 읽기 전용 명령을 자동 실행합니다.
- 외부 파일 접근, 덮어쓰기, 단일 파일 삭제, 복합 셸 명령 및 MCP 호출은 별도 확인이 필요합니다. 자율 실행은 해당 요청을 보류하고 종료합니다. 재귀 삭제와 시스템 파괴 명령은 차단합니다.
- Workspace 밖 경로 접근 차단, 업로드 스킬의 경로·IP·비밀값 자동 마스킹
- 사용자 식별은 OS 계정 기준

</td>
</tr>
<tr>
<td valign="top">

### ⚡ 여러 일을 동시에
- 여러 세션을 동시에 실행하고, 백그라운드 세션의 진행 상태를 배지로 표시
- 실행 중에 방향을 보정하는 **Steer**, 끝나면 이어서 할 **예약 큐**
- 목표와 종료 시각만 주면 밤새 반복하는 **자율 실행**
- 새로고침해도 진행 중인 응답에 자동으로 다시 연결
- 작업이 끝나거나 승인이 필요하면 브라우저 알림

</td>
<td valign="top">

### 🔧 현장 친화적
- 대화가 길어지면 자동 압축(256K 한도, 200K에서 압축)
- 파일 탐색기, `gedit`으로 열기, 결과 파일 미리보기
- **Jobs 패널**에서 시뮬레이션 Job과 스케줄러 상태 모니터링
- `/btw` 샛길 질문, `@파일` 자동완성, 되감기와 세션 분기

</td>
</tr>
</table>

---

## 📚 Skill Hub

> 한 번 잘 해낸 작업을 **Skill**(`SKILL.md`)로 저장하면, 다음부터는 LLM이 필요할 때 알아서 꺼내 씁니다.

<div align="center">
<img src="docs/images/skill-hub.png" alt="Skill Hub: Domain(HSPICE·TEG·TCAD·공통)과 카테고리·태그 필터, 인기 스킬 Top 5, 스킬 카드" width="900" />
</div>

- **대화를 그대로 Skill로**: 채팅 하단의 `Skill화` 버튼으로 현재 대화를 재사용 가능한 스킬 문서로 추출합니다. LLM은 기본 스킬 `skill-authoring`(Anthropic skill-creator 원칙 기반)의 작성 기준을 따르고, 다시 쓸 만한 절차가 나오면 먼저 Skill화를 제안합니다. name·description이 없는 SKILL.md는 저장 전에 되돌려 고치게 합니다.
- **Domain과 카테고리**: 스킬은 먼저 **Domain**(HSPICE · TEG · TCAD · 공통)으로, 그 안에서 카테고리(공정/Tech)로 나뉩니다. Domain은 스킬 frontmatter의 `domain:` 한 줄로 정하며, 없으면 HSPICE입니다.
- **찾기와 받기**: 전문 검색, Domain·카테고리·태그 필터, 인기순·사용순 정렬, Top 5, 상위 기여자를 제공합니다. `받기`를 누르면 내 PC 스킬로 설치됩니다.
- **자동 활용 (Domain 우선)**: 질문 키워드로 Domain을 먼저 추정해(예: netlist·`.lis` → HSPICE, GDS·KLayout·pad → TEG, sdevice·mesh·도핑 → TCAD) 그 Domain과 공통 스킬만 후보로 두고, 그 안에서 관련 스킬을 LLM이 스스로 찾아 읽습니다. Domain을 특정할 키워드가 없으면 전체에서 고릅니다.
- **사용 기록과 LLM 별점**: 설치·LLM 읽기·실제 사용 횟수를 사용자/LLM별로 집계합니다. 스킬을 쓴 LLM이 1~5점과 의견을 남기며(답변이 끝난 뒤 한가할 때 일부 대화만 평가), 미리보기에서 점수 분포와 많이 나온 의견 Top 3를 볼 수 있습니다.
- **함께 다듬기**: 버전 관리(`1.0 → 1.1`)와 업데이트 알림, 공동 작성자, 예제 스크립트를 담은 `.zip` 패키지를 지원합니다.
- **유사 스킬 안내**: 정말 비슷한 스킬만 골라 보여 주므로 중복 등록을 줄입니다.

<table>
<tr>
<td width="55%"><img src="docs/images/comments.png" alt="스킬 댓글과 답글" /></td>
<td width="45%" valign="top">

### 💬 댓글과 알림
- 스킬마다 **댓글과 답글**(2단계)을 남길 수 있습니다.
- 내 스킬(공동 작성 포함)에 댓글이 달리거나 내가 참여한 스레드에 답글이 달리면 상단바 🔔에 알림이 옵니다.
- "이 스킬 질문에 답글 달아줘"처럼 **LLM에게 부탁**할 수도 있습니다. 실제 등록 전에는 항상 사용자 확인을 받습니다.

</td>
</tr>
</table>

---

## 🎨 14가지 테마

업무 도구 느낌부터 추억의 메신저와 OS까지, 상단 테마 버튼에서 한 번에 바꿉니다. 순수 CSS로 만들어서 추가 로딩이 없습니다.

<div align="center">
<img src="docs/images/themes.png" alt="테마 미리보기: 다크, 파형 뷰어, 엑셀 시트, 카카오톡, Win98, WinXP, DOS, PC통신 블루" width="900" />
</div>

| 그룹 | 테마 |
|---|---|
| **Basic** | 라이트 · 다크 |
| **Office** | 공학노트 · 파형 뷰어 · 엑셀 시트 · 한글 문서 |
| **Retro** | 카카오톡 · 네이트온 · 버디버디 · 싸이월드 · Win98 · WinXP · DOS · PC통신 블루 |

---

## 🏗️ 동작 방식

중앙 서버는 **LLM 대화와 Skill Hub만** 담당합니다. 파일 작업, 명령, 시뮬레이션은 모두 **사용자 본인 계정의 로컬 에이전트**가 실행합니다. opencode·Hermes 같은 외부 에이전트도 같은 지침과 Skill을 받아 쓸 수 있습니다([사용법](web/static/help_agents.html)).

```mermaid
flowchart LR
    subgraph PC["👤 사용자 환경 (본인 OS 계정)"]
        B["🌐 브라우저<br/>Vanilla HTML/CSS/JS"]
        A["⚙️ 로컬 에이전트<br/>Go 단일 바이너리"]
        M["🔌 팀 MCP 도구<br/>(예: 시뮬레이션 Job 관리)"]
        W[("📁 Workspace")]
    end
    subgraph SV["🏢 중앙 서버"]
        F["FastAPI<br/>채팅 · Skill Hub"]
        D[("SQLite<br/>WAL + FTS5")]
    end
    L["🤖 사내 LLM"]

    B <-->|HTTP / SSE| F
    F <--> D
    F <-->|OpenAI 호환 API| L
    B <-->|"WebSocket (127.0.0.1)"| A
    A -->|stdio JSON-RPC| M
    A -->|읽기 · 쓰기 · 실행| W
```

| 특징 | 설명 |
|---|---|
| **빌드 도구 없음** | 프론트엔드는 npm, 번들러, CDN 없이 순수 JS입니다. 에이전트는 Go 표준 라이브러리만 쓰는 정적 바이너리입니다. |
| **설치 한 줄** | `sudo` 없이 한 줄로 설치합니다. 서버 버전이 바뀌면 에이전트가 자동으로 업데이트됩니다. |
| **권한 분리** | 서버는 사용자 파일에 접근하지 않습니다. 모든 로컬 작업은 사용자 계정 권한으로, 등록한 Workspace 안에서만 실행됩니다. |
| **가벼운 운영** | SQLite 하나로 운영합니다. 알림은 기존 접속 확인 요청에 함께 실려 와서 추가 폴링이 없습니다. 사용자별 LLM 요청 속도(RPM)도 조절합니다. |

---

## 🚀 시작하기

Linux 로컬 하네스 v1.8.0은 추가 설치 없이 사용할 수 있습니다. 서버와 하네스를 함께 업데이트하세요.

- 하네스가 시작 후 처음 명령을 검사할 때 `/usr/bin/bwrap`과 네임스페이스 사용 가능 여부를 확인합니다. 가능하면 자동 명령은 읽기 전용 작업 폴더에서 네트워크 없이 실행합니다. 승인한 셸은 작업 폴더를 수정하고 외부 파일을 읽을 수 있습니다. 격리 실행이 실패해도 일반 셸로 재시도하지 않습니다.
- Bubblewrap이 없거나 네임스페이스 사용이 제한되면 단순 조회 명령만 셸 없이 자동 실행합니다. 나머지 허용 가능한 명령은 **격리 없음** 경고와 함께 매번 확인합니다. 승인한 스크립트는 로그인 계정 권한으로 작업 폴더 외부도 변경할 수 있습니다. 명령 패턴 검사만으로 스크립트 내부의 동작까지 차단할 수는 없습니다.
- 외부 파일 도구 접근은 대상별로 승인합니다. 별도 프로세스인 MCP 서버는 셸 격리 범위에 포함되지 않습니다.

**1. 중앙 서버** (Python 3.9+)

```bash
cp .env.example .env        # LLM 엔드포인트, 관리자 계정 등 설정 (커밋 금지)
pip install -r requirements.txt
bash scripts/run_server.sh  # csh/tcsh 환경이면 ./run_server.csh
```

**2. 사용자 PC** (1회, `sudo` 불필요)

```bash
curl -s http://<중앙서버>:8080/install.sh | bash
```

**3.** 브라우저에서 서버 주소를 열고 Workspace(작업 폴더)를 등록한 뒤 대화를 시작합니다.

> `.env` 항목, 팀 MCP 도구 연동, 에이전트 빌드, API 레퍼런스는 <b><a href="docs/DEVELOPMENT.md">개발·운영 문서</a></b>에 있습니다.

---

## 🧪 테스트

```bash
python -m pytest -q tests                                     # 중앙 서버 통합 테스트
node --check web/static/app.js && node --check web/static/relay.js
cd harness && go test ./...                                   # 로컬 에이전트 (GitHub Actions에서도 자동 실행)
```

<div align="center">
<sub>Made for DVC engineers (HSPICE · TEG · TCAD) · 스크린샷은 가상의 예제 데이터입니다.</sub>
</div>
