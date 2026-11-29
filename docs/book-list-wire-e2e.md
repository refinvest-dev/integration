# Book 목록 위임·최대 페이지·소비자 검증

ADR-088 Book 목록을 실제 Core와 Go Main, PostgreSQL에서 검증한다. 이전 [경합·취소·종료 검증](book-list-service-e2e.md)에 위임과 응답 크기, 소비자 수치 검증을 추가한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode book-list-wire
```

기존 [Owner Query 실행 환경](owner-query-service-e2e.md)에 Node.js의 Fetch API를 사용한다. Web을 포함한 계약 검사 뒤 전용 integration 스키마와 실행별 TLS/RS256 자격을 만든다.

- **위임** — metadata·Account 목록·Book 목록을 동시에 켜고 각 Core route에서 실제 토큰을 받는다. 같은 프로필 요청은 Core primary authority를 거쳐 성공하고, 6개 교차 요청은 Go에서 `401 USER_DELEGATION_INVALID`로 끝난다. 거절한 요청은 authority callback에 도달하지 않는다. Core의 Book 권한은 기본 거부이며 부여와 회수는 기존 조회 권한을 유지한다.
- **페이지** — 한 Account에 Book 101개를 같은 생성 시각으로 구성한다. 100개 첫 페이지, 1개 다음 페이지, 최대 offset에서의 빈 페이지 모두 `total: 101`을 보존한다. ID 내림차순, 9필드, parent ID, archived 항목, 16 KiB를 넘는 실제 응답을 확인한다.
- **입력·가시성** — 중복 paging과 선행 0 parent는 authority 호출 전에 400이다. 없는 parent와 다른 소유자의 parent는 404, 소유한 빈 parent는 200이다.
- **정밀도** — 실제 Go 200 뒤에만 TLS 중계기에서 합성 `total: 9223372036854775807`을 주입한다. Core가 정확한 JSON integer를 보낸 뒤 Node Fetch의 `Response.json()`은 `total`을 반올림하지만 문자열 ID 두 개는 유지한다. PostgreSQL 페이지의 실제 `total`은 101이다.
- **소비자** — 고정 Web 커밋의 tracked `src`에서 operation ID와 route 문자열을 조사한다. Node Fetch 검증과 Web 애플리케이션 동작은 별도이며 Web UI 경로는 실행하지 않았다. 새 소비자는 정확한 integer 파싱 또는 큰 숫자의 명시적인 미지원을 결정해야 한다.

운영 key/Member·DB 이관·부하와 실제 삭제 Use Case는 별도 범위다. 경합 실행 10개와 이번 결과는 각각 독립 증적을 둔다.

## 고정 실행 증적

Core `72bbc787e4f7`, Go `750b30295088`, Context `02752398ec14`, harness `681465ed39ba`에서 7개 시나리오가 통과했다.
100개 응답은 Core 기준 24,160 bytes다. 서로 다른 실제 위임의 6개 교차 사용은 모두 authority 전에 401이었다.
Web `643aaf4a195e`의 tracked `src`에서 Book 목록 호출 후보를 찾지 못했다.

시나리오, 실행물 SHA, 기동 실패 1회 및 소유 프로세스·스키마 정리를 [실행 증적](../evidence/book-list-service/2026-11-30-wire.json)에 기록했다.
