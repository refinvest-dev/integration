---
paths:
  - "scripts/**"
  - "fixtures/**"
  - "compose.yaml"
---

# harness script·fixture를 다룰 때

- 소유권·교차 저장소·fixture·로컬 데이터 규칙은 AGENTS.md 1~4절이 정본이다. 제품 계약은 `../context`에서 먼저 바꾼다.
- sibling 경로는 script parameter로 바꿀 수 있어야 하며 submodule·runtime dependency로 만들지 않는다.
- DB 작업은 `refinvest_integration`과 loopback 대상만 허용한다. 다른 DB에 destructive 작업을 하지 않는다.
- internal API key는 `REFINVEST_INTERNAL_API_KEY` 하나만 쓴다. 환경 파일 값을 로그·증적에 남기지 않는다.
- 편집 후 `/verify-change`의 대응 `scripts/test_*.py`를 실행한다.
