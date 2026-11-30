# 계정 생성과 같은 키 재호출 서비스 검증

ADR-089의 생성 전용 경로를 일반 Core bootJar와 Go API Main으로 실행한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode account-create
```

[Owner Query 실행 안내](owner-query-service-e2e.md)의 인증서·실행 파일·sibling 경로 인자를 재사용한다. Web을 포함한 스냅샷 검사를 먼저 완료해야 기동한다. Web 프로세스는 이 검증에 기동하지 않는다.

- Core의 브라우저 JWT 인증과 CSRF, 캐시 제어, 실제 위임과 현재 권위, 승인 revision을 동반하는 Go 트랜잭션을 통과한다.
- 실제 PostgreSQL의 준비된 Snowflake state에서 생성된 ID가 응답과 같은 멱등 매핑에 저장되는지 확인한다. 다른 owner를 주장하는 브라우저 헤더를 보낸 경우도 검사한다.
- 같은 키의 보관 상태 재호출과 다른 입력의 409, 회원·operation 차단, allocator 부재에서의 기존 결과 재호출과 신규 요청의 503, 삭제 우선 410을 확인한다.
- 합성 키와 스키마를 실행마다 준비한다. 스키마의 Snowflake와 권위 상태는 운영 등록이나 운영 쓰기 전환의 증거에 해당하지 않는다.

2026-11-30 실행에서 Web 포함 계약 검사와 [실제 Main 시나리오 9개](../evidence/account-create-service/2026-11-30-main.json)를 통과했다. Core 런타임에 Core 계약 스냅샷만 임시 적용했고, Web 스냅샷은 별도 checkout에서 검사했다. 실제 commit 응답 유실은 Go 저장 통합 테스트의 범위다. 이번 실행에서 Core는 정상 종료하고 주 연결을 반환했으며, Go 프로세스와 임시 스키마도 정리했다.
