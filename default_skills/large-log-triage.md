---
name: large-log-triage
title: 대용량 HSPICE 로그(.lis/.sp/.log) 선검색·후확대 분석 가이드
description: 대용량 .lis, .log, .sp, .csv 파일을 컨텍스트 폭발 없이 grep_file과 read_file(구간/tail)로 효율적으로 분석하는 표준 절차
tags: [hspice, lis, debug, performance]
---

# 대용량 HSPICE 파일 분석 절차 (Search-First Triage)

`.lis`, `.log`, `.sp`, `.csv`, `.mt0` 등 대용량 파일을 다룰 때는 **절대 전체를 통째로 읽지 말고** 아래 4단계 순서를 따릅니다.

## 1단계: 결과 요약(Tail) 및 헤더(Head) 먼저 확인
- 먼저 `read_file(path, tail_lines=100)`으로 파일 끝부분의 `job concluded` / `job aborted`, 총 실행 시간, 최종 수렴/에러 요약을 확인합니다.
- 필요 시 `read_file(path, start_line=1, end_line=60)`으로 HSPICE 버전, `.option`, `.lib`/`.include` 구성을 파악합니다.

## 2단계: 우선순위 키워드로 `grep_file` 스캔
1. **치명적 에러 / 수렴 실패**:
   - `grep_file(path, pattern="\\*\\*error\\*\\*|aborted|no convergence|timestep too small|singular matrix|unable to find", context_lines=2)`
2. **경고 / 모델·노드 문제**:
   - `grep_file(path, pattern="\\*\\*warning\\*\\*|not found|clamped|out of range|floating", context_lines=1)`
3. **측정(.measure) / 코너(.alter) 결과**:
   - `grep_file(path, pattern="failed|alter#|temper=|transient analysis|dc transfer", context_lines=1)`

## 3단계: 최초 원인(Root Cause) 1곳만 정밀 확대
- SPICE 로그는 **첫 번째 에러** 하나 때문에 뒤로 수백 개의 연쇄 에러가 발생하는 경우가 많습니다.
- `grep_file`이 알려준 **가장 이른 에러 줄 번호** 전후 ±30줄만 `read_file(path, start_line=N-30, end_line=N+30)`로 정밀 확인합니다.

## 4단계: 다수 코너/수치 집계는 MCP 또는 로컬 스크립트로 오프로드
- `hspice-mcp`의 `parse_hspice_results` 툴이 연결되어 있으면 `.mt0`/`.lis` 수치 파싱에 우선 사용합니다.
- 수백 줄 이상의 수치 추출·표 정리가 필요하면 생 텍스트를 읽지 말고 `run_cmd`로 간단한 `python`/`awk` 스크립트를 실행해 요약 결과만 받아옵니다.
