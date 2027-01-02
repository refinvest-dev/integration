# 운영 전환 순서 리허설

Go의 [운영 전환 순서](https://github.com/refinvest-dev/trading-review-api/blob/317dedd7ec994377bd2b19d172689e52e8483a98/engineering/ACTIVATION_PLAN.md)대로 시험용 DB에 설치하고, 제한된 DB 역할로 전체 흐름을 실행한 뒤 Core로 되돌린다.
운영 DB는 조사하거나 변경하지 않았다. 이 결과는 운영 활성화나 승인이 아니다.

## 결과

**시나리오 38개가 모두 통과한다.** 2026-12-30 로컬 Windows에서 실행했고 계약 검사도 같은 실행에서 통과했다.
Context `e992366`, Go `bff6844`, Core `f7721cb`, Compute `4deca52`, Web `a47f742`, integration `8afceec`이고 여섯 저장소 모두 미커밋 변경이 없었다.
Go `bff6844`와 integration `8afceec`는 실행할 때 아직 병합 전이었다.

[통과 증적](../evidence/activation-rehearsal/2026-12-30-service-e2e.json)

### 통과 전의 실패와 503의 원인

처음 통과하기 전에 계약 검사를 포함한 실행이 네 번 실패했다. 한 번은 하네스의 `psql` 접속이, 세 번은 503으로 끝난 공개 요청이 원인이었다.

503은 실패한 실행의 원인 기록이 없어, 같은 구성에서 Account와 Book 조회를 반복해 따로 재현했다.
원인은 이 Windows PC가 새 소켓을 여는 데 가끔 실패하는 것(10014)이다. Go가 회원 권한을 확인하려고 연결을 여는 순간 실패하면 `AUTHORITY_UNAVAILABLE` 503이 된다.

| 권한 확인 경로 | 새 연결 | 실패 |
|---|---|---|
| 하네스의 관찰 중계(연결을 매번 닫던 때) | 요청마다 | 3,524건 중 8건 |
| Core에 직접, 연결 재사용 | 거의 없음 | 6,215건 중 0건 |
| Core에 직접, 재사용하지 않음 | 요청마다 | 3,387건 중 12건 |
| Go 표준 라이브러리로 자기 자신에게 연결만 반복 | 매번 | 3,242건 중 12건 |
| 고친 관찰 중계 | 2개 | 4,943건 중 0건 |

- 503 20건은 모두 Go의 연결 단계에서 10014로 끝났고 Core까지 가지 않았다.
- 측정은 실패 단계를 출력하도록 고친 임시 사본으로 했고 커밋하지 않았다. 앞선 세 번의 실패가 같은 원인이었는지는 당시 기록이 없어 증명할 수 없다.
- 실패는 몰려서 나고 IPv4 소켓에서만 났다. 연결·수신 대기·UDP bind를 섞어 시도했을 때 IPv4는 8,766번 중 395번, IPv6는 8,766번 중 0번이었다.
  그 가운데 384번이 수신 대기였다. Windows가 왜 그러는지는 모르고 Linux에서는 재지 않았다.
- 시험한 Go `bff6844`는 권한 확인이 실패한 단계를 로그에 남기지 않아 503만으로는 원인을 구분할 수 없었다. 이후 [trading-review-api#362](https://github.com/refinvest-dev/trading-review-api/pull/362)부터 실패한 단계와 OS 오류 번호를 `authority_check` 로그로 남긴다. 이 리허설은 그 로그를 쓰지 않았다.

중계를 고친 뒤 계약 검사를 포함해 세 번 실행했다. 처음 두 번은 Go Worker가 포트를 열 때 10014가 세 번 연속 나서 실패했고 503은 없었다.
세 번째가 위의 통과한 실행이다. 권한 확인 262건을 연결 8개로 처리했다.

## 리허설 순서

1. **Core만 실행.** 빈 schema를 superuser가 아닌 소유자 역할로 만들고 Core의 Flyway가 V1~V23을 적용한다. 기존 Core 경로로 Account와 Book을 만든다.
2. **설치.** Core를 종료해 DB 연결이 없는 것을 확인하고, 소유자 역할로 Auth SQL 12개와 Go SQL을 파일마다 Tx 하나로 적용한다.
   위의 2026-12-30 실행은 ID 발급·Import pin 표를 이 저장소의 시험용 SQL로, 재처리 삭제 표를 Go의 후보 SQL로 만들었다. 지금은 모두 Go의 migration을 쓴다.
3. **역할.** Go의 `api.sql`·`worker.sql`·`api-member-locks.sql`을 고치지 않고 그대로 실행하고 `check.sql`이 0행인지 확인한다.
4. **활성화.** [Analysis 서비스 검증](analysis-main-e2e.md)의 전체 흐름을 이 schema에서 다시 실행한다. Import, 정규화, 발행, 분석, 근거 조회, 원본 삭제, Book 삭제 접수다.
   이어서 모든 중계를 켜고 Core가 만든 Account·Book을 Go로 읽고 새로 만든 뒤, 업로드 복구 Worker로 만료된 후보 하나를 정리하고 삭제 Worker로 Book과 Account 삭제를 끝낸다.
5. **되돌리기.** 중계를 끄고 Go를 종료하고 역할을 `NOLOGIN`으로 잠근 다음, 기존 Core가 양쪽이 만든 자료를 읽는지 확인한다.
6. **다시 켜기.** Core가 그동안 만든 Account에 제어 행이 없어 Go가 쓰지 못하는 것과, 행을 채우면 되는 것을 확인한다.

## 확인한 것

- 순서를 앞당긴 두 경우(표보다 먼저 실행한 권한 파일, tradingrecord 0011 없는 analysis 0003)는 실패하고 schema를 바꾸지 않는다.
- 모든 Go SQL을 두 번째로 실행하면 0011을 뺀 전부가 실패하고 schema는 그대로다. 0011은 같은 함수를 다시 정의한다.
- Flyway 이력은 설치·활성화·되돌리기 동안 바뀌지 않는다. Core는 매번 Flyway를 켠 채 시작한다.
- 두 Go 역할은 표를 소유하지 않고 DDL을 할 수 없으며 `members`·`auth_*`·Compute 표를 읽지 못한다.

## 제한된 역할로 다시 실행한 다른 모드

`-RestrictedRoles`는 어느 모드에서나 Go 프로세스만 제한된 역할로 바꾼다. 모드가 만들지 않는 표의 권한은 건너뛰고 증적의 `runtimeRoles.notInThisSchema`에 남긴다.

계약 검사 없이 2026-12-30에 하나씩 실행했고 모드 16개가 통과했다. `normalization-worker`는 V1과 V2로 한 번씩이다.

| 영역 | 모드(시나리오 수) |
|---|---|
| 조회·Account·Book | `main`(16), `account-list`(16), `account-create`(9), `account-delete`(5), `book-list`(10), `book-create`(9), `book-delete`(5) |
| Import | `import-create`(6), `import-artifact-upload`(9), `import-session-get`(6), `import-session-list`(8), `import-retry`(10), `raw-delete`(9), `import-session-delete`(12) |
| 정규화·장부 | `normalization-worker` V1(6)과 V2(6), `ledger-revision`(14) |

- `account-create`, `account-delete`, `book-delete`, `import-session-delete`, `normalization-worker` V1은 아래 누락을 모두 고치기 전의 권한 파일로 실행했다. 그 뒤의 수정은 권한을 추가하기만 했다.
- `analysis`는 권한 누락으로 실패한 뒤 단독으로 다시 실행하지 않았다. 같은 흐름 전체가 리허설 안에서 통과했다.
- `raw-recovery-cutover`는 이 옵션과 함께 쓸 수 없다. 권한이 하나 모자란 전용 역할로 Worker의 시작 거절을 확인하는데, 옵션이 그 역할을 권한이 모두 있는 역할로 바꾼다. 옵션 없이 자기 역할로 실행하면 시나리오 8개가 통과한다.
  처음에는 Go `80cf393`부터 시작 검사가 요구하는 권한이 모드의 역할에 없어 시작하지 못했고, integration `54aed01`에서 더했다. 제한된 역할의 업로드 복구 Worker는 리허설에서 확인했다.
- `import-retry`와 `ledger-revision`도 처음에는 접속 오류와 502로 실패했고, 단독으로 다시 실행해 통과했다. 502의 원인은 확인하지 않았다.

이 실행으로 처음 작성한 권한 파일의 누락을 찾아 고쳤다. 원본 삭제 접수의 inventory 봉인, 정규화 결과의 임시 저장, 분석 입력 파일 제공에 필요한 권한이다.

## 하네스 변경

- 삭제 재호출의 완료 시각을 문자열이 아니라 시각으로 비교한다. Go와 Core는 같은 시각의 끝자리 0을 다르게 쓴다. 원본 삭제 모드가 이 차이로 한 번 실패했다.
- 하네스의 `psql`은 첫 연결이 Windows 10014로 실패한 경우에만 최대 3회 시도한다. 기존 PowerShell 스크립트와 같은 규칙이며, 한국어로 나온 오류도 알아본다. 그 밖의 실패는 종료 코드와 접속 오류 문구를 증적에 남긴다.
- Core의 회원 권한 응답을 관찰하는 중계는 Go와의 연결을 닫지 않고 다시 쓴다. 전에는 확인마다 닫아서 Go가 매번 새 연결을 열었다. 실제 Core는 연결을 유지하므로 고친 쪽이 실제 구성에 가깝다.
  중계가 받은 확인 수, 연결 수, Core로 보내지 못한 확인은 증적의 `authorityObserver`에 남긴다.

## 실행

[Import validate 서비스 검증](import-validate-main-e2e.md#실행)과 같은 준비가 필요하고, Python에 `PyYAML`과 `jsonschema`가 더 있어야 한다.
접속 역할은 역할과 schema를 만들 수 있어야 한다. 하네스는 자기가 만든 schema와 역할 세 개를 끝에 지운다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode activation-rehearsal -PythonPath $computePython `
    -ContextPath $context -CorePath $core -GoPath $go -ComputePath $compute -WebPath $web
```

다른 모드를 제한된 역할로 실행하려면 그 모드에 `-RestrictedRoles`를 붙인다.

## 확인하지 않은 범위

- 운영 DB의 실제 schema, Flyway 이력, 역할, 자료 크기. 자료가 많은 표에서 DDL이 잡는 잠금 시간도 재지 않았다.
- 기존 운영 자료의 upgrade와 backup·복구. 빈 schema에 작은 자료를 넣고 시작했다.
- Core가 접수한 채 끝나지 않은 삭제·정규화가 있는 상태의 전환. [인계 점검](trading-deletion-handoff-inventory.md)을 따로 실행해야 한다.
- 되돌린 뒤 Core의 기존 정규화·삭제 Worker를 다시 켜는 것.
- raw 저장소와 키의 인계. Core와 Go가 다른 저장소를 썼다.
- 목록 두 개(ImportSession, 장부)의 중계와 ImportSession 삭제 Worker는 이 모드에서 켜지 않았다. 각각의 모드에서 제한된 역할로 확인했다.
- 여러 Go·Core instance, 무중단 교체, Linux CI, 브라우저 UI.
