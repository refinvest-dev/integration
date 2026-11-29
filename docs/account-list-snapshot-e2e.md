# Account 목록 snapshot·삭제 commit 경합 검증

Context [AL-P03/AL-A07](https://github.com/refinvest-dev/context/blob/41d68dc735e3912932f56f098dd3dbad48034181/docs/TRADING_REVIEW_ACCOUNT_LIST_POLICY.md)의
단일 statement snapshot과 삭제 commit 전후 가시성을 일반 Core/Go Main에서 검증한다.
[기존 목록 Main16개](account-list-service-e2e.md)와 별도 모드이며 성공 건수를 합산하지 않는다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode account-list-snapshot
```

경로·도구·격리 DB·TLS·자원 정리는 [서비스 실행 안내](owner-query-service-e2e.md)를 따른다.
계약 sync `-IncludeWeb`을 먼저 실행한다. Web snapshot 검사는 브라우저 UI 검증을 뜻하지 않는다.
첫 고정 실행은 계약 검사600초 예산이 만료돼 서비스 시나리오0개 상태에서 중단됐다. DB schema·키·서비스는 아직 생성하지 않았고
소유 검사 프로세스 정리를 확인했다. 정적 verifier의 지속 계산을 관측해 이 경합 모드만 검사 예산을1200초로 늘렸다.
기존 모드의600초 기본값과 검사 조건은 유지하며 API/Compute deadline·운영 SLO와 혼동하지 않는다.
다음 실행은6개 시나리오 통과 뒤 Member 재허용 후 조회에서 예상502로 실패했다. 그 전에 실제403과 resource SELECT 대기 부재는 확인했다.
자원 정리는 완료했으며502의 출처는 기존 기록만으로 확정하지 않는다. 중계기의 upstream status와 타입/숫자 오류 코드만 수집하도록 보강했다.
진단은 최대128개 status·16개 오류 chain으로 제한하고 URL·header·본문·원문 오류를 보관하지 않는다. HTTP 자동 재시도는 추가하지 않는다.

## 경합을 고정하는 위치

[Go Reader SQL](https://github.com/refinvest-dev/trading-review-api/blob/fc836c7ee9bbdb6e60f362a4597d03db5ed0f7e8/internal/modules/tradingrecord/internal/adapter/outbound/postgres/ownerquery/list_accounts.go)은 변경하지 않는다.
기존 [Go snapshot component 검사](https://github.com/refinvest-dev/trading-review-api/blob/fc836c7ee9bbdb6e60f362a4597d03db5ed0f7e8/internal/modules/tradingrecord/tests/integration/accountlist/snapshot_test.go)의 fixture gate 기법을 HTTP 경로에 적용한다.

일반 Main이 시작된 뒤 자신이 만든 `refinvest_integration.tnorm_<12hex>` schema 안에서만 Account table을 rename하고,
기존 이름의 view에 `VOLATILE` function을 붙인다. function은 advisory transaction lock을 기다린 뒤 true를 반환한다.
Go를 재시작해 원 table의 prepared plan을 버린다. runtime SQL·cache 설정·DB isolation·소유권 판정은 바꾸지 않는다.

소유 psql holder가 해당 lock을 가진 상태에서 실제 목록 GET을 시작한다. `pg_blocking_pids`와 실제 Go SELECT의 대기를 관측한 뒤
별도 연결이 fixture write를 commit한다. holder를 해제하면 원 statement snapshot의 응답이 끝난다.
그 다음 요청은 새 snapshot을 얻으므로 새 items와 total을 함께 반환해야 한다. sleep 간격을 추측해 경합 성공을 판정하지 않는다.

| 시나리오 | 진행 중이던 응답 | 다음 응답 |
|---|---|---|
| insert commit | 기존100개 snapshot | 새 total101과 새 선두 항목을 포함한100개 page |
| 상태·generation·request·tombstone의 동일 Tx commit | 삭제 전101개 snapshot | 대상 제외100개 |
| ACTIVE row의 owned tombstone만 존재하는 방어 입력 | tombstone 전101개 snapshot | tombstone 반영100개 |
| authority를 보류한 사이 삭제 commit | resource snapshot 전이므로 대상 제외 | 대상 제외 유지 |
| resource gate 보유 중 Member 차단 commit | 실제 authority403, resource SELECT 대기 없음 | 재허용 후 정상 목록 |

이미 시작한 bounded snapshot의 응답까지 즉시 철회한다고 주장하지 않는다. page 사이 동결 pagination도 보장하지 않는다.
writer는 짧은 fixture SQL Tx이며 production Deletion Use Case·Scope Guard writer 전체·purge/actual absence 실행이 아니다.
특히 tombstone-only 입력은 Reader 방어 경계 검사다. 정상 삭제에서 status/generation을 생략해도 된다는 정책이 아니다.

모든 mutation은 자신의 fixture row에만 적용한다. holder는 실행 schema를 포함한 고정 application name으로 식별하고
그 backend만 취소·종료한다. 실패해도 holder·HTTP future를 정리한 뒤 process/중계기·소유 schema를 제거한다.
최종 증적에는 payload·원 JWT/subject/jti/hash 대신 관측 여부·count·고정 source/binary SHA·정리 결과를 남긴다.

## Web 소비자 조사

조사 기준은 Web `9ff421396a1afad814e29c746457115897a679d7`의 추적된 `src/`와 `tests/`다.
Trading Account 목록 API 함수·hook·화면·E2E consumer는 없었다. `entities/account`의
[account-api.ts](https://github.com/refinvest-dev/web/blob/9ff421396a1afad814e29c746457115897a679d7/src/entities/account/api/account-api.ts)는 `/me/usage`·로그인 URL·logout을 다루며 TradingRecord Account가 아니다.
OpenAPI snapshot과 sidebar의 Trading Journal 문구를 구현 소비자로 간주하지 않는다.

공통 [apiFetch](https://github.com/refinvest-dev/web/blob/9ff421396a1afad814e29c746457115897a679d7/src/shared/api/http.ts)는 성공 body를 `Response.json()`으로 읽는다.
Node v22.16.0의 native JSON probe에서 `9223372036854775807`은 Number로 읽으면 `Number.isSafeInteger=false`였고,
그 값을 BigInt로 변환해도 `9223372036854775808`이 됐다. 이는 native Number 파싱의 경계 관측이며 실제 Web 목록 UI 결과가 아니다.
브라우저 검증이나 제품 소비자 수용 성공으로 기록하지 않는다.

실제 목록 소비자를 만들 때에는 원문 JSON 단계에서 total을 무손실로 다룰 API 경계 타입/decoder,
페이지 계산·표시·직렬화와 실제 browser acceptance를 함께 설계해야 한다. number로 읽은 후 문자열/BigInt로 바꾸는 것으로는 복구되지 않는다.
현재 이 작업에서 공통 parser·다른 목록 타입·wire total의 integer 형식·UI를 변경하지 않는다.

## 검사와 남은 범위

`python -B -m unittest discover -s scripts -p 'test_owner_query*.py'`는 기존 검사와 snapshot assertion 경계를 검사한다.
items 수만 맞거나 total만 맞는 혼합 snapshot을 거절하며, size100/total101도 구분한다.
실제 서비스 결과와 source·binary·자원 정리는 고정 실행 증적에 별도로 연결한다.

실제 삭제 접수/전체 writer lock graph·raw-only workflow·모든 ingress/authority fault·운영 fleet/DB history/ID/키/회원·
backup restore·부하/heap 및 Web lossless consumer는 남아 있다. AL-A07 전체·AL-A 전체·운영 인계를 완료 처리하지 않는다.

## 고정 실행 결과

[2026-11-29 snapshot 증적](../evidence/account-list-service/2026-11-29-snapshot.json)에8개 PASS를 기록했다.
Core `674b82e66087719f57f45d76a264cfd7b3e9eb1c`·Go `fc836c7ee9bbdb6e60f362a4597d03db5ed0f7e8`·
Context `41d68dc735e3912932f56f098dd3dbad48034181`와 harness `8262628ef447d85263b8be313d8672609f8bea10`에서
tracked source가 clean인 상태로 빌드·실행했다. source/binary SHA와 계약 checkout ref를 증적에 함께 보관했다.

실제 Go SELECT가 막힌 것을 관측한 뒤 writer가 commit한3종 경합은 이전/다음 total100→101·101→100·101→100을 확인했다.
각 경우 items·정렬·size100도 동일한 snapshot 기대값과 비교했다. authority 보류 중 삭제는 같은 진행 요청에서 제외됐고,
Member 차단은 resource gate를 잡은 채403으로 끝났다. 재허용 뒤에는 실제 upstream200과 정상 목록을 확인했다.

최종 실행은 Core·Go·gate 설치 뒤 Go 재시작이 모두 첫 startup에서 READY였다. read relay의 연결 오류 기록은 없었다.
trace/baggage·durable admission 미생성·남은 holder0을 확인했고 process·두 중계기·소유 schema를 정리했다.
기존 사용자·환경 파일20개와 다른 저장소 상태를 보존했다. 이번 종료 정리는 graceful drain 검증이 아니다.

harness 안전성24개도 통과했다. 선행600초 계약 timeout과6개 통과 뒤의502 실패는 별도로 기록했으며,
후자의 출처는 미확정으로 남긴다. 재실행 성공을 Windows 네트워크 문제 해결로 해석하지 않는다.
기존 Main16개와 합산하거나 실제 삭제 Use Case·Web 소비자·운영 수용 완료로 판정하지 않는다.
