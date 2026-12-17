# 서버 제공 스킬 디렉토리 (`SERVER_SKILLS_DIR`)

이 디렉토리는 **카테고리 단위(`Default/` + Tech별 폴더)** 로 스킬을 관리합니다.
폴더를 추가하거나 파일을 넣으면 **서버 재시작 없이** 즉시 웹 UI `Skill` 팝업에 반영됩니다.

## 폴더 구조

```text
skills/
  Default/                        # 기본 카테고리 (전 사용자 Default ON, 개별/전체 OFF 가능)
    large-log-triage.md           # 단일 Markdown 스킬
    skill-authoring/SKILL.md      # Skill 작성·개선 가이드 (Skill화 때 LLM이 먼저 읽음)
    common-kit/                   # 멀티파일(예제 코드/스크립트 포함) 스킬 폴더
      SKILL.md
      examples/run.sp
  <TECH_A>/                       # Tech 단위 카테고리 (Default OFF, 사용자가 원클릭 ON)
    corner-guide.md
    sram-margin/
      SKILL.md
      scripts/parse.py
  <TECH_B>/                       # 다른 Tech 폴더 (폴더명이 곧 카테고리명)
    ...
```

## 동작 규칙
- **`Default/` 폴더**: 모든 사용자에게 **기본 활성화(ON)** 되며, 웹 UI에서 카테고리 전체 또는 개별 스킬을 끌 수 있습니다.
- **그 외 하위 폴더 (Tech 단위)**: 폴더명이 그대로 카테고리 이름이 되며 **기본 비활성화(OFF)** 상태로 노출됩니다. 사용자가 담당 Tech 카테고리 스위치를 켜면 해당 Tech 스킬 전체가 활성화됩니다.
- 서로 다른 Tech 폴더 안에 같은 파일명(예: `corner-guide.md`)이 있어도 `<Tech>/<slug>`로 자동 구분되어 충돌하지 않습니다.
- 각 폴더의 `README.md`는 안내 전용으로 스킬 목록에서 자동 제외됩니다.
- `.env`의 `SERVER_SKILLS_DIR`로 사내 공용 NFS 경로를 지정해 운영할 수 있습니다. (기존 `DEFAULT_SKILLS_DIR`도 하위 호환)
- 이 폴더는 그대로 두고 다른 폴더를 **추가**하려면 `SERVER_SKILLS_EXTRA_DIRS`에 쉼표로 지정합니다(예: `../sharedworkspace/skills`). 추가 폴더도 같은 구조(`Default/` + Tech 폴더)이며, 같은 이름의 스킬이 있으면 이 폴더(`SERVER_SKILLS_DIR`) 쪽이 우선합니다.
