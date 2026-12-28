"""하이브리드 감성 분석.

1단계: 로아 은어 사전 + 규칙 (오프라인, 비용 0)
2단계: 애매한 건만 `claude` CLI 를 subprocess 로 호출해 재판정

사람 편집 영역이 learned 보다 항상 우선한다. CLI 를 못 쓰면 사전 전용으로
강등되지만, 조용히 넘어가지 않고 로그 + runs.degraded_reason + 리포트 배지로 드러낸다.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
from dataclasses import dataclass, field

from common import (FAILED_LLM_DIR, LEXICON_PATH, get_logger, load_json,
                    save_failed_payload)

log = get_logger("sentiment")

POS, NEU, NEG = "긍정", "중립", "부정"
NEG_WINDOW = 4          # 부정어를 찾는 문자 창 크기
INT_WINDOW = 4          # 강조어를 찾는 문자 창 크기
NEGATION_DAMP = 0.8     # 부정 반전 시 강도 감쇠
FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.I)

SYSTEM_PROMPT = (
    "You are a Korean sentiment classifier for Lost Ark game community posts "
    "(Inven free board). Output ONLY valid JSON, no prose, no markdown fences."
)

SUMMARY_SYSTEM_PROMPT = (
    "너는 게임 전문지 기자다. 로스트아크 커뮤니티 여론 집계를 받아 "
    "오늘자 기사의 제목과 리드를 쓴다. 어느 커뮤니티인지는 집계의 '대상' 줄에 있다.\n"
    "- 제목의 주어는 게시판 전체 흐름에서 고른다. [분류], [급등 키워드], 인기글 가운데 글이 가장 많거나 "
    "감성이 한쪽으로 크게 쏠린 것을 주어로 삼는다. [중점 주제] 는 참고 자료이고 우선순위가 아니다. "
    "관련 글이 0건인 주제는 쓰지 않는다.\n"
    "- [중점 주제] 가운데 '인물 확인' 이 붙은 줄은 제목에 인물 이름이 든 글 중 본문을 읽어 실제로 그 인물 "
    "이야기로 확인된 글만 센 것이다. 인물 이름이 들어가도 다른 유저를 비꼬거나 인물과 무관한 글은 인물 여론이 "
    "아니다. 인물을 제목의 주어로 쓰는 것은 그 인물 글이 구간 글의 15% 이상일 때뿐이다. 인물 이야기는 "
    "reasons 에서 2문장까지만 쓴다.\n"
    "- 제목: 신문 기사 제목 문체. 주체, 사건, 여론 반응이 드러나게, 체언 종결이나 "
    "인용형('\"반발\"', '엇갈린 반응')으로 끝낸다. 40자 이내. "
    "'여론 중립' 같은 지표 나열형 제목은 쓰지 않는다.\n"
    "- reasons: 기사 본문 리드 문장 3~5개. '~했다', '~로 나타났다' 체의 완결 문장, "
    "각 70자 이내. 첫 문장은 제목의 근거가 되는 핵심 사실, 이어서 수치(글 수, 비율), "
    "대표 글 반응, 다른 주요 흐름 순으로 쓴다.\n"
    "- 주어진 수치와 글 제목만 근거로 쓴다. 추측, 과장, 인물 비방은 하지 않는다. "
    "인물은 이름만 쓰고 별칭으로 부르지 않는다.\n"
    "- 한국 기사에서 잘 쓰지 않는 부호(—, ·, …)는 쓰지 않는다. 쉼표와 마침표를 쓴다.\n"
    "- '민심테스트' 글은 추천 수가 운영 지지 표다. 추천이 많으면 지지가 많다는 뜻으로 쓴다.\n"
    "- [분류] 줄은 대분류이고, 그 아래 '대분류 › 중분류' 줄은 중분류다. 중분류 하나에 언급이 몰리거나 "
    "감성이 대분류와 다르게 쏠리면, 대분류 이름보다 중분류 이름으로 구체적으로 쓴다. "
    "문장에는 '›' 부호를 쓰지 않고 중분류 이름만 쓴다.\n"
    "- 글 제목 앞의 [글N] 은 근거 번호다. 문장마다 그 문장의 근거가 된 글 번호를 refs 에 넣는다. "
    "수치만 쓴 문장이면 빈 목록이다. 문장 안에는 [글N] 을 쓰지 않는다.\n"
    '출력은 JSON 하나만: {"headline": "...", "reasons": [{"text": "...", "refs": [1, 3]}, ...]}'
)

USER_PROMPT_HEAD = """로스트아크 인벤 자유게시판 글의 감성을 분류해라.

판정 대상은 말투가 아니라 '게임과 운영(업데이트, 디렉터, 정책, 상품)에 대한 글쓴이의 태도'다.
욕설, 거친 말투, 한숨이 있어도 게임과 운영에 대한 불만이 아니면 부정이 아니다.

판정 기준:
- 긍정: 게임/운영/업데이트에 만족, 칭찬, 기대, 이득을 봤다는 내용
  - 운영이나 디렉터를 밈으로 띄우는 글 (예: "디렉터 이번엔 사람 같네")
  - 운영에 불평하는 유저나 분탕을 비꼬는 글은 현재 운영을 지지하는 것이므로 긍정이다
    (예: "불만러들 다 어디 갔냐", "징징이들은 그냥 접어라")
  - 상품 출시 요구, 가격 회복, 앞으로 남은 과제를 바라는 글 (예: "이 펫 빨리 팔아라")
- 부정: 게임/운영에 대한 불만, 실망, 비난, 손해, 이탈 의사, 운영 비판
- 중립: 단순 질문, 정보 요청, 사실 전달, 거래/모집, 감성이 불분명한 잡담
  - 자기 플레이 실패담, 개인 고민, 게임 밖 이야기는 거친 말투여도 중립이다
    (예: "강화 또 터짐 ㅡㅡ", "아 그거만 했으면 깼는데", "점심 뭐 먹지 하")
  (예: "점검 언제 끝나냐", "이 각인 뭐가 좋음?" 은 중립이다)

주의:
- 반어법이 흔하다. "역시 믿고 있었다구요 ㅋㅋ", "갓창섭 감사합니다" 처럼 운영을 비꼬는 게
  명확할 때만 부정이다. 칭찬이 그대로 읽히면 긍정이다
- 인물(디렉터, 운영진, 스트리머)을 띄우는 척하는 반어도 흔하다. 다음 단서가 있으면 반어다:
  칭찬 뒤에 손해, 불만, 사건이 붙는다 (예: "재학이형 덕분에 골드 다 날렸네 감사합니다")
  과장된 존칭, 신격화 별칭(갓○○, 킹○○, ○○님 천재)에 ㅋㅋ, ^^, ~ 가 붙는다 (예: "역시 우리 갓디렉 일처리 클라스 ㅋㅋ")
  같은 칭찬을 반복하거나 '역시', '또', '이번에도'로 기대가 무너졌음을 비꼰다
  운영진을 비꼬면 부정, 불만러나 분탕 유저를 비꼬면 긍정, 운영과 무관한 인물을 비꼬면 중립이다
- 글 끝의 [반응: ...] 은 판정 대상이 아니라 단서다. 비추천이 많거나 댓글이 글쓴이를
  조롱·반박하면 반어일 가능성이 크다. terms 는 [반응] 이 아니라 본문에서만 뽑는다
- 비속어가 있어도 대상이 게임이 아니면 그 글의 감성이 아닐 수 있다
- 은어: 망겜/섭종(부정), 혜자/ㅆㅅㅌㅊ(긍정), 기만(부정), 밸패(맥락에 따라)

각 글에 대해 다음을 돌려줘라:
- idx: 입력 번호
- label: "긍정" | "중립" | "부정"
- score: -1.0 ~ 1.0 (부정이 음수)
- terms: 판정을 끌어낸 표현들. [{"t":"표현","pol":-1 또는 1,"irony":true/false}]
         irony 는 그 표현이 반어로 쓰였는지. 최대 3개
- topics: 글의 주제어 1~3개 (명사, 2~6자). 내용이 없거나 주제가 없으면 [] 로 둔다.
          "내용없음", "기타", "없음", "잡담", "감사" 같은 빈 말은 넣지 않는다
- about: 줄 끝에 [인물 확인: 이름] 이 붙은 글에만 넣는다. 본문까지 읽고, 글쓴이의 태도가 정말로 그 인물
         (그 인물의 운영, 발언, 결정)을 향하면 true, 아니면 false 다. 다음은 false 다:
         · 인물 이름이나 별명을 빌려 다른 유저, 불만러, 분탕, 다른 게임을 비꼬는 글
         · 인물 이름이 지나가듯 나오고 실제 주제는 다른 것 (예: 재학생, 동명이인, 방송 클립 잡담)
         · 인물 밈으로 노는 글이고 그 인물에 대한 불만이나 칭찬이 없는 글
         about 이 false 이면 label 은 인물이 아니라 실제로 비꼬거나 다룬 대상에 대한 태도로 정한다.
         제목만 보고 인물 부정으로 정하지 않는다. 비꼬는 대상이 운영과 무관하면 중립이다.
         [인물 확인] 이 없는 글에는 about 을 넣지 않는다
- offtopic: 로스트아크와 무관한 글이면 true. 일상 잡담, 다른 게임(롤, 피파온라인 등)·e스포츠,
            시사·정치·사회 뉴스, 스포츠 이야기가 해당. 로아와 비교하는 글은 false
            로아 운영진·디렉터(전재학, 금강선 등), 직업(알카, 바드 등), 로아 커뮤니티·스트리머
            이야기는 욕설만 있어도 false. 애매하면 false

JSON 배열만 출력:
[{"idx":1,"label":"부정","score":-0.6,"terms":[{"t":"기만","pol":-1,"irony":false}],"topics":["운영"],"offtopic":false}]

--- 입력 ---
"""


# ------------------------------------------------------------- lexicon

class Lexicon:
    """사람 편집 사전 + 학습된 사전. 충돌 시 사람 편집이 이긴다."""

    def __init__(self, data: dict):
        self.raw = data
        human_neg = _num_map(data.get("negative"))
        human_pos = _num_map(data.get("positive"))
        self.human_terms = dict(human_neg)
        self.human_terms.update(human_pos)

        self.learned_terms = {}
        for term, info in (data.get("learned") or {}).items():
            if not isinstance(info, dict):
                log.warning("learned['%s'] 형식이 잘못됐다 (dict 아님) — 무시한다", term)
                continue
            score = info.get("score")
            if not isinstance(score, (int, float)):
                log.warning("learned['%s'].score 가 숫자가 아니다 — 무시한다", term)
                continue
            if term in self.human_terms:
                log.info("사전 충돌: '%s' 는 사람 편집(%+.2f)을 쓰고 "
                         "learned(%+.2f)는 무시한다",
                         term, self.human_terms[term], score)
                continue
            self.learned_terms[term] = float(score)

        self.terms = dict(self.learned_terms)
        self.terms.update(self.human_terms)
        # 긴 표현을 먼저 매칭해야 '개이득' 이 '개' + '이득' 으로 쪼개지지 않는다
        self.term_order = sorted(self.terms, key=len, reverse=True)

        self.negators = [str(x) for x in (data.get("negators") or [])]
        self.intensifiers = _num_map(data.get("intensifiers"))
        self.irony_markers = [str(x) for x in (data.get("irony_markers") or [])]
        self.ambiguous = set((data.get("ambiguous") or {}).keys())

        log.info("사전 로드: 사람 %d, learned %d, 반어마커 %d, ambiguous %d",
                 len(self.human_terms), len(self.learned_terms),
                 len(self.irony_markers), len(self.ambiguous))

    @classmethod
    def load(cls) -> "Lexicon":
        return cls(load_json(LEXICON_PATH, "lexicon.json"))


def _num_map(d) -> dict:
    out = {}
    if not isinstance(d, dict):
        return out
    for k, v in d.items():
        if k.startswith("_"):
            continue
        if isinstance(v, (int, float)):
            out[str(k)] = float(v)
        else:
            log.warning("사전 항목 '%s' 의 값이 숫자가 아니다 (%r) — 무시한다", k, v)
    return out


@dataclass
class Verdict:
    label: str
    score: float
    matched: list = field(default_factory=list)
    confidence: float = 1.0
    needs_llm: bool = False
    reason: str = ""


def score_text(text: str, lex: Lexicon, cfg: dict) -> Verdict:
    """사전·규칙 판정. 반환값의 needs_llm 이 True 면 2단계 대상."""
    s_cfg = cfg["sentiment"]
    band = s_cfg["neutral_band"]
    amb_band = s_cfg["ambiguous_score_band"]
    min_len = s_cfg["ambiguous_min_title_len"]

    text = text or ""
    total = 0.0
    matched = []
    pos_hits = neg_hits = 0
    consumed = [False] * len(text)

    for term in lex.term_order:
        weight = lex.terms[term]
        start = 0
        while True:
            i = text.find(term, start)
            if i < 0:
                break
            start = i + 1
            if any(consumed[i:i + len(term)]):
                continue          # 더 긴 표현이 이미 먹은 구간
            for j in range(i, i + len(term)):
                consumed[j] = True

            value = weight
            left = text[max(0, i - INT_WINDOW):i]
            for intensifier, mult in lex.intensifiers.items():
                if intensifier in left:
                    value *= mult
                    break

            around = left[-NEG_WINDOW:] + text[i + len(term):i + len(term) + NEG_WINDOW]
            if any(n in around for n in lex.negators):
                value = -value * NEGATION_DAMP

            total += value
            matched.append(term)
            if value > 0:
                pos_hits += 1
            elif value < 0:
                neg_hits += 1

    score = math.tanh(total / 3.0)
    label = POS if score > band else NEG if score < -band else NEU

    irony_present = any(m in text for m in lex.irony_markers)
    amb_term = any(t in text for t in lex.ambiguous)

    needs_llm = False
    reason = ""
    confidence = 1.0
    if not matched and len(text.strip()) >= min_len:
        needs_llm, reason, confidence = True, "no_match", 0.2
    elif irony_present and pos_hits:
        needs_llm, reason, confidence = True, "irony_with_positive", 0.3
    elif pos_hits and neg_hits:
        needs_llm, reason, confidence = True, "mixed_polarity", 0.4
    elif abs(score) < amb_band:
        needs_llm, reason, confidence = True, "weak_score", 0.5
    elif amb_term:
        needs_llm, reason, confidence = True, "ambiguous_term", 0.4
    elif label == POS:
        # 반어는 겉으로 긍정이다 ("경제의신 우리 탁디 믿고있습니다"). 사전 긍정은 다 재확인한다
        needs_llm, reason, confidence = True, "positive_check", 0.6

    return Verdict(label=label, score=round(score, 4), matched=matched,
                   confidence=confidence, needs_llm=needs_llm, reason=reason)


# ----------------------------------------------------------- claude CLI

class CLIUnavailable(Exception):
    """CLI 를 쓸 수 없는 상태. 호출자는 사전 전용으로 강등하고 사유를 기록한다."""


@dataclass
class LLMStats:
    calls: int = 0
    cost: float = 0.0
    classified: int = 0
    failures: dict = field(default_factory=dict)
    degraded_reason: str = ""

    def note(self, kind: str) -> None:
        self.failures[kind] = self.failures.get(kind, 0) + 1

    def summary(self) -> str:
        return ", ".join("%s=%d" % kv for kv in sorted(self.failures.items()))


class ClaudeCLI:
    """`claude -p` headless 호출.

    --restricted 는 쓰지 않는다: JSON 봉투가 사라져 usage/is_error/비용을 못 읽는다.
    --bare 도 쓰지 않는다: 인증을 ANTHROPIC_API_KEY 로만 제한해 키 없는 운영이 깨진다.
    """

    def __init__(self, cfg: dict):
        s = cfg["sentiment"]
        self.model = s["llm_model"]
        self.timeout = s["llm_timeout"]
        self.batch_size = s["llm_batch_size"]
        self.excerpt = s["body_excerpt_chars"]
        self.path = self._resolve_path(s.get("claude_cli_path"))
        self.stats = LLMStats()

    @staticmethod
    def _resolve_path(configured):
        if configured:
            if shutil.which(configured) or _exists(configured):
                return configured
            raise CLIUnavailable(
                "config.sentiment.claude_cli_path 가 가리키는 실행 파일이 없다: %s"
                % configured)
        for candidate in ("claude.cmd", "claude"):
            found = shutil.which(candidate)
            if found:
                return found
        raise CLIUnavailable(
            "claude CLI 를 PATH 에서 찾을 수 없다 "
            "(config.sentiment.claude_cli_path 로 지정할 수 있다)")

    def _call(self, system: str, prompt: str, what: str):
        """CLI 1회 호출. 모델 응답 텍스트를 돌려준다. 타임아웃·봉투 손상은 None,
        CLI 자체 불능은 CLIUnavailable."""
        cmd = [self.path, "-p",
               "--model", self.model,
               "--tools", "",
               # claude.cmd(배치 파일)는 인자 속 줄바꿈에서 명령줄을 끊는다 — 뒤 플래그
               # (--output-format json 등)가 사라져 평문이 돌아온다. 한 줄로 접는다.
               "--system-prompt", " ".join(system.split()),
               "--exclude-dynamic-system-prompt-sections",
               "--output-format", "json"]
        try:
            proc = subprocess.run(
                cmd, input=prompt, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=self.timeout)
        except subprocess.TimeoutExpired:
            self.stats.note("timeout")
            log.warning("CLI 타임아웃 %ds — %s", self.timeout, what)
            return None
        except OSError as e:
            self.stats.note("spawn_failed")
            log.error("CLI 실행 자체가 실패했다: %s", e, exc_info=True)
            raise CLIUnavailable("CLI 실행 실패: %s" % e)

        self.stats.calls += 1

        if proc.returncode != 0:
            self.stats.note("exit_%d" % proc.returncode)
            # --output-format json 은 오류를 stdout 봉투에 담는다 — stderr 만 보면 원인이 사라진다
            detail = (proc.stdout or "").strip()
            try:
                env = json.loads(detail)
                detail = "subtype=%r api_status=%r result=%r" % (
                    env.get("subtype"), env.get("api_error_status"),
                    str(env.get("result"))[:300])
            except (json.JSONDecodeError, AttributeError):
                detail = detail[:500]
            save_failed_payload(FAILED_LLM_DIR, "exit_%d.txt" % proc.returncode,
                                "STDOUT:\n%s\n\nSTDERR:\n%s" % (proc.stdout, proc.stderr))
            log.error("CLI 종료코드 %d — stdout: %s / stderr: %s",
                      proc.returncode, detail, (proc.stderr or "").strip()[:500])
            raise CLIUnavailable("CLI 종료코드 %d" % proc.returncode)

        try:
            envelope = json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            self.stats.note("envelope_bad_json")
            log.warning("CLI 봉투 JSON 파싱 실패 (%s) — 원문을 보존한다", e.msg)
            save_failed_payload(FAILED_LLM_DIR, "envelope.json", proc.stdout or "")
            return None

        if envelope.get("is_error"):
            self.stats.note("is_error")
            log.error("CLI 가 오류를 보고했다: subtype=%r api_status=%r",
                      envelope.get("subtype"), envelope.get("api_error_status"))
            raise CLIUnavailable(
                "CLI is_error (subtype=%r)" % envelope.get("subtype"))

        self.stats.cost += float(envelope.get("total_cost_usd") or 0.0)
        return envelope.get("result") or ""

    def summarize(self, facts: str):
        """집계 수치로 뉴스 헤드라인 + 근거 3~5줄. 실패하면 None (호출 측이 템플릿으로 대체)."""
        result = self._call(SUMMARY_SYSTEM_PROMPT, facts, "요약은 템플릿으로 대체한다")
        if result is None:
            return None
        text = FENCE_RE.sub("", result.strip())
        try:
            data = json.loads(text[text.find("{"):text.rfind("}") + 1])
        except (json.JSONDecodeError, ValueError):
            data = None
        if (not isinstance(data, dict) or not isinstance(data.get("headline"), str)
                or not isinstance(data.get("reasons"), list)):
            self.stats.note("summary_bad_json")
            log.warning("요약 응답 형식이 틀렸다 — 원문 보존, 템플릿으로 대체한다")
            save_failed_payload(FAILED_LLM_DIR, "summary.txt", result)
            return None
        # 프롬프트로 막아도 새는 부호(—, ·, …)는 여기서 쉼표로 바꾼다
        plain = lambda s: re.sub(r"\s*[—·…]+\s*", ", ", str(s)).strip(" ,")
        items = []
        for r in data["reasons"]:
            ns = []
            if isinstance(r, dict):  # {"text", "refs"} 형식
                ns = [n for n in r.get("refs") or [] if isinstance(n, int)]
                r = r.get("text") or ""
            r = re.sub(r"\[글\d+\]\s*", "", str(r))
            if r.strip():
                items.append((plain(r), ns))
        items = items[:5]
        if not any(ns for _, ns in items):
            self.stats.note("summary_no_refs")
            log.warning("요약 응답에 근거 글 번호가 없다 — 링크 없이 쓴다")
        return {"headline": plain(data["headline"])[:80],
                "reasons": [t for t, _ in items], "refs": [ns for _, ns in items]}

    def classify(self, items: list) -> dict:
        """items: [{'id':.., 'text':..}]. 반환: {id: parsed_dict}."""
        out = {}
        for chunk_start in range(0, len(items), self.batch_size):
            chunk = items[chunk_start:chunk_start + self.batch_size]
            out.update(self._classify_chunk(chunk))
        return out

    def _classify_chunk(self, chunk: list) -> dict:
        lines = []
        index_to_id = {}
        for n, item in enumerate(chunk, 1):
            index_to_id[n] = item["id"]
            text = (item["text"] or "").replace("\n", " ").strip()
            ctx = (item.get("ctx") or "").replace("\n", " ")
            lines.append("%d. %s%s%s" % (n, text[:item.get("excerpt") or self.excerpt],
                                        " [반응: %s]" % ctx if ctx else "",
                                        " [인물 확인: %s]" % item["person"] if item.get("person") else ""))
        prompt = USER_PROMPT_HEAD + "\n".join(lines) + "\n"

        result = self._call(SYSTEM_PROMPT, prompt, "이 배치 %d건은 사전 결과를 유지한다 (uid: %s)"
                            % (len(chunk), ", ".join(str(i["id"]) for i in chunk[:10])))
        if result is None:
            return {}

        parsed = _parse_result(result)
        if parsed is None:
            self.stats.note("result_bad_json")
            log.warning("모델 응답을 JSON 으로 읽지 못했다 — 원문 보존, "
                        "이 배치 %d건은 사전 결과 유지", len(chunk))
            save_failed_payload(FAILED_LLM_DIR, "result.txt", result)
            return {}

        out = {}
        for entry in parsed:
            if not isinstance(entry, dict):
                self.stats.note("entry_not_dict")
                continue
            idx = entry.get("idx")
            if not isinstance(idx, int) or idx not in index_to_id:
                self.stats.note("entry_bad_idx")
                continue
            label = entry.get("label")
            if label not in (POS, NEU, NEG):
                self.stats.note("entry_bad_label")
                log.warning("알 수 없는 label %r (idx=%s) — 건너뛴다", label, idx)
                continue
            score = entry.get("score")
            if not isinstance(score, (int, float)):
                self.stats.note("entry_bad_score")
                continue
            out[index_to_id[idx]] = {
                "label": label,
                "score": max(-1.0, min(1.0, float(score))),
                "terms": _clean_terms(entry.get("terms")),
                "topics": _clean_topics(entry.get("topics")),
                "offtopic": entry.get("offtopic") is True,
                "about": entry.get("about") if isinstance(entry.get("about"), bool) else None,
            }

        missing = set(index_to_id.values()) - set(out)
        if missing:
            self.stats.note("idx_missing")
            log.warning("응답에 %d건이 빠졌다 — 사전 결과를 유지한다 (id: %s)",
                        len(missing),
                        ", ".join(str(m) for m in sorted(missing)[:10]))
        self.stats.classified += len(out)
        return out


def _exists(path: str) -> bool:
    from pathlib import Path
    try:
        return Path(path).is_file()
    except OSError:
        return False


def _parse_result(result: str):
    """모델이 ```json 펜스를 붙이는 경우가 실측으로 있으므로 제거 후 파싱한다."""
    text = FENCE_RE.sub("", (result or "").strip())
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("["), text.rfind("]")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, list) else None


def _clean_terms(raw) -> list:
    out = []
    if not isinstance(raw, list):
        return out
    for t in raw[:3]:
        if not isinstance(t, dict):
            continue
        term = t.get("t")
        if not isinstance(term, str) or not term.strip():
            continue
        pol = t.get("pol")
        out.append({
            "t": term.strip(),
            "pol": 1 if isinstance(pol, (int, float)) and pol > 0 else -1,
            "irony": bool(t.get("irony")),
        })
    return out


def _clean_topics(raw) -> list:
    out = []
    if not isinstance(raw, list):
        return out
    for t in raw[:3]:
        if isinstance(t, str) and 1 < len(t.strip()) <= 8:
            out.append(t.strip())
    return out


def is_offtopic(text: str, cfg: dict) -> bool:
    """config sentiment.offtopic_patterns(정규식) 중 하나라도 맞으면 타게임·시사 글로 보고 여론에서 뺀다."""
    pats = cfg["sentiment"].get("offtopic_patterns") or []
    return any(re.search(p, text or "", re.I) for p in pats)
