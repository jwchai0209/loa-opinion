"""학습 루프 — Haiku 판정 결과를 lexicon.json / keywords.json 으로 환류.

사람 편집 영역은 절대 덮지 않는다. 학습값은 learned / ambiguous /
candidates / discovered 라는 별도 영역에만 쓴다.

미성숙 통계는 DB(term_stats, topic_stats)에 버퍼링하고, 승격 조건을
통과한 것만 설정 파일로 나간다.
"""

from __future__ import annotations

import json
import re
import statistics

from common import (KEYWORDS_PATH, LEXICON_PATH, REJECTED_PATH,
                    atomic_write_json, get_logger, load_json)
from store import now_str

log = get_logger("learn")

PARTICLE_ONLY = re.compile(
    r"^(은|는|이|가|을|를|의|에|에서|으로|로|와|과|도|만|까지|부터|보다|"
    r"처럼|같이|라고|이라고|하다|했다|한다|합니다|입니다|그|저|것|거|수|좀|더)$")
HANGUL_OR_WORD = re.compile(r"^[가-힣a-zA-Z0-9ㄱ-ㅎㅏ-ㅣ ]+$")


# --------------------------------------------------------- 스키마 검증

def validate_lexicon(data) -> str:
    if not isinstance(data, dict):
        return "최상위가 dict 가 아니다"
    for key in ("negative", "positive", "intensifiers", "learned", "ambiguous"):
        if key in data and not isinstance(data[key], dict):
            return "%s 가 dict 가 아니다" % key
    for key in ("negators", "irony_markers"):
        if key in data and not isinstance(data[key], list):
            return "%s 가 list 가 아니다" % key
    for key in ("negative", "positive"):
        for term, val in (data.get(key) or {}).items():
            if term.startswith("_"):
                continue
            if not isinstance(val, (int, float)):
                return "%s['%s'] 가 숫자가 아니다" % (key, term)
    for term, info in (data.get("learned") or {}).items():
        if not isinstance(info, dict):
            return "learned['%s'] 가 dict 가 아니다" % term
        if not isinstance(info.get("score"), (int, float)):
            return "learned['%s'].score 가 숫자가 아니다" % term
    if not (data.get("negative") or data.get("positive")):
        return "사람 편집 사전이 비어 있다 — 덮어쓰기 사고로 보인다"
    return ""


def validate_keywords(data) -> str:
    if not isinstance(data, dict):
        return "최상위가 dict 가 아니다"
    groups = data.get("groups")
    if not isinstance(groups, list) or not groups:
        return "groups 가 비어 있거나 list 가 아니다"
    for g in groups:
        if not isinstance(g, dict):
            return "group 항목이 dict 가 아니다"
        if not isinstance(g.get("id"), str) or not g["id"]:
            return "group.id 가 없다"
        if not isinstance(g.get("terms"), list):
            return "group['%s'].terms 가 list 가 아니다" % g.get("id")
        if "candidates" in g and not isinstance(g["candidates"], list):
            return "group['%s'].candidates 가 list 가 아니다" % g["id"]
    tops = {g["id"] for g in groups if not g.get("parent")}
    for g in groups:
        par = g.get("parent")
        if par is None:
            continue
        if par not in tops:
            return "group['%s'].parent '%s' 가 대분류가 아니다 (분류는 대, 중 두 단계까지다)" % (g["id"], par)
    if "discovered" in data and not isinstance(data["discovered"], list):
        return "discovered 가 list 가 아니다"
    if "history" in data and not isinstance(data["history"], list):
        return "history 가 list 가 아니다"
    return ""


def load_rejected() -> dict:
    try:
        data = load_json(REJECTED_PATH, "rejected.json")
    except (OSError, json.JSONDecodeError):
        log.warning("rejected.json 을 읽지 못했다 — 거절 목록 없이 진행한다")
        return {"terms": [], "topics": []}
    return {"terms": set(data.get("terms") or []),
            "topics": set(data.get("topics") or [])}


# ------------------------------------------------------------- 누적

def accumulate(conn, llm_results: dict, bucket_by_id: dict) -> None:
    """LLM 판정의 terms/topics 를 DB 통계에 누적한다.

    llm_results: {target_id: {'label','score','terms','topics'}}
    bucket_by_id: {target_id: 'YYYY-MM-DD HH'}  (주제어 버킷 다양성 판정용)
    """
    ts = now_str()
    term_rows = 0
    topic_rows = 0

    for target_id, res in llm_results.items():
        score = res.get("score", 0.0)
        for t in res.get("terms") or []:
            term = t["t"]
            if not _term_shape_ok(term):
                continue
            _bump_term(conn, term, score, t["pol"], bool(t.get("irony")), ts)
            term_rows += 1
        bucket = bucket_by_id.get(target_id)
        for topic in res.get("topics") or []:
            if not _term_shape_ok(topic):
                continue
            _bump_topic(conn, topic, score, bucket, ts)
            topic_rows += 1

    log.info("학습 통계 누적: 표현 %d건, 주제어 %d건 (대상 %d개)",
             term_rows, topic_rows, len(llm_results))


def _term_shape_ok(term: str) -> bool:
    term = (term or "").strip()
    if not 2 <= len(term) <= 10:
        return False
    if term.isdigit():
        return False
    if PARTICLE_ONLY.match(term):
        return False
    if not HANGUL_OR_WORD.match(term):
        return False
    return True


def _bump_term(conn, term, score, pol, irony, ts) -> None:
    row = conn.execute(
        "SELECT n, pos_count, neg_count, score_sum, scores_json, irony_count,"
        " first_seen FROM term_stats WHERE term=?", (term,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO term_stats (term, n, pos_count, neg_count, score_sum,"
            " scores_json, irony_count, first_seen, last_seen, promoted)"
            " VALUES (?,1,?,?,?,?,?,?,?,0)",
            (term, 1 if pol > 0 else 0, 1 if pol < 0 else 0, score,
             json.dumps([score]), 1 if irony else 0, ts, ts))
        return
    try:
        scores = json.loads(row["scores_json"]) or []
    except json.JSONDecodeError:
        log.warning("term_stats['%s'].scores_json 파싱 실패 — 초기화한다", term)
        scores = []
    scores.append(score)
    scores = scores[-200:]
    conn.execute(
        "UPDATE term_stats SET n=n+1, pos_count=pos_count+?, neg_count=neg_count+?,"
        " score_sum=score_sum+?, scores_json=?, irony_count=irony_count+?,"
        " last_seen=? WHERE term=?",
        (1 if pol > 0 else 0, 1 if pol < 0 else 0, score, json.dumps(scores),
         1 if irony else 0, ts, term))


def _bump_topic(conn, topic, score, bucket, ts) -> None:
    row = conn.execute(
        "SELECT buckets_json FROM topic_stats WHERE topic=?", (topic,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO topic_stats (topic, n, buckets_json, score_sum,"
            " first_seen, last_seen, promoted) VALUES (?,1,?,?,?,?,0)",
            (topic, json.dumps([bucket] if bucket else []), score, ts, ts))
        return
    try:
        buckets = json.loads(row["buckets_json"]) or []
    except json.JSONDecodeError:
        log.warning("topic_stats['%s'].buckets_json 파싱 실패 — 초기화한다", topic)
        buckets = []
    if bucket and bucket not in buckets:
        buckets.append(bucket)
    conn.execute(
        "UPDATE topic_stats SET n=n+1, buckets_json=?, score_sum=score_sum+?,"
        " last_seen=? WHERE topic=?",
        (json.dumps(buckets[-48:]), score, ts, topic))


# ------------------------------------------------------------- 승격

def promote(conn, cfg: dict) -> dict:
    """승격 조건을 통과한 표현/주제어를 설정 파일에 반영한다.

    반환: 변경 요약 dict. 쓰기 실패는 예외로 올라가고 원본은 보존된다.
    """
    lcfg = cfg["learn"]
    if not lcfg.get("enabled", True):
        log.info("학습이 설정에서 꺼져 있다 — 승격을 건너뛴다")
        return {"learned": 0, "ambiguous": 0, "irony": 0,
                "candidates": 0, "discovered": 0, "evicted": 0}

    rejected = load_rejected()
    lexicon = load_json(LEXICON_PATH, "lexicon.json")
    keywords = load_json(KEYWORDS_PATH, "keywords.json")

    human = set()
    for key in ("negative", "positive"):
        human |= {k for k in (lexicon.get(key) or {}) if not k.startswith("_")}

    learned = dict(lexicon.get("learned") or {})
    ambiguous = dict(lexicon.get("ambiguous") or {})
    irony_markers = list(lexicon.get("irony_markers") or [])

    counts = {"learned": 0, "ambiguous": 0, "irony": 0,
              "candidates": 0, "discovered": 0, "evicted": 0}

    rows = conn.execute(
        "SELECT * FROM term_stats WHERE n >= ?", (lcfg["term_min_n"],))
    for row in rows:
        term = row["term"]
        if term in rejected["terms"]:
            continue
        if term in human:
            if term in learned:
                learned.pop(term)
                log.info("'%s' 는 사람 편집에 있으므로 learned 에서 제거한다", term)
            continue
        if not (lcfg["term_min_len"] <= len(term) <= lcfg["term_max_len"]):
            continue

        n = row["n"]
        pos, neg = row["pos_count"], row["neg_count"]
        decided = pos + neg
        if decided == 0:
            continue
        agree = max(pos, neg) / decided

        irony_ratio = row["irony_count"] / n if n else 0.0
        if irony_ratio > lcfg["irony_ratio_threshold"]:
            if term not in irony_markers:
                irony_markers.append(term)
                counts["irony"] += 1
                log.info("'%s' 반어 비율 %.0f%% (n=%d) → irony_markers 후보로 분리",
                         irony_ratio * 100, n)
            ambiguous.pop(term, None)
            conn.execute("UPDATE term_stats SET promoted=2 WHERE term=?", (term,))
            continue

        if agree < lcfg["term_min_agree"]:
            if term not in ambiguous:
                counts["ambiguous"] += 1
            ambiguous[term] = {
                "n": n, "pos": pos, "neg": neg,
                "note": "극성 상충(일치율 %.2f) — 사전 미반영" % agree,
            }
            learned.pop(term, None)
            conn.execute("UPDATE term_stats SET promoted=3 WHERE term=?", (term,))
            continue

        try:
            scores = json.loads(row["scores_json"]) or []
        except json.JSONDecodeError:
            log.warning("term_stats['%s'].scores_json 파싱 실패 — 승격 건너뜀", term)
            continue
        if not scores:
            continue
        # 중앙값을 쓴다 — 이상치 한두 건에 흔들리지 않게.
        median = statistics.median(scores)
        weight = round(median * 2.5, 2)       # -1~1 점수를 사전 가중치 스케일로
        if abs(weight) < 0.4:
            continue

        if term not in learned:
            counts["learned"] += 1
            log.info("learned 승격: '%s' score=%+.2f n=%d agree=%.2f",
                     term, weight, n, agree)
        learned[term] = {
            "score": weight, "n": n, "agree": round(agree, 3),
            "first_seen": row["first_seen"], "last_seen": row["last_seen"],
        }
        ambiguous.pop(term, None)
        conn.execute("UPDATE term_stats SET promoted=1 WHERE term=?", (term,))

    # 상한 초과분은 신뢰도(n x agree) 최하위부터 제거
    cap = lcfg["learned_max_entries"]
    if len(learned) > cap:
        ranked = sorted(learned.items(),
                        key=lambda kv: kv[1].get("n", 0) * kv[1].get("agree", 0))
        for term, _ in ranked[:len(learned) - cap]:
            learned.pop(term)
            counts["evicted"] += 1
        log.info("learned 상한 %d 초과 — 신뢰도 최하위 %d건 제거",
                 cap, counts["evicted"])

    lexicon["learned"] = learned
    lexicon["ambiguous"] = ambiguous
    lexicon["irony_markers"] = irony_markers

    counts.update(_promote_topics(conn, keywords, lcfg, rejected))

    atomic_write_json(LEXICON_PATH, lexicon,
                      backup_keep=lcfg["backup_keep"], validator=validate_lexicon)
    atomic_write_json(KEYWORDS_PATH, keywords,
                      backup_keep=lcfg["backup_keep"], validator=validate_keywords)

    log.info("승격 결과: learned +%d, ambiguous +%d, irony +%d, "
             "candidates +%d, discovered +%d, 제거 %d",
             counts["learned"], counts["ambiguous"], counts["irony"],
             counts["candidates"], counts["discovered"], counts["evicted"])
    return counts


def _is_junk(topic: str, rejected: dict) -> bool:
    """주제어로 쓸모없는 말: 거절 목록, 1글자, 한글·영문이 없는 것(숫자·기호만)."""
    return (topic in rejected["topics"] or len(topic) < 2
            or not re.search(r"[가-힣A-Za-z]", topic))


def _drop_pending(keywords: dict, term: str) -> bool:
    """candidates·discovered 에서 term 을 뺀다. 뺀 게 있으면 True."""
    hit = False
    for g in keywords["groups"]:
        if term in (g.get("candidates") or []):
            g["candidates"].remove(term)
            hit = True
    before = len(keywords.get("discovered") or [])
    keywords["discovered"] = [d for d in keywords.get("discovered") or []
                              if d.get("term") != term]
    return hit or len(keywords["discovered"]) < before


def move_keyword(cfg: dict, term: str, group_id: str) -> bool:
    """승인 대기 주제어를 다른 그룹의 candidates 로 옮긴다 (discovered → 그룹 후보 포함)."""
    keywords = load_json(KEYWORDS_PATH, "keywords.json")
    target = next((g for g in keywords["groups"] if g["id"] == group_id), None)
    if target is None:
        log.error("그룹 '%s' 가 없다. 가능한 id: %s", group_id,
                  ", ".join(g["id"] for g in keywords["groups"]))
        return False
    if not _drop_pending(keywords, term):
        log.error("'%s' 는 승인 대기 목록에 없다", term)
        return False
    target.setdefault("candidates", []).append(term)
    atomic_write_json(KEYWORDS_PATH, keywords,
                      backup_keep=cfg["learn"]["backup_keep"],
                      validator=validate_keywords)
    log.info("'%s' 를 그룹 %s 후보로 옮겼다", term, group_id)
    return True


def _promote_topics(conn, keywords: dict, lcfg: dict, rejected: dict) -> dict:
    """주제어를 그룹 candidates 또는 discovered 로 올린다. terms 는 건드리지 않는다."""
    counts = {"candidates": 0, "discovered": 0}
    groups = keywords["groups"]
    term_to_group = {}
    for g in groups:
        for t in g.get("terms") or []:
            term_to_group[t] = g
        g.setdefault("candidates", [])
        # 거절 목록이 나중에 늘어도 이미 올라간 쓰레기가 남지 않게 매번 다시 거른다
        g["candidates"] = [c for c in g["candidates"] if not _is_junk(c, rejected)]
    discovered = {d["term"]: d for d in keywords.get("discovered") or []
                  if isinstance(d, dict) and "term" in d
                  and not _is_junk(d["term"], rejected)}

    rows = conn.execute(
        "SELECT * FROM topic_stats WHERE n >= ? AND promoted = 0",
        (lcfg["topic_min_n"],))
    for row in rows:
        topic = row["topic"]
        if _is_junk(topic, rejected) or topic in term_to_group:
            continue
        try:
            buckets = json.loads(row["buckets_json"]) or []
        except json.JSONDecodeError:
            log.warning("topic_stats['%s'].buckets_json 파싱 실패 — 건너뜀", topic)
            continue
        # 한 이슈의 단발성 단어를 배제: 서로 다른 시간 버킷에 나타나야 한다
        if len(set(buckets)) < lcfg["topic_min_buckets"]:
            continue

        host = _match_group(topic, groups)
        avg = row["score_sum"] / row["n"] if row["n"] else 0.0
        if host is not None:
            if topic not in host["candidates"]:
                host["candidates"].append(topic)
                counts["candidates"] += 1
                log.info("candidates 승격: '%s' → 그룹 %s (n=%d, 버킷 %d개) "
                         "— 집계 미반영, 승인 대기",
                         topic, host["id"], row["n"], len(set(buckets)))
        elif topic not in discovered:
            discovered[topic] = {
                "term": topic, "n": row["n"],
                "avg_sentiment": round(avg, 3),
                "first_seen": row["first_seen"],
            }
            counts["discovered"] += 1
            log.info("discovered 승격: '%s' (n=%d, 평균감성 %+.2f) "
                     "— 집계 미반영, 승인 대기", topic, row["n"], avg)
        else:
            discovered[topic].update(
                {"n": row["n"], "avg_sentiment": round(avg, 3)})
        conn.execute("UPDATE topic_stats SET promoted=1, mapped_group=? "
                     "WHERE topic=?", (host["id"] if host else None, topic))

    keywords["discovered"] = sorted(
        discovered.values(), key=lambda d: -d.get("n", 0))[:200]
    return counts


def _match_group(topic: str, groups: list):
    """주제어가 기존 그룹 terms 와 부분 문자열로 겹치면 그 그룹에 붙인다."""
    for g in groups:
        for t in g.get("terms") or []:
            if len(t) >= 2 and (t in topic or topic in t):
                return g
    return None


# ------------------------------------------------- 사람이 검토하는 경로

def review(conn, cfg: dict) -> dict:
    lexicon = load_json(LEXICON_PATH, "lexicon.json")
    keywords = load_json(KEYWORDS_PATH, "keywords.json")
    learned = sorted((lexicon.get("learned") or {}).items(),
                     key=lambda kv: -(kv[1].get("n", 0) * kv[1].get("agree", 0)))
    ambiguous = sorted((lexicon.get("ambiguous") or {}).items(),
                       key=lambda kv: -kv[1].get("n", 0))
    candidates = [(g["id"], c) for g in keywords["groups"]
                  for c in g.get("candidates") or []]
    pending = conn.execute(
        "SELECT COUNT(*) AS c FROM term_stats WHERE promoted=0 AND n < ?",
        (cfg["learn"]["term_min_n"],)).fetchone()["c"]
    return {
        "learned": learned,
        "ambiguous": ambiguous,
        "irony_markers": lexicon.get("irony_markers") or [],
        "candidates": candidates,
        "discovered": keywords.get("discovered") or [],
        "pending_terms": pending,
    }


def promote_terms(cfg: dict, terms: list) -> int:
    """learned → 사람 편집 영역(negative/positive)으로 옮긴다."""
    lexicon = load_json(LEXICON_PATH, "lexicon.json")
    learned = lexicon.get("learned") or {}
    moved = 0
    for term in terms:
        info = learned.get(term)
        if info is None:
            log.warning("'%s' 는 learned 에 없다 — 건너뛴다", term)
            continue
        score = float(info["score"])
        bucket = "positive" if score > 0 else "negative"
        lexicon.setdefault(bucket, {})[term] = score
        learned.pop(term)
        moved += 1
        log.info("'%s' 를 %s 로 승격했다 (score=%+.2f)", term, bucket, score)
    if moved:
        lexicon["learned"] = learned
        atomic_write_json(LEXICON_PATH, lexicon,
                          backup_keep=cfg["learn"]["backup_keep"],
                          validator=validate_lexicon)
    return moved


def promote_keyword(cfg: dict, term: str, group_id: str) -> bool:
    """candidates/discovered → 그룹 terms. 이제부터 지표 집계에 들어간다."""
    keywords = load_json(KEYWORDS_PATH, "keywords.json")
    target = next((g for g in keywords["groups"] if g["id"] == group_id), None)
    if target is None:
        log.error("그룹 '%s' 가 없다. 가능한 id: %s", group_id,
                  ", ".join(g["id"] for g in keywords["groups"]))
        return False
    if term in (target.get("terms") or []):
        log.warning("'%s' 는 이미 그룹 %s 의 terms 에 있다", term, group_id)
        return False
    other = next((g["id"] for g in keywords["groups"] if term in (g.get("terms") or [])), None)
    if other:   # 수동 추가가 다른 분류의 집계 키워드와 겹치면 두 번 세게 된다
        log.error("'%s' 는 이미 분류 %s 에서 집계 중이다 — 옮기려면 '선택한 키워드 옮기기' 를 쓴다", term, other)
        return False

    target.setdefault("terms", []).append(term)
    _record_history(keywords, term, group_id, "added")
    _drop_pending(keywords, term)
    atomic_write_json(KEYWORDS_PATH, keywords,
                      backup_keep=cfg["learn"]["backup_keep"],
                      validator=validate_keywords)
    log.info("'%s' 를 그룹 %s 의 terms 로 승격했다 — 다음 analyze 부터 집계에 반영된다",
             term, group_id)
    return True


def _record_history(keywords: dict, term: str, group_id: str, action: str) -> None:
    """키워드 추가·제거를 keywords.json 의 history 에 남긴다 (리포트가 신규/삭제 표시에 쓴다)."""
    keywords.setdefault("history", []).append(
        {"term": term, "group": group_id, "action": action, "at": now_str()[:16]})


def remove_keyword(cfg: dict, term: str) -> bool:
    """그룹 terms 에서 뺀다. 다음 analyze 부터 집계에서 빠지고, 리포트의 삭제 표로 간다."""
    keywords = load_json(KEYWORDS_PATH, "keywords.json")
    owner = next((g for g in keywords["groups"] if term in (g.get("terms") or [])), None)
    if owner is None:
        log.error("'%s' 는 어느 그룹 terms 에도 없다", term)
        return False
    owner["terms"].remove(term)
    _record_history(keywords, term, owner["id"], "removed")
    atomic_write_json(KEYWORDS_PATH, keywords,
                      backup_keep=cfg["learn"]["backup_keep"],
                      validator=validate_keywords)
    log.info("'%s' 를 그룹 %s 의 terms 에서 제거했다", term, owner["id"])
    return True


# ---------------------------------------------------------------- 그룹(카테고리) 관리
# 그룹 이벤트는 history(키워드 단위, 리포트의 신규/삭제 표가 읽는다)와 섞지 않고
# group_history 에 따로 남긴다.

GROUP_LABEL_MAX = 20


def _record_group_history(keywords: dict, group_id: str, action: str, **extra) -> None:
    keywords.setdefault("group_history", []).append(
        {"group": group_id, "action": action, "at": now_str()[:16], **extra})


ETC_LABEL = "기타"   # analyze 의 '기타' 집계 단위와 겹치지 않게 중분류 이름으로 쓰지 않는다


def _label_taken(keywords: dict, label: str, except_id: str | None = None,
                 parent: str | None = None) -> dict | None:
    """같은 층(대분류끼리, 또는 같은 대분류 아래 중분류끼리)에 같은 이름이 있으면 그 그룹."""
    key = label.strip().casefold()
    return next((g for g in keywords["groups"] if g["id"] != except_id
                 and g.get("parent") == parent
                 and str(g.get("label") or g["id"]).strip().casefold() == key), None)


def _label_error(keywords: dict, label: str, parent: str | None,
                 except_id: str | None = None) -> str:
    if not label or len(label) > GROUP_LABEL_MAX:
        return "그룹 이름은 1~%d자다: %r" % (GROUP_LABEL_MAX, label)
    if parent and label.casefold() == ETC_LABEL:
        return "중분류 이름으로 '%s' 는 쓸 수 없다 (중분류에 안 넣은 키워드 칸 이름이다)" % ETC_LABEL
    dup = _label_taken(keywords, label, except_id=except_id, parent=parent)
    if dup is not None:
        return "같은 %s에 같은 이름이 이미 있다: '%s' (id %s)" % (
            "대분류 안" if parent else "대분류 목록", label, dup["id"])
    return ""


def _clean_label(label: str) -> str:
    return " ".join((label or "").split())


GROUP_ID_RE = re.compile(r"^w[0-9a-f]{8,16}$")


def add_group(cfg: dict, label: str, parent: str | None = None, gid: str | None = None) -> bool:
    """빈 그룹을 만든다. parent 를 주면 그 대분류 아래 중분류다. id 는 자동(g + 시각)이다.
    웹에서 만든 분류는 결정 API 가 정한 id(w + 16진수)를 받는다. 적용 전에도 그 id 로 키워드를
    미리 넣어 둘 수 있게 하기 위해서다."""
    label = _clean_label(label)
    parent = parent or None
    keywords = load_json(KEYWORDS_PATH, "keywords.json")
    if parent is not None:
        pg = next((g for g in keywords["groups"] if g["id"] == parent), None)
        if pg is None or pg.get("parent"):
            log.error("상위 분류 '%s' 가 대분류가 아니다 (분류는 대, 중 두 단계까지다)", parent)
            return False
    err = _label_error(keywords, label, parent)
    if err:
        log.error(err)
        return False
    ids = {g["id"] for g in keywords["groups"]}
    if gid is not None:
        if not GROUP_ID_RE.match(gid) or gid in ids:
            log.error("분류 id '%s' 를 쓸 수 없다 (형식이 틀렸거나 이미 있다)", gid)
            return False
    else:
        base = "g" + now_str()[:16].replace("-", "").replace(":", "").replace(" ", "")
        gid, i = base, 2
        while gid in ids:
            gid, i = "%s_%d" % (base, i), i + 1
    g = {"id": gid, "label": label, "terms": [], "candidates": []}
    if parent:
        g["parent"] = parent
    keywords["groups"].append(g)
    _record_group_history(keywords, gid, "added", label=label, **({"parent": parent} if parent else {}))
    atomic_write_json(KEYWORDS_PATH, keywords, backup_keep=cfg["learn"]["backup_keep"],
                      validator=validate_keywords)
    log.info("그룹 '%s' (id %s%s) 를 만들었다", label, gid, ", 상위 %s" % parent if parent else "")
    return True


def rename_group(cfg: dict, group_id: str, label: str) -> bool:
    """그룹 이름만 바꾼다. id 와 키워드는 그대로라 지표가 이어진다."""
    label = _clean_label(label)
    keywords = load_json(KEYWORDS_PATH, "keywords.json")
    target = next((g for g in keywords["groups"] if g["id"] == group_id), None)
    if target is None:
        log.error("그룹 '%s' 가 없다", group_id)
        return False
    old = target.get("label") or group_id
    if old == label:
        log.warning("그룹 %s 는 이미 이름이 '%s' 다", group_id, label)
        return False
    err = _label_error(keywords, label, target.get("parent"), except_id=group_id)
    if err:
        log.error(err)
        return False
    target["label"] = label
    _record_group_history(keywords, group_id, "renamed", old=old, label=label)
    atomic_write_json(KEYWORDS_PATH, keywords, backup_keep=cfg["learn"]["backup_keep"],
                      validator=validate_keywords)
    log.info("그룹 %s 의 이름을 '%s' 에서 '%s' 로 바꿨다", group_id, old, label)
    return True


def delete_group(cfg: dict, group_id: str) -> bool:
    """그룹을 지운다. 집계 중 키워드는 제거와 같이 history 에 removed 로 남기고(집계에서 빠짐),
    그 키워드와 후보는 신규 발견(discovered)으로 돌려보내 다른 그룹에 다시 넣을 수 있게 한다.
    마지막 남은 그룹은 지우지 않는다."""
    keywords = load_json(KEYWORDS_PATH, "keywords.json")
    target = next((g for g in keywords["groups"] if g["id"] == group_id), None)
    if target is None:
        log.error("그룹 '%s' 가 없다", group_id)
        return False
    kids = [g for g in keywords["groups"] if g.get("parent") == group_id]
    if kids:
        log.error("그룹 '%s' 아래에 중분류 %d개가 있다. 중분류를 먼저 지운다: %s",
                  group_id, len(kids), ", ".join(g.get("label") or g["id"] for g in kids))
        return False
    if target.get("parent"):
        return _delete_subgroup(cfg, keywords, target)
    if sum(1 for g in keywords["groups"] if not g.get("parent")) == 1:
        log.error("마지막 남은 대분류 '%s' 는 지울 수 없다", group_id)
        return False
    terms = list(target.get("terms") or [])
    cands = list(target.get("candidates") or [])
    keywords["groups"] = [g for g in keywords["groups"] if g["id"] != group_id]
    for t in terms:
        _record_history(keywords, t, group_id, "removed")
    # 다른 그룹에 이미 있는 말은 돌려보내지 않는다
    elsewhere = {t for g in keywords["groups"]
                 for t in (g.get("terms") or []) + (g.get("candidates") or [])}
    disc = keywords.setdefault("discovered", [])
    have = {d.get("term") for d in disc if isinstance(d, dict)}
    returned = 0
    for t in terms + cands:
        if t in have or t in elsewhere:
            continue
        disc.append({"term": t, "n": 0, "avg_sentiment": None, "first_seen": now_str(),
                     "from_group": group_id})
        have.add(t)
        returned += 1
    _record_group_history(keywords, group_id, "deleted", label=target.get("label") or group_id,
                          terms=terms, candidates=cands)
    atomic_write_json(KEYWORDS_PATH, keywords, backup_keep=cfg["learn"]["backup_keep"],
                      validator=validate_keywords)
    log.info("그룹 '%s' (id %s) 를 지웠다. 집계 키워드 %d개 제거, 신규 발견으로 %d개 돌려보냄",
             target.get("label") or group_id, group_id, len(terms), returned)
    return True


def reparent_group(cfg: dict, group_id: str, parent: str | None) -> bool:
    """분류의 위치를 바꾼다. parent 가 대분류 id 면 그 아래 중분류로, None 이면 대분류로 올린다.
    id 와 키워드는 그대로라 그 분류 자신의 지표는 이어지고, 상위 대분류 합산만 바뀐다.
    중분류가 있는 대분류는 다른 대분류 아래로 옮기지 않는다 (세 단계가 된다)."""
    parent = parent or None
    keywords = load_json(KEYWORDS_PATH, "keywords.json")
    by_id = {g["id"]: g for g in keywords["groups"]}
    target = by_id.get(group_id)
    if target is None:
        log.error("분류 '%s' 가 없다", group_id)
        return False
    old = target.get("parent") or None
    if old == parent:
        log.warning("분류 %s 는 이미 그 위치다", group_id)
        return False
    if parent is not None:
        pg = by_id.get(parent)
        if pg is None or pg.get("parent") or parent == group_id:
            log.error("새 상위 분류 '%s' 가 대분류가 아니다", parent)
            return False
        kids = [g for g in keywords["groups"] if g.get("parent") == group_id]
        if kids:
            log.error("분류 '%s' 아래에 중분류 %d개가 있어 다른 대분류 아래로 옮길 수 없다 "
                      "(세 단계가 된다). 중분류를 먼저 옮기거나 지운다", group_id, len(kids))
            return False
    if parent is not None and old is None and \
            sum(1 for g in keywords["groups"] if not g.get("parent")) == 1:
        log.error("마지막 남은 대분류 '%s' 는 중분류로 옮길 수 없다", group_id)
        return False
    label = str(target.get("label") or group_id)
    err = _label_error(keywords, label, parent, except_id=group_id)
    if err:
        log.error("위치를 바꿀 수 없다: %s", err)
        return False
    if parent is None:
        target.pop("parent", None)
    else:
        target["parent"] = parent
    _record_group_history(keywords, group_id, "reparented", label=label,
                          old_parent=old, parent=parent)
    atomic_write_json(KEYWORDS_PATH, keywords, backup_keep=cfg["learn"]["backup_keep"],
                      validator=validate_keywords)
    log.info("분류 '%s' (id %s) 의 위치를 바꿨다: %s → %s", label, group_id,
             old or "대분류", parent or "대분류")
    return True


def _delete_subgroup(cfg: dict, keywords: dict, target: dict) -> bool:
    """중분류를 지운다. 키워드와 후보는 대분류로 돌려보낸다 (대분류 '기타'가 된다, 집계는 이어진다)."""
    parent = next(g for g in keywords["groups"] if g["id"] == target["parent"])
    terms = list(target.get("terms") or [])
    cands = list(target.get("candidates") or [])
    keywords["groups"] = [g for g in keywords["groups"] if g["id"] != target["id"]]
    pt = parent.setdefault("terms", [])
    pt += [t for t in terms if t not in pt]
    pc = parent.setdefault("candidates", [])
    pc += [c for c in cands if c not in pc and c not in pt]
    _record_group_history(keywords, target["id"], "deleted", label=target.get("label") or target["id"],
                          parent=parent["id"], terms=terms, candidates=cands)
    atomic_write_json(KEYWORDS_PATH, keywords, backup_keep=cfg["learn"]["backup_keep"],
                      validator=validate_keywords)
    log.info("중분류 '%s' (id %s) 를 지웠다. 키워드 %d개, 후보 %d개를 대분류 %s 로 돌려보냈다",
             target.get("label") or target["id"], target["id"], len(terms), len(cands), parent["id"])
    return True


def move_terms(cfg: dict, moves: list, group_id: str) -> bool:
    """집계 중 키워드 여러 개를 다른 분류로 옮긴다. moves = [{"term", "from"}].
    키워드는 집계에서 빠지지 않으므로 history(신규/삭제 표)에는 남기지 않고 group_history 에 남긴다.
    하나라도 옮기면 True. 옮기지 못한 것은 사유를 로그에 남긴다."""
    keywords = load_json(KEYWORDS_PATH, "keywords.json")
    by_id = {g["id"]: g for g in keywords["groups"]}
    target = by_id.get(group_id)
    if target is None:
        log.error("옮길 분류 '%s' 가 없다", group_id)
        return False
    tt = target.setdefault("terms", [])
    moved, skipped = [], []
    for mv in moves or []:
        term, src = (mv or {}).get("term") or "", (mv or {}).get("from") or ""
        g = by_id.get(src)
        if g is None or term not in (g.get("terms") or []):
            skipped.append("%s(%s 에 없음)" % (term, src))
            continue
        if src == group_id:
            skipped.append("%s(이미 그 분류)" % term)
            continue
        g["terms"].remove(term)
        if term not in tt:
            tt.append(term)
        moved.append({"term": term, "from": src})
    if skipped:
        log.warning("키워드 옮기기에서 건너뜀 %d건: %s", len(skipped), ", ".join(skipped))
    if not moved:
        log.error("옮긴 키워드가 없다 (대상 %s)", group_id)
        return False
    _record_group_history(keywords, group_id, "terms_moved", moves=moved)
    atomic_write_json(KEYWORDS_PATH, keywords, backup_keep=cfg["learn"]["backup_keep"],
                      validator=validate_keywords)
    log.info("키워드 %d개를 분류 %s 로 옮겼다: %s", len(moved), group_id,
             ", ".join(m["term"] for m in moved))
    return True


def bulk_terms(cfg: dict, op: str, terms: list, group_id: str) -> bool:
    """분류에 속하지 않은 키워드(후보, 신규 발견) 여러 개에 같은 작업을 한다. 파일은 한 번만 쓴다.
    op: add(분류 집계로, 수동 추가 포함), move(그 분류 후보로), delete(거절).
    하나라도 적용하면 True 다. 건너뛴 키워드와 사유는 로그에 남긴다."""
    terms = [t for t in dict.fromkeys(terms or []) if t]
    if not terms:
        log.error("일괄 작업할 키워드가 없다")
        return False
    if op == "delete":
        reject(cfg, terms, kind="topics")
        return True
    if op not in ("add", "move"):
        log.error("알 수 없는 일괄 작업: %r", op)
        return False
    keywords = load_json(KEYWORDS_PATH, "keywords.json")
    target = next((g for g in keywords["groups"] if g["id"] == group_id), None)
    if target is None:
        log.error("그룹 '%s' 가 없다", group_id)
        return False
    owner = {t: g["id"] for g in keywords["groups"] for t in (g.get("terms") or [])}
    done, skipped = [], []
    for t in terms:
        if op == "add":
            if t in owner:
                skipped.append("%s(이미 %s 에서 집계 중)" % (t, owner[t]))
                continue
            target.setdefault("terms", []).append(t)
            owner[t] = group_id
            _record_history(keywords, t, group_id, "added")
            _drop_pending(keywords, t)
        else:
            if not _drop_pending(keywords, t):
                skipped.append("%s(승인 대기 목록에 없음)" % t)
                continue
            target.setdefault("candidates", []).append(t)
        done.append(t)
    if skipped:
        log.warning("일괄 %s 에서 건너뜀 %d건: %s", op, len(skipped), ", ".join(skipped))
    if not done:
        log.error("일괄 %s 로 적용한 키워드가 없다 (대상 %s)", op, group_id)
        return False
    atomic_write_json(KEYWORDS_PATH, keywords, backup_keep=cfg["learn"]["backup_keep"],
                      validator=validate_keywords)
    log.info("일괄 %s: 키워드 %d개 → 분류 %s", op, len(done), group_id)
    return True


def reject(cfg: dict, terms: list, kind: str = "terms") -> int:
    """거절 목록에 넣어 다시 승격되지 않게 한다. 기존 학습 항목도 제거한다."""
    try:
        data = load_json(REJECTED_PATH, "rejected.json")
    except (OSError, json.JSONDecodeError):
        data = {"terms": [], "topics": []}
    bucket = data.setdefault(kind, [])
    added = 0
    for t in terms:
        if t not in bucket:
            bucket.append(t)
            added += 1
    atomic_write_json(REJECTED_PATH, data, backup_keep=cfg["learn"]["backup_keep"])
    if kind == "topics":  # 주제어 거절 = 대시보드의 삭제. 승인 대기에서도 뺀다
        keywords = load_json(KEYWORDS_PATH, "keywords.json")
        if sum(_drop_pending(keywords, t) for t in terms):
            atomic_write_json(KEYWORDS_PATH, keywords,
                              backup_keep=cfg["learn"]["backup_keep"],
                              validator=validate_keywords)

    lexicon = load_json(LEXICON_PATH, "lexicon.json")
    changed = False
    for t in terms:
        for area in ("learned", "ambiguous"):
            if t in (lexicon.get(area) or {}):
                lexicon[area].pop(t)
                changed = True
                log.info("'%s' 를 %s 에서 제거했다 (거절)", t, area)
        if t in (lexicon.get("irony_markers") or []):
            lexicon["irony_markers"].remove(t)
            changed = True
            log.info("'%s' 를 irony_markers 에서 제거했다 (거절)", t)
    if changed:
        atomic_write_json(LEXICON_PATH, lexicon,
                          backup_keep=cfg["learn"]["backup_keep"],
                          validator=validate_lexicon)
    log.info("거절 목록에 %d건 추가했다 (%s)", added, kind)
    return added
