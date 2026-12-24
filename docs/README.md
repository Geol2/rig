# rig 문서

rig는 YAML로 여러 AI 작업자(hand)를 정의하고 실행하는 Python CLI·로컬 웹 도구입니다. 영어 사용 설명서는 루트의 [README.md](../README.md), 남은 일은 [TODO.md](../TODO.md)에 있습니다.

| 문서 | 내용 |
|---|---|
| [01-구성.md](01-구성.md) | 구성도, 스택·버전, 진입점, 폴더·모듈 표, 실행 흐름, 꼭 알아야 할 규칙 |
| [02-기능-설정.md](02-기능-설정.md) | 명령·웹 API별 기능, rig.yaml 설정, 환경 변수, 알아 둘 동작 |
| [03-배포.md](03-배포.md) | 변경이 main에 들어가는 순서, PC에 반영하는 방법, 버전 규칙 |
| [04-테스트.md](04-테스트.md) | 테스트 명령, 파일별로 보는 것, 새 테스트 붙이는 법, 증상 → 확인할 곳 |

관련 레포: [Geol2/Integration-api-backend](https://github.com/Geol2/Integration-api-backend) — PC끼리 실행 기록을 함께 볼 때만 쓰는 서버(`api.geol2.com`). 없어도 rig는 그대로 동작합니다. rig로 작업하는 다른 프로젝트는 각 설정 파일(`*.rig.yaml`)의 `workspace`로 가리킵니다.

이 문서는 project-docs 스킬로 갱신합니다.
