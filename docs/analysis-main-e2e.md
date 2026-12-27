# 분석 서비스 검증

공개 분석 요청이 Core 중계, Go API·분석 Worker, 실제 Compute를 거쳐 저장된 결과로 돌아오는지 확인한다.
거래 원본의 업로드와 정규화도 같은 프로세스들이 먼저 처리한다. 분석은 정규화 결과 V2로 발행한 Revision만 받는다.

- 계약: Context [ADR-102·ADR-105·ADR-106·ADR-107](https://github.com/refinvest-dev/context/blob/1a61f8d6983b/docs/DECISIONS.md)과 `openapi/core-api.yaml`의 분석 operation 8개
- Core 중계 [core-api#219](https://github.com/refinvest-dev/core-api/pull/219), Go 설정 [trading-review-api#342](https://github.com/refinvest-dev/trading-review-api/pull/342),
  Compute 결과 V2 [compute-api#143](https://github.com/refinvest-dev/compute-api/pull/143)·재진입 수정 [compute-api#144](https://github.com/refinvest-dev/compute-api/pull/144)
- 정규화까지의 흐름은 [Go Normalization Worker 서비스 검증](normalization-worker-main-e2e.md)의 하네스를 그대로 쓴다.

이 검증은 임시 schema의 시험이며 운영 활성화가 아니다.

## 구성

| 프로세스 | 구성 |
| --- | --- |
| Core Main | 분석 설정 8개를 끈 구성과 켠 구성으로 각각 기동. 정규화 scheduler는 끔 |
| Go API | 분석 접수·조회·입력 grant 선택. `TRADING_REVIEW_ANALYSIS_MAX_TRADES=9` |
| Go Worker 둘 | `normalization`과 `analysis` 모드. `INTERVAL`·`POLL_INTERVAL`만 500ms |
| Compute | API, 정규화 Worker, 분석 Worker |

거래 수 한도 9는 기간 안의 거래 수와 같게 둔 시험값이며 권장값이 아니다. pin catalog와 분석 VersionSet은 합성 값이다.

입력은 [합성 거래 10건](../scripts/trading_analysis_fixture.py)이다. 기대값은 Context `docs/TRADING_ANALYTICS.md`의 정의로 손으로
계산했고 Compute나 Go의 출력에서 가져오지 않았다. 지표에는 손실 뒤 30분 안의 재진입 세 건과 40분 뒤의 진입 한 건, 증가·동일·감소
pair, 기준값이 있는 pair와 없는 pair가 들어 있다. 한 건은 기간 밖이다.

Compute의 식별 키는 고정한 합성 값이다. 이 값에서는 재진입 거래 세 건의 저장된 할당이 모두 청산, 진입 순서로 놓인다.
할당은 체결 순서가 아니라 `allocationId` 순서로 저장되므로, 순서를 체결 순서로 잘못 읽는 결함이 매번 드러난다. 키가 무작위면
같은 결함이 우연히 통과할 수 있다.

## 결과

**최신 main으로 시나리오 20개가 모두 통과한다.** 2026-12-27 로컬 Windows에서 실행했다. 계약 검사도 같은 실행에서 통과했다.
Context `1a61f8d`, Core `c6c12f0`, Go `865fd7d`, Compute `eb34100`, Web `19906ed`, integration `8183f00`이다.

| Compute | 계약 검사 | 결과 |
| --- | --- | --- |
| main `eb34100` ([compute-api#144](https://github.com/refinvest-dev/compute-api/pull/144) 병합 뒤) | 통과 | 시나리오 20개 통과 |
| main `61d7dd5` (병합 전) | 생략한 디버그 실행 | **실패** `METRIC_VALUES_ENTRY_WITHIN_WINDOW_AFTER_LOSS`. 재진입 3건이 0건으로 계산됨 |

### 이 시험이 찾은 Compute 결함

병합 전 Compute는 재진입 거래의 첫 할당을 진입으로 읽었다
([`engine.py:385`](https://github.com/refinvest-dev/compute-api/blob/61d7dd57c57623c73c6499492c3c37c779d15255/src/refinvest/trading_review/analytics/engine.py#L385)).
발행된 할당은 `allocationId` 순서로 놓이므로 청산이 앞에 올 수 있다. 그런 재진입은 세지 않고 그 pair도 빠졌으며, 오류나 경고 없이
완료된 결과로 저장됐다. 같은 거래를 식별 키 8개로 계산하면 재진입이 0~2건으로 달라졌다. compute-api#144는 진입 할당을 `action`으로 찾는다.

Compute의 회귀 검사에서는 증상 두 가지가 더 드러났다. 이 하네스의 거래에는 없는 경우다.

- 30분 안에 더 늦은 거래가 있으면 건너뛴 거래 대신 그 거래를 연결한다. 이때는 개수가 맞아 보일 수 있다.
- 반전 진입을 같은 시각의 진입으로 분류한다.

병합 전 Compute로 계산해 저장한 결과는 이 수정으로 바뀌지 않는다. 그런 결과가 있으면 재진입과 노출 변화 지표가 틀렸을 수 있다.

### 시험이 결함을 잡는지 확인한 실행

Go API에 결함을 하나씩 심어 확인했다. 한도와 같은 거래 수를 거절하는 결함, pair를 거꾸로 돌려주는 결함, pair 조회
권한이 다른 operation의 설정에 묶인 결함이 모두 실패로 드러났다. 공용 하네스를 고친 뒤 `normalization-worker`(V1·V2)와
`import-validate`도 통과했다. 이 실행들은 compute-api#144 병합 전에 계약 검사를 생략하고 한 디버그 실행이며, 병합 뒤 다시 하지 않았다.

### 실행 환경과 증적

실행한 PC는 IPv4 loopback 소켓 호출이 무작위로 `WinError 10014`를 낸다. 실패한 호출만 반복하도록 Go `net` overlay로 빌드한 binary와
로컬에서 고친 JDK·Python·`psql` 래퍼를 썼다. 제품 코드는 이 때문에 바꾸지 않았다.

최신 main 실행은 네 번째에 통과했다. 앞의 세 번은 계약 검사와 첫 시나리오를 통과한 뒤 이 오류로 서버가 시작하지 못해
`SERVICE_STARTUP_FAILED`로 멈췄고, 제품 검사가 실패한 것은 아니다. 네 번째는 이 오류로 실패한 서버 시작만 더 반복하는 로컬 실행기로 같은
진입점을 실행했다.

- [최신 main의 통과 증적](../evidence/analysis-main/2026-12-27-service-e2e-merged.json)
- [병합 전의 실패와 결함 분석 증적](../evidence/analysis-main/2026-12-27-service-e2e.json). 당시 값을 그대로 둔다.

## 실행

[Import validate 서비스 검증](import-validate-main-e2e.md#실행)과 같은 준비가 필요하고, Python에 `PyYAML`과 `jsonschema`가 더 있어야 한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode analysis -PythonPath $computePython `
    -ContextPath $context -CorePath $core -GoPath $go -ComputePath $compute -WebPath $web
```

`-ResultVersion`은 받지 않는다. 이 모드는 V1과 V2를 스스로 차례로 고른다.

## 검증 범위

1. 설정을 끈 Core에는 분석 경로 8개가 없다(`404`). 켠 Core에만 중계 Controller 8개가 있다.
2. CSRF 누락, 다른 Member, 없는 Revision, V1 Revision, 한도를 넘는 거래 수는 계약의 코드로 거절되고 행을 남기지 않는다.
3. 접수는 `202 PENDING` Run 하나를 만든다. Go 분석 Worker가 없으면 5초 동안 그대로이며 결과 조회 5개는 `409 RESULT_NOT_AVAILABLE`이다.
4. Go Worker가 입력 두 개를 준비해 Compute 작업 하나를 만들고, 입력 grant는 각각 1회 발급·1회 소비된다.
5. Compute 결과를 Go가 발행하고 ACK한다. Go가 저장한 payload는 Compute 작업의 SHA-256·결과 hash와 같다.
6. 지표 3개, ReviewUnit 9건, pair 3건이 손으로 계산한 값과 같다. 목록은 여러 페이지로 나눠 읽고 단건 조회와 비교한다.
7. 같은 키는 같은 Run을 돌려주고, 같은 키의 다른 요청은 `409`이며, 같은 분석의 새 키는 완료된 Run에 합류한다.
8. `publishAsLatest=false`인 둘째 Run은 최신 분석을 바꾸지 않는다.
9. operation마다 미인증, 다른 Member, Core 권한 열, Go caller 권한, Go 중단을 따로 확인한다.
10. 성공 응답은 모두 Context `core-api.yaml`의 schema로 검사하며 `Cache-Control: no-store`다.

## 확인하지 않은 범위

다음은 이 실행으로 검증하지 않았으며 통과로 읽지 않는다.

- 제한된 DB 역할의 권한. Go가 superuser로 실행됐다.
- 승인된 `implementationDigest`·VersionSet·pin catalog. 합성 값을 썼다.
- 권장 한도 2,000건 부근의 크기, 시간, 메모리.
- 여러 종목, 반전, 부분 체결, 같은 시각의 진입, 정확히 30분 경계, 표본 부족·분모 0. 지표 정의의 경계는 Compute의 단위 검사가 맡는다.
- 분석 실패, 작업·grant 재시도, lease 만료, Worker 재시작·중복, 종료 drain.
- 분석 중이거나 완료된 Book의 삭제.
- 결과 V1 분석 작업이 남은 상태의 전환, 정규화 V1에서 V2로의 운영 전환.
- 운영 DDL·권한 SQL 반영, TLS·secret 배포, Linux CI, 브라우저 UI.
