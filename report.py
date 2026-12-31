"""자체포함 HTML 리포트 — 외부 CDN·JS 프레임워크 없음, 인라인 SVG 차트.

디자인 월드는 개표방송 개표현황(surface brief 의 Direction contract 참조).
월드는 타이포·팔레트·밀도·시그니처 동작 네 가지만 보탠다 — 레이아웃·내비게이션·
컨트롤은 표준 웹 구성요소다. 시그니처 동작은 시간대별 개표 추이판.
"""

from __future__ import annotations

import base64
import html
import json
import math
import re
from datetime import timedelta
from pathlib import Path

from common import BASE_DIR, SOURCES, get_logger, parse_ts

log = get_logger("report")

FONT_PATH = BASE_DIR / "assets" / "archivo-narrow-latin.woff2"

# 섹션당 행 예산 — 표가 무한히 늘어나지 않는다 (끌어올린 규율)
BUDGET = {"keywords": 14, "spikes": 10, "pending": 12, "authors": 12,
          "bursts": 8, "posts": 14, "repeaters": 8}


# 열 순서와 이름. 열은 켜진 소스에서만 만든다
SITE_COLS = (("inven", "인벤"), ("dc", "디시"), ("arca", "아카"))
COLS2 = tuple(c for c in SITE_COLS if c[0] in SOURCES)
COLS3 = (("all", "전체"),) + COLS2


def render(datas: dict, cfg: dict) -> str:
    """datas = {"all": 합산 분석, "inven": ..., "arca": ...}. 소스 DB 가 없으면 키가 빠진다."""
    d0 = datas["all"]
    global COLS2, COLS3   # 수집이 막혀 빠진 소스는 열도 뺀다 (datas 에 있는 소스만)
    COLS2 = tuple(c for c in SITE_COLS if c[0] in SOURCES and c[0] in datas)
    COLS3 = (("all", "전체"),) + COLS2
    urls = {k: v["post_url"] for k, v in cfg["sources"].items()}
    rcfg = {**REPORT_DEFAULTS, **(cfg.get("report") or {})}
    for d in datas.values():
        d["_urls"] = urls
        d["_rcfg"] = rcfg
    rng = d0["range"]
    buckets = rng["buckets"]
    engine_mode, engine_note = _engine_mode(d0["quality"], (datas.get("inven") or {}).get("last_run"))
    an = lambda d: (_block_anomaly(d, buckets, d["hourly"]) if not _baseline_note(d) else "")
    day = "최근 %d시간" % len(buckets)

    parts = [
        "<!DOCTYPE html>",
        '<html lang="ko"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>로아 커뮤니티 여론 %s</title>" % _esc(rng["end"][:13]),
        "<style>%s%s</style>" % (_font_face(), CSS),
        "</head><body>",
        _header(datas, engine_mode, engine_note),
        '<div class="band"><div class="wrap">',
        _row("종합 요약 (%s)" % day, datas, COLS3,
             lambda d: _sum_urgent(d) + _sum_news(d) + _sum_spikes(d) + _sum_trolls(d)
             + _sum_reps(d)
             + '<h3 class="sub-h">하루 여론</h3>' + _sum_grade(d) + _sum_kpi(d),
             note=GRADE_NOTE + " " + SUM_NOTE),
        _section_query(d0),
        _row("주요 키워드 (%s)" % day, datas, COLS3, _sum_cloud,
             note="크기는 등장 글 수, 색은 그 글들의 평균 감성. N은 임계를 넘어 급등한 키워드"),
        _baseline_note(d0),
        _row("이상 감지", datas, COLS3, an, note=ANOMALY_NOTE % _num(d0.get("_zthr", 2.5), 1),
             empty="평소와 다르지 않다", skip_if_empty=True),
        _row("구간 여론 방향 (%d시간 단위)" % rcfg["block_hours"], datas, COLS3,
             lambda d: _block_direction(d, buckets, d["hourly"]), note=DIRECTION_NOTE),
        _row("주도 지수", datas, COLS3, _block_coordination, note=COORD_NOTE),
        "</div></div>",
        '<main class="wrap">',
        _section_trend(datas, buckets),
        _section_heatmap(d0, buckets),
        _section_split_heatmap(datas, buckets),
        _section_keywords(d0),
        _section_split_keywords(datas),
        _pending_link(d0),
        '<details class="etc"><summary>기타: 작성자, 대표 글</summary>',
        _row("작성자", datas, COLS2, _section_actors, cls="sub"),
        _row("대표 글", datas, COLS2, _section_posts, cls="sub"),
        "</details>",
        _footnotes(datas, cfg),
        "</main>",
        _script(),
        _copy_script(),
        _kw_modal(datas),
        "</body></html>",
    ]
    out = "".join(parts)
    log.info("리포트 렌더링: %d자 (글 %d, 버킷 %d)", len(out), d0["totals"]["posts"], len(buckets))
    return out


# 리포트 임계·단위 기본값 — config.json 의 report 가 덮는다
REPORT_DEFAULTS = {"urgent_z": 2.5, "block_hours": 3, "block_keywords": 2}
DIRECTION_NOTE = ("한 칸은 3시간이다. 색은 그 시간대 여론 지수의 등급(매우 부정~매우 긍정)이고, "
                  "아래 글자는 그 시간대 글에 가장 많이 나온 주요 키워드다.")


def _row(title, datas, cols, fn, note="", empty="자료 없음", cls="", skip_if_empty=False) -> str:
    """같은 블록을 소스별 열로 나란히. 블록 자체의 제목·설명은 행 제목으로 올린다."""
    cells, filled = [], 0
    for key, label in cols:
        d = datas.get(key)
        body = fn(d) if d else ""
        body = re.sub(r'<p class="lede">.*?</p>', "", re.sub(r"<h2>.*?</h2>", "", body, count=1),
                      count=1)
        filled += bool(body)
        cells.append('<div class="cell"><h3 class="src src-%s">%s</h3>%s</div>' % (
            key, label, body or '<p class="empty">%s</p>' % _esc(empty)))
    if skip_if_empty and not filled:
        return ""
    if cols and cols[0][0] == "all" and len(cols) >= 2:
        cls = (cls + " stack").strip()  # 전체는 위 한 줄, 사이트는 아래에 한 열씩
    return ('<section class="row %s"><h2>%s</h2><div class="cols c%d">%s</div>%s</section>' % (
        cls, _esc(title), len(cols), "".join(cells),
        '<p class="hint">%s</p>' % note if note else ""))


def _post_url(p, d) -> str:
    return d["_urls"][p.get("source") or d["source"]].format(uid=p["uid"])


GRADE_NOTE = ("하루 지수는 구간 전체, 3시간 지수는 최근 3시간이다. 여론 지수는 글이 얼마나 많은지가 아니라 <b>분위기</b>다. "
              "−1(전부 부정)에서 +1(전부 긍정)까지이고, 반응 많은 글에 가중한다. "
              "±0.10 안은 중립, ±0.30 밖은 매우. "
              "직전 대비는 그 지수가 앞 3시간보다 얼마나 올랐는지다(+는 덜 부정적).")
ANOMALY_NOTE = ("z는 그 시간 글 수가 평소(직전 7일 같은 시각)와 얼마나 다른지다. "
                "0이면 평소대로, +는 많고 −는 적다. ±%s를 넘으면 이상으로 본다. "
                "급등 표현은 평소보다 갑자기 많이 쓰인 표현이고, 자동 발견이라 집계에는 "
                "들어가지 않는다.")
COORD_NOTE = ("주도 지수는 최근 3시간 동안 소수 작성자가 게시판 흐름을 끌고 가는 정도(0~100)다. "
              "상위 5인 집중도는 글을 가장 많이 쓴 5명의 몫(40%면 만점), "
              "1인 반복 작성도는 한 사람이 한 시간에 3건 이상 쓴 글의 비중(25%면 만점, 잡담 제외), "
              "키워드 집중도는 30분 안에 서로 다른 4명 이상이 같은 키워드 그룹을 같은 감정(긍정 또는 부정)으로 "
              "쓴 경우의 수(5건이면 만점), "
              "신규 작성자 작성비중은 이전에 본 적 없는 닉네임이 쓴 글의 비중(60%면 만점)이다. "
              "상위 5명 비중(CR5)은 글을 가장 많이 쓴 5명의 몫, "
              "쏠림(HHI)은 0이면 여럿이 고르게 1이면 한 명이 다 쓴 것, "
              "불균등(지니)은 0이면 모두 같은 수를 쓰고 1에 가까우면 소수가 몰아 쓴 것이다. "
              "통계적 신호이며 실제 조작을 증명하지 않는다.")


def _baseline_note(d) -> str:
    anom = d["anomaly"]
    if any((anom.get(b) or {}).get("z") is not None for b in d["range"]["buckets"]):
        return ""
    return ('<p class="hint">이상 감지: 직전 7일 동시간대 기준선이 아직 없어 '
            '판정하지 않았다</p>')


# ------------------------------------------------------------- 자원

def _font_face() -> str:
    """압축 그로테스크를 base64 로 심는다 — 뷰어 쪽 외부 의존을 0으로 둔다."""
    try:
        raw = FONT_PATH.read_bytes()
    except OSError as e:
        log.warning("표식 서체를 읽지 못했다 (%s): %s — 시스템 스택으로 떨어진다",
                    FONT_PATH, e)
        return ""
    b64 = base64.b64encode(raw).decode("ascii")
    return ("@font-face{font-family:'Tally';font-style:normal;"
            "font-weight:400 700;font-display:block;"
            "src:url(data:font/woff2;base64,%s) format('woff2');"
            "unicode-range:U+0000-00FF,U+2212,U+2013,U+2014;}" % b64)


def _esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _num(v, digits=2, plus=False, dash="-") -> str:
    if v is None:
        return dash
    fmt = "%+.*f" if plus else "%.*f"
    return fmt % (digits, v)


def _pct(v, digits=1, dash="-") -> str:
    return dash if v is None else "%.*f%%" % (digits, 100 * v)


def _hour_label(bucket: str) -> str:
    return bucket[11:13] if len(bucket) >= 13 else bucket


def _mask(name: str, on: bool) -> str:
    if not on or not name:
        return name or ""
    if len(name) <= 2:
        return name[0] + "*"
    return name[0] + "*" * (len(name) - 2) + name[-1]


# --------------------------------------------------- 헤더 (남색 필드)

def _engine_mode(q: dict, last_run) -> tuple:
    reason = (last_run or {}).get("degraded_reason") if last_run else None
    engines = q.get("engines") or {}
    if reason in ("cli_not_found", "cli_error"):
        return "사전 전용", "claude CLI 를 쓸 수 없어 강등됨 (%s)" % reason
    if reason == "llm_disabled_by_flag":
        return "사전 전용", "--no-llm 으로 실행됨"
    if engines.get("lexicon_fallback"):
        return "하이브리드", "LLM 미적용 %d건은 사전 결과 유지" % engines["lexicon_fallback"]
    if engines.get("llm"):
        return "하이브리드", None
    return "사전 전용", "LLM 재판정 기록이 없다"


def _header(datas: dict, engine_mode: str, engine_note) -> str:
    data = datas["all"]
    rng, q, tot = data["range"], data["quality"], data["totals"]
    missing = sum((d.get("last_run") or {}).get("skipped") or 0 for d in datas.values())
    per_src = ", ".join("%s %d" % (lab, datas[k]["totals"]["posts"])
                        for k, lab in COLS2 if k in datas)
    rows = [
        ("추정 시각", _pct(q["estimated_ratio"]),
         "목록에 시각이 없는 과거 글을 글번호 보간으로 추정한 비율"),
        ("수집 누락", "%d건" % missing, "직전 실행에서 건너뛴 행 수"),
        ("사전 커버리지", _pct(q["lexicon_coverage"]),
         "매칭어가 하나라도 있는 글의 비율"),
        ("LLM 재판정", _pct(q["llm_ratio"]),
         "사전이 애매하다고 본 비율. 학습이 되면 내려간다"),
    ]
    cells = "".join(
        '<div class="q"><dt>%s</dt><dd class="tnum">%s</dd>'
        '<p class="qh">%s</p></div>' % (_esc(k), _esc(v), _esc(h))
        for k, v, h in rows)
    note = ('<p class="badge-note">%s</p>' % _esc(engine_note)) if engine_note else ""
    degraded = " degraded" if engine_mode == "사전 전용" else ""
    return (
        '<header class="field">'
        '<div class="wrap head">'
        '<div class="head-id">'
        '<h1>로아 커뮤니티 여론 (%s)</h1>'
        '<p class="period tnum">%s → %s</p>'
        '<p class="meta">생성 %s, 글 <span class="tnum">%s</span> (%s)'
        ', 댓글 <span class="tnum">%s</span>'
        ', 시간당 <span class="tnum">%s</span></p>'
        '<p class="badge%s">감성 엔진: %s</p>%s%s'
        "</div>"
        '<dl class="quality">%s</dl>'
        "</div></header>" % (
            ", ".join(lab for _, lab in COLS2),
            _esc(rng["start"]), _esc(rng["end"]), _esc(data["generated_at"]),
            _esc(tot["posts"]), _esc(per_src), _esc(tot["comments"]),
            _num(tot["posts_per_hour"], 0), degraded, _esc(engine_mode), note,
            ('<p class="badge-note">%s 수집이 막혀(접속 확인 화면, HTTP 403) 이번 리포트에서 뺐다. '
             '수집이 다시 되면 자동으로 들어간다.</p>' % _esc(", ".join(
                 SITE_NAME.get(s, s) for s in data["_blocked"]))) if data.get("_blocked") else "",
            cells))


# ------------------------------------------- 동등 3블록 (같은 비중)

def _block_anomaly(data, buckets, hourly) -> str:
    anom = data["anomaly"]
    ranked = sorted(
        (b for b in buckets if (anom.get(b) or {}).get("z") is not None),
        key=lambda b: -abs(anom[b]["z"]))
    usable = [b for b in ranked if abs(anom[b]["z"]) >= data.get(
        "_zthr", 2.5)] if ranked else []
    if not usable and not (data["spikes"].get("items") or []):
        return ""   # 실제 이상이 있을 때만 띄운다 (기준선 없음은 요약 행에 적는다)

    if not ranked:
        # 베이스라인이 없어도 빈 칸으로 두지 않는다 — 구간 안 시간별 분량은 보여준다
        vol = [(b, (hourly.get(b) or {}).get("posts", 0)) for b in buckets]
        peak = max((n for _, n in vol), default=0) or 1
        rowsv = "".join(
            '<li><span class="hh tnum">%s시</span>'
            '<span class="vbar"><i style="width:%.1f%%"></i></span>'
            '<span class="tnum">%d</span></li>' % (
                _hour_label(b), 100.0 * n / peak, n) for b, n in vol)
        body = ('<p class="empty">직전 7일 동시간대 자료가 없어 z-score 를 낼 수 없다. '
                '며칠 쌓이면 나온다. 그동안 구간 안 분량만 보인다.</p>'
                '<ul class="zlist vol">%s</ul>' % rowsv)
    elif not usable:
        top = ranked[0]
        body = ('<p class="calm">임계(z 2.5) 넘는 시간대가 없다. '
                '가장 벗어난 시각은 %s시 <span class="tnum">z %s</span>'
                ' (글 %d, 평소 %s).</p>' % (
                    _hour_label(top), _num(anom[top]["z"], 2, plus=True),
                    anom[top]["count"], _num(anom[top]["baseline_mean"], 0)))
    else:
        items = []
        for b in usable[:5]:
            a = anom[b]
            items.append(
                '<li><span class="hh tnum">%s시</span>'
                '<span class="z tnum %s">z %s</span>'
                '<span class="aux tnum">글 %d, 평소 %s%s</span></li>' % (
                    _hour_label(b), "hot" if a["z"] > 0 else "cold",
                    _num(a["z"], 2, plus=True), a["count"],
                    _num(a["baseline_mean"], 0),
                    (" (%.1f배)" % (a["count"] / a["baseline_mean"]))
                    if a["baseline_mean"] else ""))
        body = '<ul class="zlist">%s</ul>' % "".join(items)

    sp = data["spikes"]
    spikes = (sp.get("items") or [])[:6]
    spike_note = sp.get("note")
    if spikes:
        chips = "".join(
            '<li><span class="term">%s</span>'
            '<span class="tnum">%d회, z %s</span></li>' % (
                _esc(s["term"]), s["count"], _num(s["z"], 1))
            for s in spikes)
        spike_html = '<h3>급등 표현</h3><ul class="chips">%s</ul>' % chips
    elif spike_note:
        # 빈 결과와 '재보지 않음'은 다르게 말한다
        spike_html = ('<h3>급등 표현</h3><p class="empty">%s</p>'
                      % _esc(spike_note))
    else:
        spike_html = ('<h3>급등 표현</h3>'
                      '<p class="empty">임계(z %s) 넘는 표현이 없다</p>'
                      % _num(data["_zspike"], 1))

    return ('<section class="blk blk-anom"><h2>이상 감지</h2>%s%s</section>'
            % (body, spike_html))


def _grade_of(idx):
    """여론 지수 → (등급 번호 0~4, 라벨). 경계는 analyze.GRADES."""
    from analyze import GRADES
    if idx is None:
        return None, "판정 불가"
    for i, (edge, label) in enumerate(GRADES):
        if idx < edge:
            return i, label
    return len(GRADES) - 1, GRADES[-1][1]


def _block_terms(data, blk_buckets, n) -> list:
    """3시간 칸 안 글에 가장 많이 나온 주요 키워드 (top_terms 어휘, search_index 본문 앞부분 기준)."""
    want = set(blk_buckets)
    texts = [r[7] for r in data.get("search_index") or [] if r[0] in want]
    scored = []
    for t in data.get("top_terms") or []:
        c = sum(1 for tx in texts if t["term"] in tx)
        if c:
            scored.append((-c, t["term"]))
    return [term for _, term in sorted(scored)[:n]]


def _block_direction(data, buckets, hourly) -> str:
    """구간 여론 방향 — 3시간 칸마다 등급 색과 주요 키워드. 칸 수치는 그 칸 글의 가중 평균."""
    from analyze import _window
    rc = data.get("_rcfg") or REPORT_DEFAULTS
    step, nkw = rc["block_hours"], rc["block_keywords"]
    tot = data["totals"]
    if not buckets:
        return ""
    cells = []
    for i in range(0, len(buckets), step):
        bs = buckets[i:i + step]
        w = _window(hourly, bs)
        g, label = _grade_of(w["index"])
        kws = _block_terms(data, bs, nkw)
        cells.append(
            '<li class="dc g%s" title="%s시~, %s, 지수 %s, 글 %d건">'
            '<span class="dc-h tnum">%s시</span><span class="dc-g">%s</span>'
            '<span class="dc-k">%s</span></li>' % (
                "x" if g is None else g, _hour_label(bs[0]), label,
                _num(w["index"], 2, plus=True), w["posts"],
                _hour_label(bs[0]), label, _esc(" ".join(kws)) or "&nbsp;"))
    from analyze import GRADES
    legend = "".join('<li><i class="sw dcg g%d"></i>%s</li>' % (i, lbl)
                     for i, (_, lbl) in enumerate(GRADES))
    unscored = ('<p class="hint">판정 안 된 글 <span class="tnum">%d</span>건은 '
                '분포에서 제외했다</p>' % tot["unscored"]) if tot["unscored"] else ""
    return ('<section class="blk blk-dir"><h2>구간 여론 방향</h2>'
            '<p class="tally"><span class="tally-n tnum %s">%s</span></p>'
            '<ol class="dirstrip">%s</ol><ul class="legend dirlegend">%s</ul>%s</section>' % (
                _sign_class(tot["index"]), _num(tot["index"], 2, plus=True),
                "".join(cells), legend, unscored))


def _sign_class(v) -> str:
    if v is None:
        return "flat"
    return "pos" if v > 0.02 else "neg" if v < -0.02 else "flat"


def _delta_mark(delta) -> str:
    if delta is None:
        return '<span class="aux">직전 시간 비교 불가</span>'
    cls = "pos" if delta > 0 else "neg" if delta < 0 else "flat"
    arrow = (ARROW_UP if delta > 0 else ARROW_DOWN if delta < 0 else "")
    return ('<span class="delta %s">%s<span class="tnum">%s</span>'
            '<span class="aux">직전 시간 대비</span></span>' % (
                cls, arrow, _num(delta, 2, plus=True)))


ARROW_UP = ('<svg class="ico" viewBox="0 0 12 12" aria-hidden="true">'
            '<path d="M6 10V2.6M6 2.2 2.6 5.6M6 2.2 9.4 5.6" fill="none"/></svg>')
ARROW_DOWN = ('<svg class="ico" viewBox="0 0 12 12" aria-hidden="true">'
              '<path d="M6 2v7.4M6 9.8 2.6 6.4M6 9.8 9.4 6.4" fill="none"/></svg>')
WARN = ('<svg class="ico" viewBox="0 0 12 12" aria-hidden="true">'
        '<path d="M6 1.6 11 10.4H1zM6 4.8v2.6M6 8.6v.6" fill="none"/></svg>')


def _index_history(series, onset) -> str:
    """표식 수치의 최근 이력 — 변곡 지점에 표시를 둔다."""
    pts = [(i, v) for i, (_, v) in enumerate(series) if v is not None]
    if len(pts) < 2:
        return '<p class="hint">이력을 그릴 자료가 모자라다</p>'
    w, h = 300, 46
    n = max(1, len(series) - 1)
    lim = max(0.25, max(abs(v) for _, v in pts))

    def X(i):
        return round(i / n * w, 1)

    def Y(v):
        return round(h / 2 - (v / lim) * (h / 2 - 3), 1)

    line = " ".join("%s%s,%s" % ("M" if k == 0 else "L", X(i), Y(v))
                    for k, (i, v) in enumerate(pts))
    marks = ['<path class="hs-zero" d="M0,%s H%s"/>' % (h / 2, w),
             '<path class="hs-line" d="%s"/>' % line]
    if onset is not None:
        oi = next((i for i, (b, _) in enumerate(series) if b == onset), None)
        if oi is not None:
            ov = series[oi][1]
            marks.append('<path class="hs-onset" d="M%s,0 V%s"/>' % (X(oi), h))
            if ov is not None:
                marks.append('<circle class="hs-dot" cx="%s" cy="%s" r="2.6"/>'
                             % (X(oi), Y(ov)))
    last_i, last_v = pts[-1]
    marks.append('<circle class="hs-now" cx="%s" cy="%s" r="3"/>'
                 % (X(last_i), Y(last_v)))
    caption = ("변곡 %s시" % _hour_label(onset)) if onset else "변곡 없음"
    return ('<figure class="hist"><svg viewBox="0 0 %d %d" '
            'preserveAspectRatio="none" role="img" '
            'aria-label="여론 지수 시간별 이력">%s</svg>'
            '<figcaption><span class="tnum">%s시–%s시</span>'
            '<span class="aux">%s</span></figcaption></figure>' % (
                w, h, "".join(marks), _hour_label(series[0][0]),
                _hour_label(series[-1][0]), _esc(caption)))


def _block_coordination(data) -> str:
    c = data.get("coord3") or data["coordination"]
    if c.get("score") is None:
        return ('<section class="blk blk-coord"><h2>주도 지수</h2>'
                '<p class="empty">%s</p></section>'
                % _esc(c.get("reason", "자료 부족")))

    bars = "".join(
        '<li><span class="pl">%s</span>'
        '<span class="pbar"><i style="width:%.1f%%"></i></span>'
        '<span class="pv tnum">%s</span>'
        '<span class="pw aux tnum">반영 %s</span></li>' % (
            _esc(k), 100 * v, _num(v, 2), _num(c["weights"][k], 2))
        for k, v in c["parts"].items())

    stats = [
        ("상위 5명 비중 (CR5)", _pct(c["cr5"], 1),
         "글을 가장 많이 쓴 5명이 전체 글의 몇 %를 썼나"),
        ("쏠림 (HHI)", _num(c["hhi"], 3),
         "0에 가까우면 여러 사람이 고르게, 1이면 한 명이 다 씀"),
        ("불균등 (지니)", _num(c["gini"], 3),
         "0이면 모두 같은 수를 씀, 1에 가까우면 소수가 몰아 씀"),
        ("고유 작성자", "%d" % c["unique_authors"], "구간 내 서로 다른 닉네임 수"),
        ("신규 작성자 글", _pct(c["new_post_ratio"], 1),
         "이 구간 전에 DB 에 없던 닉네임이 쓴 글의 비중"),
        ("저레벨(≤30) 글", _pct(c["low_level_ratio"], 1),
         "계정 레벨 30 이하가 쓴 글의 비중"),
    ]
    # 세 열에 같은 설명을 되풀이하지 않는다. 용어 풀이는 행 아래 한 번, 여기는 툴팁
    rows = "".join(
        '<div class="cs" title="%s"><dt>%s</dt><dd class="tnum">%s</dd></div>'
        % (_esc(h), _esc(k), _esc(v)) for k, v, h in stats)

    return ('<section class="blk blk-coord"><h2>주도 지수</h2>'
            '<p class="gauge"><span class="g-n tnum g-%s">%s</span>'
            '<span class="g-g">%s</span>'
            '<span class="aux">0~100</span></p>'
            '<ul class="parts">%s</ul>%s%s'
            '<dl class="cstats">%s</dl>'
            "</section>" % (
                _grade_class(c["grade"]), _num(c["score"], 1), _esc(c["grade"]),
                bars,
                '<p class="hint">집중 키워드: %s</p>' % _esc(", ".join(
                    "%s「%s」(%s·%d명 %s~)" % (
                        b["label_text"], "·".join(b.get("terms") or []), b["polarity"],
                        b["authors"], b["start"][11:]) for b in c.get("bursts") or [])
                    or "없음"),
                ('<p class="hint">%s</p>' % _esc(c["excluded_note"]))
                if c.get("excluded_note") else "",
                rows))


def _grade_class(grade: str) -> str:
    return {"높음": "hi", "주의": "mid"}.get(grade, "lo")


# ------------------------------- 시그니처 동작: 시간대별 개표 추이판

def _section_trend(datas, buckets) -> str:
    """시간마다 사이트별 막대를 나란히 쌓고, 여론 지수 선은 소스마다 따로."""
    buckets = buckets[-12:]   # 차트는 현재 기준 12시간, 48시간 수치는 아래 상세표로
    srcs = [(k, lab, datas[k]["hourly"]) for k, lab in COLS2 if k in datas]
    if not buckets or not srcs:
        return ""
    w, h = 1000, 290
    pad_l, pad_b, pad_t = 44, 42, 22
    iw = w - pad_l - 44   # 오른쪽 여백은 여론 지수 축 글자 자리
    ih = h - pad_b - pad_t
    tot = lambda r: r["pos"] + r["neu"] + r["neg"]
    peak = max(tot(hr[b]) for _, _, hr in srcs for b in buckets) or 1
    slot = iw / len(buckets)
    gap = 3.0
    cw = min((slot * 0.8 - gap) / len(srcs), 36.0)
    group_w = cw * len(srcs) + gap * (len(srcs) - 1)
    base_y = pad_t + ih

    bars, vals, caps, sub = [], [], [], []
    for i, b in enumerate(buckets):
        x0 = pad_l + i * slot + (slot - group_w) / 2
        for j, (key, lab, hr) in enumerate(srcs):
            r = hr[b]
            x = x0 + j * (cw + gap)
            cx = x + cw / 2
            y = base_y
            for cls in ("neg", "neu", "pos"):
                if not r[cls]:
                    continue
                seg = r[cls] / peak * ih
                y -= seg
                bars.append('<rect class="bd %s s-%s" x="%.1f" y="%.1f" width="%.1f" '
                            'height="%.1f"/>' % (cls, key, x, y, cw, seg))
                if seg >= 13 and cw >= 16:   # 칸이 좁으면 숫자는 상세표에서 본다
                    vals.append('<text class="bv" x="%.1f" y="%.1f">%d</text>'
                                % (cx, y + seg / 2 + 4, r[cls]))
            if tot(r):
                vals.append('<text class="bt" x="%.1f" y="%.1f">%d</text>' % (cx, y - 5, tot(r)))
            sub.append('<text class="xs" x="%.1f" y="%.1f">%s</text>'
                       % (cx, base_y + 12, lab[0]))
            if i:
                pt = tot(hr[buckets[i - 1]])
                if 0 < pt < tot(r):   # 앞 시간보다 글이 늘었다
                    caps.append('<rect class="gain" x="%.1f" y="%.1f" width="%.1f" height="3"/>'
                                % (x, base_y - tot(r) / peak * ih - 3, cw))

    pts = {key: [(i, hr[b]["index"]) for i, b in enumerate(buckets)
                 if hr[b]["index"] is not None] for key, _, hr in srcs}
    lim = max([0.3] + [abs(v) for p in pts.values() for _, v in p])
    IY = lambda v: pad_t + ih / 2 - (v / lim) * (ih / 2 - 8)
    lines = []
    for key, lab, _ in srcs:
        p = pts[key]
        if len(p) < 2:
            continue
        cx = lambda i: pad_l + i * slot + slot / 2
        lines.append('<path class="idx i-%s" d="%s"/>' % (key, " ".join(
            "%s%.1f,%.1f" % ("M" if k == 0 else "L", cx(i), IY(v))
            for k, (i, v) in enumerate(p))))
        lines += ['<circle class="idxd i-%s" cx="%.1f" cy="%.1f" r="2.4"/>' % (key, cx(i), IY(v))
                  for i, v in p]

    ticks = ['<text class="xt" x="%.1f" y="%d">%s시</text>'
             % (pad_l + i * slot + slot / 2, h - 8, _hour_label(b)) for i, b in enumerate(buckets)]
    grid = []
    for frac in (0, 0.5, 1.0):
        y = base_y - frac * ih
        grid.append('<path class="yg" d="M%d,%.1f H%d"/>' % (pad_l, y, pad_l + iw))
        grid.append('<text class="yt" x="%d" y="%.1f">%d</text>'
                    % (pad_l - 8, y + 3.5, round(peak * frac)))
    grid.append('<path class="zg" d="M%d,%.1f H%d"/>' % (pad_l, pad_t + ih / 2, pad_l + iw))
    if lines:   # 지수 선의 축은 막대(글 수)와 다르다. 오른쪽에 따로 적는다
        grid.append('<text class="yt idxt" x="%d" y="%.1f">긍정↑</text>'
                    '<text class="yt idxt" x="%d" y="%.1f">0</text>'
                    '<text class="yt idxt" x="%d" y="%.1f">부정↓</text>' % (
                        w - 2, pad_t + 10, w - 2, pad_t + ih / 2 + 3.5, w - 2, base_y - 4))

    legend = ('<li><i class="sw pos"></i>긍정</li><li><i class="sw neu"></i>중립</li>'
              '<li><i class="sw neg"></i>부정</li>'
              '<li><i class="sw gain"></i>글 수 증가 (앞 시간 대비)</li>')
    legend += "".join('<li><i class="sw idx i-%s"></i>%s 여론 지수</li>' % (key, lab)
                      for key, lab, _ in srcs if len(pts[key]) >= 2)
    keys = {"inven": "인은 인벤", "dc": "디는 디시", "arca": "아는 아카"}
    lede = ("시간마다 사이트별 막대가 나란히 선다: %s의 글 수다. " % ", ".join(keys[k] for k, _ in COLS2) +
            "색은 긍정, 중립, 부정이고 위 숫자는 그 시간 합계다. 막대가 높을수록 글이 활발했다. "
            "선은 사이트별 여론 지수(분위기)로, 글 수와 무관하게 가운데 0선 위면 긍정 우세, "
            "아래면 부정 우세다. 막대 꼭대기의 밝은 선은 앞 시간보다 글이 늘어난 시각이다.")
    return ('<section class="sec trend"><h2>시간대별 분석 추이</h2>'
            '<p class="lede">%s</p>'
            '<figure class="chart"><svg viewBox="0 0 %d %d" role="img" '
            'aria-label="최근 12시간 사이트별 감성 분포와 여론 지수">%s%s%s%s%s%s%s</svg>'
            '<figcaption><ul class="legend wide">%s</ul></figcaption></figure>%s</section>' % (
                lede, w, h, "".join(grid), "".join(bars), "".join(caps), "".join(vals),
                "".join(lines), "".join(sub), "".join(ticks), legend, _table48(datas)))


def _table48(datas) -> str:
    srcs = [(k, lab, datas[k]) for k, lab in COLS2 if k in datas]
    b48 = datas["all"].get("buckets48") or []
    if not b48 or not srcs:
        return ""
    head = "".join('<th colspan="5" class="sg">%s</th>' % lab for _, lab, _ in srcs)
    sub = "<th>글</th><th>긍정</th><th>중립</th><th>부정</th><th>지수</th>" * len(srcs)
    rows = []
    for b in reversed(b48):
        cells = []
        for _, _, d in srcs:
            r = (d.get("hourly48") or {}).get(b)
            if not r or r["posts"] == 0:
                cells.append('<td class="nodata sg">0</td><td colspan="4" class="nodata">글 없음</td>')
                continue
            cells.append('<td class="sg">%d</td><td class="pos">%d</td><td>%d</td>'
                         '<td class="neg">%d</td><td class="%s">%s</td>' % (
                             r["posts"], r["pos"], r["neu"], r["neg"],
                             _sign_class(r["index"]), _num(r["index"], 2, plus=True)))
        rows.append('<tr><td>%s %s시</td>%s</tr>' % (b[5:10], b[11:13], "".join(cells)))
    return ('<details class="notes more"><summary>상세보기: 직전 48시간 수치</summary>'
            '<div class="tblwrap"><table class="t48 tnum"><thead>'
            '<tr><th rowspan="2">시각</th>%s</tr><tr>%s</tr></thead><tbody>%s</tbody>'
            '</table></div></details>' % (head, sub, "".join(rows)))


# ---------------------------- 분류 계층 (대분류 행 아래 중분류 행)

HIER_NOTE = ('들여 쓴 행은 중분류다. 대분류 숫자는 자기 키워드와 중분류 키워드를 모두 합친 값이고, '
             '한 글이 여러 중분류에 걸려도 대분류에서는 한 번만 센다. 기타는 아직 중분류에 넣지 않은 키워드다.')


def _hier(items, key, top_n=None) -> list:
    """(id, 지표) 목록을 대분류 순서로 세우고, 각 대분류 바로 뒤에 그 중분류를 붙인다.
    정렬 기준(key)은 같은 층 안에서만 쓴다. 기타는 중분류 맨 뒤다. top_n 은 대분류 수 제한."""
    tops = [(k, v) for k, v in items if not v.get("parent")]
    kids = {}
    for k, v in items:
        if v.get("parent"):
            kids.setdefault(v["parent"], []).append((k, v))
    tops.sort(key=key)
    if top_n:
        tops = tops[:top_n]
    out = []
    for k, v in tops:
        out.append((k, v))
        out += sorted(kids.get(k, []), key=lambda kv: (kv[1].get("etc", False), key(kv)))
    return out


def _has_sub(items) -> bool:
    return any(v.get("parent") for _, v in items)


def _cat_label(m) -> str:
    """분류 행 머리. 중분류는 들여 쓰고 '대분류 › 중분류' 를 title 로 둔다."""
    if m.get("parent"):
        return '<span class="sub-mark" aria-hidden="true">└</span><span title="%s">%s</span>' % (
            _esc(m.get("path") or m["label"]), _esc(m["label"]))
    return _esc(m["label"])


def _cat_tr(m) -> str:
    return ' class="cat-sub"' if m.get("parent") else ""


# ---------------------------- 시간 × 분류 (PC 격자 / 모바일 행)

def _section_heatmap(data, buckets) -> str:
    changes = data.get("keyword_changes") or {"added": [], "removed": []}
    added = []  # 표에는 분류만 둔다 (신규 키워드 행 제외)
    kws = [(k, v) for k, v in data["keywords"].items()
           if not k.startswith("__") and v["mentions"] > 0]
    removed_html = _removed_keywords(changes["removed"])
    if (not kws and not added) or not buckets:
        return ('<section class="sec"><h2>시간 × 분류</h2>'
                '<p class="empty">집계된 분류가 없다</p>%s</section>' % removed_html)
    sub = _has_sub(kws)
    kws = _hier(kws, lambda kv: -kv[1]["mentions"], BUDGET["keywords"])
    # 신규 키워드는 표 최상단에 따로 — 그룹 행과 같은 축으로 비교된다
    rows_src = [("new", a["term"], "신규 %s" % a["at"][5:16], a["series"], a["mentions"])
                for a in added]
    rows_src += [("", m.get("path") or m["label"], "", m["series"], m["mentions"]) for _, m in kws]
    keys = [None] * len(added) + [k for k, _ in kws]
    metas = [None] * len(added) + [m for _, m in kws]
    marks = {(b["keyword"], b["bucket"]): b for b in data.get("burst_marks") or []}
    peak = max((max(s.values()) if s else 0) for _, _, _, s, _ in rows_src) or 1

    hourly = data["hourly"]
    nodata = {b for b in buckets if (hourly.get(b) or {}).get("posts", 0) == 0}
    head = "".join(
        '<th class="hx tnum%s" title="%s">%s</th>' % (
            " nodata" if b in nodata else "",
            "글 없음" if b in nodata else "", _hour_label(b))
        for b in buckets)
    rows = []
    spark_rows = []
    for (kind, label, tag, series, mentions), key, meta in zip(rows_src, keys, metas):
        rhead = _cat_label(meta) if meta else _esc(label)
        trc = ' class="kw-new"' if kind else (_cat_tr(meta) if meta else "")
        cells = []
        for b in buckets:
            n = series.get(b, 0)
            lvl = 0 if not n else min(4, 1 + int(3 * (n - 1) / max(1, peak - 1)))
            bm = marks.get((key, b))
            cells.append('<td class="hc l%d%s%s" title="%s시 %s %s%s">'
                         "</td>" % (
                             lvl, " nodata" if b in nodata else "",
                             " bst bst-%s" % bm["status"] if bm else "",
                             _hour_label(b), _esc(label),
                             "글 없음" if b in nodata else "%d회" % n,
                             " · 키워드 집중「%s」(%s %d명) %s" % (
                                 "·".join(bm.get("terms") or []), bm["polarity"], bm["authors"],
                                 BURST_STATUS[bm["status"]]) if bm else ""))
        tag_html = '<span class="new-tag">%s</span>' % _esc(tag) if tag else ""
        rows.append('<tr%s><th scope="row" class="hk">%s'
                    '<span class="aux tnum">%d</span>%s</th>%s</tr>' % (
                        trc, rhead, mentions, tag_html, "".join(cells)))
        vals = [series.get(b, 0) for b in buckets]
        spark_rows.append(
            '<li%s><span class="sk">%s%s</span>%s'
            '<span class="sv tnum">%d</span></li>' % (
                trc, rhead, tag_html, _sparkline(vals, peak), mentions))

    return ('<section class="sec"><h2>시간 × 분류</h2>'
            '<p class="lede">칸 밝기는 분류별 언급량이다. 동그라미는 키워드 집중이 시작된 시각이다'
            ' (●: 3시간 뒤에도 집중 지속, ○: 3시간 안에 잦아듦, 점선: 아직 3시간이 안 지남).%s%s</p>'
            '<div class="hm-pc"><table class="hm">'
            '<thead><tr><th class="hk"></th>%s</tr></thead>'
            '<tbody>%s</tbody></table></div>'
            '<ul class="hm-sm">%s</ul>'
            '<p class="hint hm-sm-cap">왼쪽 %s시 → 오른쪽 %s시</p>%s'
            "</section>" % (
                " " + HIER_NOTE if sub else "",
                " 맨 위 강조 행은 새로 추가된 키워드다." if added else "",
                head, "".join(rows), "".join(spark_rows),
                _hour_label(buckets[0]), _hour_label(buckets[-1]), removed_html))


def _removed_keywords(removed: list) -> str:
    if not removed:
        return ""
    rows = "".join('<tr><td>%s</td><td>%s</td><td class="tnum">%s</td></tr>' % (
        _esc(r["term"]), _esc(r["group"]), _esc(r["at"])) for r in removed)
    return ('<h3>삭제된 키워드</h3><p class="hint">집계에서 빠졌다. '
            'keywords.json 의 history 에 기록돼 있다.</p>'
            '<table class="t48 rm"><thead><tr><th>키워드</th><th>그룹</th>'
            '<th>삭제 시각</th></tr></thead><tbody>%s</tbody></table>' % rows)


def _sparkline(vals, peak) -> str:
    """모바일에서 24칸 격자를 가로로 압축하지 않고 행 하나로 바꾼다."""
    if not vals:
        return ""
    w, h = 160, 22
    n = max(1, len(vals) - 1)
    bw = w / len(vals)
    bars = []
    for i, v in enumerate(vals):
        if not v:
            continue
        bh = max(1.5, v / peak * (h - 2))
        bars.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f"/>'
                    % (i * bw + bw * 0.1, h - bh, bw * 0.8, bh))
    return ('<svg class="spark" viewBox="0 0 %d %d" preserveAspectRatio="none" '
            'aria-hidden="true">%s</svg>' % (w, h, "".join(bars)))


# ------------------------------------------------- 분류 영향도

def _section_keywords(data) -> str:
    kws = [(k, v) for k, v in data["keywords"].items()
           if not k.startswith("__") and v["mentions"] > 0]
    if not kws:
        return ""
    sub = _has_sub(kws)
    kws = _hier(kws, lambda kv: -abs(kv[1]["impact"] or 0), BUDGET["keywords"])
    lim = max((abs(v["impact"] or 0) for _, v in kws), default=0) or 1

    rows = []
    cards = []
    for kid, m in kws:
        imp = m["impact"]
        rows.append(
            "<tr%s><th scope=\"row\">%s</th>" % (_cat_tr(m), _cat_label(m)) +
            '<td class="tnum">%d</td><td class="tnum">%s</td>'
            '<td class="tnum %s">%s</td><td>%s</td>'
            '<td class="tnum">%s</td><td class="tnum">%s</td>'
            '<td class="tnum">%s</td><td class="tnum">%s</td>'
            '<td class="tnum">%d</td></tr>' % (
                m["mentions"], _pct(m["share"], 1),
                _sign_class(m["avg_sentiment"]),
                _num(m["avg_sentiment"], 2, plus=True),
                _impact_bar(imp, lim),
                _hour_label(m["first_seen"] or "") or "-",
                _hour_label(m["peak_bucket"] or "") or "-",
                ("%sh" % _num(m["half_life_h"], 1)) if m["half_life_h"]
                else "관측 중",
                "%dh" % m["sustained_h"], m["reignitions"]))
        cards.append(
            '<li class="kcard%s"><h3>%s</h3>%s'
            '<dl class="kd">'
            "<div><dt>언급</dt><dd class=\"tnum\">%d</dd></div>"
            '<div><dt>점유율</dt><dd class="tnum">%s</dd></div>'
            '<div><dt>평균감성</dt><dd class="tnum %s">%s</dd></div>'
            '<div><dt>영향도</dt><dd class="tnum %s">%s</dd></div>'
            '<div><dt>최초/피크</dt><dd class="tnum">%s시/%s시</dd></div>'
            '<div><dt>반감기</dt><dd class="tnum">%s</dd></div>'
            '<div><dt>지속</dt><dd class="tnum">%dh</dd></div>'
            '<div><dt>재점화</dt><dd class="tnum">%d</dd></div>'
            "</dl></li>" % (
                " cat-sub" if m.get("parent") else "",
                _esc(m.get("path") or m["label"]) if m.get("parent") else _esc(m["label"]),
                _impact_bar(imp, lim), m["mentions"],
                _pct(m["share"], 1), _sign_class(m["avg_sentiment"]),
                _num(m["avg_sentiment"], 2, plus=True),
                _sign_class(imp), _num(imp, 3, plus=True),
                _hour_label(m["first_seen"] or "") or "-",
                _hour_label(m["peak_bucket"] or "") or "-",
                ("%sh" % _num(m["half_life_h"], 1)) if m["half_life_h"]
                else "관측 중",
                m["sustained_h"], m["reignitions"]))

    return ('<section class="sec"><h2>분류 영향도</h2>'
            '<p class="lede">영향도 = (그 분류 키워드가 든 글의 가중 감성 − 전체 가중 감성) '
            '× 점유율 × log1p(반응량). 부호가 방향이다.%s</p>'
            '<div class="tw"><table class="kt">'
            "<thead><tr><th>분류</th><th>언급</th><th>점유율</th>"
            "<th>평균감성</th><th>영향도</th><th>최초</th><th>피크</th>"
            "<th>반감기</th><th>지속</th><th>재점화</th></tr></thead>"
            "<tbody>%s</tbody></table></div>"
            '<ul class="kcards">%s</ul></section>' % (
                " " + HIER_NOTE if sub else "", "".join(rows), "".join(cards)))


BURST_STATUS = {"sustained": "→ 3시간 뒤에도 지속", "ended": "→ 3시간 안에 잦아듦",
                "pending": "→ 지속 여부 확인 중"}


def _kw_rows(d0) -> list:
    """사이트별 표의 행: 분류만, d0(인벤) 언급 수 내림차순. 대분류 아래 중분류를 붙인다."""
    kws = _hier([(k, v) for k, v in d0["keywords"].items() if not k.startswith("__")],
                lambda kv: -kv[1]["mentions"], BUDGET["keywords"])
    return [("", m, k) for k, m in kws]


def _kw_series(d, kind, key) -> tuple:
    m = d["keywords"].get(key)
    return (m["series"], m["mentions"]) if m else ({}, 0)


def _section_split_heatmap(datas, buckets) -> str:
    """같은 키워드를 한 행에, 사이트를 열로. 막대 높이는 사이트마다 따로 맞춘다."""
    srcs = [(k, lab, datas[k]) for k, lab in COLS2 if k in datas]
    rows = _kw_rows(datas.get("inven") or datas["all"])
    if not rows or not srcs or not buckets:
        return ""
    cols = {k: [_kw_series(d, kind, key) for kind, _, key in rows] for k, _, d in srcs}
    peaks = {k: max([max(s.values(), default=0) for s, _ in v] + [1]) for k, v in cols.items()}
    body = []
    for i, (kind, m, _) in enumerate(rows):
        cells = "".join(
            '<td><span class="sp">%s<b class="tnum">%d</b></span></td>' % (
                _sparkline([cols[k][i][0].get(b, 0) for b in buckets], peaks[k]), cols[k][i][1])
            for k, _, _ in srcs)
        body.append('<tr%s><th scope="row">%s%s</th>%s</tr>' % (
            ' class="kw-new"' if kind else _cat_tr(m), _cat_label(m),
            '<span class="new-tag">신규</span>' if kind else "", cells))
    sub = any(m.get("parent") for _, m, _ in rows)
    return ('<section class="sec"><h2>사이트별 시간 × 분류</h2>'
            '<p class="lede">같은 분류를 한 행에 두고 사이트를 나란히 본다. 막대 높이는 '
            '사이트마다 따로 맞췄다(사이트마다 글 수가 크게 다르다). 왼쪽 %s시, 오른쪽 %s시.%s</p>'
            '<div class="tw2"><table class="split"><thead><tr><th>분류</th>%s</tr></thead>'
            '<tbody>%s</tbody></table></div></section>' % (
                _hour_label(buckets[0]), _hour_label(buckets[-1]),
                " 들여 쓴 행은 중분류다." if sub else "",
                "".join('<th><span class="src src-%s">%s</span></th>' % (k, lab) for k, lab, _ in srcs),
                "".join(body)))


def _section_split_keywords(datas) -> str:
    srcs = [(k, lab, datas[k]) for k, lab in COLS2 if k in datas]
    d0 = datas["all"]
    kws = _hier([(k, v) for k, v in d0["keywords"].items()
                 if not k.startswith("__") and v["mentions"] > 0],
                lambda kv: -abs(kv[1]["impact"] or 0), BUDGET["keywords"])
    if not kws or not srcs:
        return ""
    lims = {k: max([abs((d["keywords"].get(kid) or {}).get("impact") or 0) for kid, _ in kws]
                   + [1e-9]) for k, _, d in srcs}
    body = []
    for kid, m in kws:
        cells = []
        for k, _, d in srcs:
            s = d["keywords"].get(kid)
            if not s or not s["mentions"]:
                cells.append('<td class="tnum aux sg">0</td><td></td><td></td>')
                continue
            cells.append('<td class="tnum sg">%d</td><td class="tnum %s">%s</td><td>%s</td>' % (
                s["mentions"], _sign_class(s["avg_sentiment"]),
                _num(s["avg_sentiment"], 2, plus=True), _impact_bar(s["impact"], lims[k])))
        body.append('<tr%s><th scope="row">%s</th>%s</tr>' % (_cat_tr(m), _cat_label(m), "".join(cells)))
    return ('<section class="sec"><h2>사이트별 분류 영향도</h2>'
            '<p class="lede">같은 분류의 사이트별 언급, 평균 감성, 영향도다. '
            '영향도 막대는 사이트마다 따로 맞췄다.%s</p>'
            '<div class="tw2"><table class="split kt2"><thead>'
            '<tr><th rowspan="2">분류</th>%s</tr><tr>%s</tr></thead>'
            '<tbody>%s</tbody></table></div></section>' % (
                " 들여 쓴 행은 중분류다." if _has_sub(kws) else "",
                "".join('<th colspan="3" class="sg"><span class="src src-%s">%s</span></th>' % (k, lab)
                        for k, lab, _ in srcs),
                '<th class="sg">언급</th><th>평균감성</th><th>영향도</th>' * len(srcs),
                "".join(body)))


def _impact_bar(imp, lim) -> str:
    if imp is None:
        return '<span class="ib"><span class="ib-track"></span>'                '<span class="ib-v aux">-</span></span>'
    frac = min(1.0, abs(imp) / lim)
    side = "neg" if imp < 0 else "pos"
    return ('<span class="ib" title="영향도 %s">'
            '<span class="ib-track"><i class="ib-axis"></i>'
            '<i class="ib-f %s" style="width:%.1f%%"></i></span>'
            '<span class="ib-v tnum %s">%s</span></span>' % (
                _num(imp, 3, plus=True), side, frac * 50, side,
                _num(imp, 3, plus=True)))


# --------------------------------------------- 키워드 여론조사 (브라우저에서 집계)

def render_query(d) -> str:
    """예전 키워드 여론조사 주소(query.html). 여론조사는 메인 페이지 종합 요약 아래로 옮겼다."""
    return ('<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">'
            '<meta http-equiv="refresh" content="0; url=index.html#kq">'
            '<title>키워드 여론조사</title></head><body>'
            '<p><a href="index.html#kq">키워드 여론조사는 여론 리포트 종합 요약 아래로 옮겼다.</a></p>'
            '</body></html>')


def _section_query(d) -> str:
    """입력한 키워드가 들어간 글만 골라 여론을 따로 집계한다. 키워드는 보는 사람 브라우저에 저장."""
    data = json.dumps({"posts": d.get("search_index") or [], "urls": d["_urls"],
                       "recent": d["range"]["buckets"][-3:], "src": d.get("source")},
                      ensure_ascii=False, separators=(",", ":")).replace("</", r"<\/")
    return (
        '<section class="row kq-row" id="kq"><h2>키워드 여론조사</h2>'
        '<p class="lede"><b>최근 24시간</b>(%s ~ %s) 글에서 키워드를 추적한다. 제목·본문 앞부분에 '
        '그 말이 들어간 글만 모아 여론을 따로 집계한다. 쉼표로 묶으면 같은 주제로 합친다'
        '(예: 탁디, 전재학).</p><p class="hint">넣은 키워드는 <b>이 브라우저에만 저장</b>된다. '
        '다른 기기·브라우저나 다른 사람에게는 보이지 않는다.</p>'
        '<form class="kq-f"><input type="search" class="kq-in" maxlength="60" '
        'placeholder="키워드 (쉼표로 여러 개)" aria-label="여론조사 키워드">'
        '<button type="submit" class="cp">추가</button></form>'
        '<div class="kq-out" aria-live="polite"></div>'
        '<script type="application/json" id="kq-data">%s</script>%s</section>' % (
            _esc(d["range"]["start"][:13]), _esc(d["range"]["end"][:13]), data,
            KQ_SCRIPT.replace("__SITE_NAMES__", _js_names(COLS2))))


def _js_names(cols) -> str:
    """소스 키 → 이름의 JS 객체 리터럴."""
    return "{%s}" % ",".join("%s:'%s'" % c for c in cols)


KQ_SCRIPT = r"""<script>(function(){
var D=JSON.parse(document.getElementById('kq-data').textContent),K='loa-kq',
f=document.querySelector('.kq-f'),inp=f.querySelector('.kq-in'),out=document.querySelector('.kq-out'),
SL=__SITE_NAMES__;
function load(){try{return JSON.parse(localStorage.getItem(K))||[]}catch(e){return[]}}
function save(a){try{localStorage.setItem(K,JSON.stringify(a))}catch(e){}}
var Q=load();
function esc(s){return String(s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function n2(v){return (v>0?'+':v<0?'−':'')+Math.abs(v).toFixed(2)}
function card(q,i){
 var ts=q.toLowerCase().split(',').map(function(x){return x.trim()}).filter(Boolean);
 var rows=D.posts.filter(function(p){var t=p[7].toLowerCase();return ts.some(function(x){return t.indexOf(x)>=0})});
 var c={1:0,0:0,'-1':0},sum=0,sc=0,rc=0,src={};
 rows.forEach(function(p){if(p[3]!=null)c[p[3]]++;if(p[4]!=null){sum+=p[4];sc++}
  if(D.recent.indexOf(p[0])>=0)rc++;var s=p[1]||D.src;src[s]=(src[s]||0)+1});
 var lab=c[1]+c[0]+c[-1],avg=sc?sum/sc:null,cls=avg==null?'flat':avg>0.02?'pos':avg<-0.02?'neg':'flat';
 function w(k){return lab?(c[k]/lab*100).toFixed(1):0}
 var hot=rows.slice().sort(function(a,b){return(b[5]*2+b[6])-(a[5]*2+a[6])}).slice(0,5).map(function(p){
  var s=p[1]||D.src,u=(D.urls[s]||'').replace('{uid}',p[2]),t=p[7].split('\n')[0];
  return '<li><span class="lb '+(p[3]===1?'pos':p[3]===-1?'neg':'flat')+'">'+(p[3]===1?'긍정':p[3]===-1?'부정':'중립')+'</span> '
  +'<a href="'+esc(u)+'" target="_blank" rel="noopener">'+esc(t)+'</a> <span class="aux tnum">'+(SL[s]||s)+' · 추천 '+p[5]+' · 댓글 '+p[6]+'</span></li>'}).join('');
 return '<div class="kq-c"><h3>'+esc(q)+' <button type="button" class="cp kq-x" data-i="'+i+'" aria-label="'+esc(q)+' 지우기">삭제</button></h3>'
 +(rows.length?'<p class="tnum">글 <b>'+rows.length+'</b>건 (최근 3시간 '+rc+') · 평균 감성 <b class="'+cls+'">'+(avg==null?'-':n2(avg))+'</b> · '
  +Object.keys(src).map(function(s){return (SL[s]||s)+' '+src[s]}).join(', ')+'</p>'
  +'<div class="kq-bar" role="img" aria-label="긍정 '+c[1]+', 중립 '+c[0]+', 부정 '+c[-1]+'">'
  +'<i style="width:'+w(1)+'%;background:var(--pos)"></i><i style="width:'+w(0)+'%;background:var(--neu)"></i><i style="width:'+w(-1)+'%;background:var(--neg)"></i></div>'
  +'<p class="aux tnum">긍정 '+c[1]+' · 중립 '+c[0]+' · 부정 '+c[-1]+'</p><ul class="kq-hot">'+hot+'</ul>'
  :'<p class="empty">이 구간에 해당 글이 없다</p>')+'</div>'}
function draw(){out.innerHTML=Q.length?Q.map(card).join(''):'<p class="empty">아직 넣은 키워드가 없다</p>'}
f.addEventListener('submit',function(e){e.preventDefault();var v=inp.value.trim();
 if(v&&Q.indexOf(v)<0){Q.unshift(v);save(Q)}inp.value='';draw()});
out.addEventListener('click',function(e){var b=e.target.closest('.kq-x');if(!b)return;
 Q.splice(+b.getAttribute('data-i'),1);save(Q);draw()});
draw()})();</script>"""


# --------------------------------------------- 승인 대기 키워드

def _pending_link(data) -> str:
    p = data["pending"]
    n_c, n_d = len(p["candidates"]), len(p["discovered"])
    if not n_c and not n_d:
        return ""
    return ('<section class="sec"><h2>승인 대기 키워드</h2>'
            '<p class="lede">그룹 후보 %d개, 신규 발견 %d개가 승인을 기다린다. '
            '<a href="keywords.html">키워드 대시보드</a>에서 보고 승인한다.</p></section>'
            % (n_c, n_d))


def _mention_counts(data, terms) -> dict:
    """키워드마다 리포트 구간(최근 24시간) 글 중 그 말이 든 글 수. 여론조사와 같은 기준이다
    (search_index 의 제목 + 본문 앞 150자). 뒤쪽에만 나오는 언급은 세지 못한다."""
    texts = [r[7] for r in data.get("search_index") or []]
    return {t: sum(1 for x in texts if t in x) for t in set(terms) if t}


def render_keywords(data, flags=None) -> str:
    """키워드 대시보드 (keywords.html). 분류 관리(대분류, 중분류), 키워드 수동 추가, 분류에 속하지 않은
    키워드(후보, 신규 발견 태그), 분류에 속한 키워드(집계 중)를 보인다. 목록은 최근 24시간 언급이 많은
    순이다. 속하지 않은 키워드는 골라서(또는 전체를) 한 번에 추가, 이동, 삭제한다. 버튼은 결정 API 로
    보낸다 (첫 접속 때 비밀번호 확인). 적용 전 결정은 페이지가 미리보기로 먼저 그린다.
    flags = {키워드: ["급등", "분탕 의심 (디시)"]} (keyword_flags)."""
    p = data["pending"]
    flags = flags or {}
    from common import KEYWORDS_PATH, load_json
    kwdata = load_json(KEYWORDS_PATH, "keywords.json")
    raw = kwdata["groups"]
    top_ids = {g["id"] for g in raw if not g.get("parent")}
    tops = [g for g in raw if not g.get("parent") or g["parent"] not in top_ids]
    kids = {}
    for g in raw:
        if g.get("parent") in top_ids:
            kids.setdefault(g["parent"], []).append(g)
    lab = {g["id"]: str(g.get("label") or g["id"]) for g in raw}
    path = {}
    order = []                                   # (그룹, 층) 대분류 뒤에 중분류
    for t in tops:
        path[t["id"]] = lab[t["id"]]
        order.append((t, 1))
        for c in kids.get(t["id"], []):
            path[c["id"]] = "%s › %s" % (lab[t["id"]], lab[c["id"]])
            order.append((c, 2))
    cnt = _mention_counts(data, [c["term"] for c in p["candidates"]]
                          + [d.get("term") for d in p["discovered"]]
                          + [t for g in raw for t in (g.get("terms") or [])])

    def ftags(term):
        """급등, 분탕 의심 태그. 급등 표현과 키워드가 서로 포함하면 같은 말로 본다."""
        out = []
        term = term or ""
        for f, names in flags.items():
            if f == term or (len(f) >= 2 and len(term) >= 2 and (f in term or term in f)):
                out += [n for n in names if n not in out]
        return "".join(
            ' <span class="%s" title="%s">%s</span>' % (
                "spiketag" if n == "급등" else "trolltag",
                "리포트 종합 요약에서 급등으로 잡힌 키워드" if n == "급등"
                else "리포트 종합 요약에서 분탕 의심으로 잡힌 키워드", _esc(n)) for n in out)

    def options(selected=None):
        return "".join('<option value="%s"%s>%s</option>' % (
            _esc(g["id"]), " selected" if g["id"] == selected else "", _esc(path[g["id"]]))
            for g, _ in order)

    def acts(term, group=None):
        cur = ' data-cur="%s"' % _esc(group) if group else ""
        t = _esc(term)
        return ('<td class="acts"><select class="grp"%s aria-label="%s 분류">%s</select>'
                '<button type="button" class="cp" data-act="add" data-term="%s">추가</button>'
                '<button type="button" class="cp" data-act="move" data-term="%s">이동</button>'
                '<button type="button" class="cp del" data-act="delete" data-term="%s">삭제</button>'
                '<span class="rs" aria-live="polite"></span></td>' % (cur, t, options(group), t, t, t))

    def by_count(terms):
        return sorted(terms, key=lambda t: (-cnt.get(t, 0), t))

    # ---- 분류에 속하지 않은 키워드: 후보(어느 분류에 넣자고 올라온 것)와 신규 발견(분류 제안 없음)
    disc_info = {d.get("term"): d for d in p["discovered"] if d.get("term")}
    loose = [{"term": c["term"], "kind": "cand", "group": c["group"]} for c in p["candidates"]]
    loose += [{"term": t, "kind": "disc", "group": None} for t in disc_info]
    loose.sort(key=lambda r: (-cnt.get(r["term"], 0), r["term"]))
    n_cand = sum(1 for r in loose if r["kind"] == "cand")

    def loose_row(r):
        t, d = r["term"], disc_info.get(r["term"]) or {}
        tag = ('<span class="ktag cand" title="학습 루프가 이 분류에 넣자고 올린 키워드">후보</span>'
               '<span class="aux"> %s</span>' % _esc(path.get(r["group"], r["group"]))
               if r["kind"] == "cand" else
               '<span class="ktag disc" title="어느 분류에도 없는 새 주제어">신규발견</span>')
        return ('<tr data-term="%s" data-kind="%s"><td class="ck"><input type="checkbox" class="lpick" '
                'value="%s" aria-label="%s 고르기"></td><th scope="row">%s%s</th><td>%s</td>'
                '<td class="tnum">%d</td><td class="tnum aux">%s</td><td class="tnum %s">%s</td>'
                '<td class="tnum aux">%s</td>%s</tr>' % (
                    _esc(t), r["kind"], _esc(t), _esc(t), _esc(t), ftags(t), tag, cnt.get(t, 0),
                    d.get("n", "") if d else "", _sign_class(d.get("avg_sentiment")),
                    _num(d.get("avg_sentiment"), 2, plus=True) if d else "",
                    _esc((d.get("first_seen") or "")[:16]), acts(t, r["group"])))

    loose_sec = (
        '<section class="sec" id="loose"><h2>분류에 속하지 않은 키워드 <span class="aux tnum">%d개 '
        '(후보 %d, 신규발견 %d)</span></h2>'
        '<p class="lede">아직 집계에 들어가지 않은 키워드다. <b>후보</b>는 학습 루프가 특정 분류에 넣자고 올린 '
        '것이고(옆에 그 분류), <b>신규발견</b>은 어느 분류에도 맞지 않아 제안할 분류가 없는 새 주제어다. '
        '언급이 많은 순. 줄마다 분류를 골라 <b>추가</b>(집계로), <b>이동</b>(그 분류 후보로), '
        '<b>삭제</b>(거절)한다. 네모 칸으로 여러 개를, <b>전체 선택</b>으로 보이는 것 모두를 골라 한 번에 '
        '처리한다. 학습은 학습 루프가 그 주제어를 뽑은 누적 횟수다.</p>'
        '<div class="bulk" id="bulk"><label><input type="checkbox" class="lall"> 전체 선택</label>'
        '<select class="lfilter" aria-label="보기"><option value="">모두 보기</option>'
        '<option value="cand">후보만</option><option value="disc">신규발견만</option></select>'
        '<span class="mv-n tnum">선택 0개</span>'
        '<select class="bto" aria-label="고른 키워드를 넣을 분류">%s</select>'
        '<button type="button" class="cp" data-act="bulk" data-op="add">선택 추가</button>'
        '<button type="button" class="cp" data-act="bulk" data-op="move">선택 후보로 이동</button>'
        '<button type="button" class="cp del" data-act="bulk" data-op="delete">선택 삭제</button>'
        '<span class="rs" aria-live="polite"></span></div>'
        '<div class="ktw"><table class="kt"><thead><tr><th class="ck"></th><th>키워드</th><th>구분</th>'
        '<th>언급</th><th>학습</th><th>평균감성</th><th>처음 발견</th><th>작업</th></tr></thead>'
        '<tbody>%s</tbody></table></div></section>') % (
        len(loose), n_cand, len(loose) - n_cand, options(),
        "".join(loose_row(r) for r in loose) or '<tr><td colspan="8" class="empty">없음</td></tr>')

    # ---- 수동 추가
    manual = ('<section class="sec" id="manual"><h2>키워드 수동 추가</h2>'
              '<p class="lede">학습 루프가 올리지 않은 키워드도 직접 넣는다. 고른 분류의 집계 키워드가 된다. '
              '쉼표로 여러 개를 한 번에 넣는다. 이미 다른 분류에서 집계 중인 키워드는 적용 때 거절된다 '
              '(그때는 아래 <b>선택한 키워드 옮기기</b>를 쓴다).</p>'
              '<p class="gadd"><input class="mterm" type="text" maxlength="200" placeholder="키워드 (쉼표로 여러 개)" '
              'aria-label="추가할 키워드"><select class="mto" aria-label="넣을 분류">%s</select>'
              '<button type="button" class="cp" data-act="manual">수동 추가</button>'
              '<span class="rs" aria-live="polite"></span></p></section>') % options()

    # ---- 분류에 속한 키워드 (집계 중): 대분류마다 묶음, 그 안에 기타와 중분류. 골라서 옮긴다
    def term_chips(g):
        return '<p class="chips" data-gid="%s">%s</p>' % (_esc(g["id"]), " ".join(
            '<span class="rm-t" data-term="%s"><label><input type="checkbox" class="pick" value="%s" '
            'data-from="%s"> %s <span class="aux tnum">%d</span></label>%s '
            '<button type="button" class="cp del" data-act="remove" data-term="%s">제거</button>'
            '<span class="rs" aria-live="polite"></span></span>'
            % (_esc(t), _esc(t), _esc(g["id"]), _esc(t), cnt.get(t, 0), ftags(t), _esc(t))
            for t in by_count(g.get("terms") or [])) or '<span class="aux none">없음</span>')

    blocks = []
    for t in tops:
        ch = kids.get(t["id"], [])
        total = len({x for g in [t] + ch for x in (g.get("terms") or [])})
        default = ch[0]["id"] if ch else t["id"]
        parts = []
        if ch:
            parts.append('<div class="sub-blk"><h4>기타 <span class="aux tnum">%d개</span> '
                         '<span class="aux">아직 중분류에 넣지 않은 키워드</span></h4>%s</div>'
                         % (len(t.get("terms") or []), term_chips(t)))
            parts += ['<div class="sub-blk"><h4><span class="sub-mark" aria-hidden="true">└</span>%s '
                      '<span class="aux tnum">%d개</span></h4>%s</div>'
                      % (_esc(lab[c["id"]]), len(c.get("terms") or []), term_chips(c)) for c in ch]
        else:
            parts.append(term_chips(t))
        blocks.append(
            '<div class="kg cat-block" data-top="%s"><h3>%s <span class="aux tnum">%d개</span></h3>'
            '<p class="mv"><span class="mv-n tnum">선택 0개</span> '
            '<select class="mvto" aria-label="%s 에서 고른 키워드를 옮길 분류">%s</select>'
            '<button type="button" class="cp" data-act="terms_move">선택한 키워드 옮기기</button>'
            '<span class="rs" aria-live="polite"></span></p>%s<div class="pv-subs"></div></div>' % (
                _esc(t["id"]), _esc(lab[t["id"]]), total, _esc(lab[t["id"]]), options(default),
                "".join(parts)))
    inside = ('<section class="sec" id="inside"><h2>분류에 속한 키워드 (집계 중)</h2>'
              '<p class="lede">지표에 쓰이는 키워드다. 언급이 많은 순. 키워드를 골라 <b>선택한 키워드 옮기기</b>로 '
              '다른 분류(중분류)로 한 번에 옮긴다. 옮겨도 집계에서 빠지지 않는다. <b>제거</b>는 집계에서 뺀다.</p>'
              '%s<div id="pv-groups"></div></section>') % "".join(blocks)

    # ---- 분류 관리
    ncand = {}
    for c in p["candidates"]:
        ncand[c["group"]] = ncand.get(c["group"], 0) + 1
    labels_by_level = {"": [lab[t["id"]] for t in tops]}
    for t in tops:
        labels_by_level[t["id"]] = [lab[c["id"]] for c in kids.get(t["id"], [])]

    def grow(g, level):
        gid, lbl = g["id"], lab[g["id"]]
        nk = len(kids.get(gid, [])) if level == 1 else 0
        own = len(g.get("terms") or [])
        name = ('<span class="sub-mark" aria-hidden="true">└</span>%s' % _esc(lbl)) if level == 2 else _esc(lbl)
        cur_par = g.get("parent") or ""
        loc = '<option value=""%s>대분류로</option>' % (" selected" if not cur_par else "") + "".join(
            '<option value="%s"%s>%s 아래</option>' % (
                _esc(t["id"]), " selected" if t["id"] == cur_par else "", _esc(lab[t["id"]]))
            for t in tops if t["id"] != gid)
        return ('<tr data-gid="%s"%s><th scope="row">%s</th><td class="tnum">%d</td><td class="tnum">%d</td>'
                '<td class="acts"><select class="gloc" aria-label="%s 위치">%s</select>'
                '<button type="button" class="cp" data-act="group_reparent" data-group="%s" data-label="%s" '
                'data-parent="%s" data-kids="%d">위치 바꾸기</button> '
                '<input class="gname" type="text" maxlength="20" value="%s" aria-label="%s 새 이름">'
                '<button type="button" class="cp" data-act="group_rename" data-group="%s" data-label="%s" '
                'data-parent="%s">이름 바꾸기</button>'
                '<button type="button" class="cp del" data-act="group_delete" data-group="%s" data-label="%s" '
                'data-parent="%s" data-parent-label="%s" data-n="%d" data-kids="%d">분류 삭제</button>'
                '<span class="rs" aria-live="polite"></span></td></tr>' % (
                    _esc(gid), ' class="cat-sub"' if level == 2 else "", name, own, ncand.get(gid, 0),
                    _esc(lbl), loc, _esc(gid), _esc(lbl), _esc(cur_par), nk,
                    _esc(lbl), _esc(lbl), _esc(gid), _esc(lbl), _esc(g.get("parent") or ""),
                    _esc(gid), _esc(lbl), _esc(g.get("parent") or ""),
                    _esc(lab.get(g.get("parent"), "")), own, nk))

    par_opts = '<option value="">대분류로 추가</option>' + "".join(
        '<option value="%s">%s 아래 중분류로</option>' % (_esc(t["id"]), _esc(lab[t["id"]])) for t in tops)
    gmanage = (
        '<section class="sec" id="groups" data-labels="%s" data-paths="%s" data-tops="%s"><h2>분류 관리 '
        '<span class="aux tnum">대분류 %d개, 중분류 %d개</span></h2>'
        '<p class="lede">대분류와 그 아래 중분류를 추가하고, 이름을 바꾸거나 지운다. 이름을 바꿔도 분류 안 키워드와 '
        '지표는 이어진다. 중분류를 지우면 그 키워드와 후보는 대분류로 돌아가 기타가 된다(집계는 이어진다). '
        '대분류를 지우면 그 집계 키워드는 집계에서 빠지고, 키워드와 후보는 신규 발견으로 돌아간다. 중분류가 있는 '
        '대분류는 중분류를 먼저 지운다. <b>위치 바꾸기</b>로 대분류를 다른 대분류 아래 중분류로 옮기거나, '
        '중분류를 대분류로 올린다. 옮긴 분류의 키워드와 지표는 그대로 이어지고 상위 대분류 합산만 바뀐다. '
        '적용은 매시 7분 정시 실행 때다. 새로 추가한 분류는 적용 전에도 <b>미리보기</b>로 목록과 분류 선택 칸에 '
        '나타나서, 키워드를 미리 넣어 둘 수 있다.</p>'
        '<p class="gadd"><select class="gpar" aria-label="추가할 위치">%s</select>'
        '<input class="gname" type="text" maxlength="20" placeholder="새 분류 이름 (20자까지)" '
        'aria-label="새 분류 이름"><button type="button" class="cp" data-act="group_add">분류 추가</button>'
        '<span class="rs" aria-live="polite"></span></p>'
        '<div class="ktw"><table class="kt"><thead><tr><th>분류</th><th>집계</th><th>후보</th><th>작업</th></tr>'
        '</thead><tbody>%s</tbody></table></div></section>') % (
        _esc(json.dumps(labels_by_level, ensure_ascii=False)),
        _esc(json.dumps(path, ensure_ascii=False)),
        _esc(json.dumps([t["id"] for t in tops])), len(tops),
        sum(len(v) for v in kids.values()), par_opts, "".join(grow(g, lv) for g, lv in order))

    preview = ('<section class="sec pvsec" id="pv"><h2>적용 예정 <span class="aux tnum" id="pv-n"></span></h2>'
               '<p class="lede">접수됐지만 아직 정시 실행(매시 7분)에서 적용되지 않은 결정이다. 아래 목록에도 '
               '<span class="pv">미리보기</span> 표시로 먼저 그려 둔다. 적용되면 그 뒤 게시에서 실제 목록으로 '
               '바뀐다.</p><ol class="pvlist" id="pv-list"><li class="aux">비밀번호를 확인하면 적용 예정 '
               '결정을 불러온다.</li></ol></section>')

    howto = ('분류를 고르고 <b>추가</b>(분류 terms 로 승인), <b>이동</b>(그 분류 후보로 옮김), '
             '<b>삭제</b>(거절 목록에 넣어 다시 안 올라옴)를 누르면 결정이 서버에 접수된다. '
             '접수된 결정은 매시 7분 정시 실행 때 적용되고, 그 전에는 이 페이지에 미리보기로 보인다. '
             '승인 전에는 지표에 들어가지 않는다. 언급은 최근 24시간 글 중 제목과 본문 앞부분에 '
             '그 말이 든 글 수다. <span class="spiketag">급등</span> <span class="trolltag">분탕 의심</span> '
             '태그는 리포트 종합 요약과 같은 기준이다.')
    gate = ('<section class="gate" id="gate" aria-label="비밀번호 확인">'
            '<form id="gate-f" autocomplete="off"><label for="gate-pw">결정 전송 비밀번호</label> '
            '<input id="gate-pw" type="password" autocomplete="current-password" required> '
            '<button type="submit" class="cp">확인</button></form>'
            '<p id="gate-ok" hidden>비밀번호 확인됨. 브라우저를 닫을 때까지 유지된다. '
            '<button type="button" class="cp" id="gate-out">잠금</button></p>'
            '<p id="gate-msg" class="hint">비밀번호 확인 상태를 묻는 중이다.</p></section>')
    return "".join([
        "<!DOCTYPE html>",
        '<html lang="ko"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>키워드 대시보드</title>",
        "<style>%s%s%s</style>" % (_font_face(), CSS, KW_CSS),
        '</head><body class="locked"><main class="wrap kwpage">',
        '<p class="aux"><a href="index.html">← 여론 리포트</a></p>',
        '<h1>키워드 대시보드</h1>',
        '<p class="lede">학습 루프가 올린 승인 대기 키워드와 분류다. 생성 %s. %s</p>' % (
            _esc(data.get("generated_at") or ""), howto),
        gate, preview, gmanage, manual, loose_sec, inside,
        "</main>",
        '<div id="kwstat" class="kwstat" role="status" aria-live="polite" hidden></div>',
        _decision_script(), "</body></html>"])


KW_CSS = (
    "[hidden]{display:none !important;}"
    ".kwpage{padding-bottom:72px;}"
    ".kg{margin:0 0 16px;}.kg h3{margin:0 0 6px;}"
    ".ktw{overflow-x:auto;-webkit-overflow-scrolling:touch;}"   # 메인 리포트의 .tw 와 달리 좁은 화면에서도 보인다
    ".grp{margin-right:6px;}.acts{white-space:nowrap;}.acts .cp{margin-left:3px;}"
    ".cp.del:hover,.cp.del:focus-visible{border-color:var(--neg,#d55);}"
    ".rs{margin-left:6px;font-size:12px;color:var(--fg2);}"
    ".sent .rs{color:var(--fg);font-weight:600;}.sent .cp{opacity:.4;}"
    ".rm-t{display:inline-block;margin:0 6px 6px 0;}"
    ".sub-blk{margin:6px 0 10px 10px;padding-left:10px;border-left:2px solid var(--seam);}"
    ".sub-blk h4{margin:0 0 4px;font-size:13px;}"
    ".mv{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:4px 0 8px;}"
    ".mv select{max-width:16em;}.mv-n{font-size:12px;color:var(--fg2);min-width:4.5em;}"
    ".rm-t label{cursor:pointer;}.pick{margin:0 2px 0 0;vertical-align:-2px;}"
    ".rm-t.sent{opacity:.55;}"
    "tr.cat-sub>th{padding-left:16px;font-weight:500;color:var(--fg2);}"
    ".sub-mark{margin-right:4px;color:var(--fg3);font-weight:400;}"
    ".gname{font:inherit;padding:4px 7px;width:11em;margin-right:4px;}"
    ".gadd{display:flex;flex-wrap:wrap;gap:6px;align-items:center;}"
    ".gate{margin:14px 0 18px;padding:12px 14px;border:1px solid var(--seam);background:var(--panel);}"
    ".gate form{display:flex;flex-wrap:wrap;gap:6px 8px;align-items:center;margin:0;}"
    ".gate input{font:inherit;padding:5px 8px;min-width:12em;}"
    ".gate p{margin:6px 0 0;}"
    ".locked button.cp[data-act]{opacity:.45;}"
    ".kwstat{position:fixed;left:0;right:0;bottom:0;z-index:20;padding:11px 16px;"
    "background:var(--panel);border-top:2px solid var(--seam);color:var(--fg);font-size:14px;}"
    ".kwstat.ok{border-top-color:var(--pos,#3a8);}.kwstat.err{border-top-color:var(--neg,#d55);}"
    ".bulk{display:flex;flex-wrap:wrap;gap:6px 8px;align-items:center;margin:6px 0 8px;}"
    ".bulk select{max-width:16em;}.bulk label{cursor:pointer;}"
    "td.ck,th.ck{width:1.6em;text-align:center;padding-left:2px;padding-right:2px;}"
    "#loose tr.sent{opacity:.55;}"
    ".ktag{display:inline-block;font-size:10.5px;font-weight:700;padding:0 5px;border-radius:3px;"
    "line-height:1.6;white-space:nowrap;border:1px solid var(--seam-s);}"
    ".ktag.cand{color:var(--pos-t);border-color:var(--pos-m);}.ktag.disc{color:var(--gain);border-color:var(--gain);}"
    ".pv{display:inline-block;margin-left:4px;font-size:10.5px;font-weight:600;padding:0 5px;border-radius:3px;"
    "line-height:1.6;white-space:nowrap;border:1px dashed var(--gain);color:var(--gain);}"
    ".rm-t.pvw{border:1px dashed var(--gain);border-radius:3px;padding:0 4px;}"
    "tr.pvrow>th{color:var(--gain);}.pvblk{border-left-style:dashed;}"
    ".pvlist{margin:6px 0 0;padding-left:1.4em;font-size:13px;}.pvlist li{margin:2px 0;overflow-wrap:anywhere;}"
    ".mterm{font:inherit;padding:4px 7px;width:16em;max-width:100%;}"
)

# 결정 버튼 스크립트. 조용히 끝나는 경로가 없다: 모든 갈래가 아래 상태줄(kwstat)에 문구를 낸다.
# 앱 안 브라우저도 돌도록 화살표 함수와 Element.closest 를 쓰지 않는다.
DECISION_JS = r"""
(function(){
var stat=document.getElementById('kwstat'),gate=document.getElementById('gate'),
gf=document.getElementById('gate-f'),pw=document.getElementById('gate-pw'),
ok=document.getElementById('gate-ok'),gm=document.getElementById('gate-msg'),
out=document.getElementById('gate-out'),unlocked=false,busy=false,
NAMES={add:'추가',move:'이동','delete':'삭제',remove:'제거',
group_add:'추가',group_rename:'이름 바꾸기',group_delete:'삭제',terms_move:'옮기기',group_reparent:'위치 바꾸기',
bulk:'일괄 처리',manual:'수동 추가',terms_bulk:'일괄 처리'},
BULK={add:'추가',move:'후보로 이동','delete':'삭제'},
GL=(function(){var el=document.getElementById('groups');try{return JSON.parse(el.getAttribute('data-labels'))||{};}catch(x){return {};}})();
GP=(function(){var el=document.getElementById('groups');try{return JSON.parse(el.getAttribute('data-paths'))||{};}catch(x){return {};}})(),
PENDING=[],PVN={};
function gpath(id){return GP[id]||PVN[id]||id||'';}
function each(sel,fn){var a=document.querySelectorAll(sel);for(var i=0;i<a.length;i++)fn(a[i]);}
function byAttr(sel,attr,v){var a=document.querySelectorAll(sel),r=[];for(var i=0;i<a.length;i++)if(a[i].getAttribute(attr)===v)r.push(a[i]);return r;}
function pvSpan(txt){var s=document.createElement('span');s.className='pv pvx';s.textContent='미리보기: '+txt;return s;}
function markRow(term,txt){var rs=byAttr('#loose tr[data-term]','data-term',term);for(var i=0;i<rs.length;i++){var th=rs[i].querySelector('th');if(th)th.appendChild(pvSpan(txt));}}
function markChip(term,txt){var cs=byAttr('#inside .rm-t[data-term]','data-term',term);for(var i=0;i<cs.length;i++)cs[i].appendChild(pvSpan(txt));}
function markGroup(gid,txt){var rs=byAttr('#groups tr[data-gid]','data-gid',gid);for(var i=0;i<rs.length;i++){var th=rs[i].querySelector('th');if(th)th.appendChild(pvSpan(txt));}}
function addChip(gid,term,txt){var c=byAttr('#inside .chips[data-gid]','data-gid',gid)[0];if(!c)return;
var none=c.querySelector('.none');if(none)none.style.display='none';
var sp=document.createElement('span');sp.className='rm-t pvw pvx';sp.appendChild(document.createTextNode(term+' '));sp.appendChild(pvSpan(txt));c.appendChild(sp);}
function addOpt(id,label,isTop){each('select.grp,select.mvto,select.bto,select.mto',function(s){var o=document.createElement('option');
o.value=id;o.textContent='(예정) '+label;o.setAttribute('data-pv','1');o.className='pvx';s.appendChild(o);});
if(isTop)each('select.gpar',function(s){var o=document.createElement('option');o.value=id;o.textContent='(예정) '+label+' 아래 중분류로';o.className='pvx';s.appendChild(o);});}
function pvGroup(d){var par=d.group||'',label=d.term,path=par?gpath(par)+' › '+label:label;PVN[d.new_id]=path;addOpt(d.new_id,path,!par);
(GL[par]=GL[par]||[]).push(label);
var tb=document.querySelector('#groups tbody'),tr=document.createElement('tr');tr.className='pvx pvrow'+(par?' cat-sub':'');tr.setAttribute('data-gid',d.new_id);
var th=document.createElement('th');th.scope='row';th.textContent=(par?'└ ':'')+label+' ';th.appendChild(pvSpan('추가 예정'));tr.appendChild(th);
tr.innerHTML+='<td class="tnum">0</td><td class="tnum">0</td><td class="aux">적용 뒤에 이름, 위치를 바꿀 수 있다</td>';
var after=par?byAttr('#groups tr[data-gid]','data-gid',par)[0]:null;
if(after){while(after.nextSibling&&/cat-sub/.test(after.nextSibling.className||''))after=after.nextSibling;tb.insertBefore(tr,after.nextSibling);}else tb.appendChild(tr);
var box=document.createElement('div');box.className=(par?'sub-blk':'kg')+' pvx pvblk';
var h=document.createElement(par?'h4':'h3');h.textContent=label+' ';h.appendChild(pvSpan('새 분류'));box.appendChild(h);
var ch=document.createElement('p');ch.className='chips';ch.setAttribute('data-gid',d.new_id);ch.innerHTML='<span class="aux none">아직 없음</span>';box.appendChild(ch);
var host=par&&byAttr('#inside .cat-block','data-top',par)[0]?byAttr('#inside .cat-block','data-top',par)[0].querySelector('.pv-subs'):null;
(host||document.getElementById('pv-groups')).appendChild(box);}
function desc(d){var k=d.kind,g=gpath(d.group);
if(k==='add')return '키워드 추가: "'+d.term+'" → '+g;
if(k==='move')return '후보 이동: "'+d.term+'" → '+g+' 후보';
if(k==='delete')return '키워드 삭제(거절): "'+d.term+'"';
if(k==='remove')return '집계에서 제거: "'+d.term+'"';
if(k==='terms_move')return '키워드 옮기기 '+(d.moves||[]).length+'개 → '+g+': '+(d.moves||[]).map(function(m){return m.term;}).join(', ');
if(k==='terms_bulk')return '일괄 '+(BULK[d.op]||d.op)+' '+(d.terms||[]).length+'개'+(d.op==='delete'?'':' → '+g)+': '+(d.terms||[]).join(', ');
if(k==='group_add')return (d.group?'중분류 추가: '+gpath(d.group)+' › ':'대분류 추가: ')+d.term;
if(k==='group_rename')return '분류 이름 바꾸기: '+g+' → '+d.term;
if(k==='group_delete')return '분류 삭제: '+g;
if(k==='group_reparent')return '분류 위치 바꾸기: '+g+' → '+(d.parent?gpath(d.parent)+' 아래':'대분류');
return k+' '+(d.term||'');}
function preview(){each('.pvx',function(el){if(el.parentNode)el.parentNode.removeChild(el);});
each('#inside .chips .none',function(el){el.style.display='';});PVN={};
for(var i=0;i<PENDING.length;i++){var d=PENDING[i];if(d.kind==='group_add'&&d.new_id)pvGroup(d);}
for(i=0;i<PENDING.length;i++){d=PENDING[i];var k=d.kind,g=gpath(d.group);
if(k==='add'){markRow(d.term,'추가 → '+g);addChip(d.group,d.term,'추가 예정');}
else if(k==='move')markRow(d.term,'후보 이동 → '+g);
else if(k==='delete')markRow(d.term,'삭제 예정');
else if(k==='remove')markChip(d.term,'제거 예정');
else if(k==='terms_move'){for(var j=0;j<(d.moves||[]).length;j++){markChip(d.moves[j].term,'→ '+g);addChip(d.group,d.moves[j].term,'옮김 예정');}}
else if(k==='terms_bulk'){for(j=0;j<(d.terms||[]).length;j++){var t=d.terms[j];
if(d.op==='add'){markRow(t,'추가 → '+g);addChip(d.group,t,'추가 예정');}else if(d.op==='move')markRow(t,'후보 이동 → '+g);else markRow(t,'삭제 예정');}}
else if(k==='group_rename')markGroup(d.group,'이름 → '+d.term);
else if(k==='group_delete')markGroup(d.group,'삭제 예정');
else if(k==='group_reparent')markGroup(d.group,'위치 → '+(d.parent?gpath(d.parent)+' 아래':'대분류'));}
var L=document.getElementById('pv-list'),N=document.getElementById('pv-n');N.textContent=PENDING.length+'건';
L.innerHTML='';if(!PENDING.length){L.innerHTML='<li class="aux">적용을 기다리는 결정이 없다.</li>';return;}
for(i=0;i<PENDING.length;i++){var li=document.createElement('li');li.textContent=desc(PENDING[i]);
var at=document.createElement('span');at.className='aux tnum';var dt=new Date(PENDING[i].at);
at.textContent='  접수 '+(isNaN(dt)?'':(dt.getMonth()+1)+'/'+dt.getDate()+' '+('0'+dt.getHours()).slice(-2)+':'+('0'+dt.getMinutes()).slice(-2));li.appendChild(at);L.appendChild(li);}}
function loadPending(){var L=document.getElementById('pv-list');
api('GET','/api/decisions/pending').then(function(r){if(!r.ok)throw new Error('상태 '+r.status);return r.json();})
.then(function(j){PENDING=(j&&j.decisions)||[];preview();})
.then(null,function(x){L.innerHTML='';var li=document.createElement('li');li.className='aux';li.textContent='적용 예정 결정을 불러오지 못했다: '+x.message;L.appendChild(li);});}
function lrows(){var a=document.querySelectorAll('#loose input.lpick'),r=[];for(var i=0;i<a.length;i++)r.push(a[i]);return r;}
function lvisible(c){var tr=up(c,'tr');return tr&&tr.style.display!=='none';}
function lpicked(){return lrows().filter(function(c){return c.checked&&!c.disabled&&lvisible(c);});}
function lrecount(){var el=document.querySelector('#bulk .mv-n');if(el)el.textContent='선택 '+lpicked().length+'개';}
function norm(v){return (v||'').replace(/\s+/g,' ').replace(/^ | $/g,'');}
function taken(v,except,par){var L=GL[par||'']||[],k=v.toLowerCase();
for(var i=0;i<L.length;i++){if(L[i].toLowerCase()===k&&L[i]!==except)return true;}return false;}
function say(msg,kind){stat.hidden=false;stat.textContent=msg;stat.className='kwstat'+(kind?' '+kind:'');}
function lock(open,msg){unlocked=open;gf.hidden=open;ok.hidden=!open;gm.textContent=msg||'';
document.body.className=open?'':'locked';}
function up(el,sel){while(el&&el.nodeType===1){var m=el.matches||el.webkitMatchesSelector||el.msMatchesSelector;
if(m&&m.call(el,sel))return el;el=el.parentNode;}return null;}
function toGate(){if(gate.scrollIntoView)gate.scrollIntoView();if(pw&&!pw.hidden)pw.focus();}
function setBtns(cell,dis){var bs=cell.querySelectorAll('button.cp,select.grp,select.gpar,select.gloc,select.mvto,input.gname');
for(var i=0;i<bs.length;i++)bs[i].disabled=dis;}
function picked(block){var a=block.querySelectorAll('input.pick'),r=[];for(var i=0;i<a.length;i++)if(a[i].checked&&!a[i].disabled)r.push(a[i]);return r;}
function recount(block){var n=picked(block).length,el=block.querySelector('.mv-n');if(el)el.textContent='선택 '+n+'개';}
window.addEventListener('error',function(ev){say('스크립트 오류: '+ev.message+'. 새로고침 뒤에도 같으면 알려 주세요.','err');});
if(!window.fetch){lock(false,'이 브라우저는 결정 전송을 지원하지 않는다.');
say('이 브라우저는 결정 전송을 지원하지 않는다. 휴대폰 기본 브라우저(Chrome, Safari)로 연다.','err');return;}
function api(method,path,body){var o={method:method,credentials:'same-origin',headers:{}};
if(body){o.headers['Content-Type']='application/json';o.body=JSON.stringify(body);}return fetch(path,o);}
api('GET','/api/decisions/session').then(function(r){
if(r.ok){lock(true,'');say('비밀번호 확인됨. 버튼을 눌러 결정을 보낼 수 있다.','ok');loadPending();}
else if(r.status===401){lock(false,'버튼을 쓰려면 먼저 비밀번호를 확인한다.');}
else{lock(false,'서버 확인 실패 (상태 '+r.status+').');say('서버 확인 실패 (상태 '+r.status+'). 잠시 뒤 새로고침한다.','err');}
}).catch(function(x){lock(false,'서버에 닿지 못했다.');say('서버에 닿지 못했다: '+x.message+'. 연결을 확인하고 새로고침한다.','err');});
gf.addEventListener('submit',function(e){e.preventDefault();var v=pw.value;
if(!v){say('비밀번호를 입력한다.','err');pw.focus();return;}
say('비밀번호 확인 중이다.','');
api('POST','/api/decisions/session',{password:v}).then(function(r){pw.value='';
if(r.ok){lock(true,'');say('비밀번호 확인됨. 브라우저를 닫을 때까지 유지된다.','ok');loadPending();}
else if(r.status===401){say('비밀번호가 틀렸다. 다시 입력한다.','err');pw.focus();}
else{say('비밀번호 확인 실패: 서버 오류 '+r.status,'err');}
}).catch(function(x){say('비밀번호 확인 실패: 네트워크 오류 '+x.message,'err');});});
out.addEventListener('click',function(){api('DELETE','/api/decisions/session').then(function(r){
if(r.ok){lock(false,'잠갔다. 다시 쓰려면 비밀번호를 확인한다.');say('잠갔다.','ok');}
else{say('잠금 실패: 서버 오류 '+r.status,'err');}}).catch(function(x){say('잠금 실패: 네트워크 오류 '+x.message,'err');});});
document.addEventListener('change',function(e){var c=up(e.target,'input.pick');if(c){var bl=up(c,'.cat-block');if(bl)recount(bl);}
if(up(e.target,'input.lpick'))lrecount();
if(up(e.target,'input.lall')){var on=e.target.checked;lrows().forEach(function(x){if(!x.disabled&&lvisible(x))x.checked=on;});lrecount();}
if(up(e.target,'select.lfilter')){var v=e.target.value;each('#loose tr[data-kind]',function(tr){var show=!v||tr.getAttribute('data-kind')===v;
tr.style.display=show?'':'none';if(!show){var x=tr.querySelector('input.lpick');if(x)x.checked=false;}});
var all=document.querySelector('#bulk input.lall');if(all)all.checked=false;lrecount();}});
document.addEventListener('click',function(e){try{
var b=up(e.target,'button.cp');if(!b||!b.getAttribute('data-act'))return;
var act=b.getAttribute('data-act'),t=b.getAttribute('data-term'),cell=b.parentNode,
s=cell.querySelector('.grp'),g=s?s.value:'',rs=cell.querySelector('.rs'),body=null;
if(!unlocked){say('먼저 페이지 위에서 비밀번호를 확인한다.','err');toGate();return;}
var cur=b.getAttribute('data-label')||'',par=b.getAttribute('data-parent')||'',what='"'+t+'" ',moved=[];
if(act==='terms_move'){var bl=up(b,'.cat-block'),to=cell.querySelector('select.mvto'),ps=picked(bl);
g=to.value;var toTxt=to.options[to.selectedIndex].text;
if(!ps.length){say('옮길 키워드를 먼저 고른다 (키워드 앞 네모 칸).','err');return;}
for(var i=0;i<ps.length;i++){if(ps[i].getAttribute('data-from')!==g)moved.push(ps[i]);}
if(!moved.length){say('고른 키워드가 모두 이미 "'+toTxt+'" 에 있다. 옮길 분류를 다시 고른다.','err');to.focus();return;}
var mv=[];for(i=0;i<moved.length;i++)mv.push({term:moved[i].value,from:moved[i].getAttribute('data-from')});
body={kind:act,moves:mv,group:g};t=mv.length+'개 키워드';
what='키워드 '+mv.length+'개를 "'+toTxt+'" 로 '+(ps.length>moved.length?'(이미 그 분류인 '+(ps.length-moved.length)+'개 빼고) ':'');}
else if(act==='bulk'){var op=b.getAttribute('data-op'),lp=lpicked(),bt=cell.querySelector('select.bto');
if(!lp.length){say('처리할 키워드를 먼저 고른다 (키워드 앞 네모 칸, 또는 전체 선택).','err');return;}
g=op==='delete'?'':bt.value;
if(op==='delete'&&b.getAttribute('data-armed')!=='1'){b.setAttribute('data-armed','1');b.textContent='한 번 더 눌러 삭제';
say('고른 키워드 '+lp.length+'개를 거절하려면 8초 안에 한 번 더 누른다. 거절한 키워드는 다시 올라오지 않는다.','err');
setTimeout(function(){if(b.getAttribute('data-armed')==='1'){b.removeAttribute('data-armed');b.textContent='선택 삭제';}},8000);return;}
b.removeAttribute('data-armed');if(op==='delete')b.textContent='선택 삭제';
moved=lp;var ts=lp.map(function(x){return x.value;}).filter(function(v,i,a){return a.indexOf(v)===i;});
body={kind:'terms_bulk',op:op,terms:ts,group:g};t=ts.length+'개 키워드';
what='키워드 '+ts.length+'개 '+(op==='delete'?'':'"'+bt.options[bt.selectedIndex].text+'" 로 ')+BULK[op]+' ';}
else if(act==='manual'){var mi=cell.querySelector('input.mterm'),ms=cell.querySelector('select.mto'),
mt=(mi.value||'').split(',').map(norm).filter(function(v,i,a){return v&&a.indexOf(v)===i;});
if(!mt.length){say('추가할 키워드를 입력한다.','err');mi.focus();return;}
for(var q=0;q<mt.length;q++){if(mt[q].length>40){say('키워드는 40자까지다: "'+mt[q].slice(0,20)+'…"','err');mi.focus();return;}}
g=ms.value;body=mt.length===1?{kind:'add',term:mt[0],group:g}:{kind:'terms_bulk',op:'add',terms:mt,group:g};
t=mt.length===1?mt[0]:mt.length+'개 키워드';what=(mt.length===1?'"'+mt[0]+'" ':'키워드 '+mt.length+'개 ')+'"'+ms.options[ms.selectedIndex].text+'" 로 ';}
else if(act.indexOf('group_')===0){var inp=cell.querySelector('input.gname'),v=inp?norm(inp.value):'';g=b.getAttribute('data-group')||'';
if(act==='group_add'){var gp=cell.querySelector('select.gpar');par=gp?gp.value:'';g=par;}
if(act==='group_add'||act==='group_rename'){
if(!v){say('분류 이름을 입력한다.','err');inp.focus();return;}
if(v.length>20){say('분류 이름은 20자까지다. 지금 '+v.length+'자다.','err');inp.focus();return;}
if(par&&v==='기타'){say('중분류 이름으로 "기타" 는 쓸 수 없다. 아직 중분류에 넣지 않은 키워드 칸 이름이다.','err');inp.focus();return;}
if(act==='group_rename'&&v===cur){say('지금 이름과 같다. 새 이름을 입력한 뒤 누른다.','err');inp.focus();return;}
if(taken(v,act==='group_rename'?cur:null,par)){say('같은 '+(par?'대분류 안에':'대분류 목록에')+' "'+v+'" 이 이미 있다. 다른 이름을 쓴다.','err');inp.focus();return;}
t=v;what=act==='group_add'?(par?'중분류 "'+v+'" ':'대분류 "'+v+'" '):'분류 "'+cur+'" → "'+v+'" ';}
else if(act==='group_reparent'){var ls=cell.querySelector('select.gloc'),np=ls?ls.value:'',npTxt=ls?ls.options[ls.selectedIndex].text.replace(/ 아래$/,''):'',nk2=+(b.getAttribute('data-kids')||0);
if(np===par){say('지금 위치와 같다. 옮길 위치를 고른 뒤 누른다.','err');ls.focus();return;}
if(np&&nk2>0){say('"'+cur+'" 아래에 중분류 '+nk2+'개가 있어 다른 대분류 아래로 옮길 수 없다. 중분류를 먼저 옮기거나 지운다.','err');return;}
if(np&&!par&&(GL['']||[]).length<=1){say('마지막 남은 대분류는 중분류로 옮길 수 없다.','err');return;}
if(np&&cur==='기타'){say('중분류 이름으로 "기타" 는 쓸 수 없다. 이름을 먼저 바꾼다.','err');return;}
if(taken(cur,null,np)){say('옮길 위치에 같은 이름 "'+cur+'" 이 이미 있다. 이름을 먼저 바꾼다.','err');return;}
t=cur;body={kind:act,term:cur,group:g,parent:np};what='분류 "'+cur+'" 를 '+(np?'"'+npTxt+'" 아래 중분류로 ':'대분류로 ');}
else{var nk=+(b.getAttribute('data-kids')||0);
if(nk>0){say('대분류 "'+cur+'" 아래에 중분류 '+nk+'개가 있다. 중분류를 먼저 지운다.','err');return;}
if(b.getAttribute('data-armed')!=='1'){b.setAttribute('data-armed','1');b.textContent='한 번 더 눌러 삭제';
var n=b.getAttribute('data-n')||0;
say(par?'중분류 "'+cur+'" 을 지우려면 8초 안에 한 번 더 누른다. 키워드 '+n+'개와 후보는 대분류 "'+b.getAttribute('data-parent-label')+'" 의 기타로 돌아간다 (집계는 이어진다).'
:'대분류 "'+cur+'" 을 지우려면 8초 안에 한 번 더 누른다. 집계 키워드 '+n+'개가 집계에서 빠지고, 그 키워드와 후보는 신규 발견으로 돌아간다.','err');
setTimeout(function(){if(b.getAttribute('data-armed')==='1'){b.removeAttribute('data-armed');b.textContent='분류 삭제';
say('분류 "'+cur+'" 삭제를 보내지 않았다 (두 번째 누름이 없었다).','');}},8000);return;}
b.removeAttribute('data-armed');b.textContent='분류 삭제';t=cur;what='분류 "'+cur+'" ';}}
if(act==='move'&&s&&g===s.getAttribute('data-cur')){say('"'+t+'" 은 이미 이 분류 후보다. 옮길 분류를 고른 뒤 이동을 누른다.','err');s.focus();return;}
if(busy){say('앞 결정을 보내는 중이다. 끝난 뒤 다시 누른다.','err');return;}
busy=true;setBtns(cell,true);say(what+NAMES[act]+' 결정을 보내는 중이다.','');
api('POST','/api/decisions',body||{kind:act,term:t,group:g}).then(function(r){
if(r.status===201){r.clone().json().then(function(j){if(j&&j.decision){PENDING.push(j.decision);try{preview();}catch(x){say('미리보기 오류: '+x.message,'err');}}},function(){});
if(act==='bulk'){for(var j2=0;j2<moved.length;j2++){moved[j2].checked=false;moved[j2].disabled=true;var tr2=up(moved[j2],'tr');if(tr2)tr2.className+=' sent';}
setBtns(cell,false);lrecount();if(rs)rs.textContent='접수됨: '+moved.length+'개';
say('접수됨: '+what+'. 매시 7분 정시 실행 때 적용된다. 그 전까지는 미리보기로 보인다.','ok');return;}
if(act==='manual'){cell.querySelector('input.mterm').value='';setBtns(cell,false);if(rs)rs.textContent='접수됨: '+t;
say('접수됨: '+what+NAMES[act]+'. 매시 7분 정시 실행 때 적용된다. 그 전까지는 미리보기로 보인다.','ok');return;}
var gl=(s&&(act==='add'||act==='move'))?' → '+s.options[s.selectedIndex].text:'';
say('접수됨: '+(act.indexOf('group_')===0||act==='terms_move'?what:'"'+t+'" ')+NAMES[act]+gl+'. 매시 7분 정시 실행 때 적용되고, 그 뒤 게시에서 이 페이지가 바뀐다.','ok');
if(act==='terms_move'){for(var j=0;j<moved.length;j++){var sp=moved[j].parentNode.parentNode;moved[j].checked=false;moved[j].disabled=true;
sp.className+=' sent';var q=sp.querySelector('.rs');if(q)q.textContent='옮김 접수됨';}
setBtns(cell,false);if(rs)rs.textContent='접수됨: '+moved.length+'개';recount(up(b,'.cat-block'));return;}
if(act==='group_add'){(GL[par]=GL[par]||[]).push(t);cell.querySelector('input.gname').value='';setBtns(cell,false);
if(rs)rs.textContent='접수됨: '+t;return;}
if(act==='group_rename'){(GL[par]=GL[par]||[]).push(t);}
if(act==='group_reparent'){(GL[np]=GL[np]||[]).push(cur);}
if(rs)rs.textContent='접수됨 ('+NAMES[act]+')';cell.className+=' sent';return;}
setBtns(cell,false);
if(r.status===401){lock(false,'비밀번호 확인이 풀렸다. 다시 확인한다.');say('보내지 못했다: 비밀번호 확인이 풀렸다. 위에서 다시 확인한다.','err');toGate();return;}
return r.json().then(function(j){return j;},function(){return {};}).then(function(j){
say('보내지 못했다: 서버 '+r.status+(j&&j.error?' ('+j.error+')':''),'err');});
}).then(null,function(x){setBtns(cell,false);say('보내지 못했다: 네트워크 오류 '+x.message,'err');})
.then(function(){busy=false;});
}catch(x){busy=false;say('스크립트 오류: '+x.message,'err');}});
})();
"""


def _decision_script() -> str:
    return "<script>%s</script>" % DECISION_JS


PROMOTE_CMD = "python loa_opinion.py promote-keyword"
KW_CMDS = {"promote": PROMOTE_CMD + " %s --group %s",
           "move": "python loa_opinion.py move-keyword %s --group %s",
           "reject": "python loa_opinion.py reject-topic %s"}


def _arg(term: str) -> str:
    """셸 인자 하나로 — 공백이 있으면 따옴표."""
    return '"%s"' % term.replace('"', '') if (" " in term or not term) else term


def _copy_script() -> str:
    """승인 명령 복사. file:// 에서 clipboard API 가 막히면 execCommand 로, 그것도
    실패하면 명령을 화면에 띄워 직접 복사하게 한다."""
    return (
        "<script>document.addEventListener('click',function(e){"
        "var b=e.target.closest&&e.target.closest('.cp');if(!b)return;"
        "var c=b.getAttribute('data-cmd');"
        "if(!c){var s=b.parentNode.querySelector('.grp'),t=b.getAttribute('data-term'),"
        "f=" + json.dumps(KW_CMDS) + "[b.getAttribute('data-act')||'promote'];"
        "c=f.replace('%s',t).replace('%s',s?s.value:'');}"
        "var o=b.closest('section').querySelector('.cp-out');"
        "function done(ok){o.textContent=(ok?'복사됨: ':'복사 실패. 직접 복사: ')+c;}"
        "if(navigator.clipboard&&window.isSecureContext){"
        "navigator.clipboard.writeText(c).then(function(){done(true)},function(){done(false)});"
        "}else{var t=document.createElement('textarea');t.value=c;"
        "document.body.appendChild(t);t.select();var ok=false;"
        "try{ok=document.execCommand('copy')}catch(x){}t.remove();done(ok);}"
        "});</script>")


def _cloud_class(v) -> str:
    """클라우드는 단어마다 색이 붙으므로 ±0.10 이상만 색을 준다."""
    if v is None or abs(v) < 0.10:
        return "flat"
    return "pos" if v > 0 else "neg"


def _sum_news(data) -> str:
    """헤드라인과 근거, 가장 많이 쓰인 키워드의 대표 글."""
    sm = data.get("summary") or {}
    refs = sm.get("refs") or []
    ev = lambda ps: "".join(
        '<a class="ev" href="%s" target="_blank" rel="noopener" title="%s (추천 %d, 댓글 %d)">'
        '%s</a>%s' % (_esc(_post_url(p, data)), _esc(p["title"]), p["recommends"],
                      p["comments"], _esc(p["title"]), _del_tag(p, data)) for p in ps)
    reasons = "".join(
        "<li>%s%s</li>" % (_esc(r), '<span class="evs">근거 %s</span>' % ev(refs[i])
                           if i < len(refs) and refs[i] else "")
        for i, r in enumerate(sm.get("reasons") or []))
    src = ("최근 3시간 헤드라인. " if sm.get("slot") else "") + ("Haiku가 집계 수치로 작성" if sm.get("engine") == "llm"
           else "LLM 요약 실패. 규칙 기반 문장으로 대체")
    if sm.get("slot"):
        src += ". 헤드라인은 3시간마다 새로 쓴다 (이번: %s 칸)" % sm["slot"]
    lead = ""
    top = ((data.get("top_terms") or [{}])[0]).get("lead")
    if top:
        link = lambda tag, p: (
            '<li><span class="tag">%s</span><a href="%s" target="_blank" rel="noopener">%s</a>%s'
            '<span class="aux tnum">추천 %d, 댓글 %d</span></li>' % (
                tag, _esc(_post_url(p, data)), _esc(p["title"]), _del_tag(p, data),
                p["recommends"], p["comments"]))
        same = top["top_rec"]["uid"] == top["top_cmt"]["uid"]
        lead = ('<div class="lead"><h3>%s 가장 많이 쓰인 키워드 「%s」 %d건의 대표 글</h3>'
                '<ul>%s%s</ul></div>' % (
                    top["window"], _esc(top["term"]), top["count"],
                    link("추천, 댓글 최다" if same else "추천 최다", top["top_rec"]),
                    "" if same else link("댓글 최다", top["top_cmt"])))
    return ('<div class="sum-news"><p class="headline">%s</p>'
            '<ul class="reasons">%s</ul>%s<p class="hint">%s</p></div>' % (
                _esc(sm.get("headline") or "요약 없음"), reasons, lead, src))


def _sum_urgent(data) -> str:
    """임계(report.urgent_z)를 넘어 급등한 키워드가 있으면 긴급 표시."""
    items = _urgent_items(data)
    if not items:
        return ""
    return ('<p class="urgent"><b class="urgent-tag">긴급</b> 급등 키워드 %s</p>' % ", ".join(
        '<span class="term">%s</span>%s<span class="aux tnum"> z %s</span>' % (
            _esc(it["term"]), _site_tag(it), _num(it["z"], 1)) for it in items))


SUM_NOTE = ("<b>삭제됨</b>은 매시간 리포트를 만들 때 다시 열어 보니 지워진 글이다 (인벤만 확인된다. 디시는 "
            "접속 확인 화면 때문에 확인하지 못한다). <b>분탕 의심</b>은 커뮤니티별 최근 3시간 주도 지수의 "
            "1인 반복 작성도나 상위 5인 집중도가 0.5 이상일 때, 그 작성자들이 반복해서 올린 키워드다. 통계 "
            "신호이고 분탕을 증명하지 않는다. <b>전체</b> 열의 대표 글은 작성자 집중도 계수를 곱해 고른다. 구간에 "
            "n건을 쓴 작성자의 글은 반응 점수가 1/√n 배다 (4건 0.5배, 9건 0.33배). 글 수와 지수 같은 집계는 그대로다.")


def _src_of(p, d):
    return p.get("source") or d.get("source")


def _del_tag(p, d) -> str:
    """매시간 다시 확인해 지워진 글이면 '삭제됨' 표시."""
    return ('<span class="deltag" title="리포트를 만들 때 다시 열어 보니 지워진 글">삭제됨</span>'
            if (_src_of(p, d), p.get("uid")) in (d.get("_deleted") or ()) else "")


def _plink(p, d, extra="") -> str:
    return ('<li>%s<a href="%s" target="_blank" rel="noopener">%s</a>%s'
            '<span class="aux tnum">추천 %d, 댓글 %d%s</span></li>' % (
                extra, _esc(_post_url(p, d)), _esc(p["title"]), _del_tag(p, d),
                p["recommends"], p["comments"],
                (", %s" % SITE_NAME.get(p.get("source"), "")) if d.get("source") == "all"
                and p.get("source") else ""))


SITE_NAME = dict(SITE_COLS)
LABEL_CLS = {"긍정": "pos", "중립": "flat", "부정": "neg"}


def _sum_spikes(data) -> str:
    """급등 키워드(긴급 기준 이상)마다 근거 수치와 대표 글."""
    items = _urgent_items(data)
    if not items:
        return ""
    trolls = {t["term"] for t in (data.get("trolls") or {}).get("items") or []}
    rows = "".join(
        '<div class="spk"><p class="spk-h"><span class="term">%s</span>%s%s '
        '<span class="aux tnum">글 %d건%s, 평소라면 %s건 (%s배, z %s)</span></p>'
        '<ul class="reps">%s</ul></div>' % (
            _esc(it["term"]), _site_tag(it),
            ' <span class="trolltag">분탕 의심</span>' if it["term"] in trolls else "",
            it.get("posts_n", it["count"]),
            " (%s)" % ", ".join("%s %d" % (SITE_NAME.get(s, s), c) for s, c in sorted(
                it["by_src"].items(), key=lambda kv: -kv[1])) if it.get("by_src") else "",
            _num(it.get("expected"), 1), _num(it["lift"], 1),
            _num(it["z"], 1),
            "".join(_plink(p, data) for p in it.get("reps") or [])
            or '<li class="aux">대표 글 없음</li>')
        for it in items)
    return ('<div class="sum-blk"><h3 class="sub-h">급등 키워드 근거</h3>'
            '<p class="hint">평소 = 직전 48시간 같은 글 수 기준 기대치. 대표 글은 그 말이 든 글 가운데 '
            '추천과 댓글이 많은 순이다.%s</p>%s</div>' % (
                " 인벤과 디시 양쪽에서 쓰는 말을 위에 두고, 한쪽에서만 쓰는 말에는 그 사이트 태그를 단다 "
                "(사이트가 그 말 글의 10% 이상, 2건 이상이면 그 사이트에서 쓰는 말로 본다)."
                if any(it.get("by_src") for it in items) else "", rows))


def _sum_trolls(data) -> str:
    """커뮤니티별 분탕 의심 키워드와 근거. '전체' 열은 커뮤니티가 섞여 보이지 않는다."""
    t = data.get("trolls") or {}
    if data.get("source") == "all" or not t.get("triggered"):
        return ""
    why = []
    if t["rep"] >= t["threshold"]:
        why.append("1인 반복 작성도 %s" % _num(t["rep"], 2))
    if t["top5"] >= t["threshold"]:
        why.append("상위 5인 집중도 %s" % _num(t["top5"], 2))
    mask = data.get("mask_authors")
    items = "".join(
        '<div class="spk"><p class="spk-h"><span class="term">%s</span> '
        '<span class="trolltag">분탕 의심</span> <span class="aux tnum">이 말이 든 글 %d건 중 %d건을 '
        '집중 작성자가 씀 (%s)</span></p><ul class="reps">%s</ul></div>' % (
            _esc(it["term"]), it["posts"], it["sus_posts"],
            _esc(", ".join("%s %d건" % (_mask(a, mask), n) for a, n in it["authors"])),
            "".join(_plink(p, data) for p in it["reps"]))
        for it in t["items"])
    return ('<div class="sum-blk troll"><h3 class="sub-h">분탕 의심 키워드</h3>'
            '<p class="hint">최근 3시간 %s (기준 %s 이상). 그 작성자들이 3건 이상, 그 말 글의 절반 이상을 '
            '쓴 키워드다.</p>%s</div>' % (
                _esc(", ".join(why)), _num(t["threshold"], 1),
                items or '<p class="aux">기준을 넘었지만 반복된 키워드는 없다</p>'))


def _sum_reps(data) -> str:
    """긍정, 중립, 부정 대표 글 하나씩."""
    reps = data.get("sentiment_reps") or {}
    if not reps:
        return ""
    eng = {"llm": "LLM 판정", "lexicon": "사전 판정", "lexicon_fallback": "사전 판정"}
    rows = "".join(
        _plink(reps[lab], data, '<span class="lb %s">%s</span> ' % (LABEL_CLS[lab], lab)).replace(
            "</span></li>", ", 감성 %s, %s, %s 글 %d건 중</span></li>" % (
                _num(reps[lab]["score"], 2, plus=True), eng.get(reps[lab]["engine"], "판정"),
                lab, reps[lab]["n"]), 1)
        for lab in ("긍정", "중립", "부정") if lab in reps)
    return ('<div class="sum-blk"><h3 class="sub-h">긍정, 중립, 부정 대표 글</h3>'
            '<p class="hint">구간 글 가운데 판정마다 추천과 댓글이 가장 많은 글.</p>'
            '<ul class="reps">%s</ul></div>' % rows)


def displayed_posts(datas) -> list:
    """리포트 요약에 링크로 보이는 글 (소스, 글번호). 매시간 삭제 여부를 확인할 대상이다."""
    out = []

    def add(p, d):
        src = _src_of(p, d)
        if src and src != "all" and p.get("uid") is not None:
            out.append((src, p["uid"]))
    for d in datas.values():
        for ps in (d.get("summary") or {}).get("refs") or []:
            for p in ps:
                add(p, d)
        lead = ((d.get("top_terms") or [{}])[0]).get("lead") or {}
        for k in ("top_rec", "top_cmt"):
            if lead.get(k):
                add(lead[k], d)
        for it in (d.get("spikes") or {}).get("items") or []:
            for p in it.get("reps") or []:
                add(p, d)
        for it in (d.get("trolls") or {}).get("items") or []:
            for p in it.get("reps") or []:
                add(p, d)
        for p in (d.get("sentiment_reps") or {}).values():
            add(p, d)
    return list(dict.fromkeys(out))


def keyword_flags(datas) -> dict:
    """키워드 대시보드 태그: {키워드: ["급등", "분탕 의심 (디시)"]}. 급등은 긴급 기준 이상."""
    flags = {}
    for key, d in datas.items():
        thr = (d.get("_rcfg") or REPORT_DEFAULTS)["urgent_z"]
        if key == "all":
            for it in (d.get("spikes") or {}).get("items") or []:
                if it.get("z") is not None and it["z"] >= thr:
                    flags.setdefault(it["term"], []).append("급등")
            continue
        for it in (d.get("trolls") or {}).get("items") or []:
            flags.setdefault(it["term"], []).append("분탕 의심 (%s)" % SITE_NAME.get(key, key))
    return flags


def _urgent_items(data) -> list:
    """긴급 기준 이상 급등 키워드 상위 5개. 전체 열은 여러 사이트에서 통용되는 말을 위로 올린다."""
    thr = (data.get("_rcfg") or REPORT_DEFAULTS)["urgent_z"]
    items = [s for s in (data.get("spikes") or {}).get("items") or []
             if s.get("z") is not None and s["z"] >= thr][:5]
    return sorted(items, key=lambda it: _spike_site(it) is not None)


def _spike_site(it):
    """한 사이트에서만 쓰는 급등어면 그 사이트, 양쪽 통용이거나 사이트별 열이면 None.
    사이트가 그 말 글의 10% 이상이고 2건 이상이면 그 사이트에서 쓰는 말로 본다."""
    by = it.get("by_src") or {}
    n = sum(by.values())
    if not n:
        return None
    used = [s for s, c in by.items() if c >= 2 and c >= 0.1 * n]
    if len(used) >= 2:
        return None
    return used[0] if used else max(by, key=by.get)


def _site_tag(it) -> str:
    s = _spike_site(it)
    return ('<span class="sitetag site-%s" title="이 말이 든 글이 거의 %s에서만 나온다">%s</span>' % (
        s, SITE_NAME.get(s, s), SITE_NAME.get(s, s)) if s else "")


def _urgent_terms(data) -> list:
    thr = (data.get("_rcfg") or REPORT_DEFAULTS)["urgent_z"]
    return [(s["term"], s["z"]) for s in (data.get("spikes") or {}).get("items") or []
            if s.get("z") is not None and s["z"] >= thr]


def _sum_grade(data) -> str:
    """5단계 여론 방향. 등급·지수는 하루(구간 전체), 3시간 항목은 따로 표시한다."""
    from analyze import GRADES
    tot, cur = data["totals"], data["current"]
    g, label = _grade_of(tot["index"])
    scale = "".join('<li class="g%d%s">%s</li>' % (
        i, " on" if i == g else "", lbl) for i, (_, lbl) in enumerate(GRADES))
    decided = tot["pos"] + tot["neu"] + tot["neg"]
    pct = (lambda n: _pct(n / decided, 0)) if decided else (lambda n: "-")
    return ('<div class="sum-grade">'
            '<p class="grade %s">%s</p><ol class="gscale">%s</ol>'
            '<dl class="evid">'
            '<div><dt>여론 지수 (하루)</dt><dd class="tnum %s">%s</dd></div>'
            '<div><dt>최근 %d시간 지수</dt><dd class="tnum %s">%s</dd></div>'
            '<div><dt>최근 %d시간, 직전 대비</dt><dd class="tnum %s">%s</dd></div>'
            '<div><dt>부정 / 긍정 (하루)</dt><dd class="tnum">'
            '<span class="neg">%s</span> / <span class="pos">%s</span></dd></div>'
            '<div><dt>판정 글 (하루)</dt><dd class="tnum">%d건</dd></div></dl></div>' % (
                _sign_class(tot["index"]), label, scale,
                _sign_class(tot["index"]), _num(tot["index"], 2, plus=True),
                cur["hours"], _sign_class(cur["index"]), _num(cur["index"], 2, plus=True),
                cur["hours"], _sign_class(cur["delta"]), _num(cur["delta"], 2, plus=True),
                pct(tot["neg"]), pct(tot["pos"]), decided))


def _kpi_delta(cur, prev, pct=True, unit="") -> str:
    """전날 같은 구간 대비 변화. 비교값이 없거나 0이면 표시하지 않는다."""
    if cur is None or prev is None or (pct and not prev):
        return ""
    if pct:
        v = (cur - prev) / prev
        txt, cls = "%+.0f%%" % (100 * v), "pos" if v > 0 else "neg" if v < 0 else "flat"
    else:
        v = cur - prev
        txt, cls = "%+.0f%s" % (100 * v, unit), "pos" if v > 0 else "neg" if v < 0 else "flat"
    return '<span class="kpi-d tnum %s">전날 같은 구간 대비 %s</span>' % (cls, txt)


def _sum_kpi(data) -> str:
    """지표 카드(언급량·속도·순감성·고유 작성자). 값이 없는 카드는 뺀다."""
    k = data.get("kpi")
    if not k:
        return ""
    cur, prev, h = k["cur"], k["prev"], k["hours"]
    cards = []
    if cur["mentions"]:
        cards.append(("언급량", "%d건" % cur["mentions"],
                      "구간 안 글 수", _kpi_delta(cur["mentions"], prev["mentions"])))
        cards.append(("속도", "%s건/시간" % _num(k["speed"], 1),
                      "최근 %d시간 글 수 ÷ %d" % (h, h),
                      _kpi_delta(k["speed"], k["speed_prev"])))
    if cur["net"] is not None:
        cards.append(("순감성", _num(100 * cur["net"], 0, plus=True) + "%",
                      "(긍정 글 − 부정 글) ÷ 판정 글 × 100",
                      _kpi_delta(cur["net"], prev["net"], pct=False, unit="%p")))
    if cur["authors"]:
        cards.append(("고유 작성자", "%d명" % cur["authors"],
                      "구간 안 글쓴이 수 (닉네임 기준, 중복 제외)",
                      _kpi_delta(cur["authors"], prev["authors"])))
    if not cards:
        return ""
    return '<div class="kpis">%s</div>' % "".join(
        '<div class="kpi"><div class="kpi-n">%s</div><div class="kpi-v tnum">%s</div>'
        '<div class="kpi-f">%s</div>%s</div>' % (_esc(n), _esc(v), _esc(f), d)
        for n, v, f, d in cards)


def _sum_cloud(data) -> str:
    terms = data.get("top_terms") or []
    if not terms:
        return '<p class="empty">반복 표현이 아직 없다</p>'
    hi, lo = terms[0]["count"], min(t["count"] for t in terms)
    ordered = []
    for i, t in enumerate(sorted(terms, key=lambda t: -t["count"])):
        # 큰 단어가 가운데로 모이게 좌우 번갈아 쌓는다
        ordered.insert(0, t) if i % 2 else ordered.append(t)
    idx = {id(t): i for i, t in enumerate(terms)}   # 모달 자료(_kw_modal)의 순번
    urgent = [u for u, _ in _urgent_terms(data)]
    is_urgent = lambda term: any(term in u or u in term for u in urgent)
    return '<p class="cloud">%s</p>' % "".join(
        '<span class="%s" style="font-size:%.1fpx" title="%d건, 감성 %s. 눌러서 글 목록 보기" '
        'role="button" tabindex="0" data-k="%s|%d">%s</span>' % (
            _cloud_class(t["avg_sentiment"]),
            12 + 16 * (t["count"] - lo) / max(1, hi - lo), t["count"],
            _num(t["avg_sentiment"], 2, plus=True), data["source"], idx[id(t)],
            _esc(t["term"]) + ('<sup class="nmark" title="임계를 넘어 급등">N</sup>'
                               if is_urgent(t["term"]) else ""))
        for t in ordered)


def _kw_modal(datas) -> str:
    """워드클라우드 키워드를 누르면 여는 글 목록 모달. 글은 소스:글번호로 한 번만 싣는다."""
    posts, lists = {}, {}
    for key, d in datas.items():
        for i, t in enumerate(d.get("top_terms") or []):
            ids = []
            for p in t.get("posts") or []:
                pk = "%s:%s" % (p.get("source") or d["source"], p["uid"])
                posts.setdefault(pk, [p["title"] or "(제목 없음)", p["recommends"],
                                      p["comments"], _post_url(p, d),
                                      (p["posted_at"] or "")[5:16], p["label"] or ""])
                ids.append(pk)
            lists["%s|%d" % (key, i)] = {"t": t["term"], "n": t["count"], "p": ids}
    if not lists:
        return ""
    blob = json.dumps({"posts": posts, "lists": lists}, ensure_ascii=False).replace("</", r"<\/")
    return (
        '<dialog id="kwdlg" aria-labelledby="kwdlg-h"><div class="kwd-head">'
        '<h3 id="kwdlg-h"></h3><form method="dialog"><button class="kwd-x" aria-label="닫기">닫기</button>'
        '</form></div><p class="aux kwd-sub"></p><ol class="kwd-list"></ol></dialog>'
        '<script type="application/json" id="kwdata">' + blob + '</script>'
        "<script>(function(){"
        "var D=JSON.parse(document.getElementById('kwdata').textContent),"
        "g=document.getElementById('kwdlg');"
        "function open(k){var L=D.lists[k];if(!L)return;"
        "g.querySelector('h3').textContent='「'+L.t+'」 글 목록';"
        "g.querySelector('.kwd-sub').textContent='구간 '+L.n+'건 중 추천, 댓글 순 '+L.p.length+'건. 제목을 누르면 원문이 새 탭에서 열린다.';"
        "var ol=g.querySelector('ol');ol.textContent='';"
        "L.p.forEach(function(pk){var p=D.posts[pk],li=document.createElement('li'),"
        "a=document.createElement('a'),m=document.createElement('span');"
        "a.href=p[3];a.target='_blank';a.rel='noopener';a.textContent=p[0];"
        "m.className='aux tnum';m.textContent=(" + _js_names(COLS2) + "[pk.split(':')[0]]||'인벤')+', '+p[4]+', 추천 '+p[1]+', 댓글 '+p[2]+(p[5]?', '+p[5]:'');"
        "li.appendChild(a);li.appendChild(m);ol.appendChild(li);});"
        "g.showModal();}"
        "document.addEventListener('click',function(e){var t=e.target.closest('.cloud [data-k]');"
        "if(t)open(t.dataset.k);else if(e.target===g)g.close();});"
        "document.addEventListener('keydown',function(e){var t=e.target.closest&&e.target.closest('.cloud [data-k]');"
        "if(t&&(e.key==='Enter'||e.key===' ')){e.preventDefault();open(t.dataset.k);}});"
        "})();</script>")


# ------------------------------------- 상위 작성자, 동조 버스트

def _section_actors(data) -> str:
    c = data["coordination"]
    mask = data.get("mask_authors", False)
    authors = (c.get("top_authors") or [])[:BUDGET["authors"]]
    if not authors:
        return ""

    rows = "".join(
        '<tr><th scope="row">%s</th><td class="akw-c">%s</td>'
        '<td class="tnum">%d</td><td class="tnum %s">%s</td>'
        '<td class="tnum">%s</td><td class="tnum">%d</td></tr>' % (
            _esc(_mask(a["author"], mask)),
            _esc(", ".join(a["top_keywords"]) or "-"), a["posts"],
            _sign_class(a["avg_sentiment"]),
            _num(a["avg_sentiment"], 2, plus=True),
            a["level"] if a["level"] is not None else "-", a["reaction"])
        for a in authors)

    rep = (c.get("repeaters") or [])[:BUDGET["repeaters"]]
    rep_html = ""
    if rep:
        rep_html = ('<h3>1인 반복 작성</h3><ul class="rep">%s</ul>' % "".join(
            '<li><span class="hh tnum">%s시</span>'
            '<span class="term">%s</span>'
            '<span class="tnum">%d건</span>'
            '<span class="aux">%s 일관성 %s</span></li>' % (
                _hour_label(r["bucket"]), _esc(_mask(r["author"], mask)),
                r["posts"], _esc(r["dominant_label"] or "-"),
                _pct(r["consistency"], 0))
            for r in rep))

    bursts = (c.get("bursts") or [])[:BUDGET["bursts"]]
    burst_html = ""
    if bursts:
        burst_html = ('<h3>키워드 집중</h3>'
                      '<p class="hint">같은 키워드가 30분 안에 서로 다른 작성자 '
                      '여럿에게서 같은 극성으로 나온 구간</p>'
                      '<ul class="rep">%s</ul>' % "".join(
                          '<li><span class="term">%s</span>'
                          '<span class="tnum %s">%s</span>'
                          '<span class="tnum">작성자 %d, 글 %d</span>'
                          '<span class="aux tnum">%s</span></li>' % (
                              _esc("%s「%s」" % (b["label_text"], "·".join(b.get("terms") or []))),
                              "pos" if b["polarity"] == "긍정" else "neg",
                              _esc(b["polarity"]), b["authors"], b["posts"],
                              _esc(b["start"][11:]))
                          for b in bursts))

    pushed = c.get("pushed_keywords") or []
    pushed_html = ""
    if pushed:
        pushed_html = ('<h3>소수가 미는 키워드</h3><ul class="chips">%s</ul>'
                       % "".join(
                           '<li><span class="term">%s</span>'
                           '<span class="tnum">HHI %s, 언급 %d</span></li>'
                           % (_esc(lab), _num(h, 3), n)
                           for _, lab, h, n in pushed))

    cards = "".join(
        '<li class="acard"><h3>%s</h3>'
        '<dl class="kd">'
        '<div><dt>글</dt><dd class="tnum">%d</dd></div>'
        '<div><dt>평균감성</dt><dd class="tnum %s">%s</dd></div>'
        '<div><dt>레벨</dt><dd class="tnum">%s</dd></div>'
        '<div><dt>반응</dt><dd class="tnum">%d</dd></div>'
        '</dl><p class="akw">%s</p></li>' % (
            _esc(_mask(a["author"], mask)), a["posts"],
            _sign_class(a["avg_sentiment"]),
            _num(a["avg_sentiment"], 2, plus=True),
            a["level"] if a["level"] is not None else "-",
            a["reaction"], _esc(", ".join(a["top_keywords"]) or "주요 키워드 없음"))
        for a in authors)

    return ('<section class="sec"><h2>작성자</h2>'
            '<div class="tw"><table class="at">'
            "<thead><tr><th>작성자</th><th>주요 키워드</th><th>글</th>"
            "<th>평균감성</th><th>레벨</th><th>반응</th></tr></thead>"
            "<tbody>%s</tbody></table></div>"
            '<ul class="acards">%s</ul>%s%s%s</section>' % (
                rows, cards, rep_html, burst_html, pushed_html))


# ------------------------------------------------------- 대표 글

def _section_posts(data) -> str:
    posts = data["top_posts"]
    if not posts:
        return ""
    posts = sorted(posts, key=lambda p: -(p["recommends"] * 2 + p["comments"]))
    posts = posts[:BUDGET["posts"]]
    mask = data.get("mask_authors", False)
    items = "".join(
        '<li><a href="%s" target="_blank" rel="noopener">%s</a>'
        '<span class="pm"><span class="hh tnum">%s시</span>'
        '<span class="term">%s</span>'
        '<span class="tnum">추천 %d, 댓글 %d</span>'
        '<span class="tnum %s">%s %s</span>%s</span></li>' % (
            _esc(_post_url(p, data)), _esc(p["title"]), _hour_label(p["bucket"]),
            _esc(_mask(p["author"], mask)), p["recommends"], p["comments"],
            _sign_class(p["score"]), _esc(p["label"] or "미판정"),
            _num(p["score"], 2, plus=True),
            ('<span class="est" title="추정 시각">추정</span>'
             if p["time_source"] == "interpolated" else ""))
        for p in posts)
    return ('<section class="sec"><h2>대표 글</h2>'
            '<p class="lede">시간대별 반응 상위. 추천 2 + 댓글 1 가중.</p>'
            '<ol class="posts">%s</ol></section>' % items)


# --------------------------------------------------------- 각주

def _footnotes(datas, cfg) -> str:
    data = datas["all"]
    q = data["quality"]
    ts = q["time_sources"]
    a = cfg["analyze"]
    run_bits = []
    for key, lab in COLS2:
        lr = (datas.get(key) or {}).get("last_run")
        if not lr:
            run_bits.append("%s: 실행 기록 없음" % lab)
            continue
        run_bits.append("%s 직전 실행 #%s %s, 상태 %s" % (
            lab, lr.get("run_id"), lr.get("started_at"), lr.get("status")))
        if lr.get("error_summary"):
            run_bits.append("%s 오류 내역: %s" % (lab, lr["error_summary"]))
        if lr.get("degraded_reason"):
            run_bits.append("%s 기능 강등: %s" % (lab, lr["degraded_reason"]))
    return (
        '<details class="notes"><summary>지표 정의, 방법론, 한계</summary>'
        '<div class="nb">'
        "<h3>지표 정의</h3><dl>"
        "<div><dt>여론 지수</dt><dd>가중 감성 평균. 가중치는 "
        "<code>1 + log1p(댓글수) + log1p(추천수)</code>. 반응이 큰 글이 "
        "여론을 더 반영한다. 범위 −1~+1.</dd></div>"
        "<div><dt>동조도</dt><dd>댓글의 <code>(추천−비추천)/(추천+비추천)</code> "
        "평균. 커뮤니티 합의 강도.</dd></div>"
        "<div><dt>볼륨 z-score</dt><dd>해당 시간 글 수를 직전 %d일 동시간대와 "
        "비교. 임계 %s.</dd></div>"
        "<div><dt>영향도</dt><dd>(키워드 포함 글의 가중 감성 − 전체 가중 감성) "
        "× 점유율 × log1p(반응량).</dd></div>"
        "<div><dt>반감기</dt><dd>피크 이후 시간별 언급 수에 지수감쇠 회귀를 "
        "적용한 <code>ln2/λ</code>. 자료가 3시간 미만이면 '관측 중'.</dd></div>"
        "<div><dt>지속</dt><dd>피크의 %d%% 이상을 유지한 연속 시간 수.</dd></div>"
        "<div><dt>재점화</dt><dd>피크의 50%% 아래로 떨어진 뒤 다시 50%% 이상으로 "
        "돌아온 횟수.</dd></div>"
        "<div><dt>HHI</dt><dd>허핀달 지수 <code>Σ(점유율²)</code>. 0~1, "
        "높으면 소수 집중.</dd></div>"
        "<div><dt>Gini</dt><dd>작성자별 글 수 분포의 불균등도.</dd></div>"
        "<div><dt>CR5</dt><dd>상위 5명이 쓴 글의 비중.</dd></div>"
        "<div><dt>주도 지수</dt><dd>집중도, 반복, 신규, 버스트를 0~1로 정규화해 "
        "가중합(각 w 표시)한 뒤 100을 곱한 값. 35 이상 주의, 60 이상 높음.</dd></div>"
        "</dl>"
        "<h3>자료 출처와 한계</h3><ul>"
        "<li>시각 출처: %s. <b>interpolated</b> 는 목록에 시각이 없는 과거 글을 "
        "페이지당 2건 상세 조회를 앵커로 글번호 선형보간해 추정한 값이다 "
        "(오차 ±2분 수준). 실측과 섞어 쓰지 않도록 비율을 헤더에 띄운다.</li>"
        "<li>본문과 댓글은 댓글 많은 인기글에만 수집한다. 따라서 본문, 댓글 기반 "
        "지표는 전수가 아니다.</li>"
        "<li>작성자 식별은 닉네임뿐이다. 고유 ID가 없어 닉네임 변경을 "
        "추적할 수 없다.</li>"
        "<li><b>주도 지수는 통계적 신호이며 실제 조작을 증명하지 않는다.</b> "
        "소수가 많이 쓰는 것과 조직적으로 미는 것은 이 자료로 구분되지 않는다.</li>"
        "<li>감성 판정은 로아 은어 사전과 규칙이 기본이고, 애매한 건만 "
        "Haiku 가 재판정한다. 사전 전용 모드에서는 반어법 오판정이 늘어난다.</li>"
        "<li>승인 대기 키워드는 집계에 들어가지 않는다. 사람이 승인해야 "
        "지표에 반영된다.</li>"
        "</ul>"
        "<h3>실행 기록</h3><ul>%s"
        "<li>누적 LLM 비용 $%s</li></ul>"
        "</div></details>" % (
            a["volume_baseline_days"], _num(a["volume_z_threshold"], 1),
            int(a["persistence_sustain_ratio"] * 100),
            _esc(", ".join("%s=%d" % kv for kv in sorted(ts.items())) or "-"),
            "".join("<li>%s</li>" % _esc(b) for b in run_bits) or
            "<li>기록 없음</li>",
            _num(data.get("llm_cost_total"), 4)))


# ------------------------------------------------- 하나의 연출 동작

def _script() -> str:
    """추이판 띠가 이미 보이는 기본 상태에서 한 번 올라온다. 그 외 연출은 없다."""
    return (
        "<script>"
        "(function(){"
        "if(matchMedia('(prefers-reduced-motion: reduce)').matches)return;"
        "var b=document.querySelectorAll('.trend .bd');"
        "if(!b.length)return;"
        "for(var i=0;i<b.length;i++){b[i].style.transform='scaleY(0)';}"
        "requestAnimationFrame(function(){"
        "for(var i=0;i<b.length;i++){"
        "b[i].style.transition='transform 620ms cubic-bezier(.16,1,.3,1) '"
        "+(Math.min(i*6,260))+'ms';"
        "b[i].style.transform='';}"
        "});"
        "})();"
        "</script>")


CSS = """
:root{
  --navy:#0b1d3a; --navy-d:#061225; --navy-l:#13294d;
  --ink:#eaf1fb; --ink-2:#9db2ce; --ink-3:#7b92b0;
  --pos:#2e7be8; --pos-t:#8fbcff; --neg:#e8443c; --neg-t:#ff8f87;
  --neu:#5d7a9c; --gain:#ffd24a; --alert:#ff9d2e; --dc:#b98cff;
  --pos-m:#3f6ea8; --neg-m:#b4544e; --neu-m:#49617d;
  --seam:rgba(157,178,206,.22); --seam-s:rgba(157,178,206,.42);
  --band-seam:rgba(157,178,206,.34);
  --bg:var(--navy-d); --fg:var(--ink); --fg2:var(--ink-2); --fg3:var(--ink-3);
  --panel:#0a1a33; --field:var(--navy);
  --sans:"Pretendard","Malgun Gothic","Apple SD Gothic Neo",
         "Noto Sans KR",system-ui,sans-serif;
  --tally:"Tally","Archivo Narrow",var(--sans);
}
:root{--neu-t:#a8bdd6;}
:root:not([data-theme="light"]){color-scheme:dark;}
@media (prefers-color-scheme: light){
  :root:not([data-theme="dark"]){
    color-scheme:light;
    --bg:#eef2f9; --fg:#0b1d3a; --fg2:#3d5878; --fg3:#536d8c;
    --alert:#8a4b00; --gain:#a67c00; --dc:#6a3fc2;
    --pos-m:#8fa9c9; --neg-m:#d9a19d; --neu-m:#b3c1d4;
    --panel:#ffffff; --seam:rgba(11,29,58,.14); --seam-s:rgba(11,29,58,.28);
    --band-seam:rgba(157,178,206,.42);
    --pos-t:#1b5fc4; --neg-t:#b8291f; --neu-t:#476b91;
  }
}
:root[data-theme="dark"]{color-scheme:dark;}

*{box-sizing:border-box;}
html{-webkit-text-size-adjust:100%;}
body{
  margin:0;background:var(--bg);color:var(--fg);
  font-family:var(--sans);font-size:14px;line-height:1.5;
  font-feature-settings:"tnum" 0;
}
.tnum,.hx,.xt,.yt{
  font-family:var(--tally);
  font-variant-numeric:tabular-nums;font-feature-settings:"tnum" 1;
  letter-spacing:.01em;
}
::selection{background:var(--pos);color:#fff;}
:focus-visible{outline:2px solid var(--alert);outline-offset:2px;border-radius:1px;}
a{color:var(--fg);text-decoration-color:var(--seam-s);
  text-underline-offset:3px;text-decoration-thickness:1px;}
a:hover{text-decoration-color:var(--alert);}
code{font-family:var(--tally);font-size:.92em;background:var(--seam);
  padding:.1em .32em;border-radius:2px;}
h1,h2,h3{margin:0;font-weight:700;letter-spacing:-.01em;text-wrap:balance;}
h1{font-size:19px;}
h2{font-size:15px;}
h3{font-size:12.5px;color:var(--fg2);letter-spacing:.02em;}
dl,dd,dt,ul,ol,li,p,figure{margin:0;padding:0;}
ul,ol{list-style:none;}

.wrap{max-width:1180px;margin:0 auto;padding:0 16px;}
.aux{color:var(--fg3);font-size:11.5px;}
.hint{color:var(--fg3);font-size:11.5px;margin-top:6px;}
.lede{color:var(--fg2);font-size:12.5px;margin:4px 0 14px;max-width:72ch;}
.empty,.calm{color:var(--fg2);font-size:12.5px;}

/* ---- 남색 필드 헤더: 월드의 지배색이 셸을 덮는다 ---- */
.field{background:var(--field);color:var(--ink);
  border-bottom:1px solid var(--seam-s);}
.head{display:flex;flex-wrap:wrap;gap:20px 32px;
  align-items:flex-end;justify-content:space-between;padding:18px 16px 16px;}
.head-id h1{color:var(--ink);}
.period{font-size:12.5px;color:var(--ink-2);margin-top:3px;}
.meta{font-size:11.5px;color:var(--ink-3);margin-top:2px;}
.badge{display:inline-block;margin-top:9px;font-size:11px;
  padding:2px 8px;border:1px solid var(--seam-s);border-radius:2px;
  color:var(--ink-2);}
.badge.degraded{border-color:var(--alert);color:var(--alert);}
.badge-note{font-size:11px;color:var(--alert);margin-top:4px;}
.quality{display:grid;grid-template-columns:repeat(4,minmax(86px,1fr));
  gap:1px;background:var(--seam);border:1px solid var(--seam);}
.quality .q{background:var(--field);padding:7px 10px;}
.quality dt{font-size:10.5px;color:var(--ink-3);letter-spacing:.02em;}
.quality dd{font-size:17px;color:var(--ink);line-height:1.15;margin-top:1px;}
.qh{display:none;}

/* ---- 동등 3블록: 카드가 아니라 헤어라인 심으로 나뉜 필드 ---- */
.band{background:var(--field);color:var(--fg);
  padding:18px 0 20px;border-bottom:1px solid var(--band-seam);}
.row{padding:4px 0 16px;}
.row>h2{margin:0 0 10px;}
.band .row>h2{color:var(--ink);}
.band .row>.hint,.band .wrap>.hint{color:var(--ink-2);}
.cols{display:grid;gap:1px;background:var(--band-seam);border:1px solid var(--band-seam);}
.cols.c4{grid-template-columns:repeat(3,minmax(0,1fr));}
.cols.c4>.cell:first-child{grid-column:1/-1;}  /* 전체는 위 한 줄, 사이트는 아래 3열 */
.cols.c3{grid-template-columns:repeat(3,minmax(0,1fr));}
.cols.c2{grid-template-columns:repeat(2,minmax(0,1fr));}
/* 전체 열이 있는 행: 전체는 위 한 줄, 사이트는 아래에 한 열씩 */
.row.stack .cols.c2{grid-template-columns:minmax(0,1fr);}
.row.stack .cols.c3{grid-template-columns:repeat(2,minmax(0,1fr));}
.row.stack .cols.c4{grid-template-columns:repeat(3,minmax(0,1fr));}
.row.stack .cols>.cell:first-child{grid-column:1/-1;}
.cell{background:var(--panel);padding:14px 16px 16px;min-width:0;}
.cell .blk,.cell .sec{padding:0;background:none;border:0;}
.row>.hint{margin-top:8px;}
.row.sub{border-top:0;padding-top:0;}
.row.sub .cols{background:var(--seam);border-color:var(--seam);}
.src{font-size:11.5px;font-weight:700;color:var(--fg3);margin:0 0 10px;
  display:flex;align-items:center;gap:6px;}
.src::before{content:"";width:8px;height:8px;background:var(--fg3);}
.src-all::before{background:var(--fg);}
.src-inven::before{background:var(--pos);}
.src-arca::before{background:var(--alert);}
.src-dc::before{background:var(--dc);}
/* 사이트별 반쪽 칸: 넓은 표 대신 카드와 스파크라인 행 */
.sub .hm-pc,.sub .tw{display:none;}
.sub .hm-sm,.sub .hm-sm-cap{display:block;}
.sub .hm-sm li{display:flex;align-items:center;gap:9px;padding:5px 0;
  border-bottom:1px solid var(--seam);}
.sub .sk{font-size:12px;font-weight:600;min-width:84px;flex:none;}
.sub .sv{font-size:12px;color:var(--fg2);min-width:28px;text-align:right;}
.sub .kcards,.sub .acards{display:grid;gap:1px;background:var(--seam);
  border:1px solid var(--seam);padding:0;list-style:none;}
.sub .kcard,.sub .acard{background:var(--panel);padding:10px 12px;}
.sub .kcard h3,.sub .acard h3{font-size:13px;color:var(--fg);margin:0 0 7px;}
.sub .kcard .ib{min-width:0;width:100%;margin-bottom:8px;}
.sub .kcard .ib-track{flex:1 1 auto;width:auto;min-width:0;}
.sub .kd{display:grid;grid-template-columns:repeat(4,1fr);gap:5px 12px;}
.sub .kd dt{font-size:10.5px;color:var(--fg3);}
.sub .kd dd{font-size:13px;}
.sub .akw{font-size:11.5px;color:var(--fg2);margin-top:7px;}
.sec:first-of-type{border-top:0;}
.headline{font-size:19px;font-weight:700;line-height:1.35;margin:0 0 10px;text-wrap:balance;}
.reasons{list-style:none;padding:0;margin:0;font-size:12.5px;color:var(--fg2);}
.reasons li{padding:3px 0 3px 12px;position:relative;}
.reasons .evs{display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 10px;margin-top:1px;
  font-size:11px;color:var(--fg3);}
.reasons .ev{color:var(--fg3);text-decoration:underline;text-underline-offset:2px;
  max-width:26em;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.reasons .ev:hover{color:var(--fg);}
.reasons li::before{content:"";position:absolute;left:0;top:.8em;width:6px;height:1px;
  background:var(--fg3);}
.grade{font-size:26px;font-weight:700;margin:0;}
.gscale{display:grid;grid-template-columns:repeat(5,1fr);gap:2px;list-style:none;
  padding:0;margin:8px 0 12px;}
.gscale li{font-size:10.5px;text-align:center;padding:5px 1px;color:var(--fg3);
  background:var(--field);}
.gscale li.on{color:#fff;font-weight:700;}
.gscale .g0.on{background:var(--neg);} .gscale .g1.on{background:var(--neg-m);}
.gscale .g2.on{background:var(--neu);} .gscale .g3.on{background:var(--pos-m);}
.gscale .g4.on{background:var(--pos);}
.urgent{margin:0 0 10px;padding:6px 10px;border-left:4px solid var(--neg);
  background:color-mix(in srgb,var(--neg) 14%,transparent);}
.urgent-tag{background:var(--neg);color:#fff;padding:1px 6px;border-radius:3px;margin-right:6px;}
.nmark{color:var(--gain);font-size:.62em;font-weight:800;margin-left:1px;}
.dirstrip{display:grid;grid-auto-flow:column;grid-auto-columns:1fr;gap:2px;list-style:none;
  padding:0;margin:10px 0 6px;}
.dc{padding:6px 3px;text-align:center;color:#fff;min-width:0;font-size:11px;}
.dc-h,.dc-g,.dc-k{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.dc-g{font-weight:700;} .dc-k{font-size:10.5px;opacity:.92;}
.dc.g0,.sw.dcg.g0{background:var(--neg);} .dc.g1,.sw.dcg.g1{background:var(--neg-m);}
.dc.g2,.sw.dcg.g2{background:var(--neu);} .dc.g3,.sw.dcg.g3{background:var(--pos-m);}
.dc.g4,.sw.dcg.g4{background:var(--pos);} .dc.gx{background:var(--neu-m);opacity:.6;}
.dirlegend{display:flex;flex-wrap:wrap;gap:4px 12px;list-style:none;padding:0;}
.kpis{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:12px 0 0;}
.kpi{border:1px solid var(--line,#ddd);border-radius:6px;padding:8px 10px;}
.kpi-n{font-size:11px;color:var(--fg3);} .kpi-v{font-size:18px;font-weight:700;margin:2px 0;}
.kpi-f{font-size:11px;color:var(--fg3);} .kpi-d{display:block;font-size:11px;margin-top:2px;}
.evid{display:grid;grid-template-columns:1fr 1fr;gap:8px 12px;margin:0;}
.evid dt{font-size:11px;color:var(--fg3);} .evid dd{margin:2px 0 0;font-size:14px;font-weight:600;}
.cloud{display:flex;flex-wrap:wrap;align-items:center;justify-content:center;
  gap:2px 10px;line-height:1.15;margin:0;min-height:120px;}
.cloud span{font-weight:700;white-space:nowrap;cursor:pointer;border-radius:4px;}
.cloud span:hover,.cloud span:focus-visible{text-decoration:underline;outline:2px solid currentColor;outline-offset:2px;}
#kwdlg{width:min(680px,94vw);max-height:84vh;padding:18px 20px;border:1px solid var(--seam-s);border-radius:10px;background:var(--panel);color:var(--fg);}
#kwdlg::backdrop{background:rgba(0,0,0,.45);}
.kwd-head{display:flex;justify-content:space-between;align-items:center;gap:12px;}
.kwd-head h3{margin:0;font-size:17px;}
.kwd-x{font:inherit;padding:6px 12px;border-radius:6px;border:1px solid currentColor;background:none;color:inherit;cursor:pointer;}
.kwd-sub{margin:6px 0 10px;font-size:12px;}
.kwd-list{margin:0;padding-left:22px;}
.kwd-list li{padding:6px 0;border-top:1px solid var(--seam);}
.kwd-list a{display:block;font-weight:600;color:inherit;}
.kwd-list span{font-size:12px;}
/* 분석 추이 수치 */
.bv{font-size:11px;text-anchor:middle;fill:var(--fg);paint-order:stroke;
  stroke:var(--panel);stroke-width:3px;}
.bt{font-size:10.5px;text-anchor:middle;fill:var(--fg2);}
.more{margin-top:10px;}
.tblwrap{max-height:420px;overflow:auto;}
.t48{width:100%;border-collapse:collapse;font-size:12px;}
.t48 th,.t48 td{padding:4px 8px;border-bottom:1px solid var(--seam);text-align:right;}
.t48 th{color:var(--fg3);font-weight:600;position:sticky;top:0;background:var(--bg);}
.t48 th:first-child,.t48 td:first-child{text-align:left;}
.t48 .nodata td{color:var(--fg3);}
.rm{max-width:520px;}
/* 신규 키워드 행 */
.hm tr.kw-new th.hk{box-shadow:inset 3px 0 0 var(--alert);padding-left:8px;}
.new-tag{display:block;font-size:10px;font-weight:600;color:var(--alert);}
.hm-sm li.kw-new .sk{color:var(--alert);}
/* 승인 명령 복사 */
.cp{font:inherit;font-size:11px;padding:1px 8px;border:1px solid var(--seam-s);
  background:var(--panel);color:var(--fg);cursor:pointer;border-radius:3px;}
.cp:hover,.cp:focus-visible{border-color:var(--fg2);}
.grp{font:inherit;font-size:11px;max-width:9em;}
.cp-out{word-break:break-all;}
.sub-h { margin: 1.2em 0 .4em; font-size: .95em; }
/* 기타 묶음 */
.etc{border-top:1px solid var(--seam);margin-top:18px;}
.etc>summary{cursor:pointer;padding:16px 0 6px;font-size:15px;font-weight:700;}
.etc>summary:hover{color:var(--fg2);}
.blk{background:var(--panel);padding:14px 16px 16px;min-width:0;}
.blk h2{padding-bottom:9px;margin-bottom:11px;
  border-bottom:1px solid var(--seam);}
.blk h3{margin:14px 0 7px;}

.zlist li,.rep li{display:flex;flex-wrap:wrap;gap:4px 10px;align-items:baseline;
  padding:5px 0;border-bottom:1px solid var(--seam);}
.zlist li:last-child,.rep li:last-child{border-bottom:0;}
.hh{color:var(--fg2);font-size:12px;min-width:30px;}
.z{font-size:15px;}
.z.hot{color:var(--neg-t);} .z.cold{color:var(--pos-t);}
.chips{display:flex;flex-wrap:wrap;gap:5px;}
.chips li{display:flex;gap:6px;align-items:baseline;
  border:1px solid var(--seam);padding:3px 7px;border-radius:2px;}
.term{font-weight:600;font-size:12.5px;}

/* 여론 방향 */
.tally{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 12px;}
.tally-n{font-family:var(--tally);font-size:56px;line-height:.92;
  font-weight:700;letter-spacing:-.03em;}
.tally-n.pos{color:var(--pos-t);} .tally-n.neg{color:var(--neg-t);}
.tally-n.flat{color:var(--fg2);}
.delta{display:inline-flex;align-items:center;gap:4px;font-size:13px;}
.delta.pos{color:var(--pos-t);} .delta.neg{color:var(--neg-t);}
.delta.flat{color:var(--fg2);}
.ico{width:11px;height:11px;stroke:currentColor;stroke-width:1.6;
  stroke-linecap:round;stroke-linejoin:round;flex:none;}
.hist{margin:10px 0 2px;}
.hist svg{width:100%;height:46px;display:block;}
.hs-zero{stroke:var(--seam-s);stroke-width:1;stroke-dasharray:2 3;}
.hs-line{fill:none;stroke:var(--fg2);stroke-width:1.4;
  stroke-linejoin:round;vector-effect:non-scaling-stroke;}
.hs-onset{stroke:var(--alert);stroke-width:1;stroke-dasharray:3 2;}
.hs-dot{fill:var(--alert);}
.hs-now{fill:var(--fg);}
.hist figcaption{display:flex;gap:10px;justify-content:space-between;
  font-size:11px;color:var(--fg3);margin-top:3px;}
.ratio{display:flex;height:9px;margin:12px 0 8px;
  border:1px solid var(--seam);}
.r-pos{background:var(--pos-m);} .r-neu{background:var(--neu-m);}
.r-neg{background:var(--neg-m);}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12px;}
.legend.wide{gap:6px 18px;margin-top:8px;}
.legend li{display:flex;align-items:center;gap:5px;}
.legend b{font-weight:700;}
.sw{width:9px;height:9px;flex:none;border-radius:1px;}
.sw.pos{background:var(--pos);} .sw.neu{background:var(--neu);}
.sw.neg{background:var(--neg);} .sw.gain{background:var(--gain);}
.ratio+.legend .sw.pos{background:var(--pos-m);}
.ratio+.legend .sw.neu{background:var(--neu-m);}
.ratio+.legend .sw.neg{background:var(--neg-m);}
.sw.idx{background:transparent;border-top:2px solid var(--fg);height:0;width:14px;}
.consensus{margin-top:10px;display:flex;gap:8px;align-items:baseline;
  font-size:12.5px;}
.consensus b{font-size:15px;}
.pos{color:var(--pos-t);} .neg{color:var(--neg-t);} .flat{color:var(--fg2);}

/* 주도 지수 */
.gauge{display:flex;align-items:baseline;gap:9px;}
.g-n{font-family:var(--tally);font-size:44px;line-height:.95;font-weight:700;}
.g-n.g-hi{color:var(--neg-t);} .g-n.g-mid{color:var(--alert);}
.g-n.g-lo{color:var(--fg2);}
.g-g{font-size:14px;font-weight:700;}
.parts{margin-top:11px;}
.parts li{display:grid;grid-template-columns:42px 1fr 34px 38px;
  gap:7px;align-items:center;padding:3px 0;font-size:12px;}
.pl{color:var(--fg2);}
.pbar{height:5px;background:var(--seam);position:relative;}
.pbar i{position:absolute;inset:0 auto 0 0;background:var(--fg2);}
.zlist.vol li{display:grid;grid-template-columns:34px 1fr 34px;gap:8px;
  align-items:center;padding:3px 0;}
.vbar{height:6px;background:var(--seam);position:relative;}
.vbar i{position:absolute;inset:0 auto 0 0;background:var(--neu-m);}
.zlist.vol .tnum{text-align:right;font-size:12px;}
.cstats{display:grid;grid-template-columns:1fr 1fr;gap:1px;
  background:var(--seam);border:1px solid var(--seam);margin-top:12px;}
.cs{background:var(--panel);padding:5px 8px;}
.cs dt{font-size:10.5px;color:var(--fg3);}
.cs dd{font-size:14px;}
.cs .ex{margin:2px 0 0;font-size:10.5px;line-height:1.35;color:var(--fg3);}
.lead{margin:8px 0 4px;}
.lead h3{font-size:11.5px;color:var(--fg3);margin:0 0 4px;font-weight:500;}
.lead ul{list-style:none;padding:0;margin:0;font-size:12.5px;}
.lead li{display:flex;flex-wrap:wrap;gap:4px 8px;align-items:baseline;padding:2px 0;}
.lead a{color:var(--fg);text-decoration:underline;text-underline-offset:2px;}
.lead .tag{font-size:10.5px;padding:0 5px;border:1px solid var(--fg3);border-radius:3px;color:var(--fg2);}
.caveat{display:flex;gap:5px;align-items:flex-start;margin-top:11px;
  font-size:11px;color:var(--alert);line-height:1.4;}
.caveat .ico{margin-top:2px;}

/* ---- 섹션 ---- */
.sec{border-top:1px solid var(--seam);padding:18px 0 4px;}
.kq-f{display:flex;gap:6px;max-width:480px;}.kq-in{flex:1;min-width:0;font:inherit;padding:4px 8px;
background:var(--bg,transparent);color:inherit;border:1px solid var(--seam-s);border-radius:3px;}
.kq-out{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:14px;margin-top:12px;}
.kq-c{border:1px solid var(--seam);border-radius:4px;padding:10px 12px;min-width:0;}.kq-c h3{margin:0 0 6px;}
.kq-bar{display:flex;height:8px;border-radius:2px;overflow:hidden;background:var(--seam);margin:6px 0 2px;}
.kq-hot{margin:8px 0 0;padding:0;list-style:none;font-size:12.5px;}.kq-hot li{margin:3px 0;overflow-wrap:anywhere;}
.kq-row{background:var(--panel);color:var(--fg);border:1px solid var(--band-seam);
  padding:14px 16px 16px;margin:0 0 16px;}  /* 전용 배경: 띠(남색) 위에서 글자가 묻히지 않게 */
.band .kq-row>h2{color:var(--fg);}
.kq-row>.lede{color:var(--fg2);}.kq-row>.hint{color:var(--fg3);}
.sum-blk{margin:10px 0 4px;}.sum-blk .hint{margin:0 0 4px;}
.spk{margin:6px 0;}.spk-h{margin:0 0 2px;font-size:13px;}.spk-h .term{font-weight:700;}
.reps{list-style:none;padding:0;margin:0;font-size:12.5px;}
.reps li{display:flex;flex-wrap:wrap;gap:2px 8px;align-items:baseline;padding:2px 0;overflow-wrap:anywhere;}
.reps a{color:var(--fg);text-decoration:underline;text-underline-offset:2px;}
.lb{font-size:10.5px;font-weight:700;padding:0 5px;border:1px solid currentColor;border-radius:3px;}
.deltag,.trolltag{display:inline-block;font-size:10.5px;font-weight:700;padding:0 5px;border-radius:3px;
line-height:1.6;vertical-align:1px;white-space:nowrap;}
.deltag{background:var(--fg3);color:var(--bg);margin-left:4px;}
.trolltag{background:var(--alert);color:#1a1000;}
.sitetag{display:inline-block;font-size:10.5px;font-weight:700;padding:0 5px;margin-left:4px;
border:1px solid currentColor;border-radius:3px;line-height:1.5;white-space:nowrap;vertical-align:1px;}
.sitetag.site-inven{color:var(--pos-t);}.sitetag.site-dc{color:var(--dc);}
.spiketag{display:inline-block;font-size:10.5px;font-weight:700;padding:0 5px;border-radius:3px;
background:var(--neg);color:#fff;line-height:1.6;white-space:nowrap;}
.sec h2{margin-bottom:2px;}
.sec h3{margin:16px 0 7px;}

/* 시그니처: 개표 추이판 — 유일하게 채도를 갖는 면 */
.chart svg{width:100%;height:auto;display:block;}
.bd{transform-origin:bottom;transform-box:fill-box;}
.bd.pos{fill:var(--pos);} .bd.neu{fill:var(--neu);} .bd.neg{fill:var(--neg);}
.gain{fill:var(--gain);}
.idx{fill:none;stroke:var(--fg);stroke-width:1.8;stroke-linejoin:round;}
.idxd{fill:var(--fg);}
.idx.i-arca{stroke:var(--alert);stroke-dasharray:5 3;}
.idxd.i-arca{fill:var(--alert);}
.sw.idx.i-arca{border-top:2px dashed var(--alert);}
.idx.i-dc{stroke:var(--dc);stroke-dasharray:2 3;}
.idxd.i-dc{fill:var(--dc);}
.sw.idx.i-dc{border-top:2px dotted var(--dc);}
.xs{fill:var(--fg3);font-size:9px;text-anchor:middle;}
.t48 .sg,.split .sg{border-left:1px solid var(--seam);}
.tw2{overflow-x:auto;}
.split .src{margin:0;}
.split{border-collapse:collapse;width:100%;font-size:12.5px;}
.split th,.split td{padding:5px 8px;border-bottom:1px solid var(--seam);text-align:left;}
.split thead th{font-size:11px;color:var(--fg3);font-weight:600;}
.split tbody th{font-weight:600;white-space:nowrap;}
.split .sp{display:flex;align-items:center;gap:8px;}
.split .sp .spark{flex:1;min-width:80px;height:22px;}
.split .sp b{font-weight:500;color:var(--fg2);min-width:28px;text-align:right;}
.split tr.kw-new th{color:var(--alert);}
/* 분류 계층: 중분류 행은 들여 쓰고 옅게 */
tr.cat-sub>th{padding-left:16px !important;font-weight:500;color:var(--fg2);}
.hm-sm li.cat-sub .sk{padding-left:12px;font-weight:500;color:var(--fg2);}
.sub-mark{margin-right:4px;color:var(--fg3);font-weight:400;}
.kcard.cat-sub{padding-left:22px;}
.kcard.cat-sub h3{color:var(--fg2);}
.split .ib{min-width:120px;}
.yg{stroke:var(--seam);stroke-width:1;}
.zg{stroke:var(--seam-s);stroke-width:1;stroke-dasharray:2 3;}
.xt,.yt{fill:var(--fg3);font-size:10px;}
.xt{text-anchor:middle;} .yt{text-anchor:end;}

/* 시간 × 키워드 */
.hm{border-collapse:collapse;width:100%;}
.hm th,.hm td{border:1px solid var(--seam);}
.hm .hx{font-size:9.5px;color:var(--fg3);font-weight:400;padding:2px 0;
  text-align:center;}
.hm .hk{text-align:left;font-size:12px;font-weight:600;padding:3px 8px 3px 2px;
  white-space:nowrap;}
.hm .hk .aux{margin-left:6px;}
.hc{height:20px;text-align:center;}
.hc.nodata,.hx.nodata{background:repeating-linear-gradient(135deg,
  transparent 0 3px,var(--seam) 3px 4px);}
.hx.nodata{color:var(--fg3);}
.hc.l0{background:transparent;}
.hc.l1{background:color-mix(in srgb,var(--neu-m) 26%,transparent);}
.hc.l2{background:color-mix(in srgb,var(--neu-m) 52%,transparent);}
.hc.l3{background:color-mix(in srgb,var(--neu-m) 76%,transparent);}
.hc.l4{background:var(--neu-m);}
.hc.bst{position:relative;}
.hc.bst::after{content:"";position:absolute;inset:4px;margin:auto;width:10px;height:10px;
  border-radius:50%;border:2px solid var(--fg);box-sizing:border-box;}
.hc.bst-sustained::after{background:var(--fg);}
.hc.bst-pending::after{border-style:dashed;}
.hm-sm,.hm-sm-cap{display:none;}
.spark{width:160px;height:22px;flex:1 1 120px;}
.spark rect{fill:var(--neu-m);}

/* 표 */
.tw{overflow-x:auto;}
table.kt,table.at{border-collapse:collapse;width:100%;font-size:12px;}
.kt th,.kt td,.at th,.at td{padding:5px 8px;text-align:right;
  border-bottom:1px solid var(--seam);white-space:nowrap;}
.kt thead th:first-child,.at thead th:first-child{text-align:left;}
.kt thead th,.at thead th{font-size:10.5px;color:var(--fg3);font-weight:400;
  border-bottom:1px solid var(--seam-s);letter-spacing:.02em;}
.kt tbody th,.at tbody th,.at .akw-c{text-align:left;}
.at .akw-c{white-space:normal;width:40%;color:var(--fg2);}
.kt tbody th,.at tbody th{font-weight:600;}
.kt tbody tr:hover,.at tbody tr:hover{background:var(--seam);}
.ib{display:inline-flex;align-items:center;gap:9px;justify-content:flex-end;}
.ib-track{position:relative;width:74px;height:7px;flex:none;
  background:var(--seam);}
.ib-axis{position:absolute;left:50%;top:-4px;bottom:-4px;width:1px;
  background:var(--seam-s);}
.ib-f{height:7px;position:absolute;top:0;}
.ib-f.pos{left:50%;background:var(--pos-m);}
.ib-f.neg{right:50%;background:var(--neg-m);}
.ib-v{min-width:56px;text-align:right;}
.kcards,.acards{display:none;}

/* 승인 대기 */
.two{display:grid;grid-template-columns:1fr 1fr;gap:18px;}

/* 대표 글 */
.posts li{padding:7px 0;border-bottom:1px solid var(--seam);}
.posts a{font-size:13px;font-weight:600;}
.pm{display:flex;flex-wrap:wrap;gap:3px 12px;align-items:baseline;
  margin-top:3px;font-size:11.5px;color:var(--fg2);}
.est{border:1px solid var(--alert);color:var(--alert);font-size:10px;
  padding:0 4px;border-radius:2px;}

/* 각주 */
.notes{border-top:1px solid var(--seam-s);margin-top:22px;
  padding:14px 0 36px;}
.notes summary{cursor:pointer;font-size:12.5px;font-weight:600;
  color:var(--fg2);}
.notes summary:hover{color:var(--fg);}
.nb{margin-top:14px;font-size:12px;color:var(--fg2);max-width:78ch;}
.nb h3{margin:16px 0 7px;}
.nb dl div{padding:4px 0;border-bottom:1px solid var(--seam);}
.nb dt{font-weight:600;color:var(--fg);font-size:11.5px;}
.nb dd{margin-top:2px;}
.nb ul{margin-top:4px;}
.nb li{padding:3px 0 3px 12px;position:relative;}
.nb li::before{content:"";position:absolute;left:0;top:10px;width:5px;
  height:1px;background:var(--seam-s);}

/* 커스텀 스크롤바 — 그리지 않은 면도 디자인을 입는다 */
*{scrollbar-width:thin;scrollbar-color:var(--seam-s) transparent;}
::-webkit-scrollbar{height:9px;width:9px;}
::-webkit-scrollbar-track{background:transparent;}
::-webkit-scrollbar-thumb{background:var(--seam-s);border-radius:0;}
::-webkit-scrollbar-thumb:hover{background:var(--fg3);}

/* ---- 390px 동등 지원: 좁아지면 형태를 바꾼다 ---- */
@media (max-width:900px){
  .cols.c4,.cols.c3,.cols.c2,.row.stack .cols.c3,.row.stack .cols.c4{grid-template-columns:1fr;}
  .quality{grid-template-columns:repeat(2,1fr);}
  .two{grid-template-columns:1fr;}
}
@media (max-width:620px){
  .bv,.bt,.idxt{display:none;}  /* 축소된 SVG 위 숫자는 읽히지 않는다 — 상세표로 본다 */
  .wrap{padding:0 16px;}
  .head{padding:16px;gap:14px;}
  .tally-n{font-size:46px;}
  .hm-pc{display:none;}
  .hm-sm{display:block;}
  .hm-sm-cap{display:block;}
  .hm-sm li{display:flex;align-items:center;gap:9px;padding:5px 0;
    border-bottom:1px solid var(--seam);}
  .hm-sm li:last-child{border-bottom:0;}
  .sk{font-size:12px;font-weight:600;min-width:84px;flex:none;}
  .sv{font-size:12px;color:var(--fg2);min-width:28px;text-align:right;}
  .tw{display:none;}
  .kcards,.acards{display:grid;gap:1px;background:var(--seam);
    border:1px solid var(--seam);}
  .kcard,.acard{background:var(--panel);padding:10px 12px;}
  .kcard h3,.acard h3{font-size:13px;color:var(--fg);margin:0 0 7px;}
  .akw{font-size:11.5px;color:var(--fg2);margin-top:7px;}
  .ib-track{width:100%;}
  .ib{width:100%;}
  .kcard .ib{min-width:0;width:100%;margin-bottom:8px;}
  .kcard .ib-track{flex:1 1 auto;width:auto;min-width:0;}
  .kd{display:grid;grid-template-columns:1fr 1fr;gap:5px 12px;}
  .kd dt{font-size:10.5px;color:var(--fg3);}
  .kd dd{font-size:13px;}
  .parts li{grid-template-columns:40px 1fr 32px;}
  .pw{display:none;}
  .posts a{font-size:13.5px;}
  /* viewBox 가 축소되면 10 유저단위는 3.6px 가 된다 — 보정한다 */
  .xt,.yt{font-size:26px;}
  .xs{font-size:20px;}
  .chart svg{overflow:visible;}
}
@media (max-width:420px){
  .quality{grid-template-columns:1fr 1fr;}
  .quality dd{font-size:15px;}
}
@media print{
  body{background:#fff;color:#000;}
  .notes{display:none;}
}
"""
