# 키워드 웹 등록 작업 보고서

작업 문서: `.claude_task/keyword-web-2026-12-20.md`

## 완료
- Pages Functions 결정 API
  - `functions/api/decisions/index.js`: `POST` 결정 접수(비밀번호 헤더 `X-Admin-Password`), `GET` 대기 결정 조회(토큰 헤더 `X-Sync-Token`).
  - `functions/api/decisions/ack.js`: `POST` 적용 완료 회신(토큰 헤더). 대기 항목을 지우고 `done:<id>`를 30일 남긴다.
  - `functions/_shared.js`: 인증과 공용 도우미. 비밀값은 `env`에서만 읽고 저장소에 없다.
  - 결정 = 종류(`add`/`move`/`delete`/`remove`), 표현, 그룹, 고유 id(UUID), 시각. KV 키는 `pending:<시각>:<id>`.
  - 입력 검증: 종류 화이트리스트, 표현 1~40자, add/move는 그룹 필수.
- 로컬 동기화 `decisions.py`, 명령 `sync-decisions`
  - `run` 시작 때 먼저 호출한다. 받은 결정을 기존 learn 함수(`promote_keyword`, `move_keyword`, `reject(kind=topics)`, `remove_keyword`)로 적용한다.
  - 적용한 id를 `data/decisions_applied.json`에 기록한다. 중복 적용을 막고, 회신이 실패했으면 다음 실행에서 회신만 다시 한다.
  - 토큰 없음, 네트워크 오류, 적용 예외는 모두 로그만 남기고 기존 실행을 계속한다.
- `do_publish`: wrangler를 저장소 루트(cwd)에서 실행해 `functions/`가 같이 올라가게 했다.
- 키워드 페이지(`render_keywords`): 버튼이 명령 복사 대신 API를 호출한다. 비밀번호는 `sessionStorage`에만 둔다. 집계 중 키워드 섹션과 **제거** 버튼을 추가했다.
- 기존 수집, 분석, 학습 동작은 바꾸지 않았다. 메인 리포트의 복사 스크립트도 그대로다.

## 부분
- 키워드 페이지는 다음 게시 때 갱신된다. 결정 접수 직후에는 화면의 항목이 그대로 남고 "접수됨" 문구만 뜬다.
- 같은 결정을 여러 번 보내면 각각 접수된다. 로컬 적용 때 두 번째는 대부분 `failed`로 기록되고 회신은 정상이다.

## 미검증
- Cloudflare 실환경: KV 바인딩, 비밀값, `wrangler pages deploy`가 cwd의 `functions/`를 올리는지, 실제 URL 응답. 이 환경은 배포하지 않았고 계정도 없다.
- 검증한 것: 함수 JS를 가짜 KV로 직접 호출(401, 400, 201, 조회, 회신 삭제), 로컬 동기화를 가짜 HTTP 서버와 임시 설정 사본으로 시험(적용 3건, 재실행 시 중복 적용 없음, 토큰 없을 때 건너뜀), 키워드 페이지 렌더와 JS 문법 검사.
- 브라우저에서 버튼을 눌러 보는 시험은 하지 않았다.

## 사용자 등록 절차
1. 비밀번호(웹 쓰기용)와 토큰(로컬 동기화용)으로 쓸 임의의 긴 문자열 두 개를 만든다.
2. KV 네임스페이스를 만든다: `npx wrangler kv namespace create loa-decisions`
3. Cloudflare 대시보드 → Workers & Pages → `loa-opinion` → Settings → Bindings에서 KV 바인딩을 추가한다. 변수 이름은 `DECISIONS`, 네임스페이스는 위에서 만든 것.
4. 같은 프로젝트의 Settings → Variables and Secrets에서 비밀값(Secret) 두 개를 등록한다.
   - `ADMIN_PASSWORD`: 웹 쓰기 비밀번호
   - `SYNC_TOKEN`: 로컬 동기화 토큰
   (CLI: `npx wrangler pages secret put ADMIN_PASSWORD --project-name loa-opinion`, `... SYNC_TOKEN ...`)
5. 로컬(작업 스케줄러를 돌리는 계정)에 환경변수를 등록한다.
   - `LOA_SYNC_TOKEN`: 4번의 `SYNC_TOKEN`과 같은 값 (필수)
   - `LOA_DECISIONS_URL`: 기본값은 `https://loa-opinion.pages.dev`. 바꿀 때만 설정
   - Windows 예: `setx LOA_SYNC_TOKEN "값"` 후 새 세션에서 작업 스케줄러 재등록 또는 재로그인
6. `python loa_opinion.py publish`로 `functions/`를 포함해 게시한다 (또는 다음 `run`). 바인딩과 비밀값은 배포 이후 적용되므로 3, 4번 뒤에 다시 배포해야 한다.
7. 확인: `https://loa-opinion.pages.dev/keywords.html`에서 버튼을 누르고 비밀번호를 입력한 뒤 "접수됨"을 확인한다. 이어서 `python loa_opinion.py sync-decisions`로 적용 건수를 본다.
