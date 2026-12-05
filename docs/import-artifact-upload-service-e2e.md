# Import Artifact 업로드 서비스 검증

ADR-095 공개 업로드를 일반 Core `bootJar`, Go `cmd/api`, 격리 PostgreSQL로 실행한다.
Core에서 Go로 보내는 multipart는 실제 TLS 연결을 통과한다. Go에서 Core로 보내는 권위 호출은
기존 TLS 관측기를 사용하며 판정과 Member 조회는 Core가 수행한다.
[Core 중계](https://github.com/refinvest-dev/core-api/pull/190) · [Go 업로드 Main](https://github.com/refinvest-dev/trading-review-api/pull/169)

## 실행

Java 25, Go 저장소의 toolchain, psql, PowerShell, Python의 `requests`, `cryptography`, `psutil`이 필요하다.
`psutil`은 이 모드에서 Core와 Go 프로세스의 RSS를 읽는 데 사용한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode import-artifact-upload
```

계약 검사는 서비스 기동 전에 실행한다. Context에 별도 작업 중인 파일이 있으면 Core와 같은 계약이 담긴
깨끗한 체크아웃을 `-ContextPath`로 전달한다. Web snapshot도 검사한다.
새로 빌드한 실행 파일을 재사용할 때는 `-SkipBuild -CoreJar <jar> -GoBinary <binary>`를 사용한다.

전용 `refinvest_integration` DB의 새 스키마에 Core baseline, 업로드 권위 SQL, Go 후보 저널과
Snowflake 상태를 준비한다. 합성 Session과 로컬 암호화 저장소를 사용한다. 실행이 끝나면
소유한 프로세스, 스키마, raw 저장소를 정리한다. 증적과 fixture 로그는 로컬 `.integration-data/`에 남긴다.

## 확인하는 동작

- JWT Cookie 또는 CSRF가 없으면 Core가 거절하고 Go의 권위 및 등록 경로에 도달하지 않는다.
- 타인의 Session과 checksum 불일치는 Artifact, 원 키 매핑, 미채택 후보를 남기지 않는다.
- 파일 우선으로 제출하면 `201`을 반환하고, metadata 우선으로 같은 키와 입력을 제출하면 같은 Artifact를
  `200`으로 반환한다. PostgreSQL의 Session version·등록·원 키 매핑, RIA1 ciphertext를 확인한다.
- 업로드 전용 caller 권한을 거두면 기존 키도 `403`을 반환한다. 권위 callback에는 trace ID가 전달된다.
- 파일 50 MiB는 등록되고 실제 파일 50 MiB + 1 바이트는 `413`을 반환한다.
  동시에 50 MiB 두 건을 보내고 마지막 part를 보류해 요청이 겹치는 상태를 만든다. 두 서비스의 동시 요청
  한도를 각각 2로 설정하며, 진행 중인 두 건이 있으면 세 번째 요청에 `503`을 반환한다.

## 메모리 증적

`evidence.json`의 `uploadMemory`는 한 건과 동시 두 건의 시나리오별로 Core와 Go의 시작 RSS,
20 ms 간격에서 관측한 최대 RSS와 표본 수를 기록한다. 동시 단계의 시작 RSS에는 직전 업로드의
할당 및 GC 상태가 반영될 수 있다. JVM·Go heap의 순간 최대값이나 운영 용량을 확정하려면
런타임별 메모리 계측과 반복 부하 검증이 필요하다.

## 실행 결과

2026-12-06 Windows 격리 환경에서 9개 시나리오와 소유 프로세스·스키마·raw 저장소 정리가
통과했다. Context `7763432`에서 `verify-contract-sync.ps1 -IncludeWeb`을 먼저 완료하고,
Core `3095292`, Go `b7392ec` 및 Integration `f8b761d`의 코드로 서비스를 실행했다.

| 파일 크기와 동시 요청 | Core 시작 → 관측 최대 RSS | Go 시작 → 관측 최대 RSS | 표본 수 |
|---|---:|---:|---:|
| 50 MiB × 1 | 476.1 → 506.2 MiB | 63.3 → 176.9 MiB | 86 |
| 50 MiB × 2 | 506.1 → 529.9 MiB | 176.9 → 370.5 MiB | 84 |

두 번째 구간에서는 한도에 도달한 동안 세 번째 요청이 `503`으로 거절됐다. 최종 DB에는 Artifact와
원 키 매핑이 각각 4개 남았고 후보 저널은 비어 있었다. 50 MiB + 1 바이트 거절은 두 측정이 끝난 뒤
확인했다. 이 실행은 Go API의 신규 기록과 동일 키 재호출을 검증했다. 운영 파일시스템, 다중 인스턴스,
실제 복구 Worker 경합, Web 브라우저 동작과 운영 heap 한도는 별도 수용 범위다.

## 요청 중단과 복구

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode import-artifact-upload-faults
```

이 모드는 일반 Core·Go API·Go Recovery Worker 실행 파일을 사용한다. 이미 준비한 Worker는
`-GoWorkerBinary <binary>`로 지정할 수 있다. 작은 합성 업로드만 사용하는 전용 TLS 중계기는
검증 기한과 전체 바이트 상한을 적용하고, 원문 대신 요청 수와 중단 지점·상태만 기록한다.

- 브라우저가 본문 일부를 보낸 뒤 연결을 닫는다. 실제 Go 권위 호출까지 도달한 요청이 중단되고,
  Artifact·원 키 매핑·후보가 생기지 않는지 확인한다.
- Go에서 실제 `201`을 받은 뒤 중계기가 응답을 닫는다. Core의 `502` 뒤 같은 키를 제출해
  기존 Artifact를 `200`으로 복구한다. PostgreSQL COMMIT 결과의 불명확성과 HTTP 응답 유실은 별개다.
- 격리 스키마의 idempotency 테이블 잠금으로 등록 트랜잭션을 보류한다. Go가 작성한 RIA1 파일과 영속
  후보가 생긴 뒤 소유한 API 프로세스를 강제 종료한다. Worker는 만료 전 후보를 보존하고, fixture가
  만료를 앞당기면 실제 파일과 후보 행을 정리한다. 먼저 등록된 Artifact의 RIA1 검증은 계속 통과해야 한다.
- Worker를 실행한 상태에서 Go API를 다시 기동한다. 등록 전 중단한 키는 처음 유효한 재제출에서
  `201`, 이어 같은 키의 재호출에서 `200`을 반환해야 한다. 종료 시 전용 Worker DB role도 제거한다.

### 장애 검증 실행 결과

2026-12-06 Windows 격리 환경에서 Integration `7efda0c`, Core `3095292`, Go `b7392ec`로
7개 시나리오가 통과했다. `verify-contract-sync.ps1 -IncludeWeb`을 완료한 Context `7763432`와
동일한 계약 입력을 확인한 뒤 실행했다.

| 장애 지점 | 관측 결과 |
|---|---|
| 브라우저가 일부 본문을 전송한 뒤 연결 종료 | Go 권위 호출과 upstream 전송 종료를 관측했다. Artifact·원 키 매핑·후보는 각각 0개였다 |
| 실제 Go `201` 뒤 응답 유실 | Core는 `502`를 반환했다. 재전송은 클라이언트가 같은 키로 한 번 실행했고, 기존 Artifact를 `200`으로 받았다 |
| RIA1 파일 저장 뒤 등록 트랜잭션 대기 중 Go API 강제 종료 | 이전에 등록한 Artifact 한 건과 미채택 후보 한 건이 남았다. Worker는 만료 전 후보를 보존했다 |
| 후보 만료 뒤 Worker 정리와 API 재시작 | fixture가 해당 후보의 만료를 앞당기자 Worker가 파일과 후보 행을 제거했다. 기존 Artifact의 암호문 검증이 통과했고, 재시작 후 미완료 키는 `201`과 다음 재호출 `200`을 반환했다 |

종료 전 Artifact와 원 키 매핑은 각각 2개였고 후보 저널은 비어 있었다. 소유한 프로세스와 스키마,
raw 저장소, Worker DB role을 제거했다.

## PostgreSQL COMMIT 응답 유실

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode import-artifact-commit-unknown
```

Go API의 DB 연결에만 loopback PostgreSQL 중계기를 둔다. Core와 Worker, 상태 확인용 SQL은
같은 격리 PostgreSQL에 직접 연결한다. fixture의 Artifact INSERT trigger가 발행하는 표식을
사용해 등록 트랜잭션의 COMMIT을 구분한다. 중계기는 인증 정보나 PostgreSQL 본문을 증적에 남기지 않는다.

- COMMIT을 잠시 보류하고 별도 연결에서 원 키 매핑이 보이지 않는 것을 확인한다. COMMIT을 DB에
  전달한 뒤 성공 응답과 idle 상태를 관측하고 Go에 응답을 전달하지 않는다. 공개 `503
  UPLOAD_IMPORT_ARTIFACT_OUTCOME_UNKNOWN`을 확인한 뒤 같은 키를 제출해 동일 Artifact를 `200`으로 받는다.
- 두 번째 요청은 Go의 COMMIT 메시지를 받은 뒤 PostgreSQL에 전달하기 전에 연결을 닫는다.
  공개 응답은 같은 `503`이다. 기존 backend 연결이 사라지고 등록과 원 키 매핑이 비어 있음을
  별도 연결에서 확인한다. Go가 남긴 후보는 Worker가 만료 후 회수한다.
- 롤백된 키를 같은 입력으로 제출하면 Artifact를 한 번 `201`로 만들고, 다시 요청하면 `200`으로 반환한다.
  최종적으로 두 키의 Artifact와 매핑이 각각 한 건씩이며, 이전에 커밋된 RIA1 파일도 확인한다.

### COMMIT 유실 검증 실행 결과

2026-12-06 Windows 격리 환경에서 Integration `2beb84e`의 테스트 코드, Core `3095292`,
Go `b7392ec`로 7개 시나리오를 통과했다. `verify-contract-sync.ps1 -IncludeWeb`을 완료한
Context `7763432`와 동일한 계약 입력을 확인한 뒤 실행했다.

| PostgreSQL에서 확인한 결과 | 공개 Core 응답과 재호출 |
|---|---|
| COMMIT 성공과 idle 상태를 확인했다. 독립 연결에서 등록과 원 키 매핑이 보였다 | `503 UPLOAD_IMPORT_ARTIFACT_OUTCOME_UNKNOWN` 뒤 같은 키와 입력은 동일 Artifact를 `200`으로 반환 |
| COMMIT을 전달하기 전에 연결을 닫았다. 해당 backend가 종료되고 등록과 원 키 매핑이 생기지 않았다 | 같은 `503`을 반환했다. Worker가 만료 후보를 회수한 뒤 같은 키는 한 번 `201`, 다음 요청은 동일 Artifact를 `200`으로 반환 |

Worker는 만료 전 후보를 보존했다. fixture가 해당 후보의 만료를 앞당기자 Worker가 RIA1 파일과
후보 행을 회수했고, 앞서 등록된 Artifact의 암호문 검증은 통과했다. 종료 전 Artifact와 원 키 매핑은
각각 2개였고 후보는 0개였다. 중계기, 소유 프로세스와 스키마, raw 저장소 및 Worker DB role을 정리했다.
