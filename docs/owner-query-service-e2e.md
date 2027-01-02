# Owner Query Core→Go→Core 서비스 검증

기본 모드는 Context ADR-086의 두 metadata GET을 검증한다. 제품 계약은 Context, 서비스 구현은 Core/Go가 소유한다.
기본 `main` mode는 Go의 실제 `cmd/api`와 Core의 일반 production `bootJar`를 실행한다.
명시적인 `fixture` mode는 기존 test-classpath launcher를 유지한다.
Core의 security/issuer/proxy/primary authority와 Go의 verifier/authority client/DB owner·parent·Guard를 mock하지 않는다.
일반 Main의 opt-in 조립 검증과 운영 활성화는 구분한다.

## 실행

Go module의 toolchain, Java25, Core Gradle wrapper, psql, PowerShell/pwsh, Python의 requests/cryptography가 필요하다.
Core에는 opt-in owner-query Runtime과 spool worker 중단 설정, Go에는 owner-query Main 연결이 있어야 한다.
sibling 경로는 모두 parameter로 교체할 수 있다.

```powershell
.\scripts\test-trading-owner-query-service.ps1
# 이미 빌드한 경우에도 계약 sync는 생략하지 않는다.
.\scripts\test-trading-owner-query-service.ps1 -SkipBuild -GoBinary C:\fixture\trading-review-api.exe
# 과거 명시 조립 경로를 별도로 재검증할 때만 선택한다.
.\scripts\test-trading-owner-query-service.ps1 -CoreMode fixture
```

Python CLI는 `--core-port`, `--go-port`, `--timeout-seconds`, `--output-root`, `--core-jar`도 받는다.
키·양방향 자격의 순차 교체와 여러 node 조합은 별도의 [fleet 검증](owner-query-fleet-e2e.md)을 `-CoreMode fleet`로 실행한다.
본문 deadline·상한·socket/slot 취소는 [transport 검증](owner-query-transport-e2e.md)을 `-CoreMode transport`로 실행한다.
ADR-087 목록 전용 일반 Main 검증은 [Account 목록 안내](account-list-service-e2e.md)를 `-CoreMode account-list`로 실행하며 별도로 집계한다.
ADR-088의 [Book 목록 서비스 검증](book-list-service-e2e.md)은 `-CoreMode book-list`로 실행한다.
ADR-089의 [계정 생성·재호출 서비스 검증](account-create-service-e2e.md)은 `-CoreMode account-create`로 실행한다.
ADR-090의 [Book 생성·재호출 서비스 검증](book-create-service-e2e.md)은 `-CoreMode book-create`로 실행한다.
ADR-095의 [Import Artifact 업로드 서비스 검증](import-artifact-upload-service-e2e.md)은 `-CoreMode import-artifact-upload`로 실행한다.
`-CoreJar`/`--core-jar`를 생략하면 `app/build/libs`의 유일한 bootJar를 선택한다.
manifest의 일반 Main과 test fixture class 부재를 검사한다. `-SkipBuild`는 jar/source 일치 증명이 아니므로
리뷰용 최종 실행 전에 고정 source에서 빌드하고 SHA를 함께 확인한다.
환경 파일은 읽기만 하며 process env나 서비스 저장소의 `.env`를 수정하지 않는다. 실제 DB target은 loopback의
`refinvest_integration`으로 제한하고 실행마다 `tnorm_<12hex>` schema를 소유한다. public/기존 schema는 초기화하지 않는다.

## 조립과 보호

1. `verify-contract-sync.ps1 -IncludeWeb`을 먼저 실행한다. 여기의 IncludeWeb은 snapshot 검증이며 실제 Web UI E2E가 아니다.
2. Core의 기존 migration source와 명시 authority candidate SQL을 새로운 schema에 적용한다. Flyway baseline/repair/history를 조작하지 않는다.
   격리 실행 process에서만 Flyway를 끄고 Hibernate validate를 유지한다. 운영 DB history 수용은 아니다.
3. TLS CA·서버 key pair 둘·별도 RS256 signing key와 credential·browser HS256 secret을 생성한다.
   Core 위임 private key는 Go trust file에 넣지 않는다. private 파일은 `.integration-data/owner-query-service/`에만 보관한다.
4. main mode는 일반 component scan과 strict Runtime snapshot을 사용한다. initializer·수동 Bean 주입은 없다.
   Compute/삭제/보존 worker와 `refinvest.trading-review.normalization.delivery.spool-sweep-enabled`를 끈다.
   기존 raw key 미공급과 함께 여섯 legacy worker의 Bean 부재를 실제 `/actuator/beans`에서 확인한다.
   fixture mode는 기존 명시 조립/worker 제외를 유지한다. JVM temp는 두 mode 모두 실행 폴더로 제한한다.
5. 소유한 process만 종료하고 자신이 생성한 schema만 제거한다. port 점유자를 찾아 임의 종료하거나 기존 process를 재사용하지 않는다.

Windows startup의 알려진 10014/Bad address listen 오류만 최대3회 기록 후 재시도한다. 일반 startup/HTTP/SQL/assertion 실패를
retry하지 않는다. 성공 전 시도도 evidence에 남긴다. Windows process 종료는 강제 종료일 수 있으며 graceful drain의 증거가 아니다.
Go의 drain/join·자원 종료 순서는 별도 Go 테스트/CI에서 검증한다.

## 일반 Main의 관측과 종료 fault

main mode만 loopback TLS 관측 중계기를 Go→Core authority 경로에 둔다. 고정 Core endpoint로 원 요청/body/자격을
전달하고 실제 응답/status를 돌려준다. 판정·서명·DB 조회를 대체하지 않으며 production LB 증거로 사용하지 않는다.
중계기는 traceparent·baggage 유무만 최대256건 메모리에 보관한다. JWT·subject·jti·payload는 저장하지 않는다.
양쪽 TLS 검증과 명시 CA를 유지하며 지연 fault는 하나의 callback을 최대8초 보류한다.

기존11개 시나리오 이후 별도 ACTIVE Account를 만들어 다음을 실행한다. 삭제 중인 기존 Account를 다시 열지 않는다.

- 실제 Core primary Hikari pool2개를 authority SQL lock으로 점유한 상태에서 다른 요청의503과 해제 후 재사용.
- JDBC query timeout 뒤503, 대기 SQL 부재와 해제 후 정상 조회.
- 표준 Actuator shutdown으로 새 read를 차단한 뒤 보류했던 실제 authority callback을 전달하여 기존 read200 완료.
  Runtime 완료 → Boot servlet graceful shutdown → Hikari 종료 순서와 실제 Core DB session 반환을 확인한다.
- 같은 일반 jar를 짧은 drain budget으로 다시 실행하여 진행 read503과 `Owner query shutdown incomplete`를 확인한다.
  exit0을 성공한 join으로 해석하지 않는다.

`beans,shutdown` 노출은 생성한 loopback process 설정에만 추가한다. browser JWT·CSRF cookie/header를 사용하며
보안 chain을 해제하지 않는다. 서비스의 기본 Actuator 노출 설정을 바꾸지 않는다. Core graceful 결과와 마지막 Go
소유 process 강제 정리를 별개로 기록한다. 모든 process/중계기 종료 뒤 소유 schema를 제거한다.

## 수용과 증적

- principal 위임·큰 ID·Account5/Book9 DTO·위조 identity header 무시, foreign/absent·ADMIN의 소유권 제한.
- browser401·CSRF403·잘못된 입력400, Member 차단 commit 후403/재허용·positive cache 없음.
- key 차단·authority 미준비503과 별개인 Go readiness, archived metadata·현재 parent 삭제410.
- Core servlet thread4개에서8개 동시 callback을 완료하는 한정 fixture. 운영 처리량/SLO가 아니다.
- 자신의 TR table에 둔 ACCESS EXCLUSIVE fault로 Go 요청 deadline504와 browser disconnect 후 bounded SQL 정리를 확인한다.
  승인되지 않은 durable job 취소나 즉시 철회를 의미하지 않는다.
- Go credential snapshot을 restart로 바꿔 internal401→public502와 legacy DB fallback 부재를 확인한다.
- trace child/trace ID·baggage 비전달, 조회에 따른 idempotency/Import row 미생성, owned process/schema cleanup.

`evidence.json`에는 source revision·Go binary SHA·pass/fail·시도·소유 process·정리 결과만 기록한다.
환경/키/keystore·원 JWT·subject/jti/hash·거래 payload를 artifact에 올리지 않는다. 로그도 private local 산출물이다.
운영 회원 초기화/backfill·권한/키 교체/철회·신뢰 ACL·실제 DB history/ID·Core TR writer 인계·backup restore·전체 부하 수용은 별도다.

## 확인한 실행

[2026-11-27 payload-free 요약](../evidence/owner-query-service/2026-11-27.json)에 최종 격리 서비스 시나리오11개 PASS와
source/binary hash·정리 범위를 기록했다. 첫 sync120초 timeout과 후속 Core TLS probe 실패는 성공으로 계산하지 않는다.
sync600초·소유 process tree 정리/단계 기록, fixture CA/leaf subject 분리·PKCS12 alias·probe 원인 기록을 보완한 뒤 통과했다.
초기 기능 수용 뒤 spool sweeper 제외·JVM temp 격리를 추가하고, 세 저장소의 고정 commit에서 다시 실행했다.
최종 증적은 Go23c1216·Coree6f13be·integration5211525와 실제 binary/source SHA를 기록하며 세 working tree는 clean이었다.

integration CI의 기존 authority 부정 검사는 ADR-086 후 바뀐 오류 문구 대신 과거 `unadopted`를 기대해 실패했다.
기대 문구를 현재 Context verifier에 맞췄으며 runtime flag를 true로 바꾸는 mutation이 실제로 거절되는 조건은 유지한다.
기존 API/Web smoke와 새로운 서비스 E2E를 같은 검증으로 합산하지 않는다.

## 일반 Main 고정 실행

[2026-11-27 일반 Main 증적](../evidence/owner-query-service/2026-11-27-main.json)은 별도의16개 시나리오 PASS다.
Core `090e8e608228a5aba54974a53403480dfa9eb6e0`·Go `67e5e0df6885a2619b5c484a1f2ee5d58e7cd6cf`·harness `cc086f3f30e976bda18f3a997a61d7ccdb56b21c`에서
tracked source가 clean인 상태로 실행했다. 일반 bootJar/Go binary와 세 harness source의 SHA를 함께 기록한다.
별도의 fixture11개를 더해27개로 합산하지 않는다. 최초 개발 실행도16개를 통과했지만 실행 중 source 수정이 있어
고정 source 수용 증적으로 사용하지 않았다. 최종 실행의 짧은 drain용 Core 재기동에서 Windows10014 listen 실패가1회
발생했고 허용된 두 번째 startup에서 READY가 됐다. 실패 시도도 증적에 보존하며 원인 해결이나 무실패 실행으로 해석하지 않는다.

Core 정상 drain과 짧은 예산의 명시 incomplete를 구분해 확인했고, 두 Core 종료 후 이름으로 식별한 primary DB session이
0개임을 확인했다. 중계기·소유 process를 정리한 다음 생성한 schema를 제거했다. full production key/회원 준비,
rotation/fleet·실제 DB history·Core TR writer 인계·backup restore·운영 부하는 미실행이다.

## Import 생성 중계의 응답 유실 검증

[TLS 중계기](../scripts/owner_query_fleet_relay.py)의 `import-create` 역할은 Core와 Go 사이에 둔다.
확인된 고정 loopback Go 노드로 내부 Import POST를 보내고, `import_probe.arm_drop()` 이후 Go의 첫 완전한 `201` 응답을 읽은 뒤 Core 연결을 닫는다. `import_probe.snapshot()`에서 포워딩 요청과 상태, 원 키·요청·응답의 SHA-256을 확인한다. 응답 읽기 상한 2 MiB는 격리 fixture의 메모리 제한이다.

Core와 Go의 Import 생성 Main이 포함된 checkout에서 실행한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode import-create
```

Web을 포함한 계약 동기화를 선행한 뒤 격리 PostgreSQL에서 다음 순서로 확인한다.

1. JWT 또는 CSRF 검증에서 거절된 요청이 중계기에 도달하지 않는지 확인한다.
2. 응답 유실을 한 번 주입한다. 공개 오류를 받은 시점에 중계기 POST가 한 번뿐이고 PostgreSQL에 Session과 매핑이 한 건씩 있는지 확인한다.
3. 새 유효 인증으로 같은 키와 입력을 반복한다. 중계 기록의 키와 입력이 일치하고 공개 `201` 본문의 SHA-256이 Go 응답과 같은지, 원 Session ID와 현재 상태를 돌려받는지 확인한다.

스키마의 pin 표와 Snowflake 표는 Go checkout의 `migrations`가 만들고, 하네스는 합성 node 행만 넣는다. 승인된 배포 pin, 운영 데이터 이력과 기존 키의 재호출은 각 대상에서 별도로 수용한다.

## ImportSession 단건 GET

Context ADR-092의 Core 공개 경로를 일반 Core·Go Main으로 검증한다. 격리 PostgreSQL에서 생성용 권한과 단건 GET 권한을 각각 설정한다.
[Core 중계 PR](https://github.com/refinvest-dev/core-api/pull/178)과 [Go 내부 GET](https://github.com/refinvest-dev/trading-review-api/pull/152)이 반영된 체크아웃을 사용한다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode import-session-get
```

브라우저 인증과 입력 거절, 201 생성 응답과 200 조회의 동일한 DTO, 응답 원문 바이트, 현재 상태,
타인·부재 404, 삭제 410, 분리된 caller 권한과 현재 Member 거절을 확인한다. Go 대상이 없으면 Core는 502를 반환한다.
중계 기록에는 요청·응답 해시, 안전한 trace 및 상태만 저장한다. GET은 원문이나 인증 값, 명령 키를 기록하지 않는다.

## Book의 ImportSession 목록 GET

ADR-093의 공개 목록에는 [Core 공개 중계](https://github.com/refinvest-dev/core-api/pull/184)와
[Go Main의 목록 선택](https://github.com/refinvest-dev/trading-review-api/pull/156)이 필요하다.

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode import-session-list
```

계약 동기화 뒤 일반 Core bootJar, Go API, 격리 PostgreSQL을 실행한다. Core는 목록 중계를, Go는 내부 목록 route를
각각 명시적으로 선택한다. fixture는 현재 Member·목록 caller의 승인과 차단, 잘못된 query와 타인·부재·비활성 Book,
범위를 넘은 빈 페이지, Core fallback 부재를 검증한다.

합성 Session 100개의 품질 보고서를 실제 PostgreSQL에 넣고 Go가 생성한 페이지를 스트리밍한다. 테스트용 TLS 관측
중계기는 바이트와 해시를 계산하고, 브라우저 역할의 수신기는 공개 응답의 바이트와 SHA-256을 비교한다.
짧은 Core 예산으로 재기동한 뒤 작은 페이지에서 부분 본문과 연결 종료를 시험하고, 전송 슬롯과 임시 파일의 해제를 확인한다.
보류된 응답을 Core drain 중 완료한 뒤 connector, DB pool과 process의 종료 순서를 확인한다.
Core와 Go의 시간·바이트·슬롯 값은 격리 fixture 입력이다.

[고정 source에서 실행한 증적](../evidence/owner-query-service/2026-12-03-import-session-list.json)에 8개 통과 시나리오와
계약 동기화, process·schema 정리를 기록했다. 100건 페이지는 98,075,143 bytes였고 Go와 공개 응답의 SHA-256이
일치했다. Core 정상 drain과 primary 연결 반환이 확인됐다. Windows에서 마지막 Go process를 정리한 결과는
Go graceful 종료 증거로 사용하지 않는다. 헤더 전 disconnect는 제한 시간 안의 정리를 확인했다.

## Account·Book 통합 전환 리허설

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode account-book-cutover
```

Web을 포함한 계약 동기화를 먼저 통과해야 한다. 일반 Kotlin Core bootJar가 격리 PostgreSQL 스키마에
Flyway migration과 checksum을 기록한다. 브라우저 역할의 클라이언트가 JWT와 CSRF를 사용해 Account와
Book을 생성한다. 두 생성에서 Core가 만든 실제 멱등 매핑, 네 조회의 본문, 큰 정수 ID를 기준으로 삼는다.

1. 기존 Core를 종료하고 PostgreSQL 연결이 반환된 뒤에만 Go를 시작한다. 같은 스키마로 다시 시작한 Core는
   Account·Book의 POST, 단건 GET, 목록 GET을 Go에 위임한다. DB trigger가 기록한 transaction의 commit으로 각 구간의 쓰기 주체를 확인한다.
2. 전환 전 멱등 키를 재호출해 같은 ID와 현재 저장된 DTO가 반환되는지 확인한다. 단건·목록의 본문과 페이지 순서도
   비교한다. 기존 매핑, Flyway 이력과 checksum, 재호출 직전 allocator 값은 그대로 유지되어야 한다.
3. Go에서 새 Account를 생성한 뒤 Go를 내린다. 선택한 여섯 경로가 모두 `502 UPSTREAM_SERVICE_ERROR`를
   반환하고 Core가 새 DB 쓰기를 수행하지 않는지 확인한다. Go를 다시 시작해 같은 노드의 영속 allocator로 Book을
   생성할 수 있고 두 신규 리소스를 조회할 수 있는지 확인한다.

[2026-12-03 실행 증적](../evidence/owner-query-service/2026-12-03-account-book-cutover.json)에 Flyway 이력 21건,
7개 통과 시나리오와 소유 process·스키마 정리를 기록했다. 전환 전에는 Core, 전환 후에는 Go의 쓰기만
관찰됐다. Go 중단 후 재기동은 장애 복구와 allocator 검증에 사용했다.

리허설 대상은 합성 데이터와 일회성 스키마다. 운영 데이터 인계, production 노드 등록·복구, Account·Book 삭제와
전체 Trading Review writer 인계의 수용 기준은 별도다.
[Account·Book 삭제 전환 리허설](account-book-deletion-cutover-e2e.md)은 같은 DB에서 쓰기 주체를 교체하고
Core 원 요청 보존과 Go의 독립 Book·Account Worker 진행을 검증한다.

Book 삭제 접수 이후 Go Worker와 실제 Compute의 정규화 Run 삭제는
[Book 정규화 Run 서비스 검증](book-normalization-deletion-e2e.md)을 따른다.

## Raw 업로드 후보 복구 Worker 전환 리허설

```powershell
.\scripts\test-trading-owner-query-service.ps1 -CoreMode raw-recovery-cutover
```

계약 사전 검사를 통과하면 loopback의 `refinvest_integration`에 일회성 스키마를 만들고, 합성 PKCS12와
임시 저장소를 준비한다. 검증할 snapshot이 PR에 있으면 해당 commit의 별도 checkout을 `-CorePath`,
`-ContextPath` 등으로 지정할 수 있다. PostgreSQL fixture 계정에는 일회성 Worker 로그인 역할을 만들고
제거할 권한이 필요하다.

1. 일반 Core bootJar가 Flyway로 기존 migration을 적용한다. Core의 `TradingRawOrphanWorker`가 만료된
   미참조 합성 파일을 실제 제거하면 Core에 정상 종료를 요청한다. 프로세스 종료와 해당 PostgreSQL
   연결 반환을 확인한 뒤 Go 소유 후보 테이블을 같은 스키마에 적용한다.
2. Go `cmd/worker`의 standby는 liveness 200과 readiness 503을 반환하고 후보 journal을 건드리지 않는다.
   필수 artifact 조회 grant 누락과 저장소 UUID 불일치는 시작 시 거절되어야 한다. 최소 권한 로그인은
   후보를 삽입하거나 artifact를 수정·삭제할 수 없다.
3. 복구 모드에서 만료 후보와 이미 폐기 결정이 기록된 후보의 DB 행·파일이 제거되는지 확인한다. 공개
   artifact가 참조하는 후보, 아직 유효한 후보, 다른 저장소 UUID의 후보는 보존되어야 한다. Worker를
   중단한 사이 활성 후보의 기한을 만료시키고, 재기동 후 회수되는지 확인한다. Core Flyway 이력과
   journal에 없는 오래된 legacy 파일을 확인하고 테스트가 만든 프로세스·스키마·로그인 역할을 정리한다.

2026-12-04 실행에서 Core Flyway migration 21건과 리허설 8개 시나리오를 통과했다. Core snapshot은
전파 PR의 고정 commit으로 검증했다. Windows에서 Go Worker를 중단하고 재기동해 복구를 확인했으며,
Go의 정상 drain은 이 실행의 수용 항목에 포함하지 않았다. [실행 증적](../evidence/owner-query-service/2026-12-04-raw-recovery-cutover.json)

Worker 대상은 Go journal에 있는 후보 복구다. 이 리허설의 증적 범위는 합성 데이터, 로컬 파일 저장소,
일회성 로그인 역할이다. 운영 writer 인계와 전체 raw orphan·retention 전환에는 별도 수용 검증이 필요하다.
