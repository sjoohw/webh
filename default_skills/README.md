# 서버 기본 제공 스킬 디렉토리 (`DEFAULT_SKILLS_DIR`)

이 디렉토리에 스킬을 넣어두면 **서버 재시작 없이** 모든 SPICEmate 사용자에게 **기본 활성화(Default ON)** 상태로 제공됩니다.
(각 사용자는 웹 UI의 `Skill` 팝업에서 개별 기본 스킬을 자유롭게 ON/OFF 할 수 있습니다.)

## 지원 형식

1. **단일 Markdown 스킬**
   - 예: `default_skills/hspice-basics.md`
2. **멀티파일(예제 코드/스크립트 포함) 스킬 폴더**
   - 예:
     ```text
     default_skills/
       sram-timing-guide/
         SKILL.md
         examples/cell_read.sp
         scripts/parse_mt.py
     ```

> 이 `README.md` 파일은 안내 전용으로 스킬 목록에서 자동 제외됩니다.
> `.env`의 `DEFAULT_SKILLS_DIR`로 사내 공용 NFS 경로 등 다른 디렉토리를 지정할 수도 있습니다.
