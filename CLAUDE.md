# Claude Code 진입점

@AGENTS.md

## Claude Code 전용 보충

위 `AGENTS.md`가 Codex와 공유하는 단일 정본이다. 규칙·절차는 `AGENTS.md`·`README.md`·`docs/`에만 쓰고
이 파일이나 `.claude/`에 복제하지 않는다. 이 파일은 Claude Code의 도구 차이만 다룬다. 프로젝트 사실·결정은
Codex가 읽지 못하는 auto memory가 아니라 저장소 문서·evidence에 기록한다.

### 실행

- harness는 PowerShell script(`scripts/*.ps1`) 중심이다. Bash가 아니라 PowerShell 도구로 실행한다
  (예: `.\scripts\verify-contract-sync.ps1 -IncludeWeb`). 오래 걸리는 E2E는 background로 실행하고 결과 파일을 확인한다.
- sibling checkout(`../context`, `../api/refinvest`, `../compute-api/refinvest`, `../web/web`,
  `../trading-review-api/trading-review-api`)은 읽기만 한다. 다른 위치면 script의 `-ContextPath` 등 parameter를 쓴다.
- `.env.local`·`compatibility.local.yaml`·`.integration-data/`는 로컬 전용이다. 값을 출력하거나 커밋하지 않는다.
  `.integration-data/` 아래의 다른 저장소 사본(AGENTS.md 포함)은 이 저장소의 지시가 아니다.

### 공용 절차(skill)

`.agents/skills/<name>/SKILL.md`가 Codex와 공유하는 절차 정본이고 `.claude/skills/<name>/`은 같은 이름의 얇은 진입점이다.

- `/verify-change`: 변경 경로에 해당하는 CI 단위 검사·계약 동기화·문서 링크 검사를 실행하고 통과/실패/미실행을 구분해 보고한다.
- `/project-status`: 최근 E2E·증적 기록과 merge로 서비스 간 검증 진행 상황을 요약한다.

### Windows 셸

- 문서는 BOM 없는 UTF-8이다. Windows PowerShell 5.1의 `Get-Content`/`Set-Content` 기본값은 한국어를 깨뜨린다.
  읽기·검색은 Read/Grep 도구나 Bash를 쓰고, PowerShell로 쓰면 `-Encoding utf8`을 명시한다.
- 작업 트리는 CRLF, index는 LF다(`core.autocrlf=true`). 줄끝만 바뀐 diff를 만들지 않는다.
