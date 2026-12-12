# Book 삭제 서비스 검증

Core Main의 공개 DELETE와 기존 상태 GET을 실제 Go API·Worker 및 Python Compute에 연결한다.
Go [#194](https://github.com/refinvest-dev/trading-review-api/pull/194)와
Core [#192](https://github.com/refinvest-dev/core-api/pull/192)에 도입한 명시 선택을 사용한다.

## 실행

Core와 Go는 위 PR을 포함하는 checkout을 지정한다. Compute 런타임 의존성과 `requests`·`cryptography`가
설치된 Python, Go, Core용 JDK 및 loopback `refinvest_integration` DB가 필요하다.
호출자는 경로를 인자로 바꿀 수 있다. Core·Go 설정, 인증 자료, 실행 로그는 지정한 로컬 output 아래에 만든다.
Context와 Core·Compute 계약 sync를 먼저 검사한다. 이 시나리오에는 Web 프로세스가 없다.

```powershell
& ..\compute-api\refinvest\.venv\Scripts\python.exe -B scripts/owner_query_e2e.py --core-mode book-delete
```

## 검증

- JWT가 있어도 CSRF가 빠진 DELETE는 삭제 요청을 만들지 않는다. 정상 요청은 Core가 Go로 보내고,
  Go가 원 요청과 Workset을 만든다. 다른 Member에게는 해당 요청이 404로 보인다.
- 실제 Go Worker가 정규화 삭제를 Compute에 요청하고 원본 파일과 관련 DB 자료를 정리한다.
  테스트는 여섯 체크포인트, 별도 Book·Compute 작업·파일의 보존, Core의 `COMPLETED` 조회와
  백업 만료 진행 상태를 확인한다.
- 같은 멱등 키로 다시 호출하면 완료된 원 요청을 반환한다. 기존 Core 삭제 Worker는 명시적으로 끈다.

Analysis·재처리 Run이 없는 Book, 합성 정규화 작업과 로컬 저장소를 사용한다. 운영 설정 변경이나
인계, 실제 브라우저 UI, 외부 storage 또는 backup 물리 만료는 별도 범위다.

[2026-12-12 실행 증적](../evidence/book-deletion-main/2026-12-12-service-e2e.json)에 검증한 commit,
서비스 기동, 네 시나리오와 두 임시 schema 정리를 기록했다.
