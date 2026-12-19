# ImportSession 삭제 서비스 검증

ImportSession 삭제([ADR-100](https://github.com/refinvest-dev/context/blob/020f6d609050cb08eba2939c10f35c8b2db9955d/docs/TRADING_REVIEW_DELETE_IMPORT_SESSION_POLICY.md))의
공개 `DELETE /trading-import-sessions/{importSessionId}`를 Core 중계, Go Main 접수, 명시 모드의 Go ImportSession 삭제
Worker와 실제 Compute까지 연결해 검증한다. Core는 기존 `GET /trading-deletion-requests/{id}`로 공유 DB의 요청 상태를 읽는다.
[Raw-only 삭제 검증](raw-artifact-deletion-main-e2e.md)과 같은 구성이며 기본 꺼진 선택 설정만 켠다.

- Context [#115](https://github.com/refinvest-dev/context/pull/115): 정책과 wire 계약
- Core [#211](https://github.com/refinvest-dev/core-api/pull/211)(전용 위임·`import_session_delete_allowed`·잠금 함수 SQL 후보)와
  기본 꺼진 중계 `trading-review.import-session-delete-proxy.enabled`(commit `7ad6201`)
- Go [#257](https://github.com/refinvest-dev/trading-review-api/pull/257)까지의 `main`(접수, 상위 대조, Worker, HTTP·Main)

Core 중계 commit `7ad6201`·`e057afe`는 검증 시점에 Core `main`에 merge되지 않은 `feature/trading-deletion-import-session-relay`의
것이다. 이 모드는 중계가 있는 Core revision에서만 통과한다.

## 실행

loopback `refinvest_integration` PostgreSQL, Core의 JDK, Go, Compute 실행 의존성과 `requests`·`cryptography`가 설치된
Python이 필요하다. Context checkout이 ADR-100 반영 전이면 계약 동기화 검사가 실패하므로 반영된 commit의 worktree를 지정한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode import-session-delete -PythonPath $computePython `
    -ContextPath $context -CorePath $core -GoPath $go -ComputePath $compute
```

하네스는 계약 동기화 검사 뒤 분리된 Record·Compute schema, 합성 키와 원본 파일을 준비하고 Core·Go API·Go Worker·
Python Compute를 각각 실행한다. 종료 시 자신이 만든 프로세스와 schema를 정리한다. 실행별 로그와 `evidence.json`은
`.integration-data/owner-query-service/` 아래에 남는다.

Windows 실행 주의: `NoDefaultCurrentDirectoryInExePath=1`이 설정된 셸에서는 하네스의 `cmd /c gradlew.bat`이 실패하므로
해제하고 실행한다. 런처를 Windows PowerShell 5.1에서 `*>`로 리디렉션하지 않는다.

## Fixture

같은 Book에 Session 세 개를 둔다. Core의 실제 migration으로 만든 schema라 FK와 ADR-101의 record 행 key가 적용된다.

| Session | 상태 | 용도 |
|---|---|---|
| 정규화 중 | `VALIDATING`, 실행 중인 Run·dispatch·read grant·Compute 작업, 원본 2개 | 정규화 중 삭제 |
| 발행 완료 | `ACCEPTED`, Ledger Revision 2(Book의 최신 포인터), 원본 2개 | 원장 정리와 최신 포인터 |
| 보존 | `ACCEPTED`, Ledger Revision 1, 원본 1개. 발행 완료 Session과 같은 `recordId`를 자기 evidence에 둔다 | 다른 Session 보존 |

## 검증 범위

공개 요청은 브라우저 JWT와 CSRF를 사용한다. Core는 ImportSession 삭제 중계 하나만 선택하고 Core 삭제 Worker는 중지한다.
Go는 `importSessionDeleteEnabled`와 `core-api`의 `deleteImportSessionAllowed`만 켜고, Core Auth는
`import_session_delete_allowed`만 부여한다.

1. CSRF 누락 403, 다른 Member 404, 잘못된 ID(`0`, `-1`, `abc`, `Long` 초과)와 query의 `400 REQUEST_INVALID`,
   키 누락 `400 IDEMPOTENCY_KEY_INVALID`는 요청을 만들지 않는다.
2. 접수 전 권한 꺼짐: Core Auth의 `import_session_delete_allowed` 해제와 Member 차단은 `403 MEMBER_ACCESS_DENIED`,
   Go의 `deleteImportSessionAllowed` 해제·service credential 불일치·Go 중지는 `502 UPSTREAM_SERVICE_ERROR`다.
   어느 경우에도 요청이 없고 Session과 원본이 그대로이며 Kotlin 접수로 fallback하지 않는다.
3. 정규화 중 Session 접수 `202`: `TRADING_IMPORT_SESSION`/`IMPORT_SESSION_SUBTREE`, Session 1·원본 2. Session 상태는
   `VALIDATING`으로 남고 Run·dispatch는 `OBSOLETE`, grant는 삭제된다. 상태 GET은 원 owner에게만 보인다.
4. 같은 키 재호출은 canonical ID와 legacy 표기(`+id`, `00id`, `0x…`) 모두 같은 영수증을 반환한다. 새 키는 원 요청에
   결속되고, 같은 키로 다른 Session을 지정하면 `409 IDEMPOTENCY_PAYLOAD_CONFLICT`다.
5. 접수 뒤 권한 해제나 Member 차단 상태에서는 같은 키와 새 키 모두 403이다.
6. 발행 완료 Session은 첫 접수를 `0x` 표기로 하고 canonical ID로 재호출해 같은 fingerprint임을 확인한다.
7. Worker `import-session-deletion`이 두 요청을 여섯 체크포인트로 `COMPLETED` 처리한다. Compute의 두 Run은 부재가
   확인되고 보존 Session의 Compute 작업은 남는다. 삭제 대상 원본 파일은 사라지고 보존 Session의 파일은 남는다.
8. 삭제 대상의 Session·원본·Run·Revision·evidence·record·review unit·allocation·supplement는 없고 보존 Session의 것은
   남는다. Book의 최신 포인터는 Revision 2에서 남은 Revision 1로 바뀌고 `version`이 1 오른다. Account·Book은 남는다.
9. 완료 뒤 같은 키·legacy 표기·새 키는 원 `COMPLETED` 영수증을 반환한다. 권한을 끄면 완료된 요청의 재호출도 403이다.
10. Go에는 ImportSession 내부 DELETE만 마운트된다(인증 없이 401, Account·Book·Raw-only 경로는 404).

## 확인하지 않은 범위

다음은 이 하네스로 검증하지 않으며 통과로 읽지 않는다.

- 브라우저 UI(요청은 script가 JWT cookie와 CSRF token으로 보낸다), OAuth 로그인.
- Core 중계를 선택하지 않은 경로(기존 Kotlin 접수), 중계 선택 시 Core 부팅 거절 조건(Core 테스트의 범위).
- 커밋 응답 유실, `409 CONCURRENT_MODIFICATION`, `503 DELETE_IMPORT_SESSION_OUTCOME_UNKNOWN`, `504`의 주입.
- 업로드·검증 접수·grant 발급·발행과의 동시 경합, Raw-only·Book·Account 삭제와의 겹침, legacy `IMPORT_SUBTREE` 요청.
- Worker 중간 중단·재시작, 24시간 기한, lease 만료.
- Linux CI, 외부 Object Storage, 운영 DDL·설정·데이터 인계, Core 삭제 Worker 종료 절차.

## 관찰

- 완료 시각은 Go의 `202`와 Core 상태 GET이 같은 값을 다른 자릿수로 쓸 수 있다(`.00706Z`와 `.007060Z`). 둘 다
  RFC 3339이며 계약 위반은 아니다. 하네스는 두 응답 사이의 시각을 값으로 비교한다.
- 접수 `202`(Go)의 본문은 `startedAt`을 포함하고 Core 상태 GET의 완료 본문은 생략한다.
- Go의 내부 인증·caller 권한 실패는 공개 `502`가 되고, Core Auth 권한 해제는 Member 차단과 같은 `403 MEMBER_ACCESS_DENIED`다.
- `403`의 `Cache-Control`은 `no-store`와 Spring 기본값 두 값이 관찰됐다. 호출별 대응은 기록하지 않았으며 CSRF 필터
  응답이 기본값일 것으로 추정한다.
- 로컬 Windows에서 Go 재기동이 listener `os_error 10014`로 3번 실패해 하네스가 다시 시작했다.

## 증적

[2026-12-20 실행 증적](../evidence/import-session-deletion-main/2026-12-20-service-e2e.json)에 검증한 commit
(Context `020f6d6`, Core `e057afe`, Compute `a1c3e52`, Go `a4abb49`), 시나리오 12개의 결과, 하네스 결함으로 실패한
앞선 실행 2번, 확인하지 않은 범위와 schema·프로세스 정리를 기록했다. 로컬 Windows 결과이며 Linux CI나 운영 수용이 아니다.
