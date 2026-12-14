# Account 삭제 서비스 검증

[Go #212](https://github.com/refinvest-dev/trading-review-api/pull/212)와
[Core #196](https://github.com/refinvest-dev/core-api/pull/196)의 선택 설정을 사용해
공개 Account DELETE에서 Go Worker 완료까지 검증한다. Core는 기존 상태 GET으로 공유 DB의 요청을 읽는다.

## 실행

Core와 Go에는 위 PR이, Core의 계약 스냅샷에는 [#194](https://github.com/refinvest-dev/core-api/pull/194)가 반영되어
있어야 한다. loopback `refinvest_integration` PostgreSQL, Core의 JDK, Go, Compute 실행 의존성과
`requests`·`cryptography`가 설치된 Python이 필요하다. Context에 로컬 변경이 있으면 동기화된 정본 checkout을
`-ContextPath`로 지정한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode account-delete -PythonPath $computePython
```

`$computePython`에는 위 의존성을 갖춘 Python 실행 파일 경로를 지정한다. 하네스는 계약 동기화 검사 뒤
분리된 Record·Compute schema, 합성 키와 원본 파일을 준비한다. Core·Go API·Go Worker·Python Compute를 각각
실행하고, 종료 시 자신이 만든 프로세스와 schema를 정리한다. 실행별 로그와 `evidence.json`은
`.integration-data/owner-query-service/` 아래에 남는다.

## 검증 범위

- 브라우저 JWT와 CSRF를 사용한다. CSRF 누락은 403, 다른 Member의 Account 삭제는 404이며 두 경우 모두 삭제 요청이 생성되지 않는다.
- 공개 DELETE가 원 요청과 Account·하위 Book 두 개의 Workset을 저장한다. 기존 상태 GET은 원 owner에게만
  원 count를 제공하고, 같은 키의 반복 요청은 같은 영수증을 반환한다.
- 실제 Go Worker가 Compute의 정규화 작업 부재를 확인하고 원본 파일·두 Book·Account를 정리한다.
  여섯 체크포인트, 다른 Account·Book·Compute 작업·파일 보존, Core 상태 GET의 `COMPLETED`를 확인한다.
- Account 제거 후에도 같은 키는 원 요청·요청 시각·완료 시각·원 count를 반환한다. Core 삭제 Worker는 비활성 상태에서 실행한다.

Analysis·재처리 Run이 없는 Account와 인계된 로컬 저장소 모양의 fixture를 사용한다. 운영 데이터 인계,
외부 Object Storage, 백업의 실제 만료 및 브라우저 UI 실행은 별도 검증 범위다.

[2026-12-14 실행 증적](../evidence/account-deletion-main/2026-12-14-service-e2e.json)에 검증한 commit,
Account DELETE 5개와 Book DELETE 회귀 5개의 결과, 프로세스·schema 정리를 기록했다.
