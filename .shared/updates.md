# 공유 지침 변경 기록

이 파일은 Muse 와 Claude Code 와 Codex 가 함께 읽는 공유 기록이다.
지침이 바뀌면 날짜와 내용을 이 파일에 쌓는다.
작업 시작 시 이 파일을 먼저 읽는다.
최신 기록이 아래에 있다.

## 2026-12-20

협업 규약을 .shared/workflow-protocol.md 로 적용했다.
이 규약은 프로젝트 내용이 없는 공용 문서이다. 원본은 travel-guide-simulator 저장소의 같은 경로에 있다.
Claude Code 가 작업서 초안을 .drafts 폴더에 쓴다.
Muse 는 초안을 검수하고 보고서를 확인하고 대시보드를 확인한다. Muse 의 지침은 MUSE.md 에 있다.
사용자가 승인하면 초안을 .claude_task 또는 .codex_task 로 옮긴다. 승인 전에는 실행 폴더에 올리지 않는다.
Codex 는 커밋과 푸시를 하지 않는다.
이 저장소는 .session_guide 를 쓰지 않는다. 규약의 세션 지시서는 .claude_task 작업서로 읽는다.
이번 적용은 규약 파일만 대상이다. .github/workflows 는 바꾸지 않았다.
Codex 커밋과 푸시를 워크플로 단계로 옮기는 일과 concurrency 그룹과 QA 워크플로는 적용하지 않았다.
