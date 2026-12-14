# Account·Book 삭제 전환 리허설

기존 [Account·Book 생성·조회 전환 리허설](owner-query-service-e2e.md#accountbook-통합-전환-리허설)의 Core 종료,
DB 연결 반환, Go 기동 순서를 DELETE에 적용한다. 기존 상태 GET은 같은 PostgreSQL에서 원 요청을 읽는다.

## 실행

Core와 Go는 [Account·Book 삭제 서비스 검증](account-deletion-main-e2e.md)에 명시된 버전 이상이 필요하다.
`$computePython`에는 Compute 실행 의존성과 `requests`·`cryptography`를 갖춘 Python을 지정한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode account-book-delete-cutover -PythonPath $computePython
```

하네스는 Web을 포함한 계약 선행 검사와 격리 PostgreSQL의 실제 Core Flyway 이력을 검증한다.
각 단계에서 요청·멱등 매핑·체크포인트 변경의 DB 작성 주체를 기록하고 만든 스키마와 프로세스를 정리한다.
독립 Book과 Account Worker에 두 실행 모드를 각각 지정한다.

## 수용 시나리오

1. Core로 Book 하나와 별도 Account 하나의 DELETE를 접수한다. 이 요청을 고정 상태로 관찰하기 위해
   fixture에서는 Core 삭제 Worker를 끈 상태로 시작한다.
2. 기존 Core 프로세스 종료와 DB 연결 반환을 확인한 뒤 Go 저장소와 권위 fixture를 적용한다.
   같은 키와 상태 GET이 원 요청의 ID·시각·count를 반환하고, Go 중단 시 두 DELETE가 502로 종료되는지 확인한다.
3. Go에서 별도의 Book 삭제를 접수한 뒤 같은 부모의 Account 삭제를 접수한다. Account Worker가 독립 Book을
   선점하거나 제거하지 않고 대기하도록 확인한다. Book Worker 완료 후 Account Worker를 재기동해 저장된 요청에서
   독립 Book의 완료 증거를 확인하고, 남은 Book과 Account를 정리하는지 검사한다.
4. 삭제된 두 Go 요청의 완료 영수증을 같은 키로 재조회한다. 쓰기 추적으로 전환 전 Core와 전환 후 Go API·Worker를 확인하고,
   Core의 원 미완료 요청·멱등 매핑과 Flyway 이력이 보존됐는지 대조한다.

이번 리허설의 Core 요청에는 Go가 접수할 때 생성하는 작업 집합이 없다. Go Worker는 해당 요청을 선점하지 않는다.
운영 전환 전에는 Core 잔여 요청의 완료 또는 검증된 복구 경로와 책임을 정해야 한다. 공유 Core Worker를 중단하는 시점에는
Raw-only와 ImportSession 삭제의 신규·미완료 요청도 함께 분류해야 한다. [읽기 전용 요청 점검](trading-deletion-handoff-inventory.md)에서 보류 사유를 확인할 수 있다.

이 시나리오는 정규화 Run·Analysis·재처리 Run이 없는 합성 데이터와 빈 Compute schema를 사용한다.
정규화·원본 정리는 [삭제 서비스 검증](account-deletion-main-e2e.md)의 별도 실행 증적을 참고한다.
운영 스키마·파일 이동, 활성 Core lease 인계와 백업의 실제 만료는 별도 범위다.

[2026-12-15 실행 증적](../evidence/account-book-deletion-cutover/2026-12-15-service-e2e.json)에 삭제 전환 8개와
생성·조회 전환 회귀 7개 결과, 검증한 커밋, 실제 쓰기 주체와 스키마 정리를 기록했다.
