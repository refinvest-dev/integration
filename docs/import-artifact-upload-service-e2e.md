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
