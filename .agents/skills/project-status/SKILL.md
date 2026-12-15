---
name: project-status
description: integration 저장소의 최근 merge, docs/의 서비스 E2E 기록, evidence로 서비스 간 검증 진행 상황(수용 완료·미실행·운영 잔여)을 요약한다. 진행 상황 질문이나 다음 E2E 작업을 고르기 전에 사용한다.
---

# 진행 상황 파악

## 1. git 증거

```sh
git fetch -q origin
git log origin/main --merges --date=short --format='%ad %s' -20
git status --short
```

## 2. 검증 기록

- `docs/*-e2e.md`·`docs/TRADING_*.md`: 시나리오별 실행 범위·결과·미실행
- `docs/evidence/`·`evidence/`: 고정 증적
- `README.md`: harness 범위와 sibling 기준
- 제품 정책 채택은 `../context/AGENTS.md`의 정책 색인으로 확인한다.

## 3. 보고 형식

| 시나리오/기능 | 대상 서비스 조합 | 실제 실행 결과 | 미실행·잔여 | 근거 |
|---|---|---|---|---|

정적 계약 검사·격리 fixture·실제 서비스 E2E·운영 수용을 섞지 않는다. 로컬 `.integration-data/` 결과는
커밋된 증적과 구분한다.
