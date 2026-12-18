# Go Normalization Worker 서비스 검증

Go가 업로드·접수한 Run을 Core의 정규화 scheduler 없이 Go Normalization Worker와 실제 Compute가 발행·ACK까지
처리하는지 확인한다. 공개 요청은 Core Main의 중계(`import-create`·`import-artifact-upload`·`import-validate`)를 지난다.

- Go [#245](https://github.com/refinvest-dev/trading-review-api/pull/245)(기본 꺼진 `normalization` Worker 모드와
  API의 grant 다운로드 경로), [Go 격리 검증 기록](https://github.com/refinvest-dev/trading-review-api/blob/46b44ec47450e0b3b05f9b9594e3d90c88fed49b/engineering/NORMALIZATION_WORKER_VERIFICATION.md)
- 접수까지의 흐름은 [Import validate 서비스 검증](import-validate-main-e2e.md)의 하네스를 그대로 쓴다.

이 검증은 임시 schema의 시험이며 운영 활성화나 ADR-097 단일 writer 인계가 아니다.

## 구성

| 프로세스 | 구성 |
| --- | --- |
| Core Main | 세 중계를 선택. 정규화 scheduler는 끔. Raw 저장소·키는 Go와 **분리** |
| Go API | 업로드·validate와 `normalizationArtifactGrantsEnabled=true`(grant `baseURL`은 Go API의 https origin) |
| Go Worker | `TRADING_REVIEW_WORKER_MODE=normalization`. `INTERVAL`·`POLL_INTERVAL`만 500ms, timeout·lease는 기본값 |
| Compute API·Worker | API는 fixture CA의 TLS. `REFINVEST_TRADING_REVIEW_ARTIFACT_HOSTS`는 Go API host 하나, `SSL_CERT_FILE`은 fixture CA |

Core에 `refinvest.trading-review.normalization.scheduler-enabled`가 있으면 `false`로 둔다. 없는 Core는
`refinvest.compute.enabled=false`로 끄며, 이때는 Backtest dispatch도 함께 꺼진다. 어느 쪽을 썼는지는 증적의
`coreNormalizationScheduler`에 남는다. 두 경우 모두 `TradingNormalizationDispatchScheduler` bean이 없는지
`/actuator/beans`로 확인한다. switch를 쓴 경우에는 Backtest의 `ComputeDispatchScheduler` bean이 남아 있는지도 확인한다.

Compute의 artifact host에는 Core가 없고 Core의 Raw 저장소에는 원본이 없다. 따라서 grant가 소비되고 Run이 발행되면
원본은 Go API에서 내려받은 것이다.

## 실행

[Import validate 서비스 검증](import-validate-main-e2e.md#실행)과 같은 준비가 필요하다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode normalization-worker -PythonPath $computePython `
    -ContextPath $context -CorePath $core -GoPath $go -ComputePath $compute -WebPath $web
```

하네스는 Go의 `cmd/api`와 `cmd/worker`를 빌드한다. 이미 빌드한 Worker는 `owner_query_e2e.py`의
`--go-worker-binary`로 지정한다.

## 검증 범위

1. Go가 접수한 Run은 Compute가 떠 있어도 Go Worker가 없으면 `DISPATCH_PENDING`, dispatch `PENDING` 0회로 남고
   grant와 Compute 작업이 생기지 않는다(5초 관찰).
2. Worker 시작 전에 접수한 Run과 실행 중에 접수한 Run이 각각 Session `ACCEPTED`, Run `PUBLISHED`,
   LedgerRevision 1개, ACK `ACKNOWLEDGED`까지 간다. 원본 두 개의 grant는 각각 1회 발급·1회 소비다.
3. Compute 쪽은 작업 1개 `COMPLETED`, terminal payload의 `PERSISTED` ACK 기록을 확인한다.
4. Core의 Session GET이 `ACCEPTED`와 `createdLedgerRevisionId`를 읽고, 같은 키 replay는 `ACCEPTED`, 새 키는
   `409 RESOURCE_STATE_CONFLICT`다.
5. Worker는 발행한 Run의 staging 행과 spool 파일을 지우고, 두 Run 뒤에도 `/readyz`가 `200`이다.

## 확인하지 않은 범위

다음은 이 실행으로 검증하지 않았으며 통과로 읽지 않는다.

- 승인된 release·pin catalog. 실행 가능한 Compute VersionSet으로 만든 합성 catalog를 썼다.
- Go Worker의 종료 drain, 재시작, lease 만료·재시도, Compute 실패·grant 갱신, 삭제와의 겹침, 중복 Worker.
- Core scheduler와 Go Worker를 함께 켠 구성의 경합, 진행 중 Core Run의 인계.
- 발행한 Ledger 값의 정확성. record가 생겼는지만 확인했다.
- ACK 뒤 Compute의 terminal payload purge. Compute cleanup 프로세스를 띄우지 않았다.
- 운영 TLS·secret 배포, 저장소 공유, 외부 Object Storage, 운영 DDL, Linux CI, 브라우저 UI.
