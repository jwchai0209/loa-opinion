# 초안 폴더

이 폴더에 올린 파일은 워크플로를 실행하지 않는다.
승인 전 지시서는 여기에 둔다.

## 파일

- claude-작업명-날짜.md : Claude Code 작업서 초안이다. 이 저장소는 세션 지시서 대신 .claude_task 를 쓴다.
- codex-작업명-날짜.md : Claude Code 가 쓰는 Codex 작업서 초안이다.
- 초안 이름.review.md : Muse 가 쓰는 검수 의견이다.

## 승인 후

사용자가 승인하면 Claude Code 가 초안을 실행 폴더로 옮긴다.
Claude Code 작업서는 .claude_task 로 옮긴다.
Codex 작업서는 .codex_task 로 옮긴다.
검수 의견은 이 폴더에 남긴다.

자세한 절차는 .shared/workflow-protocol.md 에 있다.
