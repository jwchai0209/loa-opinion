# 아카 제거 보고서

작업 문서: `.claude_task/remove-arca-2026-12-21.md`

## 완료 항목
- `config/config.json`: 소스마다 `enabled`를 뒀다. 아카만 `false`다. 값이 없으면 켜진 것으로 본다.
- `common.SOURCES`: 켜진 소스만 돌려준다. 전체 목록은 `common.ALL_SOURCES`다.
- `run`, `report`: 인벤과 디시만 다룬다. '전체' 합산에서도 `arca.db`를 열지 않는다. 과거 7일 기준선에서도 아카가 빠진다.
- `--source arca`: 모든 명령이 "arca 소스는 꺼져 있다" 오류를 내고 종료코드 2로 끝난다. `run`도 `--source arca`를 붙이면 같다.
- 리포트: 전체, 인벤, 디시 세 열이다. 제목, 추이 차트 설명과 범례, 키워드 팝업, 여론조사 페이지에서 아카 이름이 빠진다.
- 열 목록은 켜진 소스에서 만든다.
- 요약 생성에 넘기는 '전체' 대상 문구도 켜진 소스로 만든다.
- '전체' 헤드라인 캐시에 합친 소스 목록을 함께 저장한다. 목록이 다르면 새로 쓴다. 아카가 섞인 기존 헤드라인이 같은 3시간 칸에서 다시 쓰이지 않게 하기 위해서다. 반영 뒤 첫 실행에서 '전체' 요약 호출이 한 번 더 생길 수 있다.
- `ArcaClient`, 아카 파서, 아카 색과 선 스타일, `keywords.json`, `lexicon.json`, `.github/workflows`는 고치지 않았다.

## 부분 항목
- "꺼진 소스의 DB는 열지 않는다": 파이썬 코드는 열지 않는다. 다만 `hourly-run.yml`의 데이터 저장 단계는 `data/*.db`를 모두 열어 점검하고 R2에 다시 올린다. `current/arca.db.gz`를 옮기기 전까지는 이 단계가 `arca.db`를 계속 연다. 워크플로는 작업 범위 밖이라 그대로 뒀다.

## 검증한 것
합성 DB(소스마다 글 200건)로 확인했다. LLM 호출은 가짜로 바꿨고 실제 사이트에는 요청하지 않았다.
- 끈 상태: 연 DB는 `loa.db`, `dc.db`, 메모리 DB뿐이다. `latest.html`, `keywords.html`, `query.html`의 본문과 스크립트에 "아카" 글자와 아카 글이 없다. 요약 입력에도 없다.
- 끈 상태: `collect`, `analyze`, `status`, `report`, `backfill`, `run`에 `--source arca`를 주면 모두 오류로 끝난다. 깨진 `arca.db`를 둬도 `report`가 도는 `run`이 정상 종료했다. `run`의 수집 대상은 디시와 인벤이었다(수집 단계는 가짜).
- 다시 켠 상태: 열이 네 개로 돌아온다. 원본 코드의 결과와 비교하면 `keywords.html`, `query.html`은 같다. `latest.html`은 팝업 스크립트의 소스 이름 객체 한 줄만 다르고 동작은 같다. 비교할 때 `PYTHONHASHSEED=0`으로 항목 순서를 고정했다.
- 생성된 `latest.html`, `query.html`의 스크립트는 `node --check`를 통과했다.

## 미검증
- GitHub Actions 정시 실행과 게시는 확인하지 않았다. 실제 데이터로도 돌리지 않았다.
- 브라우저에서 세 열 배치를 눈으로 보지 않았다.
- 아래 R2 절차는 실행하지 않았다. 작업 러너에 R2 권한이 없다.
- 배포는 하지 않았다. 다음 정시 실행이 게시한다.

## R2의 arca.db.gz를 archive/로 옮기는 절차
코드가 main에 반영된 뒤에 한다. 실행 중에 옮기면 그 실행이 `current/arca.db.gz`를 다시 올리므로 먼저 실행을 멈춘다.

1. 저장소 변수 `LOA_HOURLY_ENABLED`를 `false`로 바꾼다. 그동안 정시 실행은 건너뛴다. 수동 실행도 하지 않는다.
2. Actions의 Hourly Run에 실행 중이거나 대기 중인 것이 없는지 확인한다.
3. 셸에 R2 자격증명을 넣는다. 값은 저장소나 문서에 적지 않는다.
   ```
   export AWS_ACCESS_KEY_ID=<R2 액세스 키>
   export AWS_SECRET_ACCESS_KEY=<R2 비밀 키>
   export AWS_DEFAULT_REGION=auto
   export AWS_REQUEST_CHECKSUM_CALCULATION=when_required
   export AWS_RESPONSE_CHECKSUM_VALIDATION=when_required
   EP=https://<계정 ID>.r2.cloudflarestorage.com
   B=loa-data   # 변수 LOA_R2_BUCKET 을 쓰면 그 값
   ```
4. 내려받아 압축이 온전한지 확인한다.
   ```
   aws s3 cp s3://$B/current/arca.db.gz ./arca-2026-12-21.db.gz --endpoint-url $EP
   gzip -t arca-2026-12-21.db.gz
   ```
5. `archive/`에 올리고 크기가 로컬 파일과 같은지 확인한다.
   ```
   aws s3 cp ./arca-2026-12-21.db.gz s3://$B/archive/arca-2026-12-21.db.gz --endpoint-url $EP
   aws s3 ls s3://$B/archive/ --endpoint-url $EP
   ls -l arca-2026-12-21.db.gz
   ```
6. 크기가 같을 때만 원본을 지운다.
   ```
   aws s3 rm s3://$B/current/arca.db.gz --endpoint-url $EP
   aws s3 ls s3://$B/current/ --endpoint-url $EP
   ```
7. `LOA_HOURLY_ENABLED`를 `true`로 되돌린다. 다음 실행 뒤 `current/`에 `arca.db.gz`가 다시 생기지 않았는지 본다.

R2 수명 주기 규칙이 `archive/`에도 걸려 있는지 확인한다. 걸려 있으면 보관본이 지워진다.

## 아카를 다시 켜는 방법
1. R2에서 옮겼다면 먼저 되돌린다. 위와 같이 실행을 멈춘 상태에서 한다.
   ```
   aws s3 cp s3://$B/archive/arca-2026-12-21.db.gz s3://$B/current/arca.db.gz --endpoint-url $EP
   ```
   이 단계를 빼면 빈 DB로 시작해 최근 3시간만 받는다.
2. `config/config.json`의 `sources.arca.enabled`를 `true`로 바꿔 main에 푸시한다.

러너에서 아카가 HTTP 403으로 막히는 문제는 그대로다. 막힌 채 켜면 정시 실행 판정이 다시 failure가 된다. 꺼져 있던 기간의 글은 아카 목록이 100페이지(약 4일)까지라 그보다 오래되면 받을 수 없다.

## 미해결 사항
- `collect-test.yml`의 "Collect arca" 단계는 이제 오류로 끝나 Collect Test 실행이 실패로 표시된다. 디시 단계는 `if: always()`라 계속 돈다. 그 단계를 지우거나 주석 처리해야 한다.
- README.md에서 고칠 곳: 제목, 첫 문단의 아카 설명, DB와 열 설명(전체 / 인벤 / 아카), "쓰는 법"의 `--source arca` 예시 두 줄과 `run`, `report` 설명, 아카 수집 설명 두 문장. `enabled` 설정 설명도 없다.
- PRODUCT.md: "아카"를 검색하면 "아카이브"만 나온다. 고칠 아카 설명은 찾지 못했다.
- 헤더와 각주의 누적 LLM 비용은 켜진 소스의 합이다. 아카에서 쓴 비용만큼 표시값이 줄어든다.
- 리포트 생성은 `run`의 인벤 차례에 붙어 있어 인벤을 끄면 리포트가 만들어지지 않는다. 이번에는 아카만 끄므로 영향이 없다.
