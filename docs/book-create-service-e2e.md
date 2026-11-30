# Book 생성과 같은 키 재호출 서비스 검증

ADR-090의 공개 Book 생성 POST를 일반 Core `bootJar`에서 Go `cmd/api`로 중계한다. Go는 TLS로 같은 Core의 현재 Member authority를 확인하고, 같은 PostgreSQL primary의 격리 스키마에서 생성 또는 재호출을 처리한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode book-create
```

[Owner Query 실행 안내](owner-query-service-e2e.md)의 합성 키·격리 스키마·실행 파일 인자를 사용한다. Core·Go에 Book 생성 Main 조립이 포함된 revision을 지정한다. Web의 OpenAPI 스냅샷까지 확인한 뒤 기동하며, 요청은 Core의 JWT·CSRF 경계를 HTTP로 시험한다.

2026-12-01 실행에서 [9개 시나리오](../evidence/book-create-service/2026-12-01-main.json)를 통과했다. Book과 멱등 매핑이 한 건씩 추가되고, 같은 키 재호출에서 `201` 응답 바이트와 ID가 유지됐다. 다른 사용자 소유 Account의 `404`, 같은 키의 다른 입력 `409`, 유효하지 않은 timezone `422`, 상위 Account 삭제의 `410`과 현재 Member·operation 차단의 `403`을 확인했다. allocator가 사라진 뒤에도 기존 키는 재호출되며 신규 키는 `503`을 반환했다.

Core가 정상 종료하면서 primary 연결을 반환했다. Go·observer와 테스트 스키마도 정리됐다. 실행에 사용한 Core·Go PR과 Web 스냅샷의 SHA는 증적에 고정했다. 실제 COMMIT 응답 유실은 Go의 저장·HTTP 통합 테스트 범위다. 운영 DB role·권위 SQL 설치·기존 쓰기 주체 인계와 Web UI 수용은 별도다.
