"""시간별 집계 / 키워드 영향도·지속성 / 작성자 주도 신호.

승인 없이 집계 대상을 늘리지 않는다 — groups[].terms 만 집계에 쓰고
candidates / discovered 는 '승인 대기'로만 보여준다. 자동으로 늘리면
시간대 간 비교가 깨진다.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from common import HOUR_FMT, KEYWORDS_PATH, TS_FMT, get_logger, load_json, parse_ts

log = get_logger("analyze")

POS, NEU, NEG = "긍정", "중립", "부정"

# n-gram 자동 발견에서 걸러낼 조사·어미·대명사·흔한 커뮤니티 상투어.
STOPWORDS = {
    "그리고", "그래서", "하지만", "그런데", "근데", "이거", "저거", "그거",
    "뭔가", "진짜", "완전", "너무", "정말", "약간", "조금", "아니", "그냥",
    "지금", "오늘", "내일", "어제", "요즘", "이번", "다음", "저번", "이제",
    "우리", "너네", "니네", "자기", "본인", "여기", "저기", "거기", "어디",
    "에서", "으로", "이라", "라고", "하고", "한데", "인데", "는데", "면서",
    "니까", "어서", "아서", "다가", "려고", "거나", "든지", "같은", "같이",
    "있는", "없는", "하는", "되는", "된다", "한다", "했다", "이다", "인가",
    "입니", "습니", "합니", "ㅋㅋ", "ㅎㅎ", "ㅠㅠ", "ㅜㅜ", "ㄹㅇ", "ㅇㅇ",
    "ㄱㅅ", "ㅅㄱ", "ㅇㅂ", "사람", "생각", "느낌", "정도", "경우", "때문",
    "문제", "얘기", "소리", "이야", "인가요", "인가여", "건가", "는거",
}
TOKEN_RE = re.compile(r"[가-힣]{2,}|[a-zA-Z]{3,}|\d+[가-힣]+")


# ------------------------------------------------------------ 유틸

def hour_range(start: datetime, end: datetime) -> list:
    """[start, end) 를 1시간 버킷 문자열 리스트로."""
    out = []
    cur = start.replace(minute=0, second=0, microsecond=0)
    while cur < end:
        out.append(cur.strftime(HOUR_FMT))
        cur += timedelta(hours=1)
    return out


def reaction_weight(views, recommends, comment_count) -> float:
    """반응이 큰 글이 여론을 더 반영한다."""
    return 1.0 + math.log1p(max(0, comment_count or 0)) \
                + math.log1p(max(0, recommends or 0))


def _mean(values, default=0.0):
    values = [v for v in values if v is not None]
    return statistics.fmean(values) if values else default


def _zscore(value, baseline) -> float:
    baseline = [b for b in baseline if b is not None]
    if len(baseline) < 2:
        return 0.0
    mu = statistics.fmean(baseline)
    try:
        sd = statistics.stdev(baseline)
    except statistics.StatisticsError:
        return 0.0
    if sd < 1e-9:
        return 0.0
    return (value - mu) / sd


def gini(values) -> float:
    values = sorted(v for v in values if v > 0)
    n = len(values)
    if n <= 1:
        return 0.0
    total = sum(values)
    if total <= 0:
        return 0.0
    cum = sum((i + 1) * v for i, v in enumerate(values))
    return (2 * cum) / (n * total) - (n + 1) / n


def hhi(counts) -> float:
    """허핀달 지수. 0~1, 높으면 소수에 집중."""
    total = sum(counts)
    if total <= 0:
        return 0.0
    return sum((c / total) ** 2 for c in counts)


# --------------------------------------------------- 키워드 매칭

ETC_LABEL = "기타"


def _uniq(seq) -> list:
    seen, out = set(), []
    for t in seq:
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def load_keyword_groups() -> tuple:
    """(집계 단위, 승인대기 목록). terms 만 집계에 쓴다.

    keywords.json 의 그룹은 대분류(parent 없음)와 중분류(parent = 대분류 id) 두 단계다.
    집계 단위는 다음과 같다.
    - 대분류: 자기 terms 와 모든 중분류 terms 를 합친 것 (중분류로 옮겨도 대분류 지표가 이어진다)
    - 중분류: 자기 terms
    - 기타: 중분류가 있는 대분류에서 아직 중분류에 넣지 않은 자기 terms (id 는 '<대분류 id>.etc')
    단위마다 parent, level(1|2), path('대분류 › 중분류') 를 붙인다."""
    data = load_json(KEYWORDS_PATH, "keywords.json")
    raw = data["groups"]
    pending = {"candidates": [], "discovered": data.get("discovered") or []}
    tops = {g["id"] for g in raw if not g.get("parent")}
    kids = defaultdict(list)
    for g in raw:
        if g.get("parent") in tops:
            kids[g["parent"]].append(g)
        for c in g.get("candidates") or []:
            pending["candidates"].append({"group": g["id"], "term": c})
    groups = []
    for g in raw:
        if g.get("parent") in tops:
            continue                       # 중분류는 대분류 아래에서 만든다
        label = g.get("label", g["id"])
        own = _uniq(g.get("terms") or [])
        ch = kids.get(g["id"], [])
        roll = _uniq(own + [t for c in ch for t in (c.get("terms") or [])])
        if not roll:
            log.warning("그룹 '%s' 에 terms 가 없다 — 집계에서 제외한다", g.get("id"))
            continue
        groups.append({"id": g["id"], "label": label, "path": label, "terms": roll,
                       "parent": None, "level": 1, "children": len(ch)})
        live = 0                           # 키워드가 있는 중분류 수
        for c in ch:
            ct = _uniq(c.get("terms") or [])
            if not ct:
                continue
            live += 1
            clabel = c.get("label", c["id"])
            groups.append({"id": c["id"], "label": clabel, "path": "%s › %s" % (label, clabel),
                           "terms": ct, "parent": g["id"], "level": 2})
        if live and own:                   # 빈 중분류만 있으면 기타가 대분류와 같아 만들지 않는다
            groups.append({"id": g["id"] + ".etc", "label": ETC_LABEL,
                           "path": "%s › %s" % (label, ETC_LABEL), "terms": own,
                           "parent": g["id"], "level": 2, "etc": True})
    log.info("키워드 집계 대상: 단위 %d개 (대분류 %d) / 표현 %d개 (승인 대기 %d + %d)",
             len(groups), sum(1 for g in groups if g["level"] == 1),
             len({t for g in groups for t in g["terms"]}),
             len(pending["candidates"]), len(pending["discovered"]))
    return groups, pending


def match_keywords(text: str, groups: list) -> list:
    text = text or ""
    return [g["id"] for g in groups if any(t in text for t in g["terms"])]


def rebuild_keyword_hits(conn, groups: list, start: str, end: str) -> int:
    """키워드 히트를 범위 단위로 재계산한다 (keywords.json 변경 반영)."""
    from store import clear_keyword_hits, posts_in_range, save_keyword_hits

    clear_keyword_hits(conn, start, end)
    rows = []
    posts = posts_in_range(conn, start, end)
    for p in posts:
        text = "%s %s" % (p["title"] or "", p["body"] or "")
        bucket = (p["posted_at"] or "")[:13]
        for kid in match_keywords(text, groups):
            rows.append(("post", p["uid"], kid, bucket))
    save_keyword_hits(conn, rows)
    log.info("키워드 히트 재계산: 글 %d개 → 히트 %d건", len(posts), len(rows))
    return len(rows)


# ------------------------------------------------ 시간별 여론 지표

def hourly_metrics(posts, comments, buckets: list) -> dict:
    """버킷별 여론 지수·분포·동조도·시각 신뢰도."""
    by_bucket = defaultdict(list)
    for p in posts:
        by_bucket[(p["posted_at"] or "")[:13]].append(p)

    cmt_by_bucket = defaultdict(list)
    for c in comments:
        if c["posted_at"]:
            cmt_by_bucket[c["posted_at"][:13]].append(c)

    out = {}
    for b in buckets:
        rows = by_bucket.get(b, [])
        cmts = cmt_by_bucket.get(b, [])
        labels = Counter(r["label"] for r in rows if r["label"])

        num = den = 0.0
        for r in rows:
            if r["score"] is None:
                continue
            w = reaction_weight(r["views"], r["recommends"], r["comment_count"])
            num += w * r["score"]
            den += w
        index = num / den if den else None

        agree_vals = []
        for c in cmts:
            up, down = c["recommends"] or 0, c["not_recommends"] or 0
            if up + down > 0:
                agree_vals.append((up - down) / (up + down))

        estimated = sum(1 for r in rows if r["time_source"] == "interpolated")
        out[b] = {
            "bucket": b,
            "posts": len(rows),
            "comments": len(cmts),
            "pos": labels.get(POS, 0),
            "neu": labels.get(NEU, 0),
            "neg": labels.get(NEG, 0),
            "unscored": sum(1 for r in rows if r["label"] is None),
            "index": index,
            "consensus": _mean(agree_vals, default=None) if agree_vals else None,
            "consensus_n": len(agree_vals),
            "estimated": estimated,
        }
    return out


def volume_anomaly(conn, buckets: list, cfg: dict) -> dict:
    """글 수를 직전 N일 동시간대와 비교한 z-score."""
    days = cfg["analyze"]["volume_baseline_days"]
    rows = conn.execute(
        "SELECT substr(posted_at,1,13) AS b, COUNT(*) AS c FROM posts"
        " GROUP BY substr(posted_at,1,13)")
    counts = {r["b"]: r["c"] for r in rows}

    out = {}
    for b in buckets:
        dt = parse_ts(b)
        if dt is None:
            continue
        baseline = []
        for d in range(1, days + 1):
            prev = (dt - timedelta(days=d)).strftime(HOUR_FMT)
            if prev in counts:
                baseline.append(counts[prev])
        cur = counts.get(b, 0)
        out[b] = {"count": cur, "baseline_n": len(baseline),
                  "baseline_mean": _mean(baseline) if baseline else None,
                  "z": _zscore(cur, baseline) if len(baseline) >= 2 else None}
    return out


# ------------------------------------------------- 키워드 영향도

def keyword_metrics(conn, posts, groups: list, buckets: list) -> dict:
    """키워드별 언급·점유율·감성·영향도, 그리고 버킷별 시계열."""
    from store import keyword_hits_in_range

    if not buckets:
        return {}
    hits = keyword_hits_in_range(conn, buckets[0], _bucket_after(buckets[-1]))
    kw_of_post = defaultdict(set)
    for h in hits:
        if h["target_type"] == "post":
            kw_of_post[h["target_id"]].add(h["keyword_id"])

    post_by_uid = {p["uid"]: p for p in posts}
    labels = {g["id"]: g["label"] for g in groups}
    unit = {g["id"]: g for g in groups}

    # 전체 가중 감성 평균 — 영향도의 기준선
    all_num = all_den = 0.0
    total_reaction = 0.0
    for p in posts:
        w = reaction_weight(p["views"], p["recommends"], p["comment_count"])
        total_reaction += (p["recommends"] or 0) + (p["comment_count"] or 0)
        if p["score"] is not None:
            all_num += w * p["score"]
            all_den += w
    overall = all_num / all_den if all_den else 0.0

    series = defaultdict(lambda: {b: 0 for b in buckets})
    kw_posts = defaultdict(list)
    for uid, kids in kw_of_post.items():
        p = post_by_uid.get(uid)
        if p is None:
            continue
        b = (p["posted_at"] or "")[:13]
        for kid in kids:
            kw_posts[kid].append(p)
            if b in series[kid]:
                series[kid][b] += 1

    out = {}
    for kid, rows in kw_posts.items():
        num = den = 0.0
        reaction = 0.0
        lab = Counter()
        for p in rows:
            w = reaction_weight(p["views"], p["recommends"], p["comment_count"])
            reaction += (p["recommends"] or 0) + (p["comment_count"] or 0)
            if p["score"] is not None:
                num += w * p["score"]
                den += w
            if p["label"]:
                lab[p["label"]] += 1
        avg = num / den if den else None
        share = len(rows) / len(posts) if posts else 0.0
        impact = None
        if avg is not None:
            impact = (avg - overall) * share * math.log1p(reaction)

        u = unit.get(kid) or {}
        out[kid] = {
            "id": kid,
            "label": labels.get(kid, kid),
            "path": u.get("path") or labels.get(kid, kid),   # '대분류 › 중분류'
            "parent": u.get("parent"), "level": u.get("level", 1), "etc": bool(u.get("etc")),
            "mentions": len(rows),
            "share": share,
            "avg_sentiment": avg,
            "pos": lab.get(POS, 0), "neu": lab.get(NEU, 0), "neg": lab.get(NEG, 0),
            "reaction": reaction,
            "impact": impact,
            "series": dict(series[kid]),
            "authors": len({p["author"] for p in rows}),
            "author_hhi": hhi(list(Counter(p["author"] for p in rows).values())),
            **persistence(series[kid], buckets),
        }
    out["__overall__"] = {"weighted_sentiment": overall,
                          "total_reaction": total_reaction}
    return out


def _bucket_after(bucket: str) -> str:
    dt = parse_ts(bucket)
    return (dt + timedelta(hours=1)).strftime(HOUR_FMT) if dt else bucket


def persistence(series: dict, buckets: list) -> dict:
    """최초 등장·피크·반감기·지속시간·재점화 횟수."""
    counts = [series.get(b, 0) for b in buckets]
    nonzero = [i for i, c in enumerate(counts) if c > 0]
    if not nonzero:
        return {"first_seen": None, "peak_bucket": None, "peak": 0,
                "half_life_h": None, "sustained_h": 0, "reignitions": 0}

    first_i = nonzero[0]
    peak = max(counts)
    peak_i = counts.index(peak)

    # 반감기: 피크 이후 지수감쇠 회귀 ln(count) = a - lam*t
    half_life = None
    tail = [(t, counts[peak_i + t]) for t in range(len(counts) - peak_i)
            if counts[peak_i + t] > 0]
    if len(tail) >= 3:
        xs = [t for t, _ in tail]
        ys = [math.log(c) for _, c in tail]
        n = len(xs)
        mx, my = statistics.fmean(xs), statistics.fmean(ys)
        denom = sum((x - mx) ** 2 for x in xs)
        if denom > 1e-9:
            slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
            if slope < -1e-6:
                half_life = round(math.log(2) / -slope, 2)

    threshold = peak * 0.25
    sustained = 0
    run = 0
    for c in counts[peak_i:]:
        if c >= threshold and c > 0:
            run += 1
            sustained = max(sustained, run)
        else:
            run = 0

    half = peak * 0.5
    reignitions = 0
    below = False
    for c in counts[peak_i:]:
        if c < half:
            below = True
        elif below:
            reignitions += 1
            below = False

    return {
        "first_seen": buckets[first_i],
        "peak_bucket": buckets[peak_i],
        "peak": peak,
        "half_life_h": half_life,
        "sustained_h": sustained,
        "reignitions": reignitions,
    }


# --------------------------------------------- 급등 키워드 자동 발견

def discover_spikes(conn, buckets: list, groups: list, cfg: dict) -> dict:
    """현재 구간 n-gram 빈도를 직전 베이스라인과 비교해 급등 항목을 찾는다.

    반환: {"items": [...], "note": 생략 사유 또는 None}.
    항목이 비었을 때 '없음'인지 '재보지 않음'인지 구분할 수 있어야 한다.
    """
    acfg = cfg["analyze"]
    if not buckets:
        return {"items": [], "note": "분석 구간이 비어 있다"}
    known = {t for g in groups for t in g["terms"]}

    base_start = parse_ts(buckets[0]) - timedelta(hours=acfg["ngram_baseline_hours"])
    base_posts = conn.execute(
        "SELECT COUNT(*) AS c FROM posts WHERE substr(posted_at,1,13) >= ?"
        " AND substr(posted_at,1,13) < ?",
        (base_start.strftime(HOUR_FMT), buckets[0])).fetchone()["c"]
    if base_posts < acfg["ngram_min_baseline_posts"]:
        # 베이스라인이 없으면 모든 표현이 급등으로 보인다 — 빈 결과와 실패를 구분한다
        note = ("직전 %dh 베이스라인 글이 %d건뿐이라 탐지를 건너뛰었다 "
                "(최소 %d). 며칠 쌓이면 나온다." % (
                    acfg["ngram_baseline_hours"], base_posts,
                    acfg["ngram_min_baseline_posts"]))
        log.warning("급등 탐지 생략: %s", note)
        return {"items": [], "note": note}

    cur_posts = conn.execute(
        "SELECT COUNT(*) AS c FROM posts WHERE substr(posted_at,1,13) >= ?"
        " AND substr(posted_at,1,13) < ?",
        (buckets[0], _bucket_after(buckets[-1]))).fetchone()["c"]
    cur_counts = _token_counts(conn, buckets[0], _bucket_after(buckets[-1]), acfg)
    base_counts = _token_counts(
        conn, base_start.strftime(HOUR_FMT), buckets[0], acfg)
    base_hours = max(1, acfg["ngram_baseline_hours"])
    cur_hours = max(1, len(buckets))

    out = []
    for token, count in cur_counts.items():
        if count < acfg["ngram_min_count"]:
            continue
        if token in known or token in STOPWORDS:
            continue
        base_rate = base_counts.get(token, 0) / base_hours
        cur_rate = count / cur_hours
        # 기대값은 '글 수 대비' 비율로 잡는다. 시간당 비율로 잡으면 게시판 전체 활동이
        # 늘어난 날 모든 표현이 급등으로 보인다 (11-06 실측: 시간비율 1708건 → 글비율 715건)
        expected = base_counts.get(token, 0) * cur_posts / base_posts
        # 베이스라인이 0이면 표준편차를 못 구하므로 포아송 근사를 쓴다
        sd = math.sqrt(expected) if expected > 0 else 1.0
        z = (count - expected) / sd
        # 포아송은 표현 빈도의 자연 변동보다 민감하다 — 평소 대비 배수(lift)도 요구한다
        lift = count / max(expected, 0.5)
        if z >= acfg["ngram_z_threshold"] and lift >= acfg.get("ngram_min_lift", 3.0):
            out.append({"term": token, "count": count, "z": round(z, 2),
                        "lift": round(lift, 1), "expected": round(expected, 1),
                        "baseline_rate": round(base_rate, 3),
                        "current_rate": round(cur_rate, 3)})
    out.sort(key=lambda d: (-d["z"], -len(d["term"])))
    out = _dedupe_grams(out)
    log.info("급등 키워드 %d건 (베이스라인 %dh / 글 %d건, 현재 글 %d건, 임계 z=%.1f · lift %.1f)",
             len(out), acfg["ngram_baseline_hours"], base_posts, cur_posts,
             acfg["ngram_z_threshold"], acfg.get("ngram_min_lift", 3.0))
    return {"items": out[:40], "note": None}


def _dedupe_grams(items: list) -> list:
    """'아바타'가 잡히면 '아바'/'바타' 파편은 버린다 — 같은 말이 세 번 세어진다."""
    kept = []
    for it in sorted(items, key=lambda d: (-len(d["term"]), -d["count"])):
        term, n = it["term"], it["count"]
        if any(term in k["term"] and k["count"] >= n * 0.6 for k in kept):
            continue
        kept.append(it)
    kept.sort(key=lambda d: -d["z"])
    return kept


def _token_counts(conn, start_bucket: str, end_bucket: str, acfg: dict) -> Counter:
    rows = conn.execute(
        "SELECT title, body FROM posts"
        " WHERE substr(posted_at,1,13) >= ? AND substr(posted_at,1,13) < ?",
        (start_bucket, end_bucket))
    counts = Counter()
    lo, hi = acfg["ngram_min_len"], acfg["ngram_max_len"]
    for r in rows:
        text = "%s %s" % (r["title"] or "", r["body"] or "")
        seen = set()
        for tok in TOKEN_RE.findall(text):
            for size in range(lo, hi + 1):
                if len(tok) < size:
                    break
                for i in range(len(tok) - size + 1):
                    gram = tok[i:i + size]
                    if gram not in STOPWORDS:
                        seen.add(gram)
        counts.update(seen)
    return counts


# ------------------------------------------- 여론 주도 세력 탐지

def coordination(conn, posts, comments, keyword_metrics_out: dict,
                 buckets: list, cfg: dict, groups: list) -> dict:
    """작성자 집중도·반복·신규·버스트를 묶어 주도 지수를 만든다.

    통계적 신호이며 실제 조작을 증명하지 않는다 — 리포트가 이 고지를 표시한다.
    """
    acfg = cfg["analyze"]
    authors = Counter(p["author"] for p in posts)
    if not authors:
        return {"score": None, "grade": "자료부족", "reason": "글이 없다"}

    counts = list(authors.values())
    total = sum(counts)
    top5 = sum(c for _, c in authors.most_common(5))
    cr5 = top5 / total
    conc_hhi = hhi(counts)
    conc_gini = gini(counts)
    unique_ratio = len(authors) / total

    # 신규 작성자: 이 구간 이전에 DB 에 없던 닉네임
    first_bucket = buckets[0] if buckets else None
    known = set()
    if first_bucket:
        known = {r["author"] for r in conn.execute(
            "SELECT DISTINCT author FROM posts WHERE substr(posted_at,1,13) < ?",
            (first_bucket,))}
    newcomers = [a for a in authors if a not in known]
    new_ratio = len(newcomers) / len(authors) if authors else 0.0
    new_post_ratio = sum(authors[a] for a in newcomers) / total

    levels = [p["author_level"] for p in posts if p["author_level"] is not None]
    low_level_ratio = (sum(1 for lv in levels if lv <= 30) / len(levels)
                       if levels else None)

    # 반복 작성자: 같은 버킷에 N건 이상 + 감성 라벨 일관성
    per_bucket = defaultdict(Counter)
    labels_by_author = defaultdict(Counter)
    for p in posts:
        b = (p["posted_at"] or "")[:13]
        per_bucket[b][p["author"]] += 1
        if p["label"]:
            labels_by_author[p["author"]][p["label"]] += 1
    repeaters = []
    for b, ctr in per_bucket.items():
        for author, c in ctr.items():
            if c >= acfg["repeat_author_threshold"]:
                lab = labels_by_author.get(author) or Counter()
                decided = sum(lab.values())
                consistency = (max(lab.values()) / decided) if decided else None
                repeaters.append({
                    "bucket": b, "author": author, "posts": c,
                    "dominant_label": lab.most_common(1)[0][0] if lab else None,
                    "consistency": consistency,
                })
    repeaters.sort(key=lambda r: (-r["posts"], r["bucket"]))
    repeat_post_ratio = sum(r["posts"] for r in repeaters) / total

    bursts = _detect_bursts(posts, keyword_metrics_out, acfg, groups)

    kw_conc = []
    for kid, m in keyword_metrics_out.items():
        if kid.startswith("__") or m["mentions"] < 5:
            continue
        kw_conc.append((kid, m.get("path") or m["label"], m["author_hhi"], m["mentions"]))
    kw_conc.sort(key=lambda t: -t[2])
    pushed = [k for k in kw_conc if k[2] > conc_hhi * 2 and k[2] > 0.1]

    # 주도 지수: 지표를 0~1 로 정규화해 가중합.
    # '신규'는 과거 작성자 명단이 쌓여야 의미가 있다 — DB 가 얕으면 모두가
    # 신규로 보여 지수를 부풀린다. 그럴 땐 항목을 빼고 가중치를 재정규화하고,
    # 왜 뺐는지 리포트가 말하게 한다.
    new_reliable = len(known) >= acfg["coordination_min_known_authors"]
    parts = {
        "상위 5인 집중도": min(1.0, cr5 / 0.4),
        "1인 반복 작성도": min(1.0, repeat_post_ratio / 0.25),
        "키워드 집중도": min(1.0, len(bursts) / 5.0),
    }
    weights = {"상위 5인 집중도": 0.3, "1인 반복 작성도": 0.3, "키워드 집중도": 0.2}
    excluded = None
    if new_reliable:
        parts["신규 작성자 작성비중"] = min(1.0, new_post_ratio / 0.6)
        weights["신규 작성자 작성비중"] = 0.2
    else:
        excluded = ("신규 작성자 비율은 과거 작성자 %d명만 알고 있어 "
                    "(최소 %d) 지수에서 뺐다" % (
                        len(known), acfg["coordination_min_known_authors"]))
        log.info("주도 지수에서 '신규' 항목 제외: 과거 작성자 %d명뿐", len(known))
    wsum = sum(weights.values()) or 1.0
    score = round(100 * sum(parts[k] * weights[k] for k in parts) / wsum, 1)
    grade = "높음" if score >= 60 else "주의" if score >= 35 else "낮음"

    return {
        "score": score,
        "grade": grade,
        "parts": parts,
        "weights": weights,
        "weight_sum": wsum,
        "excluded_note": excluded,
        "new_reliable": new_reliable,
        "cr5": cr5,
        "hhi": conc_hhi,
        "gini": conc_gini,
        "unique_authors": len(authors),
        "unique_ratio": unique_ratio,
        "new_author_ratio": new_ratio,
        "new_post_ratio": new_post_ratio,
        "low_level_ratio": low_level_ratio,
        "repeaters": repeaters[:30],
        "repeat_post_ratio": repeat_post_ratio,
        "bursts": bursts,
        "pushed_keywords": pushed[:10],
        "top_authors": _author_table(posts, authors, keyword_metrics_out,
                                    conn, groups),
        "baseline_known_authors": len(known),
    }


def _detect_bursts(posts, kw_metrics: dict, acfg: dict,
                   groups: list) -> list:
    """한 키워드가 짧은 시간에 서로 다른 작성자에게서 동일 극성으로 등장."""
    window = timedelta(minutes=acfg["burst_window_minutes"])
    min_authors = acfg["burst_min_authors"]

    by_kw = defaultdict(list)
    for kid, m in kw_metrics.items():
        if kid.startswith("__"):
            continue
        by_kw[kid] = []
    if not by_kw:
        return []

    # 키워드별 (시각, 작성자, 라벨) 목록을 글에서 다시 만든다
    gmap = {g["id"]: g for g in groups}
    for p in posts:
        dt = parse_ts(p["posted_at"] or "")
        if dt is None or not p["label"] or p["label"] == NEU:
            continue
        text = "%s %s" % (p["title"] or "", p["body"] or "")
        for kid in match_keywords(text, groups):
            if kid in by_kw:
                by_kw[kid].append((dt, p["author"], p["label"], p["uid"], text))

    out = []
    for kid, items in by_kw.items():
        items.sort()
        for i, (t0, _, label0, _, _) in enumerate(items):
            same = [it for it in items[i:]
                    if it[0] - t0 <= window and it[2] == label0]
            distinct = {it[1] for it in same}
            if len(distinct) >= min_authors:
                # 큰 그룹 안에서 실제로 몰린 표현 (글 수 기준 상위 3개)
                tc = Counter(t for it in same for t in gmap.get(kid, {}).get("terms", [])
                             if t in it[4])
                out.append({
                    "terms": [t for t, _ in tc.most_common(3)],
                    "keyword": kid,
                    "label_text": gmap.get(kid, {}).get("label", kid),
                    "start": t0.strftime(TS_FMT),
                    "polarity": label0,
                    "authors": len(distinct),
                    "posts": len(same),
                    "uids": [it[3] for it in same[:10]],
                })
                break        # 키워드당 가장 이른 버스트 하나만
    out.sort(key=lambda d: -d["authors"])
    return out


def burst_timeline(posts, kw_metrics: dict, acfg: dict, groups: list,
                   buckets: list) -> list:
    """구간을 끝에서부터 3시간 블록으로 나눠 블록마다 키워드 집중(버스트)을 잡고,
    다음 블록에서도 같은 키워드 집중이 다시 잡히면 'sustained', 아니면 'ended',
    다음 블록이 아직 없으면(최근 3시간) 'pending'."""
    blocks = [buckets[max(0, i - 3):i] for i in range(len(buckets), 0, -3)][::-1]
    per = []
    for bl in blocks:
        bs = set(bl)
        ps = [p for p in posts if (p["posted_at"] or "")[:13] in bs]
        per.append({b["keyword"]: b for b in _detect_bursts(ps, kw_metrics, acfg, groups)})
    out = []
    for i, found in enumerate(per):
        for k, b in found.items():
            status = ("pending" if i == len(per) - 1
                      else "sustained" if k in per[i + 1] else "ended")
            out.append(dict(b, bucket=b["start"][:13], status=status))
    return out


def _author_table(posts, authors: Counter, kw_metrics: dict, conn,
                  groups: list) -> list:
    labels = {g["id"]: g.get("path") or g["label"] for g in groups}
    rows = []
    by_author = defaultdict(list)
    for p in posts:
        by_author[p["author"]].append(p)

    for author, count in authors.most_common(40):
        items = by_author[author]
        scores = [p["score"] for p in items if p["score"] is not None]
        kws = Counter()
        for p in items:
            text = "%s %s" % (p["title"] or "", p["body"] or "")
            kws.update(match_keywords(text, groups))
        levels = [p["author_level"] for p in items if p["author_level"] is not None]
        rows.append({
            "author": author,
            "posts": count,
            "avg_sentiment": _mean(scores, default=None) if scores else None,
            "level": min(levels) if levels else None,
            "top_keywords": [labels.get(k, k) for k, _ in kws.most_common(3)],
            "reaction": sum((p["recommends"] or 0) + (p["comment_count"] or 0)
                            for p in items),
        })
    return rows


# ------------------------------------------------------- 대표 글

def _source_of(p):
    """합친 '전체' DB 의 글만 source 열이 있다. 소스별 DB 는 리포트가 채운다."""
    return p["source"] if "source" in p.keys() else None


def top_posts(posts, buckets: list, per_bucket: int = 1, heat=None) -> list:
    heat = heat or _heat
    by_bucket = defaultdict(list)
    for p in posts:
        by_bucket[(p["posted_at"] or "")[:13]].append(p)
    out = []
    for b in buckets:
        rows = sorted(
            by_bucket.get(b, []),
            key=lambda p: -heat(p))
        for p in rows[:per_bucket]:
            if (p["recommends"] or 0) + (p["comment_count"] or 0) == 0:
                continue
            out.append({
                "bucket": b, "uid": p["uid"], "title": p["title"],
                "author": p["author"], "recommends": p["recommends"] or 0,
                "comments": p["comment_count"] or 0,
                "label": p["label"], "score": p["score"],
                "time_source": p["time_source"], "source": _source_of(p),
                "heat": round(heat(p), 2),
            })
    return out


# ------------------------------------------------- 전체 묶음

def build_analysis(conn, start: datetime, end: datetime, cfg: dict) -> dict:
    """리포트가 쓰는 분석 결과 전체를 만든다."""
    from store import (comments_in_range, engine_counts, lexicon_coverage,
                       posts_in_range, time_source_counts)

    s, e = start.strftime(TS_FMT), end.strftime(TS_FMT)
    buckets = hour_range(start, end)
    groups, pending = load_keyword_groups()

    rebuild_keyword_hits(conn, groups, s, e)

    posts = posts_in_range(conn, s, e)
    comments = comments_in_range(conn, s, e)
    log.info("분석 대상: 글 %d, 댓글 %d, 버킷 %d개 (%s ~ %s)",
             len(posts), len(comments), len(buckets), s, e)

    hourly = hourly_metrics(posts, comments, buckets)
    anomaly = volume_anomaly(conn, buckets, cfg)
    kw = keyword_metrics(conn, posts, groups, buckets)
    spikes = discover_spikes(conn, buckets, groups, cfg)
    coord = coordination(conn, posts, comments, kw, buckets, cfg, groups)
    # 주도 지수 블록은 헤드라인처럼 최근 3시간만 본다 (작성자 표는 전체 구간 coord)
    b3 = set(buckets[-3:])
    coord3 = coordination(conn, [p for p in posts if p["posted_at"][:13] in b3],
                          [c for c in comments if (c["posted_at"] or "")[:13] in b3],
                          kw, buckets[-3:], cfg, groups)

    hit, scored = lexicon_coverage(conn, s, e)
    engines = engine_counts(conn, s, e)
    tsources = time_source_counts(conn, s, e)

    overall_index = kw.get("__overall__", {}).get("weighted_sentiment")

    # 분석 추이 상세표: 리포트 구간과 별개로 직전 48시간
    start48 = end - timedelta(hours=48)
    buckets48 = hour_range(start48, end)
    hourly48 = hourly_metrics(
        posts_in_range(conn, start48.strftime(TS_FMT), e), [], buckets48)
    labels = Counter(p["label"] for p in posts if p["label"])

    # 합친 '전체' 분석만: 글을 많이 쓴 작성자일수록 대표 글 고르기에서 반응 점수를 깎는다
    heat = author_heat(posts) if posts and "source" in posts[0].keys() else _heat
    spike_evidence(posts, spikes, heat=heat)
    terms_out = top_terms(conn, posts, buckets, cfg, heat=heat)
    vocab = _uniq([t["term"] for t in terms_out] + [i["term"] for i in spikes.get("items") or []])
    trolls = troll_suspects([p for p in posts if p["posted_at"][:13] in b3], coord3, vocab, cfg)

    return {
        "range": {"start": s, "end": e, "buckets": buckets},
        "totals": {
            "posts": len(posts),
            "comments": len(comments),
            "pos": labels.get(POS, 0), "neu": labels.get(NEU, 0),
            "neg": labels.get(NEG, 0),
            "unscored": sum(1 for p in posts if p["label"] is None),
            "index": overall_index,
            "posts_per_hour": len(posts) / len(buckets) if buckets else 0,
        },
        "hourly": hourly,
        "anomaly": anomaly,
        "keywords": kw,
        "spikes": spikes,
        "_zspike": cfg["analyze"]["ngram_z_threshold"],
        "_zthr": cfg["analyze"]["volume_z_threshold"],
        "coordination": coord,
        "coord3": coord3,
        "burst_marks": burst_timeline(posts, kw, cfg["analyze"], groups, buckets),
        "pending": pending,
        "quality": {
            "lexicon_coverage": (hit / scored) if scored else None,
            "engines": engines,
            "llm_ratio": (engines.get("llm", 0) / scored) if scored else None,
            "time_sources": tsources,
            "estimated_ratio": (tsources.get("interpolated", 0) / len(posts)
                                if posts else 0.0),
        },
        "top_posts": top_posts(posts, buckets, cfg["report"]["top_posts_per_hour"], heat=heat),
        "hourly48": hourly48,
        "buckets48": buckets48,
        "top_terms": terms_out,
        "trolls": trolls,
        "sentiment_reps": sentiment_reps(posts, heat=heat),
        "keyword_changes": keyword_changes(posts, buckets),
        "current": current_opinion(hourly, buckets),
        "kpi": kpi_cards(conn, start, end, posts),
        "search_index": search_index(posts),
        "focus": focus_topics(posts, buckets, cfg["report"].get("focus_topics") or [], heat=heat),
    }


def _kpi_window(posts) -> dict:
    """한 구간의 지표 카드 원자료. 판정 글이 없으면 순감성은 None."""
    lab = Counter(p["label"] for p in posts if p["label"])
    decided = lab.get(POS, 0) + lab.get(NEU, 0) + lab.get(NEG, 0)
    return {
        "mentions": len(posts),
        "net": (lab.get(POS, 0) - lab.get(NEG, 0)) / decided if decided else None,
        "decided": decided,
        "authors": len({(_source_of(p), p["author"]) for p in posts if p["author"]}),
    }


def kpi_cards(conn, start: datetime, end: datetime, posts, hours: int = 3) -> dict:
    """지표 카드: 언급량·속도·순감성·고유 작성자. 비교 대상은 전날 같은 구간.
    속도 = 최근 `hours`시간 글 수 / hours (전날 같은 시간대와 비교)."""
    from store import posts_in_range
    day = timedelta(hours=24)
    cut = end - timedelta(hours=hours)
    s_prev, e_prev = (start - day).strftime(TS_FMT), (end - day).strftime(TS_FMT)
    prev_posts = posts_in_range(conn, s_prev, e_prev)
    cur = _kpi_window(posts)
    prev = _kpi_window(prev_posts)
    cut_s, cut_prev = cut.strftime(TS_FMT), (cut - day).strftime(TS_FMT)
    recent = [p for p in posts if p["posted_at"] >= cut_s]
    recent_prev = [p for p in prev_posts if p["posted_at"] >= cut_prev]
    return {
        "hours": hours, "cur": cur, "prev": prev,
        "speed": len(recent) / hours, "speed_prev": len(recent_prev) / hours,
        "speed_posts": len(recent), "speed_prev_posts": len(recent_prev),
    }


def search_index(posts) -> list:
    """리포트의 '키워드 여론조사' 가 브라우저에서 검색할 글 목록 (구간 전체, 본문 앞부분만).
    shortcut: 본문 150자만 담는다, 뒤쪽에만 나오는 키워드는 놓친다 — 페이지가 무거워지면 서버 검색으로."""
    lab = {POS: 1, NEU: 0, NEG: -1}
    return [[(p["posted_at"] or "")[:13], _source_of(p), p["uid"], lab.get(p["label"]),
             None if p["score"] is None else round(p["score"], 2),
             p["recommends"] or 0, p["comment_count"] or 0,
             "%s\n%s" % (p["title"] or "", (p["body"] or "")[:150])] for p in posts]


def focus_topics(posts, buckets: list, topics: list, recent_hours: int = 3, heat=None) -> list:
    """config.report.focus_topics 의 중점 주제별 언급·감성·대표 글 (헤드라인 근거)."""
    heat = heat or _heat
    recent = set(buckets[-recent_hours:])
    out = []
    for t in topics:
        rows = [p for p in posts
                if any(term in "%s %s" % (p["title"] or "", p["body"] or "")
                       for term in t["terms"])]
        extra = {}
        if t.get("person"):
            # 인물 주제는 제목에 이름이 든 글만, 그중 본문 확인에서 인물과 무관(person_rel=0)으로
            # 나온 글은 뺀다. 본문에만 이름이 나오는 글은 확인하지 않으므로 세지 않는다
            titled = [p for p in rows if any(term in (p["title"] or "") for term in t["terms"])]
            rel = lambda p: p["person_rel"] if "person_rel" in p.keys() else None
            rows = [p for p in titled if rel(p) != 0]
            extra = {"person": True, "titled": len(titled),
                     "excluded": sum(1 for p in titled if rel(p) == 0),
                     "verified": sum(1 for p in rows if rel(p) == 1),
                     "unverified": sum(1 for p in rows if rel(p) is None)}
        labels = Counter(p["label"] for p in rows if p["label"])
        scored = [p["score"] for p in rows if p["score"] is not None]
        hot = sorted(rows, key=lambda p: -heat(p))[:3]
        out.append({
            "label": t["label"], "posts": len(rows),
            "recent": sum(1 for p in rows if (p["posted_at"] or "")[:13] in recent),
            "pos": labels.get(POS, 0), "neu": labels.get(NEU, 0), "neg": labels.get(NEG, 0),
            "avg_sentiment": _mean(scored, default=None) if scored else None,
            "hot": [{"uid": p["uid"], "source": _source_of(p),
                     "title": p["title"], "recommends": p["recommends"] or 0,
                     "comments": p["comment_count"] or 0, "label": p["label"]} for p in hot],
            **extra,
        })
    return out


def _brief(p) -> dict:
    return {"uid": p["uid"], "source": _source_of(p), "title": p["title"],
            "recommends": p["recommends"] or 0, "comments": p["comment_count"] or 0,
            "label": p["label"], "score": p["score"], "engine": p["engine"],
            "posted_at": p["posted_at"]}


def _heat(p) -> int:
    return (p["recommends"] or 0) * 2 + (p["comment_count"] or 0)


def author_weights(posts) -> dict:
    """작성자 집중도 계수. 구간에 n건을 쓴 작성자의 글은 1/sqrt(n) 배 (1건 1배, 4건 0.5배, 9건 0.33배).
    같은 닉네임이라도 사이트가 다르면 다른 사람으로 본다."""
    n = Counter((_source_of(p), p["author"]) for p in posts)
    return {k: 1 / math.sqrt(c) for k, c in n.items()}


def author_heat(posts):
    """대표 글 고르기용 반응 점수 = (추천 2 + 댓글) x 작성자 집중도 계수. 집계 숫자는 바꾸지 않는다."""
    w = author_weights(posts)
    return lambda p: _heat(p) * w.get((_source_of(p), p["author"]), 1.0)


def spike_evidence(posts, spikes: dict, per: int = 2, heat=None) -> None:
    """급등 키워드마다 그 말이 든 글 수와 대표 글(반응 순). spikes 항목에 붙인다."""
    heat = heat or _heat
    texts = [("%s %s" % (p["title"] or "", p["body"] or ""), p) for p in posts]
    for it in spikes.get("items") or []:
        hit = [p for tx, p in texts if it["term"] in tx]
        it["posts_n"] = len(hit)
        srcs = Counter(_source_of(p) for p in hit if _source_of(p))
        if srcs:    # 합친 '전체' 분석만: 사이트별 글 수 (양쪽 통용인지 리포트가 가른다)
            it["by_src"] = dict(srcs)
        it["reps"] = [_brief(p) for p in sorted(hit, key=lambda p: -heat(p))[:per]]


def sentiment_reps(posts, heat=None) -> dict:
    """긍정, 중립, 부정 대표 글 하나씩. 반응(추천 2 + 댓글)이 큰 글, 같으면 LLM 판정 글을 고른다."""
    heat = heat or _heat
    out = {}
    for lab in (POS, NEU, NEG):
        rows = [p for p in posts if p["label"] == lab]
        if rows:
            p = max(rows, key=lambda p: (heat(p), p["engine"] == "llm"))
            out[lab] = dict(_brief(p), n=len(rows))
    return out


def troll_suspects(posts, coord: dict, vocab: list, cfg: dict) -> dict:
    """주도 지수의 '1인 반복 작성도' 나 '상위 5인 집중도' 가 기준(기본 0.5) 이상이면, 집중된 작성자들이
    반복해서 올린 키워드를 '분탕 의심' 으로 고른다. posts 는 주도 지수와 같은 창(최근 3시간)의 글이다.
    통계 신호일 뿐 분탕을 증명하지 않는다."""
    rcfg = cfg.get("report") or {}
    thr = rcfg.get("troll_part_threshold", 0.5)
    min_posts = rcfg.get("troll_min_posts", 3)
    parts = (coord or {}).get("parts") or {}
    rep, top5 = parts.get("1인 반복 작성도", 0), parts.get("상위 5인 집중도", 0)
    out = {"threshold": thr, "rep": rep, "top5": top5, "items": [], "triggered": False}
    if rep < thr and top5 < thr:
        return out
    out["triggered"] = True
    authors = Counter(p["author"] for p in posts)
    sus = set()
    if top5 >= thr:
        sus |= {a for a, _ in authors.most_common(5)}
    if rep >= thr:
        sus |= {r["author"] for r in coord.get("repeaters") or []}
    texts = [("%s %s" % (p["title"] or "", p["body"] or ""), p) for p in posts]
    items = []
    for term in vocab:
        hit = [p for tx, p in texts if term in tx]
        by = Counter(p["author"] for p in hit if p["author"] in sus)
        mine = sum(by.values())
        # 의심 작성자가 그 말로 min_posts 건 이상, 그 말 글의 절반 이상을 썼다
        if mine >= min_posts and mine >= 0.5 * len(hit):
            items.append({"term": term, "posts": len(hit), "sus_posts": mine,
                          "authors": by.most_common(3),
                          "reps": [_brief(p) for p in sorted(
                              (p for p in hit if p["author"] in sus), key=lambda p: -_heat(p))[:2]]})
    items.sort(key=lambda d: (-d["sus_posts"], d["term"]))
    kept = []
    for it in items:    # '아바타' 와 '아바타 픽업' 처럼 같은 글이면 하나만
        if any(k["term"] in it["term"] or it["term"] in k["term"] for k in kept):
            continue
        kept.append(it)
    out["items"] = kept[:8]
    return out


# 여론 등급 경계 (가중 감성 지수, -1~+1)
GRADES = ((-0.30, "매우 부정적"), (-0.10, "부정적"), (0.10, "중립"),
          (0.30, "긍정적"), (float("inf"), "매우 긍정적"))


def _window(hourly, bs: list) -> dict:
    rows = [hourly[b] for b in bs if b in hourly]
    pos = sum(r["pos"] for r in rows)
    neu = sum(r["neu"] for r in rows)
    neg = sum(r["neg"] for r in rows)
    scored = [(r["index"], r["pos"] + r["neu"] + r["neg"]) for r in rows
              if r["index"] is not None]
    w = sum(n for _, n in scored)
    return {"pos": pos, "neu": neu, "neg": neg, "posts": sum(r["posts"] for r in rows),
            "index": (sum(i * n for i, n in scored) / w) if w else None}


def current_opinion(hourly, buckets: list, hours: int = 3) -> dict:
    """'현재' = 최근 3시간. 등급과 근거 수치(지수·분포·직전 3시간 대비)."""
    cur = _window(hourly, buckets[-hours:])
    prev = _window(hourly, buckets[-2 * hours:-hours])
    grade = None
    if cur["index"] is not None:
        grade = next(label for edge, label in GRADES if cur["index"] < edge)
    decided = cur["pos"] + cur["neu"] + cur["neg"]
    return {**cur, "hours": hours, "grade": grade, "decided": decided,
            "prev_index": prev["index"],
            "delta": (cur["index"] - prev["index"]
                      if cur["index"] is not None and prev["index"] is not None else None)}


def top_terms(conn, posts, buckets: list, cfg: dict, limit: int = 30, heat=None) -> list:
    """반복 키워드(워드클라우드). n-gram 은 조사·어미 조각이 섞이므로, 의미 있는 어휘
    (LLM 주제어 · 키워드 그룹 표현 · 발견 표현)를 사전으로 삼아 구간 안 등장 글 수를 센다."""
    if not buckets:
        return []
    vocab = {r[0] for r in conn.execute("SELECT topic FROM topic_stats WHERE n >= 2")}
    kw = load_json(KEYWORDS_PATH, "keywords.json")
    for g in kw["groups"]:
        vocab.update(g.get("terms") or [])
    vocab.update(d["term"] for d in kw.get("discovered") or [] if d.get("term"))
    # 게임 이름처럼 어디에나 나오는 말은 정보가 없다
    stop = set(cfg["report"].get("cloud_stopwords") or [])
    vocab = {v for v in vocab if v and len(v) >= 2 and v not in stop}

    texts = [("%s %s" % (p["title"] or "", p["body"] or ""), p) for p in posts]
    items = []
    for term in vocab:
        hit = [p for tx, p in texts if term in tx]
        if len(hit) >= 3:
            scored = [p["score"] for p in hit if p["score"] is not None]
            items.append({"term": term, "count": len(hit), "_hit": hit,
                          "avg_sentiment": _mean(scored, default=None) if scored else None})
    items.sort(key=lambda d: (-d["count"], d["term"]))
    # '아바타'와 '아바타 픽업'처럼 겹치면 긴 쪽이 거의 같은 글이면 짧은 쪽만 남긴다
    kept = []
    for it in items:
        if any(k["term"] in it["term"] and it["count"] >= k["count"] * 0.8 for k in kept):
            continue
        kept.append(it)
    kept = kept[:limit]
    if kept:
        # 요약 행의 대표 글 — 매시간 바뀌도록 최근 3시간(현재 여론과 같은 창)에 가장 많이
        # 쓰인 키워드와 그 글에서 고른다. 그 사이 글이 없으면 구간 전체 1위 키워드로 고른다
        since = buckets[-3:][0]
        recent = {id(it): [p for p in it["_hit"] if (p["posted_at"] or "") >= since]
                  for it in kept}
        lead = max(kept, key=lambda it: len(recent[id(it)]))
        hit = recent[id(lead)]
        window = "최근 3시간"
        if not hit:
            lead, hit, window = kept[0], kept[0]["_hit"], "구간 전체"
            log.info("대표 글: 최근 3시간 키워드 글이 없어 구간 전체 1위 '%s'에서 고른다",
                     lead["term"])
        kept[0]["lead"] = {"term": lead["term"], "count": len(hit), "window": window}
        w = (lambda p: heat(p) / max(1, _heat(p))) if heat else (lambda p: 1.0)  # 작성자 계수
        for out, key in (("top_rec", "recommends"), ("top_cmt", "comment_count")):
            p = max(hit, key=lambda p: (p[key] or 0) * w(p))
            kept[0]["lead"][out] = {"uid": p["uid"], "title": p["title"],
                                    "recommends": p["recommends"] or 0,
                                    "comments": p["comment_count"] or 0,
                                    "source": _source_of(p)}
    for it in kept:
        # 워드클라우드 모달용 글 목록: 추천, 댓글 순 상위 30건
        top = sorted(it.pop("_hit"), key=lambda p: (-(p["recommends"] or 0),
                                                    -(p["comment_count"] or 0)))[:30]
        it["posts"] = [{"uid": p["uid"], "title": p["title"], "posted_at": p["posted_at"],
                        "recommends": p["recommends"] or 0,
                        "comments": p["comment_count"] or 0, "label": p["label"],
                        "source": _source_of(p)} for p in top]
    return kept


def keyword_changes(posts, buckets: list) -> dict:
    """keywords.json history 로 신규(현재 terms 에 있는 추가분)와 삭제분을 가른다.
    신규는 표 최상단에 따로 보이도록 키워드별 시계열을 직접 센다."""
    data = load_json(KEYWORDS_PATH, "keywords.json")
    current = {t: g["id"] for g in data["groups"] for t in (g.get("terms") or [])}
    last = {}
    for h in data.get("history") or []:
        last[h["term"]] = h          # 같은 표현의 마지막 동작만 본다
    added, removed = [], []
    for term, h in last.items():
        if h["action"] == "added" and term in current:
            series = Counter()
            for p in posts:
                if term in "%s %s" % (p["title"] or "", p["body"] or ""):
                    series[(p["posted_at"] or "")[:13]] += 1
            added.append({"term": term, "group": current[term], "at": h["at"],
                          "series": {b: series.get(b, 0) for b in buckets},
                          "mentions": sum(series.get(b, 0) for b in buckets)})
        elif h["action"] == "removed" and term not in current:
            removed.append({"term": term, "group": h["group"], "at": h["at"]})
    added.sort(key=lambda x: x["at"], reverse=True)
    removed.sort(key=lambda x: x["at"], reverse=True)
    return {"added": added, "removed": removed}
