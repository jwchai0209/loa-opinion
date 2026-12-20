# 협업 규약

이 문서는 프로젝트 내용이 없는 공용 규약이다.
모든 저장소가 같은 문서를 쓴다.
신규 저장소도 이 문서를 그대로 복사해서 쓴다.
복사 방법은 .shared/workflow-template/README.md 에 있다.
프로젝트별 내용은 각 저장소의 CLAUDE.md 와 AGENTS.md 와 MUSE.md 에 둔다.

## 역할

| 역할 | 담당 | 하는 일 | 하지 않는 일 |
|---|---|---|---|
| 사용자 | 사람 | 요구를 전달하고 최종 승인을 한다. 직접 플레이한다. | |
| Claude Code | AI | 지시서 초안을 쓴다. 구현한다. 보고서를 쓴다. 공유 기록을 갱신한다. | 승인 없이 지시서를 실행 폴더에 올리지 않는다. |
| Muse | AI | 지시서 초안을 읽고 검수한다. 보고서를 읽고 확인한다. 대시보드를 확인한다. | 지시서를 실행 폴더에 올리지 않는다. 코드를 고치지 않는다. |
| Codex | AI | QA를 한다. 리서치를 한다. 이미지 리소스를 만든다. | 게임 코드를 고치지 않는다. 커밋과 푸시는 워크플로가 한다. |

기획과 구현을 같은 주체가 모두 닫지 않는다.
기획은 Muse와 사용자가 검수한다.
구현은 Codex QA와 사용자가 검수한다.

## 폴더 약속

| 폴더 | 용도 | 푸시하면 실행되는가 |
|---|---|---|
| .drafts | 지시서 초안과 Muse 검수 의견 | 실행되지 않는다 |
| .session_guide | 승인된 세션 지시서 | Claude Code 세션이 실행된다 |
| .codex_task | 승인된 Codex 작업서 | Codex 작업이 실행된다 |
| .claude_task | 승인된 Claude Code 단발 작업서 | Claude Code 작업이 실행된다 |
| .report | 모든 보고서 | 세션 보고서는 QA를 실행한다 |
| .shared | 공용 규약과 변경 기록 | 실행되지 않는다 |

실행 폴더에 올리는 것이 곧 실행이다.
승인 전 파일은 반드시 .drafts 에 둔다.

## 한 세션의 흐름

```
사용자
  | 요구 전달
  v
Claude Code
  | 저장소와 이전 보고서를 읽고 .drafts/sessionN.md 초안을 쓴다
  | 필요하면 .drafts/codex-작업명-날짜.md 도 쓴다
  v
Muse
  | 초안을 읽고 .drafts/sessionN.review.md 에 검수 의견을 쓴다
  | 반려이면 Claude Code 가 초안을 고친다
  v
사용자
  | 승인한다
  | 반려이면 Claude Code 가 초안을 고친다
  v
Claude Code
  | 초안을 실행 폴더로 옮기고 main 에 푸시한다
  v
워크플로 실행
  |
  +-- .session_guide 푸시: Claude Code 세션이 구현하고 보고서를 푸시한다
  |      |
  |      v
  |    배포
  |      |
  |      v
  |    Codex QA (워크플로 완료 신호로 시작한다)
  |      |
  |      v
  |    .report/qa 날짜 보고서
  |
  +-- .codex_task 푸시: Codex 가 작업하고 워크플로가 결과를 푸시한다
  |
  v
Muse
  | 보고서를 읽고 확인한다
  | 대시보드를 확인한다
  v
사용자
  | 보고서를 읽고 직접 플레이한다
  | 다음 요구를 전달한다
```

## 승인 절차

1. Claude Code 가 초안을 .drafts 에 쓰고 푸시한다. 초안 푸시는 실행을 일으키지 않는다.
2. Muse 가 같은 폴더에 검수 의견 파일을 쓴다.
3. 사용자가 승인한다고 말한다.
4. Claude Code 가 초안을 실행 폴더로 옮기고 푸시한다.
5. 반려된 초안은 고쳐서 같은 파일에 다시 쓴다.

## 파일 이름

| 대상 | 이름 |
|---|---|
| 세션 지시서 | .session_guide/sessionN.md |
| 세션 보고서 | .report/세션N_YYYY-MM-DD.md |
| Codex 작업서 | .codex_task/작업명-YYYY-MM-DD.md |
| Codex 보고서 | .report/작업명-YYYY-MM-DD.md |
| QA 보고서 | .report/qa-YYYY-MM-DD.md |
| 초안 | .drafts/sessionN.md 또는 .drafts/codex-작업명-YYYY-MM-DD.md |
| 검수 의견 | 초안 이름 뒤에 .review 를 붙인다 |

## 워크플로 규칙

- 각 폴더에는 푸시로 시작하는 워크플로가 하나씩만 있다.
- Codex 를 쓰는 워크플로는 모두 같은 concurrency 그룹을 쓴다. 동시에 main 에 쓰지 않기 위해서이다.
- Codex 의 샌드박스는 .git 쓰기가 거절될 수 있다. 커밋과 푸시는 Codex 가 아닌 워크플로 단계가 한다.
- 푸시 전에는 git pull --rebase 를 한다.
- 기본 토큰으로 푸시하면 다른 워크플로의 push 트리거가 시작되지 않는다. 연쇄 실행은 workflow_run 이나 workflow_dispatch 로 건다.
- 워크플로 파일은 .github/workflows 에만 둔다. 다른 폴더의 사본은 실행되지 않는다.

## 이미지 리소스

- Codex 가 이미지 리소스를 만든다. PixelLab MCP 가 설정되어 있으면 쓴다.
- PixelLab 토큰은 저장소 시크릿 PIXELLAB_API_TOKEN 에 둔다. 없으면 PixelLab 없이 작업한다.
- 사용 범위와 비용 한도는 각 저장소의 AGENTS.md 에 적는다.

## 대시보드

- 대시보드는 저장소 안의 정적 페이지이다.
- 스크립트가 .report 의 보고서를 읽어 생성한다. 보고서가 올라오면 자동으로 갱신한다.
- Muse 는 생성된 결과를 확인한다. 손으로 갱신하지 않는다.
- 스크립트와 위치는 만들 때 초안으로 승인받아 정한다.

## 변경 기록

- 규약이 바뀌면 .shared/updates.md 끝에 날짜와 내용을 쌓는다.
- 기존 기록은 고치지 않는다. 바뀐 내용은 새 항목으로 적는다.
- 공용 규약을 바꾸면 모든 저장소에 같은 변경을 적용한다.
