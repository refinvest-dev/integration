# Import validate 서비스 검증

Import validate([ADR-099](https://github.com/refinvest-dev/context/blob/48ad6daf1c1e767cfd702ebb13231b634e850b4d/docs/TRADING_REVIEW_IMPORT_VALIDATE_POLICY.md))의
공개 `POST /trading-import-sessions/{sessionId}/validation`을 Core 중계와 Go Main 접수까지 연결하고, Go가 만든 Run을
Core scheduler와 실제 Compute가 처리하는지 관찰한다. Session 생성과 artifact 업로드도 선택한 중계로 Go를 거친다.

- Context [#109](https://github.com/refinvest-dev/context/pull/109)·[#110](https://github.com/refinvest-dev/context/pull/110)(정책·wire),
  [#112](https://github.com/refinvest-dev/context/pull/112)(Member 잠금·caller 권한 후보)
- Core [#203](https://github.com/refinvest-dev/core-api/pull/203)(전용 authority),
  [#204](https://github.com/refinvest-dev/core-api/pull/204)(기본 꺼진 중계 `trading-review.import-validate-proxy.enabled`)
- Go [#233](https://github.com/refinvest-dev/trading-review-api/pull/233)(접수),
  [#234](https://github.com/refinvest-dev/trading-review-api/pull/234)(내부 HTTP와 `importValidateEnabled`·`validateImportAllowed` Main 선택)

이 검증은 임시 schema의 시험이며 운영 활성화나 ADR-097 단일 writer 승인이 아니다.

## Core scheduler 결론

**Core scheduler는 Go가 접수한 Run을 dispatch·poll·결과 수신·ACK까지 처리할 수 있다. 단, Core의 Raw 저장소 root와 키를
Go 업로드 저장소와 같게 구성했을 때다.**

| Core Raw 저장소 구성 | 최종 상태 | Compute 작업 |
| --- | --- | --- |
| Go와 같은 root·키 (scheduler 시작 전에 접수한 Run) | Session `ACCEPTED`, Run `PUBLISHED`, ACK `ACKNOWLEDGED` | 1개 `COMPLETED` |
| Go와 같은 root·키 (scheduler 실행 중에 접수한 Run) | 위와 같음 | 1개 `COMPLETED` |
| Core와 Go가 각자의 root·키 | Session·Run `PROCESSING_FAILED`·`TERMINAL_FAILURE`, `SOURCE_ARTIFACT_EXPIRED` | 없음 (read grant 0개) |

실패는 Run 복원·컬럼 표현·pin 문제가 아니다. Core의
[`SignedArtifactAccessGrantIssuer`](https://github.com/refinvest-dev/core-api/blob/eb892bd43ef35ff67949b0ef7cd5f5651f8a2610/tradingreview/adapter/security/src/main/kotlin/com/refinvest/core/tradingreview/adapter/security/SignedArtifactAccessGrantIssuer.kt#L39)가
자신의 Raw 저장소에서 Go가 올린 객체를 찾지 못해 `SOURCE_ARTIFACT_EXPIRED`를 던지고, dispatch가 이를 거절로 확정한다.
원본이 만료된 것이 아니라 Core가 읽지 못하는 구성인데도 Session은 만료로 종료된다.

함께 쓰는 구성에서 하네스가 맞춘 값은 다음과 같다. 제품 row나 코드는 고치지 않았다.

- Core `refinvest.trading-review.raw.root` = Go `importArtifactUploadSettings.root`
- Core `refinvest.trading-review.raw.key-alias` = Go `keyVersion`
- Go `keyFile`의 32바이트 키를 Core가 읽는 PKCS12 keystore 항목으로 옮김
  ([fixture](../scripts/fixtures/RawFixtureKeystore.java))

이번에 참조한 Context 정책과 Core·Go의 validate 문서에서는 두 서비스의 Raw 저장소 공유를 정한 내용을 찾지 못했다.
Go 업로드 중계와 Core Worker를 함께 켜기 전에 저장소·키 공유를 결정하고 문서화해야 한다.

## 실행

loopback `refinvest_integration` PostgreSQL, Core의 JDK, Go, Compute 실행 의존성과 `requests`·`cryptography`가 설치된
Python이 필요하다. 사용자 checkout을 바꾸지 않으려면 검증할 commit마다 clean detached worktree를 만들고 경로 인수로 지정한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode import-validate -PythonPath $computePython `
    -ContextPath $context -CorePath $core -GoPath $go -ComputePath $compute -WebPath $web
```

하네스는 계약 동기화 검사(`-IncludeWeb`과 Core 문서 snapshot 포함) 뒤 분리된 Record·Compute schema, 합성 키·원본 파일·pin
catalog를 준비하고 Core Main, Go Main, Compute API·Worker를 실행한다. 종료 시 자신이 만든 프로세스·schema·원본·키를
정리한다. 실행별 로그와 `evidence.json`은 `.integration-data/owner-query-service/` 아래에 남는다.

하네스는 Go `importValidateSettings`에 `resultVersionPin`(V1/V1)을 넣는다. V2를 선택한 것이 아니다. Go는 이 항목이 필수인
build에서 항목이 없으면, 항목을 모르는 build에서 항목이 있으면 시작하지 않는다. 따라서 `$go`는 `resultVersionPin`을
요구하는 build여야 하며, 아래 증적을 남긴 commit은 그보다 앞선 build다. `-CoreMode normalization-worker`도 기본은 같은 설정이며
[`-ResultVersion V2`](normalization-worker-main-e2e.md#실행)로만 V2를 선택한다.

실행 시점의 Core `eb892bd`는 문서 snapshot이 Context `48ad6da`보다 뒤라서 이 검사에서 실패한다. 증적의 실행은
[core-api#202](https://github.com/refinvest-dev/core-api/pull/202)(문서·`CONTEXT_REVISION`만 변경)를 임시 worktree에서
로컬 병합해 통과시켰다. #202는 이후 Core main `a07742a`로 병합됐고, 그 tree는 검증한 tree와 같다.

Windows 실행 주의: 일부 셸이 설정하는 `NoDefaultCurrentDirectoryInExePath=1`은 하네스의 `cmd /c gradlew.bat`을
찾지 못하게 한다. 해제하고 실행한다.

## 검증 범위

공개 요청은 브라우저 JWT와 CSRF를 사용한다. 중계를 선택한 Core는 Import 생성·업로드·validate 중계 세 개를 켜고,
Go는 해당 세 기능과 `core-api`의 생성·업로드·validate 권한만 켠다(읽기 권한은 꺼짐). 선택 여부는 Core의
`/actuator/beans`로 확인했다. 후보 잠금 함수 SQL은 격리 schema에만 적용한다.

1. 미선택 회귀: 중계를 끈 Core는 Go를 띄우지 않은 상태에서 기존 Kotlin controller로 접수하고 실제 Compute까지 `ACCEPTED`다.
2. CSRF 누락 `403`, 다른 Member·없는 Session `404`, Member 차단과 Core Auth `import_validate_allowed` 회수는
   `403 MEMBER_ACCESS_DENIED`다.
3. 서비스 credential 불일치, Go caller의 `validateImportAllowed` 해제, 위임 검증 키 불일치, Go 중지는 공개
   `502 UPSTREAM_SERVICE_ERROR`다. 중계를 선택한 Core는 Go가 없어도 Kotlin 접수로 되돌아가지 않는다.
   2·3의 거절은 Session row와 Run·attempt·dispatch·audit·idempotency 개수를 바꾸지 않는다.
4. 접수 `202`: `VALIDATING`, `no-store`. Go가 만든 Run은 `DISPATCH_PENDING`·attempt 1·version 0, dispatch는 `PENDING`
   0회, audit은 `VALIDATION_ADMITTED`이고 Session version이 1 증가한다. Core의 Session GET이 같은 상태를 읽는다.
5. 같은 키·같은 본문(`{}`, `{"targetVersionSet":null}`)은 replay, 같은 키·다른 본문이나 다른 Session은
   `409 IDEMPOTENCY_PAYLOAD_CONFLICT`다. 새 키·같은 Session은 기존 Run에 결속되어 Run이 늘지 않고, 다른 pin 요청은
   `422 VERSION_UNAVAILABLE`이다.
6. 위 표의 세 scheduler 관찰. 발행까지 간 Session은 LedgerRevision 1개, 같은 키 replay는 `ACCEPTED`, 새 키는
   `409 RESOURCE_STATE_CONFLICT`다.

## 확인하지 않은 범위

다음은 이 실행으로 검증하지 않았으며 통과로 읽지 않는다.

- 승인된 release·pin catalog. 실행 가능한 Compute VersionSet으로 만든 합성 catalog를 썼다. Go 저장소의 예시
  `scripts/testdata/import-pin-supply`는 adapter·normalizer version 값이 Compute가 지원하는 값과 달라 쓰지 않았다
  (파일 내용 비교이며 실행하지 않았다).
- 저장소를 공유할 때 Core가 올린 객체와 Go가 올린 객체가 섞인 상태, Go가 쓴 객체에 대한 Core의 삭제·보존 처리, 키 교체.
- 분리 구성에서 만료로 종료된 Session의 재업로드·재접수.
- Core Worker가 켜진 상태의 Go Worker 동시 실행, scheduler 중단·재시작, 재시도·lease 만료, 삭제와의 겹침.
- 커밋 응답 유실, `409 CONCURRENT_MODIFICATION`, `503`·`504`의 주입.
- Linux CI, 브라우저 UI, 외부 Object Storage, 운영 데이터 인계, 운영 DDL·설정.

## 관찰

- Go와 Kotlin이 저장한 Run의 `input_json`·`input_identity_json`은 최상위 key가 같고, `target_version_set_json`·
  `instrument_terms_json`·`retry_policy_json`·`result_delivery_policy_json`은 값이 같다. 앞의 두 컬럼은 Session이 달라
  값을 비교하지 않았다.
- 중계를 선택한 응답(`202/403/404/409/422/502`)의 `Cache-Control`은 `no-store`다. 미선택 Kotlin `202`는 Spring 기본값
  `no-cache, no-store, max-age=0, must-revalidate`다.
- 내부 인증·권한·위임 실패와 Go 중지의 `502`는 `retryable: true`로 반환된다.
- ADR-099는 Worker·발행 경로가 준비되기 전에 공개 route를 켜지 않도록 한다. 이번 시험에서 Core의 중계 설정은
  `refinvest.compute.enabled=false`에서도 선택됐다.

## 증적

[2026-12-18 실행 증적](../evidence/import-validate-main/2026-12-18-service-e2e.json)에 검증한 commit, 시나리오 12개의
결과, scheduler 상태 전이, 확인하지 않은 범위, 선행 실패, 정리 결과를 기록했다. 로컬 Windows 결과이며 Linux CI나 운영
수용이 아니다.
