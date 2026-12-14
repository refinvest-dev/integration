# 삭제 Worker 전환 전 요청 점검

[삭제 전환 리허설](account-book-deletion-cutover-e2e.md)은 Core 접수 요청의 조회·재시도가 Go 전환 후에도
가능하고, Go Worker가 그 요청을 선점하지 않는 것을 확인했다. 이 점검은 같은 DB에서 전환 전후 미완료 요청을
비교하고 처리 주체가 불명확한 요청을 찾는다.

## 실행

loopback `refinvest_integration`과 대상 스키마를 사용한다. `$computePython`에는 `psycopg`가 설치된
Python 실행 파일 경로를 지정한다. `-B` 다음의 스크립트에 필요하면 `--environment-file`을 넘긴다.

```powershell
& $computePython -B scripts/trading_deletion_handoff_inventory.py --schema tnorm_example
```

한 번의 읽기 전용 `REPEATABLE READ` 트랜잭션에서 스키마, 요청, Go 접수 근거, lease를 읽는다.
JSON에는 관찰 시각, 분류별 수, 검토할 요청 ID와 상태를 담는다. 정상 완료 영수증은 목록에서 생략한다.
종료 코드 `0`은 이번 snapshot에서 보류 사유를 발견하지 않았다는 뜻이다. `2`는 보류 사유 관찰,
`1`은 연결·스키마·조회 실패다.

## 분류와 처리 주체

| 관찰 결과 | 전환 전에 확인할 사항 |
|---|---|
| `NEEDS_CORE_DISPOSITION` | Go 접수 근거가 없는 Account·Book 요청이다. Core가 접수한 요청인지 확인하고, 기존 Core 처리 또는 검증된 복구 경로를 정한다. |
| `CORE_ONLY_PENDING` | Raw-only 또는 ImportSession 삭제다. 공유 Core Worker 중단 전에 기존 요청의 처리 주체와 이후 신규 접수 경로를 각각 정한다. |
| `GO_PENDING_CANDIDATE` | Go의 Record 작업 집합, tombstone, Account 제어 행과 Book의 원 parent, Analysis·재처리 인벤토리가 원 요청과 일치한다. Go Worker의 담당 범위로 검토한다. |
| `FAILED_NEEDS_DISPOSITION`, `NEEDS_RECOVERY_REVIEW` | 실패, 기존 복구 요청 또는 범위 근거가 불완전한 요청이다. 원 요청·멱등 키·체크포인트를 보존하고 복구 여부를 결정한다. |
| `INCOMPLETE_GO_SCHEMA`, `INCONSISTENT_GO_PROVENANCE`, `UNSUPPORTED_GO_RUN_SCOPE` | 불완전한 적용, 요청 근거 불일치 또는 Analysis·재처리 Run이 포함된 케이스다. 현재 Account·Book Worker의 자동 처리로 간주할 수 없다. |

활성 lease와 token·만료 시각의 불일치는 분류와 별개로 전환 보류 사유다. 만료 lease는 다른 요청 근거와
함께 검토한다. 이 보고서는 작업 집합·체크포인트의 실제 부재, 다음 재시도 시각, 외부 파일이나 backup의
물리 삭제를 검증하지 않는다.

## 전환 전 확인 순서

1. 기존 Core가 삭제의 유일한 쓰기 주체인 동안 신규 접수 경로와 미완료 요청을 범위별로 재고 조사한다.
   Go로 넘길 수 없는 요청을 Core에서 완료하거나 별도 복구 경로에 배정한다.
2. 신규 쓰기를 차단하고 Core Writer·Worker 종료와 DB 연결 반환을 확인한 뒤 같은 스키마에서 다시 점검한다.
   행이 비어 있어도 Raw-only·ImportSession의 신규 접수·처리 주체는 별도로 확인한다.
3. 필요한 Go Worker와 공유 DB·파일 인계 증거를 함께 확인하고 전환을 판단한다. Core의 기존 삭제 선점 SQL은
   Go 접수 여부로 대상을 제한하지 않으므로, Go가 접수한 뒤에는 Core 삭제 Worker를 그대로 재기동해서는 안 된다.

운영 DB 대신 통합 fixture에서 이 절차를 검증한다. 스크립트는 결과를 보고하며 Worker 토글이나 데이터 이관은
수행하지 않는다.

[2026-12-15 검증 증적](../evidence/deletion-handoff-inventory/2026-12-15-live-postgres.json)에 서비스 리허설의
세 snapshot과 별도 PostgreSQL fixture의 Raw-only·ImportSession·lease·읽기 전용 검증 결과를 기록했다.
