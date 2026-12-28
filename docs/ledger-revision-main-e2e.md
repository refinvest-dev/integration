# 장부 Revision 조회 서비스 검증

공개 장부 조회 2개(`getLedgerRevision`, `listLedgerRevisions`)가 Core 중계와 Go API를 거쳐, 업로드한 거래에서 발행된 Revision을 그대로 돌려주는지 확인한다.
업로드와 정규화, 발행도 같은 프로세스들이 먼저 처리한다.

- 계약: Context [ADR-103](https://github.com/refinvest-dev/context/blob/8c7c05f/docs/trading-review/ledger/TRADING_REVIEW_LEDGER_READ_POLICY.md)과 `openapi/core-api.yaml`의 두 operation
- Go 구현 [trading-review-api#358](https://github.com/refinvest-dev/trading-review-api/pull/358)
- 정규화까지의 흐름은 [Go Normalization Worker 서비스 검증](normalization-worker-main-e2e.md)의 하네스를 그대로 쓴다.

이 검증은 임시 schema의 시험이며 운영 활성화가 아니다.

## 결과

**시나리오 14개가 모두 통과한다.** 2026-12-29 로컬 Windows에서 실행했고 계약 검사도 같은 실행에서 통과했다.
Context `8c7c05f`, Core `613af46`, Go `bade73f`, Compute `4deca52`, Web `96fc27f`, integration `fed9f6e`이다.
Core `613af46`은 아직 병합하지 않은 중계 branch의 commit이다. Context는 Core의 문서 snapshot과 같은 revision을 썼고, 이 저장소의 `CONTEXT_REVISION`(`68949b5`)보다 새것이다.

[통과 증적](../evidence/ledger-revision-main/2026-12-29-service-e2e.json)

### 가장 큰 page

품질 보고가 Go의 한도 1 MiB에 가까운 Revision 100개를 한 page로 읽었다. 합성 문제 15,000건씩을 넣은 최악에 가까운 크기이며 보통의 page는 훨씬 작다.

| 요청 | 크기 | 첫 byte | 전체 |
| --- | ---: | ---: | ---: |
| 단건 | 948,376 byte | 0.33초 | 0.36초 |
| 100개 한 요청 | 94,837,743 byte | 14.86초 | 17.62초 |
| 100개 두 요청 동시, 첫째 | 94,837,743 byte | 14.53초 | 16.84초 |
| 100개 두 요청 동시, 둘째 | 94,837,743 byte | 14.06초 | 16.19초 |

- 설정은 Go 목록 한도와 Core `page-bytes` 128 MiB, Core `staging-bytes` 256 MiB(두 건 자리), 요청 timeout Go 29초·Core 30초, Go write timeout 40초다. **측정에 쓴 제안값이며 확정이 아니다.**
- 네 번 실행한 범위는 한 요청 15.4~20.2초, 두 요청 동시 16.8~25.8초다. 가장 느린 값은 다른 작업이 함께 돌던 실행에서 나왔다. 30초의 여유는 크지 않다. 셋째 동시 요청은 자리가 없어 `503`이 되는 설정이다(이 시험에서 요청하지는 않았다).
- Core는 page 전체를 받아 검사한 뒤 첫 byte를 보내므로 첫 byte까지의 시간이 길다.
- Core의 요청 timeout은 owner 중계 전체가 함께 쓴다. 30초로 올리면 다른 중계의 대기 상한도 같이 늘어난다.
- 로컬 값이고 메모리는 재지 않았다. 표는 통과 증적의 실행이다.

### 시험이 결함을 잡는지 확인한 실행

Go API에 결함을 하나씩 심은 실행 파일 6개를 계약 검사 없이 실행했고 모두 실패로 드러났다.

| 심은 결함 | 드러난 곳 |
| --- | --- |
| 관측 구간의 끝이 1초 늦음 | 업로드한 파일과의 비교 |
| 원본 시간대와 복기 시간대가 뒤바뀜 | 가져오기 설정과의 비교 |
| 뒤쪽 page의 시작 위치가 틀림 | page 크기를 바꿔 읽은 비교 |
| 응답 한도를 넘어도 보냄 | 작은 한도의 `503` |
| 목록이 Book 소유자를 확인하지 않음 | 다른 Member의 `404` |
| Book 삭제를 무시함 | 삭제와 겹친 조회 |

### 실행 환경

실행한 PC는 IPv4 loopback 소켓 호출이 가끔 `WinError 10014`를 낸다. [분석 서비스 검증](analysis-main-e2e.md#실행-환경과-증적)과 같이 실패한 호출을 반복하는
Go overlay와 로컬에서 고친 JDK·Python·`psql` 래퍼를 썼다. 제품 코드는 이 때문에 바꾸지 않았다.

이 모드를 더하면서 `analysis` 모드의 계약 schema 검사와 "변경 중 조회" 코드를 공용으로 옮겼다. 옮긴 뒤 `analysis`(27개), `import-validate`(12개), `normalization-worker`(V1, 6개)를 계약 검사 없이 실행해 통과했다.

## 실행

[Import validate 서비스 검증](import-validate-main-e2e.md#실행)과 같은 준비가 필요하고, Python에 `PyYAML`과 `jsonschema`가 더 있어야 한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode ledger-revision -PythonPath $computePython `
    -ContextPath $context -CorePath $core -GoPath $go -ComputePath $compute -WebPath $web
```

## 검증 범위

1. 두 설정을 끈 Core에는 두 경로가 없다(`404`). Go로 요청하지도 않는다.
2. Revision이 없는 Book의 목록은 빈 첫 page다.
3. 발행된 Revision을 업로드한 CSV(원본 hash·행 수), 가져오기 설정, 버전 묶음, 저장된 행과 비교한다. 목록의 항목과 단건은 같다. 저장 위치와 Member ID는 응답에 없다.
4. Revision 7개를 page 크기 1·3·7로 읽어도 최신순의 같은 목록이다. 끝을 넘은 page는 비어 있고 `total`이 그대로다.
5. 다른 표기의 ID, 허용하지 않은 query, 본문은 `400`이며 Go로 가지 않는다.
6. 미인증은 `401`, 다른 Member와 없는 자원은 `404`다. Core 권한 열과 Go caller 권한은 조회마다 따로 막힌다. Go가 멈추면 `502`이고 다시 뜨면 회복한다.
7. Go의 한도를 넘는 page는 자르지 않고 `503`이다. 더 작은 page와 단건은 그대로 읽힌다.
8. 위의 큰 page를 한 건, 두 건 동시로 읽는다. 세 응답의 SHA-256이 같다.
9. 목록을 계속 읽는 동안 회원 접근을 막거나 Book을 삭제한다. 모든 응답은 온전한 `200`이거나 각각 `403`·`410`이며, 변경이 끝난 뒤 시작한 조회는 모두 거절된다.
10. 조회는 아무것도 쓰지 않는다. trace가 이어지고 Go log에 자격 증명이 없으며, Core의 임시 폴더에는 남은 파일이 없다.
11. 성공 응답은 Context `core-api.yaml`의 schema로 검사하고 모두 `Cache-Control: no-store`다. 큰 page는 첫 항목만 schema로 검사한다.

3번 말고는 발행된 Revision 하나를 SQL로 복사해 만든 Revision을 함께 쓴다. 복사본이 겹치지 않도록 임시 schema의 `UNIQUE` 제약 일부를 뺐다.

## 확인하지 않은 범위

- 제한된 DB 역할의 권한. Go가 superuser로 실행됐다.
- 승인된 `implementationDigest`·VersionSet·pin catalog. 합성 값을 썼다.
- record가 많은 Revision의 시간, 두 프로세스의 메모리, 운영과 비슷한 환경의 시간.
- 여러 종목, 불완전한 구간, 품질 문제가 실제로 나온 파일의 Revision.
- ImportSession·Account 삭제와 겹친 조회, 삭제를 접수한 뒤 Worker가 행을 지우는 과정.
- 큰 page를 받는 도중의 연결 끊김과 종료 drain. Core의 단위·통합 시험이 맡는다.
- 운영 DB의 기존 Revision, 운영 DDL·권한 SQL 반영, TLS·secret 배포, Linux CI, 브라우저 UI.
