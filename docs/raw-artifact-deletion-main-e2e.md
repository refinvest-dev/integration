# Raw-only 원본 삭제 서비스 검증

Raw-only 삭제([ADR-098](https://github.com/refinvest-dev/context/blob/7b76edadf09e0459a8212a7f6fbcca4c37b5ffae/docs/TRADING_REVIEW_RAW_DELETION_POLICY.md))의
공개 `DELETE /trading-source-artifacts/{artifactId}`를 Core 중계, Go Main 접수, 명시 모드의 Go Raw-only Worker와
실제 Compute까지 연결해 검증한다. Core는 기존 `GET /trading-deletion-requests/{id}`로 공유 DB의 요청 상태를 읽는다.
[Account 삭제 검증](account-deletion-main-e2e.md)과 같은 구성이며 기본 꺼진 선택 설정만 켠다.

- Context [#111](https://github.com/refinvest-dev/context/pull/111): Member 잠금·caller 권한 후보 문서
- Core [#200](https://github.com/refinvest-dev/core-api/pull/200)(전용 위임·`artifact_delete_allowed`·잠금 함수 SQL 후보),
  [#201](https://github.com/refinvest-dev/core-api/pull/201)(기본 꺼진 중계 `trading-review.import-artifact-delete-proxy.enabled`)
- Go [#231](https://github.com/refinvest-dev/trading-review-api/pull/231)(내부 DELETE HTTP와 `importArtifactDeleteEnabled`·`deleteArtifactAllowed` Main 선택)

## 실행

loopback `refinvest_integration` PostgreSQL, Core의 JDK, Go, Compute 실행 의존성과 `requests`·`cryptography`가 설치된
Python이 필요하다. 사용자 checkout을 바꾸지 않으려면 검증할 commit마다 clean detached worktree를 만들고 경로 인수로 지정한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode raw-delete -PythonPath $computePython `
    -ContextPath $context -CorePath $core -GoPath $go -ComputePath $compute
```

하네스는 계약 동기화 검사 뒤 분리된 Record·Compute schema, 합성 키와 원본 파일을 준비하고 Core·Go API·Go Raw-only Worker·
Python Compute를 각각 실행한다. 종료 시 자신이 만든 프로세스와 schema를 정리한다. 실행별 로그와 `evidence.json`은
`.integration-data/owner-query-service/` 아래에 남는다. 이 모드는 `account-delete`와 같은 Core·Go Worker 빌드와
Compute 실행 방식을 쓰며 Raw-only의 `TRADING_REVIEW_RAW_ARTIFACT_DELETE_*` 설정에는 Revision 저장소·분석 입력·Core JVM temp root를
넘기지 않는다(Go가 거절한다).

Windows 실행 주의: 일부 셸이 설정하는 `NoDefaultCurrentDirectoryInExePath=1`은 하네스의 `cmd /c gradlew.bat`을
찾지 못하게 한다. 해제하고 실행한다. 런처를 Windows PowerShell 5.1에서 `*>`로 리디렉션하면 실패 메시지(stderr)가
종료 오류가 되어 하네스 정리 전에 중단될 수 있으므로 `Start-Process -RedirectStandardOutput/-RedirectStandardError`를 쓴다.

## 검증 범위

공개 요청은 브라우저 JWT와 CSRF를 사용한다. Core는 기본 꺼진 Raw-only 중계 하나만 선택하고 Core 삭제 Worker는 중지한다.
Go는 `importArtifactDeleteEnabled`와 `core-api`의 `deleteArtifactAllowed`만 켜고, Core Auth는 `artifact_delete_allowed`만
부여한다(다른 Account·Book·Upload·읽기 권한은 모두 꺼짐). 후보 잠금 함수 SQL은 격리 schema에만 적용한다.

1. CSRF 누락 403과 다른 Member의 artifact 404는 삭제 요청을 만들지 않고 artifact를 바꾸지 않는다.
2. 접수 `202`: `TRADING_SOURCE_ARTIFACT`/`RAW_ONLY`, count는 artifact 1·나머지 0·`REQUEST_TIME_SNAPSHOT`,
   `primaryPurgeStatus`·`backupPurgeStatus`는 `NOT_APPLICABLE`이다. 기존 Core 상태 GET은 원 owner에게만 같은 상태를 보인다.
3. 같은 키 재호출은 같은 영수증, 같은 키·다른 artifact는 `409 IDEMPOTENCY_PAYLOAD_CONFLICT`(재시도 불가),
   새 키·같은 대상은 원 요청에 결속되며 요청이 늘지 않는다. 같은 Session의 다른 artifact는 `ACTIVE`로 남는다.
4. Member를 차단하면 같은 키·새 키 모두 `403 MEMBER_ACCESS_DENIED`이고 요청은 늘지 않는다. 복구 뒤 원 요청을 다시 읽는다.
5. 명시 모드 `raw-artifact-deletion` Worker가 Compute의 영향 Run·임시 사본·원본 객체·키 부재를 확인하고
   `COMPUTE_RUNTIME`·`TEMPORARY_COPIES`·`RAW_OBJECTS`·`RAW_KEYS`를 기록한 뒤 `COMPLETED`로 처리한다. 대상 파일은 사라지고
   같은 Session의 다른 artifact와 파일, Account·Book, 다른 Member의 Account·Book, 관련 없는 Compute 작업과 Go raw 파일은 남는다.
   영향받은 Session은 `PROCESSING_FAILED / SOURCE_ARTIFACT_DELETED`, 영향받은 Run은 `OBSOLETE`다.
6. 완료 뒤 같은 키와 새 키는 원 요청의 `COMPLETED` 영수증(요청·완료 시각 보존)을 반환하고 요청은 1개로 유지된다.
7. Go의 서비스 credential 불일치, caller의 `deleteArtifactAllowed` 해제, 위임 검증 키 불일치는 각각 공개
   `502 UPSTREAM_SERVICE_ERROR`로 변환되며 새 요청을 만들지 않는다.
8. 같은 Go에서 Account·Book 내부 DELETE 경로는 마운트되지 않는다(404). Raw-only 경로는 인증 정보 없이 401이다.
9. 응답의 `Cache-Control`을 상태별로 기록한다. `202`는 `no-store`가 필수이고 다른 상태에서 관찰한 값은 증적에 둔다.

fixture는 Session의 활성 Run과 Run 입력의 artifact descriptor를 Core 저장 형태로 채운다. 이 값이 없으면 Go는 영향 범위를
확정하지 못한 legacy Run으로 보고 `COMPUTE_RUNTIME`을 기록하지 않아 Worker가 요청을 `CANCELLING_JOBS`에 유지한다(안전한
보류이며 결함이 아니다). 운영 데이터의 legacy Run이 이 경우에 해당하는지는 인계 전에 별도로 확인해야 한다.

## 확인하지 않은 범위

다음은 이 실행으로 검증하지 않았으며 통과로 읽지 않는다.

- Ledger Revision 보존(fixture에 발행된 Ledger가 없다).
- 이 설정에서 공개 Account·Book DELETE 호출(해당 중계를 선택하지 않아 Core Kotlin 쓰기 경로로 가므로 의도적으로 호출하지 않았다).
  다른 scope 격리는 권한 행·내부 경로 probe·502 변환으로만 확인했다.
- 다른 scope·audience의 위임 토큰을 Go에 직접 보내는 시험(Go 테스트의 범위), 중계 선택 시 Core 부팅 거절 조건(Core 테스트의 범위).
- 커밋 응답 유실, `409 CONCURRENT_MODIFICATION`, `503 DELETE_SOURCE_ARTIFACT_OUTCOME_UNKNOWN`, `504`의 주입.
- Worker 중간 중단·재시작, 24시간 기한, lease 만료, Session·Book·Account 삭제와의 겹침.
- Linux CI, 브라우저 UI, 외부 Object Storage, 운영 데이터 인계, Core 삭제 Worker 종료 절차, 운영 DDL·설정.

## 관찰

- 접수 `202` 본문(Go)은 `startedAt`을 포함하고 `backupPurgeDueAt`을 생략하며, Core 상태 GET은 `backupPurgeDueAt: null`을
  포함하고 `startedAt`을 생략한다. 두 필드 모두 `DeletionRequest` 계약에서 nullable·선택이라 계약 위반은 아니다.
- 내부 인증·권한·위임 실패의 공개 `502`는 `retryable: true`로 반환된다.
- `403`에서는 `no-store`와 Spring 기본값(`no-cache, no-store, max-age=0, must-revalidate`) 두 값이 관찰됐다. 호출별 대응은
  기록하지 않았으며 CSRF 필터 응답이 기본값일 것으로 추정한다. `202/404/409/502`는 모두 `no-store`다.

## 증적

[2026-12-17 실행 증적](../evidence/raw-artifact-deletion-main/2026-12-17-service-e2e.json)에 검증한 commit
(Context `7b76eda`, Core `af51891`, Compute `a1c3e52`, Go `a626c65`, 하네스 `5822e70`), 시나리오 9개의 결과, 확인하지 않은
범위, Core·Go main CI 결과, 프로세스·schema·임시 worktree 정리를 기록했다. 로컬 Windows 결과이며 Linux CI나 운영 수용이 아니다.
