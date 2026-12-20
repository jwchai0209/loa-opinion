# 로아 커뮤니티 여론 분석 (인벤, 아카)

로스트아크 인벤 자유게시판(`board/lostark/6271`)과 아카라이브 로아 채널
(`arca.live/b/lostark`)을 매시간 수집해 여론 흐름을 시간 단위로 계측하고,
외부 의존 없이 열리는 단일 HTML 리포트를 만든다.

소스마다 DB가 따로다 (`data/loa.db` 인벤, `data/arca.db` 아카). 리포트는 각 소스를
분석하고, 두 DB를 메모리에서 합친 '전체'도 같은 함수로 분석해 전체 / 인벤 / 아카 열로
나란히 보인다. 사이트가 다른 같은 닉네임은 다른 사람으로 센다.

## 설치

```
python -m pip install beautifulsoup4 lxml
```

이게 전부다. 감성 2단계는 이미 설치된 `claude` CLI를 subprocess로 부르므로
`anthropic` 패키지도 API 키도 필요 없다. CLI를 못 쓰면 사전 전용으로 떨어지고,
그 사실이 로그·`runs.degraded_reason`·리포트 배지에 남는다.

## 쓰는 법

```
python loa_opinion.py collect --hours 2          # 최근 2시간 수집
python loa_opinion.py collect                    # 기간 미지정 = 증분 수집
python loa_opinion.py backfill --days 7          # 과거 구간 (앵커 보간)
python loa_opinion.py analyze                    # 감성 판정 + 학습 승격
python loa_opinion.py report --hours 24 --open   # 리포트 생성 후 열기
python loa_opinion.py run                        # 스케줄러 진입점
python loa_opinion.py status                     # DB·품질·학습·비용 현황
python loa_opinion.py --source arca collect      # 아카 (collect/backfill/analyze/status)
python loa_opinion.py --source arca backfill --days 4
```

`--source`(기본 inven)는 collect/backfill/analyze/status 대상을 고른다. `run`과
`report`는 항상 두 소스를 다 다룬다. 아카는 목록에 초 단위 시각이 있어 보간이 없고,
글 페이지 한 번에 본문과 댓글이 다 있어 기본으로 모든 글의 본문을 받는다 (`body: all`).
아카 목록은 100페이지(약 4일)까지만 열리므로 그보다 오래된 과거는 받을 수 없다.

### 수집 기간 지정

`--hours N` / `--days N` / `--from YYYY-MM-DD[ HH] --to ...` 중 하나.
`collect`에서 기간을 생략하면 DB 최신 글 이후만 받는 증분 모드가 된다.
`backfill`은 기간을 반드시 요구한다 — 기간 없는 backfill은 증분 수집과
구분되지 않아 의도를 알 수 없기 때문이다.

### 수집 범위

| 플래그 | 뜻 |
|---|---|
| `--body hot` (기본) | 댓글 많은 인기글만 본문·댓글까지 |
| `--body all` | 모든 글의 본문 (요청이 10배 가까이 는다) |
| `--body none` | 목록만 (시간당 3~4 요청) |
| `--no-comments` | 댓글 API를 부르지 않는다 |
| `--hot-limit N` | 심층 수집 시간당 상한 |
| `--delay 0.6` | 요청 간 지연(초) |

## 학습 루프

Haiku 재판정 결과에서 **근거 표현**과 **주제어**를 받아 `config/lexicon.json`과
`config/keywords.json`에 누적한다. 사전이 커지면 "애매한 글" 비율이 떨어지고
LLM 호출과 비용이 줄어든다.

사람이 편집한 영역은 학습이 절대 덮지 않는다:

| 파일 | 사람 편집 영역 | 학습 영역 |
|---|---|---|
| `lexicon.json` | `negative` / `positive` / `negators` / `intensifiers` | `learned`, `ambiguous` |
| `keywords.json` | `groups[].terms` (지표 집계에 사용) | `groups[].candidates`, `discovered` |

**승인 대기 키워드는 집계에 들어가지 않는다.** 자동으로 집계 대상을 늘리면
시간대 간 비교가 깨지기 때문이다. 사람이 승인해야 반영된다.

```
python loa_opinion.py review-learned                      # 학습 항목 검토
python loa_opinion.py promote-terms 망무원 갓창섭           # learned → 사람 편집 사전
python loa_opinion.py promote-keyword 이관 --group content # 승인 대기 → 집계 대상
python loa_opinion.py remove-keyword 이관                  # 집계 대상에서 제거
python loa_opinion.py reject-term 잡담                     # 거절 (재승격 방지)
python loa_opinion.py analyze --no-learn                   # 학습 끄기
```

`promote-keyword` / `remove-keyword`는 `keywords.json`의 `history`에 동작과
시각을 남긴다. 리포트는 이 기록으로 신규 키워드를 히트맵 최상단에 강조하고,
삭제된 키워드를 별도 표로 보인다. 리포트의 **추가** 버튼은 승인 명령을
클립보드에 복사한다 (정적 HTML이라 설정 파일을 직접 고치지 않는다).

승격 조건: 등장 5회 이상, 극성 일관성 0.8 이상, 점수는 중앙값, 2~10자.
반어 비율이 30%를 넘으면 사전이 아니라 `irony_markers` 후보로 분리하고,
극성이 상충하면 `ambiguous`로 보내 "이 표현이 있으면 LLM으로 보내라"는
신호로만 쓴다. 설정 파일은 원자적으로 쓰고 매번 `config/backups/`에 백업한다.

## 작업 스케줄러

```
python loa_opinion.py make-task-xml
schtasks /Create /TN "로아여론분석" /XML "G:\Claude\로아여론분석\작업스케줄러_등록.xml"
```

매시 5분 실행, 중복 실행 방지(`IgnoreNew`), 40분 제한.
`run`은 어떤 단계가 실패해도 다음 단계를 가능한 만큼 진행하고 종료코드 0으로
끝낸다 — 실패를 삼키는 것이 아니라 **기록한 뒤 스케줄러에만 성공으로 보고**하는
것이다. 실제 상태는 `status` 명령과 리포트 헤더에서 본다.

`claude -p`가 OAuth 자격증명을 읽어야 하므로 작업은 현재 사용자 계정
컨텍스트로 등록된다. 비대화형 실행에서 인증이 안 되면 수집·리포트는 그대로
돌고 감성만 사전 전용으로 강등된다.

## 웹 게시

`run`은 리포트를 만든 뒤 `latest.html`을 Cloudflare Pages에 `index.html`로 덮어쓴다(`config.json`의 `publish`). 주소는 https://loa-opinion.pages.dev 다. 처음 설정할 때는 `npx wrangler login`과 `npx wrangler pages project create loa-opinion --production-branch main`을 한 번 실행한 뒤 `publish.enabled`를 true로 바꾼다. 게시가 실패하면 run이 partial이 되고, 로그에 wrangler 출력이 남는다. 수동 게시는 `python loa_opinion.py publish`로 한다.

## 웹 키워드 결정

키워드 페이지(`keywords.html`)의 추가·이동·삭제·제거 버튼은 `functions/api/decisions`(Pages Functions + KV)로 결정을 보낸다. 로컬 `run`이 시작될 때 `decisions.py`가 결정을 받아 learn 함수로 적용하고 서버에 회신한다 (`python loa_opinion.py sync-decisions`로 수동 실행). 웹은 키워드 파일을 직접 고치지 않는다. 비밀값은 Cloudflare 비밀값 `ADMIN_PASSWORD`, `SYNC_TOKEN`과 로컬 환경변수 `LOA_SYNC_TOKEN`에만 둔다. 등록 절차는 `.report/keyword-web-2026-12-20.md`.

## 실패 처리

조용한 실패를 만들지 않는다.

- 모든 예외·강등·건너뜀은 `logs/collect.log`(회전)와 stderr 양쪽에 남는다
- 파싱 실패한 원문은 `logs/failed_html/`, 모델 응답은 `logs/failed_llm/`에 보존
- 목록 파싱이 0건이거나 필수 필드가 비면 `ERROR`로 올리고 즉시 중단한다
- 건너뛴 글은 개수와 글번호까지 센다. 삭제·블라인드된 글(404)은 정상 범위로
  보고 상태에 반영하지 않는다 — 그걸로 매 실행이 `partial`이 되면 신호가 죽는다
- `runs.status`는 `ok` / `partial` / `failed` 세 값이고, 단계가 `failed`를
  보고하면 run도 `failed`다
- "그 시간에 글이 없었다"와 "수집에 실패했다"는 다르게 표현된다

## 지표

| 지표 | 정의 |
|---|---|
| 여론 지수 | 가중 감성 평균. 가중치 `1 + log1p(댓글수) + log1p(추천수)` |
| 동조도 | 댓글의 `(추천−비추천)/(추천+비추천)` 평균 |
| 볼륨 z-score | 직전 7일 동시간대 대비. 임계 2.5 |
| 영향도 | `(키워드 포함 글의 가중 감성 − 전체 가중 감성) × 점유율 × log1p(반응량)` |
| 반감기 | 피크 이후 지수감쇠 회귀의 `ln2/λ`. 3시간 미만이면 "관측 중" |
| 지속 | 피크의 25% 이상을 유지한 연속 시간 수 |
| 재점화 | 피크의 50% 아래로 떨어진 뒤 다시 50% 이상으로 돌아온 횟수 |
| 주도 지수 | 집중도·반복·버스트(+신규)를 정규화해 가중합한 0~100 |

**주도 지수는 통계적 신호이며 실제 조작을 증명하지 않는다.** 소수가 많이 쓰는
것과 조직적으로 미는 것은 이 자료로 구분되지 않는다. `--mask-authors`로
닉네임을 가릴 수 있다.

'신규 작성자' 항목은 과거 작성자 명단이 충분히 쌓여야 의미가 있어서, DB가
얕으면 지수에서 빼고 왜 뺐는지 리포트에 적는다.

## 자료의 한계

- 목록은 시각을 오늘 글만 `HH:MM`으로 준다. 과거 글은 페이지당 2건 상세
  조회를 앵커로 글번호 선형보간해 추정하고(`time_source='interpolated'`,
  오차 ±2분 수준), 추정 비율을 리포트 헤더에 항상 띄운다
- 본문·댓글은 인기글에만 수집하므로 본문 기반 지표는 전수가 아니다
- 작성자 식별은 닉네임뿐이다. 고유 ID가 없어 닉네임 변경은 추적되지 않는다
- 형태소 분석기를 쓰지 않는다(Windows 설치 난이도). n-gram + 불용어로 대체

## 파일 구조

```
loa_opinion.py   CLI
collector.py     수집 (세션·레이트리밋·목록·상세·댓글API·앵커보간)
store.py         SQLite
sentiment.py     사전·규칙 + claude CLI 재판정
learn.py         학습 환류 (승격 규칙, 원자적 쓰기)
analyze.py       시간별 집계·키워드·지속성·주도 신호
report.py        자체포함 HTML + 인라인 SVG
common.py        로깅·설정·원자적 쓰기
config/          config·lexicon·keywords·rejected·backups
assets/          리포트에 심는 woff2 (라틴 서브셋)
data/loa.db      SQLite
reports/         latest.html + report_YYYYMMDD_HH.html
logs/            collect.log, failed_html/, failed_llm/
```

디자인 결정은 `PRODUCT.md`와 `.impeccable/surfaces/report-py.md`에 있다.
