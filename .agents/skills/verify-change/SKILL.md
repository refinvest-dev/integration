---
name: verify-change
description: integration 저장소에서 script·fixture·문서·workflow를 바꾼 뒤 커밋·PR 전에 CI와 같은 Python 단위 검사, 계약 동기화 검사, 문서 링크 검사를 실행하고 통과·실패·미실행을 구분해 보고한다.
---

# 변경 검증

CI 정본은 `.github/workflows/*.yml`이다. 이 문서와 다르면 workflow를 따른다.

## 1. 범위 확인

```sh
git status --short
git diff --stat origin/main...HEAD
```

## 2. 단위 검사(외부 프로세스 없음)

검사 의존성: `python -m pip install -r scripts/requirements-contract-sync.txt`(필요 시).

```sh
python -B -m unittest discover -s scripts -p "test_contract_*.py"
python -B -m unittest discover -s scripts -p test_publish_contract_sync.py
python -B -m unittest discover -s scripts -p test_core_migrations.py
python -B -m unittest discover -s scripts -p "test_owner_query*.py"
python -B -m unittest discover -s scripts -p test_compare_performance_baselines.py
```

변경한 script에 대응하는 `scripts/test_*.py`가 위에 없으면 그 파일도 같은 형식으로 실행한다.

## 3. 계약 동기화(E2E 전 필수)

PowerShell에서 실행한다. sibling checkout이 필요하다.

```powershell
.\scripts\verify-contract-sync.ps1            # Web 포함 E2E는 -IncludeWeb
```

## 4. E2E·smoke

서비스 프로세스와 `refinvest_integration` DB가 필요한 `run-*.ps1`·`test-*.ps1`는 사용자가 요청했거나 변경이
그 경로에 직접 영향을 줄 때만 실행한다. 실행하지 않았다면 "미실행(이유)"으로 보고한다.
integration DB 이외에는 destructive 작업을 하지 않는다.

## 5. 문서 링크

```sh
python -B scripts/check-doc-links.py --changed   # 전체 검사는 인수 없이 실행
```

## 6. 보고

명령마다 통과·실패(핵심 출력)·미실행(이유)을 구분한다. 실패한 E2E run을 성공으로 해석하지 않으며
실패 원인은 로그와 integration DB에서 확인한다(AGENTS.md 3절).
