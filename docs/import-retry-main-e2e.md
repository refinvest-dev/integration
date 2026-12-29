# Import 재시도 서비스 검증

공개 `POST /trading-import-sessions/{importSessionId}/retry`가 Core 중계와 Go 접수를 거쳐, 실패한 Session을 같은 입력의 새 Run으로 발행까지 데려가는지 확인한다.
업로드와 첫 실패도 같은 프로세스들이 만든다.

- 계약: Context [ADR-110](https://github.com/refinvest-dev/context/blob/e992366/docs/trading-review/import/TRADING_REVIEW_IMPORT_RETRY_POLICY.md)과 `openapi/core-api.yaml`의 `retryTradingImportSession`
- 정규화까지의 흐름은 [Go Normalization Worker 서비스 검증](normalization-worker-main-e2e.md)의 하네스를 그대로 쓴다.

이 검증은 임시 schema의 시험이며 운영 활성화가 아니다.

## 결과

**시나리오 10개가 모두 통과한다.** 2026-12-29 로컬 Windows에서 실행했고 계약 검사도 같은 실행에서 통과했다.
Context `e992366`, Go `b5c5104`, Core `5da1bed`, Compute `4deca52`, Web `a47f742`, integration `569d139`다.

- Core `5da1bed`는 중계 commit `d88c618`에 계약 snapshot([core-api#228](https://github.com/refinvest-dev/core-api/pull/228), `6da834b`)을 로컬에서 합친 시험용 commit이라 원격에는 없다.
- Go·Core의 중계 commit과 Core·Web([web#69](https://github.com/refinvest-dev/web/pull/69))의 snapshot은 실행할 때 아직 병합 전이었다.
- 이 저장소의 `CONTEXT_REVISION`(`68949b5`)은 시험한 Context보다 옛것이다.

두 Session은 각각 5번의 제출이 거절된 뒤 `TEMPORARY_DEPENDENCY_FAILURE`로 실패했고, 재시도한 Run은 Compute 작업 하나로 끝났다.

[통과 증적](../evidence/import-retry-main/2026-12-29-service-e2e.json)

계약 검사가 공용 응답(`$ref`)을 따라가도록 [읽기 코드](../scripts/owner_query_contract.py)를 고쳤다. 이 코드를 쓰는 `ledger-revision` 모드(14개)를 계약 동기화 검사 없이 다시 실행해 통과했다.

## 첫 실패를 만드는 방법

실제 Compute의 동시 작업 상한을 1로 두고 Compute Worker 없이 시작한 뒤, 다른 Session의 작업으로 그 자리를 채운다.
시험할 두 Session의 제출은 Compute가 매번 용량 부족으로 거절하고, Go Worker가 5번을 다 쓰면 Session이 재시도할 수 있는 실패가 된다.

- Compute를 아예 끄는 방법은 쓸 수 없다. 접수됐는지 모르는 제출은 Go가 실패로 끝내지 않고 보류한다.
- 재시도를 접수한 뒤에야 상한을 20으로 올리고 Compute Worker를 시작한다. 그래서 발행된 Revision은 새 Run에서만 나올 수 있다.
- 거절 사이의 대기를 줄이려고 Compute의 `REFINVEST_TRADING_REVIEW_CAPACITY_RETRY_AFTER_SECONDS`를 30에서 1로 낮췄다.

## 실행

[Import validate 서비스 검증](import-validate-main-e2e.md#실행)과 같은 준비가 필요하고, Python에 `PyYAML`과 `jsonschema`가 더 있어야 한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode import-retry -PythonPath $computePython `
    -ContextPath $context -CorePath $core -GoPath $go -ComputePath $compute -WebPath $web
```

## 검증 범위

1. 재시도 설정만으로 중계와 기존 Kotlin 컨트롤러가 바뀐다. 다른 Import 중계는 그대로다.
2. 아직 검증하지 않은 Session은 `409`다. 검증 중인 Session은 새 Run 없이 현재 상태로 답한다.
3. CSRF 없음 `403`, 다른 Member와 없는 Session `404`, body·query·다른 표기의 ID `400`. `400`은 Go로 가지 않는다.
4. 회원 차단과 재시도 권한 회수는 `403`, Go의 자격·caller 권한 불일치와 Go 중단은 `502`다. Kotlin 재시도로 넘어가지 않는다.
5. key 두 개를 세 번씩 동시에 보내도 Run은 하나다. 새 Run은 이전 Run을 가리키고 입력·버전·결과 쌍이 같다.
6. Go Worker와 실제 Compute가 새 Run을 발행하고 Session은 `ACCEPTED`가 된다. 실패한 Run에는 Compute 작업도 Revision도 없다.
7. 발행 뒤에도 두 key는 현재 Session을 돌려주고, 새 key는 `409`다.
8. 원본이 삭제되거나 만료된 실패 Session은 `410`과 `REUPLOAD_REQUIRED`다. 이 상태는 SQL로 만든다.
9. 2~4번과 8번의 거절, 7번의 `409`는 Session·Run·attempt·dispatch·감사 기록·key를 바꾸지 않는다.
10. 성공 응답은 Context `core-api.yaml`의 schema로 검사하고 모든 재시도 응답은 `Cache-Control: no-store`다.

## 확인하지 않은 범위

- commit 응답 유실, 삭제와 겹친 재시도, 실패한 Run의 늦은 결과. Go의 통합 시험이 맡는다.
- 설정을 끈 Core에서 Kotlin 재시도가 Go가 접수한 Run을 다루는 동작.
- 다시 실패한 새 Run의 두 번째 재시도, V2 결과 쌍의 재시도.
- 제한된 DB 역할의 권한. Go가 superuser로 실행됐다.
- 운영 DDL·권한 SQL 반영, TLS·secret 배포, Linux CI, 브라우저 UI.
