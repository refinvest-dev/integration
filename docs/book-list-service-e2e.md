# Book 목록 조회 경합·취소·종료 검증

ADR-088 Book 목록의 일반 Core와 Go Main을 실행하는 integration 검증이다. 브라우저 인증은 Core에서 수행하고, Go는 Core의 현재 authority를 확인한 뒤 PostgreSQL에서 목록을 읽는다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode book-list
```

환경 파일과 sibling 경로 인자는 [Owner Query 서비스 실행 안내](owner-query-service-e2e.md)를 따른다. 시작 전에 Web을 포함해 계약 snapshot을 검사한다.
실행마다 loopback의 `refinvest_integration`에 고유한 스키마를 만들고, Core migration source와 명시 authority 후보 SQL로 비운영 fixture를 생성한다. 실행이 끝나면 소유 프로세스·TLS 중계기와 자체 스키마를 정리한다.

| 검증 | 실제 관찰 |
|---|---|
| 목록 snapshot | fixture view의 advisory lock이 Go의 실제 SELECT를 대기시킨다. 별도 writer가 commit한 뒤에도 기존 SELECT가 대기 중임을 확인하고 잠금을 푼다. |
| Book 추가·삭제 | 기존 요청의 정렬된 items와 total은 이전 snapshot과 일치한다. 다음 요청은 새 Book을 포함하거나 삭제된 Book을 제외한다. |
| parent 삭제 | 이미 시작한 요청은 이전 목록을 반환하고 다음 요청은 `410 RESOURCE_DELETED`를 반환한다. |
| Go의 TLS 요청 취소 | 실제 Kotlin 위임을 사용한 Go 요청의 소켓을 닫는다. blocker를 유지한 상태에서 Book SELECT가 요청 deadline 전에 해제되고, 후속 목록을 조회할 수 있는지 확인한다. |
| 브라우저 요청과 Core deadline | 실제 Go200 본문의 일부를 보낸 뒤 TLS 중계기가 보류한다. 요청 취소·deadline 뒤 중계기에서 peer 종료를 관찰하고 다음 요청이 같은 슬롯을 쓸 수 있는지 확인한다. Servlet의 즉시 disconnect 감지 시간은 별도로 측정하지 않는다. |
| Core 정상·강제 종료 | 정상은 본문 완료, Core 조회 client, HTTP connector, Hikari 종료 순서를 확인한다. 강제는 남은 본문 연결 취소와 `shutdown incomplete`를 확인한다. 두 경우 Core primary DB 세션이 사라지는지 검사한다. |

경합의 writer는 스키마 안에서 상태·generation·삭제 요청·tombstone을 한 Tx에 기록하는 fixture다. 실제 삭제 Use Case, 모든 writer의 잠금 순서, purge와 운영 인계는 별도 검증 대상이다. Windows의 Go 프로세스 정리는 Go graceful shutdown 수용과 구분한다.

실행 기록에 검증한 소스와 실행 파일의 SHA, 시나리오 결과, 재시도와 정리 여부를 남긴다. 검증에 쓴 위임 토큰, 자격 증명, 원문 본문은 증적에 포함하지 않는다.


## 고정 실행 증적

2026-11-30 실행에서 10개 시나리오가 통과했다. Context `02752398ec14`,
Core `72bbc787e4f7`, Go `750b30295088`, harness `da80072f2984`를 사용했다.
[실행 증적](../evidence/book-list-service/2026-11-30-main.json)에 각 커밋과 실행 파일 SHA, fixture 예산을 기록했다.

Go TLS 요청을 닫고 대기 중인 SELECT가 사라지는 데 요청 시작부터 0.61초가 걸렸다.
정상·강제 Core 종료 이후 primary DB 세션 0을 확인했다. 소유 프로세스, 중계기, 스키마 정리가 모두 완료됐다.
