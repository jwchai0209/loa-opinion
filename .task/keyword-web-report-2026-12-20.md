# 키워드 웹 등록 보고

## 완료

- `functions/api/decisions.js`: 결정 API 하나. KV 바인딩 `DECISIONS`에 쌓는다.
  - `POST` 쓰기. 헤더 `x-write-password`가 비밀값 `WRITE_PASSWORD`와 같아야 한다.
  - `GET` 대기 결정 목록. 헤더 `x-sync-token`이 비밀값 `SYNC_TOKEN`과 같아야 한다.
  - `PUT` 적용 완료 회신 `{ids:[...]}`. 같은 토큰. 회신된 결정은 KV에서 지운다.
  - 결정 = 종류(add/move/delete/remove) + 표현 + 그룹 + 고유 id(UUID) + 시각. 입력은 서버에서 검증한다. 비밀값이 비어 있으면 모두 거부한다.
- `learn.apply_decisions`: 기존 `promote_keyword`/`move_keyword`/`reject`/`remove_keyword`를 그대로 불러 적용한다. 적용한 id는 `data/applied_decisions.json`에 남겨 중복 적용을 막는다. 예외가 난 결정은 기록하지 않아 다음 실행에서 다시 시도한다.
- `loa_opinion.do_sync_decisions`: `run` 시작 때 결정을 받아 적용하고 적용한 id를 회신한다. 환경변수가 없거나 네트워크·서버 오류면 로그만 남기고 기존 실행을 계속한다(run 상태는 바꾸지 않는다).
- 키워드 페이지(`keywords.html`) 버튼이 명령 복사 대신 API를 호출한다. 추가·이동·삭제 버튼과, 새로 만든 "집계 중인 키워드" 구역의 제거 버튼. 비밀번호는 입력 한 번 뒤 탭을 닫으면 사라지는 sessionStorage에만 둔다.
- 게시: `wrangler`를 프로젝트 루트(cwd)에서 실행해 `functions/`가 같이 올라가게 했다.
- 수집·분석·학습 동작은 안 바꿨다. `analyze.load_keyword_groups`가 집계 중 표현 목록(`pending["active"]`)을 추가로 돌려준다(제거 버튼용).

## 부분

- 승인 대기 키워드 "삭제"는 이전과 같이 거절 목록에 넣는 동작이다(제거와 다르다).
- 로컬 `file://`로 연 키워드 페이지에서는 API가 닿지 않는다. 게시된 주소에서 쓴다.

## 미검증

- 실제 Cloudflare 배포, KV 바인딩, 비밀값 등록, 실제 `wrangler` 배포의 `functions/` 포함은 확인하지 못했다.
- 버튼 클릭 → 브라우저 → API 전체 흐름은 실제로 돌려보지 못했다. 서버 로직(모의 KV로 인증·검증·회신)과 로컬 적용(임시 복사본으로 4종류·중복 방지)만 시험했다. 페이지 HTML 생성은 확인했고 스크립트 동작은 못 봤다.
- 대기 결정 상한은 500건이다(넘으면 429).

## 사용자 등록 절차 (순서대로)

환경변수/비밀값 이름: 로컬 `LOA_SYNC_TOKEN`, Cloudflare 비밀값 `SYNC_TOKEN`(같은 값), Cloudflare 비밀값 `WRITE_PASSWORD`(웹에서 입력할 비밀번호).

1. 긴 무작위 토큰을 만든다. 예: `python -c "import secrets;print(secrets.token_urlsafe(32))"`. 쓰기 비밀번호도 따로 정한다.
2. KV 네임스페이스를 만든다: `npx wrangler kv namespace create DECISIONS` (또는 대시보드 Workers & Pages → KV).
3. 대시보드 → Workers & Pages → `loa-opinion` → Settings → Bindings → KV namespace 추가. 변수 이름 `DECISIONS`, 방금 만든 네임스페이스. Production에 적용.
4. 같은 화면 Variables and Secrets에 `SYNC_TOKEN`(1의 토큰), `WRITE_PASSWORD`(쓰기 비밀번호)를 Secret으로 추가. 또는 `npx wrangler pages secret put SYNC_TOKEN --project-name loa-opinion`.
5. 로컬에 환경변수를 저장한다: `setx LOA_SYNC_TOKEN "<1의 토큰>"`. 새 터미널을 열어야 적용되고, 작업 스케줄러는 로그오프·재로그인 뒤 반영된다.
6. 게시한다: `python loa_opinion.py publish` (또는 다음 `run`). 바인딩·비밀값은 새 배포부터 적용되므로 3~4 다음에 해야 한다.
7. https://loa-opinion.pages.dev/keywords.html 에서 버튼을 눌러 비밀번호를 넣고 "등록됨"이 뜨는지 본다.
8. `python loa_opinion.py run`을 실행하고 `logs/collect.log`에서 "웹 결정 N건을 받았다"와 "결정 적용" 줄을 확인한다.
