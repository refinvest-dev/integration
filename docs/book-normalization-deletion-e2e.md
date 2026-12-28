# Book 삭제의 정규화 Run 서비스 검증

Go Book 삭제 단계가 실제 Python Compute의 내부 HTTPS endpoint를 호출하고 PostgreSQL에 Run별 결과를
남기는 경로를 검증한다. Go [#178](https://github.com/refinvest-dev/trading-review-api/pull/178)의 실행
capability와 Compute의 기존 ADR-061/063 삭제 계약을 사용한다.

## 실행

Integration root에서 Compute 개발 가상환경의 Python과 Go가 준비된 상태로 실행한다.
기본값은 인접 checkout이며 Context·Core·Compute·Go 경로는 `--help`에 표시되는 옵션으로 지정할 수 있다.
계약 동기화 검사를 먼저 통과해야 한다. `.env.local`의 로컬 `refinvest_integration`에서 두 임시 schema를 사용한다.

```powershell
& ..\compute-api\refinvest\.venv\Scripts\python.exe -B scripts/book_normalization_deletion_e2e.py
```

Go 실행기는 임시 overlay로 빌드한다. Go checkout의 파일 추가 없이 실제 모듈의 접수·lease·Worker capability를 사용한다.
Python Compute는 loopback HTTPS에서 실행한다. 양쪽 DB는 Core의 canonical SQL과 Compute migration을 적용하고,
Go 테이블은 고정한 Go checkout의 `migrations/tradingrecord`, `migrations/analysis`와 재처리 SQL 후보를
[`trading_deletion_migrations.py`](../scripts/trading_deletion_migrations.py)가 찾아 번호순으로 적용한다. Book·Account·ImportSession·Raw-only
삭제와 삭제 전환 하네스도 같은 목록을 쓴다. 파일이 옮겨지거나 빠지면 빌드와 기동 전에 멈춘다.
합성 Account·Book·Run과 테스트 소유 child를 사용한다. 로컬 기록과 임시 TLS 자료는
`.integration-data/book-normalization-deletion/`에 남는다.

## 확인하는 동작

1. Compute job의 queue lease가 만료된 상태에서 child가 살아 있으면 Go는 `PENDING`을 받고 재실행을 예약한다.
   Compute에는 정확한 요청·Run·Session·두 generation의 fence가 기록된다. Go 작업 행의 확인 시각과 component
   checkpoint는 비어 있다.
2. fixture가 소유한 child를 종료하고 Compute의 기존 repository로 실행 자원을 해제한다.
   재실행 시 Compute는 해당 job을 제거하고 `ABSENT`를 반환하며, Go는 그 Run의 두 작업 행을 확인 처리한다.
   별도 Compute job은 조회 가능하다.
3. Go는 확인한 Run을 다시 계획하지 않는다. Compute의 Run tombstone은 같은 Run의 늦은 생성을 거절한다.

[2026-12-10 실행 증적](../evidence/book-normalization-deletion/2026-12-10-compute-https.json)은
실제 Compute의 두 DELETE 확인 PUT 응답, DB 진행 상태, 통과한 시나리오 세 개, 두 schema 정리를 기록한다.

이 범위는 이미 접수한 Book의 정규화 취소 단계와 Run별 증거다. Core 공개 접수, Go Worker Main,
로컬 Storage와 완료 조회는 [Book 삭제 서비스 검증](book-deletion-main-e2e.md)에서 확인한다.
