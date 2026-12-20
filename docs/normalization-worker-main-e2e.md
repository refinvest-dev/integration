# Go Normalization Worker 서비스 검증

Go가 업로드·접수한 Run을 Core의 정규화 scheduler 없이 Go Normalization Worker와 실제 Compute가 발행·ACK까지
처리하는지 확인한다. 공개 요청은 Core Main의 중계(`import-create`·`import-artifact-upload`·`import-validate`)를 지난다.

- Go [#245](https://github.com/refinvest-dev/trading-review-api/pull/245)(기본 꺼진 `normalization` Worker 모드와
  API의 grant 다운로드 경로), [Go 격리 검증 기록](https://github.com/refinvest-dev/trading-review-api/blob/46b44ec47450e0b3b05f9b9594e3d90c88fed49b/engineering/NORMALIZATION_WORKER_VERIFICATION.md)
- 접수까지의 흐름은 [Import validate 서비스 검증](import-validate-main-e2e.md)의 하네스를 그대로 쓴다.

Go가 접수에 기록할 결과 쌍은 `-ResultVersion`으로 고른다. 기본은 V1이며 `V2`는 `TRADING_NORMALIZATION_RESULT_V2`·
`TRADING_NORMALIZATION_RESULT_HASH_V2`를 `importValidateSettings.resultVersionPin`에 넣는다. 다른 `-CoreMode`는 V2를 거절한다.
V2의 책임과 수용 조건은 [Go 결과 V2 설계](https://github.com/refinvest-dev/trading-review-api/blob/9f638a8228d2a1b2d95d60001d049c33ef903175/docs/design/normalization-worker/result-v2-supplement.md)를 따른다.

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

## 결과

### 결과 V2와 V1 회귀

2026-12-21 로컬 Windows에서 V2와 V1이 각각 시나리오 6개를 통과했다. Go `9f638a8`, Core `5e1fa9c`, Context `020f6d6`,
Compute `a1c3e52`, Web `272fe8d`의 `origin/main`과 integration `cf7c39c`이며 모두 clean clone이다.

| 선택 | Compute 작업·Run·Dispatch·Revision의 쌍 | Revision당 ReviewUnit / 보충 행 | 결과 |
| --- | --- | --- | --- |
| V2 | V2 | 1 / 1 | Run 2개 `ACCEPTED`·`PUBLISHED`·ACK `ACKNOWLEDGED` (NV2-A17) |
| V1(기본) | V1 | 1 / 0, 보충 table 전체 0 | 위와 같음 (서비스 수준의 NV2-A02) |

**Go Worker의 DB 역할은 superuser다.** 임시 schema를 만든 역할로 로그인하며 RLS를 우회하고 보충 table을 소유한다. 따라서 이
실행은 제한된 운영 역할에 `trading_ledger_analytics_supplement`의 `INSERT`·`SELECT` 권한이 있는지 보여 주지 않는다.

앞선 V1 1회는 Core·Go 기동 직후의 첫 Session 생성이 `503`이어서 실패했다. 원인은 확인하지 못했고 같은 commit의 재실행은
통과했다. 상세 관찰값과 실패 기록은 [V2 실행 증적](../evidence/normalization-worker-main/2026-12-21-result-v2-service-e2e.json)에 있다.

### 결과 V1 최초 검증

2026-12-19 로컬 Windows에서 두 Core 구성 모두 시나리오 5개가 통과했다.

| Core | 정규화 scheduler를 끈 방법 | 결과 |
| --- | --- | --- |
| `1aef762`([core-api#206](https://github.com/refinvest-dev/core-api/pull/206), 병합 `449db38`과 같은 tree) | `scheduler-enabled=false`, Backtest scheduler 유지 | Run 2개 `ACCEPTED`·`PUBLISHED`·ACK `ACKNOWLEDGED` |
| `fca3440`(설정 추가 전) | `refinvest.compute.enabled=false` | 위와 같음 |

Go `46b44ec`, Context `0054ec2`, Compute `a1c3e52`, Web `a540148`이다. 앞선 1회는 하네스가 ACK 직후의 Compute payload
purge까지 요구해 실패했다. purge는 띄우지 않은 Compute cleanup 프로세스의 일이라 조건을 뺐으며 제품 코드와 row는 고치지
않았다. 상세 관찰값과 commit은 [실행 증적](../evidence/normalization-worker-main/2026-12-19-service-e2e.json)에 있다.

## 실행

[Import validate 서비스 검증](import-validate-main-e2e.md#실행)과 같은 준비가 필요하다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode normalization-worker -PythonPath $computePython `
    -ContextPath $context -CorePath $core -GoPath $go -ComputePath $compute -WebPath $web
```

결과 V2는 같은 명령에 `-ResultVersion V2`를 더한다. `owner_query_e2e.py`를 직접 실행할 때는 `--result-version V2`다.

Windows PowerShell 5.1에서 launcher의 stderr를 `*>`·`2>&1`로 돌리지 않는다. 실패하면 첫 stderr 줄에서 script가 중단되어
하네스의 프로세스·schema·키 정리가 실행되지 않는다.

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
6. Compute 작업, Run, Dispatch, Revision의 결과 쌍이 선택한 쌍이다. V2는 Revision의 ReviewUnit마다 보충 행이 하나 있고
   section digest에 `ANALYTICS_INPUT_SUPPLEMENT`가 있다. V1은 보충 행과 그 section이 없다.

## 확인하지 않은 범위

다음은 이 실행으로 검증하지 않았으며 통과로 읽지 않는다.

- 제한된 DB 역할의 권한. Go Worker가 superuser로 실행됐다.
- V2의 ReviewUnit 여러 개, 제외 unit, allocation 없는 unit, ReviewUnit 없는 Revision. fixture는 ReviewUnit 1개를 만든다.
- V2 보충 행의 내용과 section hash. 쌍, 행 수, ReviewUnit ID만 확인했다.
- NV2-A02 중 V1의 key·hash·저장 행이 V2 도입 전과 같은지의 비교. V1은 발행 흐름, 쌍, 보충 행 부재만 확인했다.
- Go가 발행한 V2 Revision을 Core·분석이 읽는 것.
- 진행 중 Run이 있는 상태의 V1→V2 전환, V1 전용 Worker 혼재, 쌍 불일치·잘못된 결과, V2 삭제, payload 크기 한도.
- 승인된 release·pin catalog. 실행 가능한 Compute VersionSet으로 만든 합성 catalog를 썼다.
- Go Worker의 종료 drain, 재시작, lease 만료·재시도, Compute 실패·grant 갱신, 삭제와의 겹침, 중복 Worker.
- Core scheduler와 Go Worker를 함께 켠 구성의 경합, 진행 중 Core Run의 인계.
- 발행한 Ledger 값의 정확성. record가 생겼는지만 확인했다.
- ACK 뒤 Compute의 terminal payload purge. Compute cleanup 프로세스를 띄우지 않았다.
- 운영 TLS·secret 배포, 저장소 공유, 외부 Object Storage, 운영 DDL, Linux CI, 브라우저 UI.
