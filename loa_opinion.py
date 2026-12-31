"""로스트아크 인벤 자유게시판 여론 분석 — CLI.

사용 예:
  python loa_opinion.py collect --hours 2 --body none --no-comments
  python loa_opinion.py analyze
  python loa_opinion.py report --hours 24 --open
  python loa_opinion.py run                 # 스케줄러가 매시간 호출
  python loa_opinion.py backfill --days 7
  python loa_opinion.py status
  python loa_opinion.py review-learned
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
import webbrowser
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import common
import store
from common import REPORTS_DIR, TS_FMT, get_logger
from collector import (ArcaClient, DcClient, InvenClient, MarkupChanged, TimeBudgetExceeded,
                       interpolate_times,
                       resolve_list_time)

log = get_logger("cli")


# ----------------------------------------------------------- 기간 해석

def resolve_period(args, cfg: dict, *, default_hours=None):
    """--hours / --days / --from --to 를 (start, end) 로. 없으면 (None, None)."""
    now = datetime.now().replace(second=0, microsecond=0)
    if getattr(args, "from_", None) or getattr(args, "to", None):
        start = common.parse_ts(args.from_) if args.from_ else None
        end = common.parse_ts(args.to) if args.to else now
        if args.from_ and start is None:
            raise SystemExit("--from 형식이 잘못됐다: %r "
                             "(YYYY-MM-DD 또는 'YYYY-MM-DD HH')" % args.from_)
        if args.to and end is None:
            raise SystemExit("--to 형식이 잘못됐다: %r" % args.to)
        if start is None:
            raise SystemExit("--to 만 주면 시작 시각을 알 수 없다. --from 도 지정해라")
        return start, end
    if getattr(args, "days", None):
        return now - timedelta(days=args.days), now
    if getattr(args, "hours", None):
        return now - timedelta(hours=args.hours), now
    if default_hours:
        return now - timedelta(hours=default_hours), now
    return None, None


# --------------------------------------------------------------- collect

def do_collect(conn, cfg, *, start, end, max_pages, body_mode, with_comments,
               delay=None, incremental=False, hot_limit=None, source="inven",
               max_seconds=None):
    """목록을 거슬러 올라가며 수집한다. 반환: 통계 dict.

    max_seconds: 목록+본문+댓글 전체의 시간 상한(초). 넘기면 받은 것까지 저장하고
    status=partial, stop_reason=time_budget 으로 끝낸다. 기본은 collect.max_seconds.
    """
    client = {"arca": ArcaClient, "dc": DcClient}.get(source, InvenClient)(cfg)
    if delay is not None:
        client.delay = delay
    ccfg = cfg["collect"]
    if max_seconds is None:
        max_seconds = ccfg.get("max_seconds")
    max_seconds = max_seconds or None   # 0 = 무제한
    client.set_budget(max_seconds)
    client.budget_hit = False
    t0 = time.monotonic()
    log.info("수집 시작: source=%s 최대 %s페이지, 본문=%s, 시간 상한 %s초",
             source, max_pages, body_mode, max_seconds or "없음")
    now = datetime.now()

    known_max = store.max_uid(conn) if incremental else None
    if incremental and known_max:
        log.info("증분 수집: DB 최신 글번호 %d 이후를 받는다", known_max)

    collected = {}
    anchors = list(store.all_anchors(conn))
    pending_interp = []
    pages_done = 0
    stop_reason = "max_pages"
    markup_error = None

    for page in range(1, max_pages + 1):
        try:
            rows = client.fetch_list_page(page)
        except MarkupChanged as e:
            markup_error = str(e)
            log.error("마크업 변경 감지 — 즉시 중단한다: %s", e)
            stop_reason = "markup_changed"
            break
        except TimeBudgetExceeded as e:
            client.budget_hit = True
            log.error("목록 수집 중단 (p%d): %s", page, e)
            stop_reason = "time_budget"
            break
        except RuntimeError as e:
            log.error("수집 중단: %s", e)
            stop_reason = "too_many_failures"
            break

        if rows is None:
            client.stats.note_error("page_failed")
            log.warning("p%d 를 받지 못했다 — 다음 페이지로 넘어간다", page)
            continue

        pages_done += 1
        log.info("목록 p%d: %d건 (누적 %d건, 요청 %d, %.0f초)",
                 page, len(rows), len(collected) + len(pending_interp),
                 client.stats.requests, time.monotonic() - t0)
        page_times = []
        needs_anchor = False

        for row in rows:
            if row.get("posted_at"):   # 아카: 목록에 정확한 시각이 있다
                stamp, source = common.parse_ts(row["posted_at"]), "list"
            else:
                stamp, source = resolve_list_time(row["date_text"], now)
            if source == "invalid":
                client.stats.note_skip("date_unparsable", row["uid"])
                log.warning("uid=%d 시각 표기를 해석할 수 없다: %r — 건너뛴다",
                            row["uid"], row["date_text"])
                continue
            if source == "list":
                row["posted_at"] = stamp.strftime(TS_FMT)
                row["time_source"] = "list"
                page_times.append(stamp)
                collected[row["uid"]] = row
            else:
                needs_anchor = True
                pending_interp.append(row)

        # 과거 날짜 행이 있으면 이 페이지의 첫/마지막 글 상세로 앵커를 잡는다
        if needs_anchor and ccfg["anchors_per_page"] > 0:
            for pick in _anchor_picks(rows, ccfg["anchors_per_page"]):
                if any(a[0] == pick["uid"] for a in anchors):
                    continue
                try:
                    detail = client.fetch_detail(pick["uid"])
                except TimeBudgetExceeded as e:
                    client.budget_hit = True
                    log.error("앵커 수집 중단: %s", e)
                    stop_reason = "time_budget"
                    break
                if detail is None:
                    continue
                anchors.append((detail["uid"], detail["posted_at"]))
                store.save_anchors(conn, [(detail["uid"], detail["posted_at"])])
                conn.commit()   # 긴 backfill 동안 쓰기 잠금을 쥐고 있지 않는다
                dt = common.parse_ts(detail["posted_at"])
                if dt:
                    page_times.append(dt)

        if client.budget_hit:
            break

        if start is not None and page_times and min(page_times) < start:
            stop_reason = "reached_start"
            log.info("p%d 에서 대상 기간 시작(%s) 이전에 도달 — 수집을 멈춘다",
                     page, start.strftime(TS_FMT))
            break

        if incremental and known_max:
            if rows and all(r["uid"] <= known_max for r in rows):
                stop_reason = "all_known"
                log.info("p%d 전체가 이미 DB 에 있다 — 증분 수집을 멈춘다", page)
                break

    # 추정 시각 채우기
    interpolated = 0
    if pending_interp:
        est = interpolate_times(pending_interp, anchors)
        for row in pending_interp:
            ts = est.get(row["uid"])
            if ts is None:
                client.stats.note_skip("interp_no_anchor", row["uid"])
                continue
            row["posted_at"] = ts
            row["time_source"] = "interpolated"
            collected[row["uid"]] = row
            interpolated += 1
        if interpolated < len(pending_interp):
            log.warning("과거 글 %d건 중 %d건만 시각을 추정했다 — "
                        "앵커가 부족하다 (앵커 %d개)",
                        len(pending_interp), interpolated, len(anchors))

    rows = list(collected.values())
    if start is not None:
        before = len(rows)
        rows = [r for r in rows
                if start.strftime(TS_FMT) <= r["posted_at"]
                <= end.strftime(TS_FMT)]
        if before != len(rows):
            log.info("기간 밖 %d건을 제외했다", before - len(rows))

    new_posts = store.upsert_posts(conn, rows)
    store.record_metrics(conn, rows)
    conn.commit()
    log.info("저장: 글 %d건 (신규 %d) / 페이지 %d / 추정시각 %d",
             len(rows), new_posts, pages_done, interpolated)

    new_comments = 0
    if body_mode != "none" and not client.budget_hit:
        new_comments = _collect_depth(conn, client, cfg, rows, body_mode,
                                      with_comments, hot_limit,
                                      skip_done=not incremental)

    status = "ok"
    benign = client.stats.error_kinds.get("deleted_or_blinded", 0)
    real_skips = client.stats.skipped - benign
    if client.budget_hit:
        stop_reason = "time_budget"
        log.error("시간 상한(%s초)에 걸려 일찍 끝냈다 — 받은 것까지만 저장됐다 (%.0f초 경과)",
                  max_seconds, time.monotonic() - t0)
    if markup_error or stop_reason == "too_many_failures":
        status = "failed"
    elif client.budget_hit or client.stats.errors or real_skips:
        status = "partial"
    if benign:
        log.info("삭제·블라인드된 글 %d건은 정상 범위로 보고 상태에 반영하지 않는다",
                 benign)

    return {
        "pages": pages_done,
        "new_posts": new_posts,
        "new_comments": new_comments,
        "requests": client.stats.requests,
        "skipped": real_skips,
        "deleted": benign,
        "errors": client.stats.errors,
        "error_summary": client.stats.summary() or None,
        "status": status,
        "stop_reason": stop_reason,
        "markup_error": markup_error,
        "interpolated": interpolated,
        "collected": len(rows),
        "skipped_uids": client.stats.skipped_uids,
    }


def _anchor_picks(rows: list, count: int) -> list:
    if not rows:
        return []
    if count == 1:
        return [rows[0]]
    return [rows[0], rows[-1]]


def _collect_depth(conn, client, cfg, rows, body_mode, with_comments,
                   hot_limit=None, skip_done=False) -> int:
    """인기글(또는 전체)의 본문·댓글을 받는다. 본문 단계 → 댓글 단계로 나눠
    CHUNK 건마다 저장한다. skip_done(기간 지정 수집)이면 이미 받은 것은 건너뛰어
    중단 후 같은 명령을 다시 돌리면 이어서 받는다. 증분 run 은 댓글 갱신을 위해 다시 받는다."""
    ccfg = cfg["collect"]
    t0 = time.monotonic()
    if body_mode == "all":
        # 시간 상한에 걸려도 반응 많은 글이 먼저 받아지도록 댓글 많은 순
        targets = sorted(rows, key=lambda r: -(r.get("comment_count", 0)))
    else:
        targets = [r for r in rows
                   if r.get("comment_count", 0) >= ccfg["hot_comment_threshold"]
                   or r.get("recommends", 0) >= ccfg["hot_recommend_threshold"]]
        targets.sort(key=lambda r: -(r.get("comment_count", 0)))
        cap = hot_limit if hot_limit is not None else ccfg["hot_max_per_hour"]
        hours = max(1, len({r["posted_at"][:13] for r in rows})) if rows else 1
        limit = cap * hours
        if len(targets) > limit:
            log.info("심층 수집 대상 %d건을 상한 %d건으로 줄인다 (%d시간 구간)",
                     len(targets), limit, hours)
            targets = targets[:limit]

    log.info("심층 수집: %d건 (모드=%s, 댓글=%s)",
             len(targets), body_mode, "예" if with_comments else "아니오")

    CHUNK = 50
    have_body, have_cmt = set(), set()
    if skip_done:
        have_body = {r[0] for r in conn.execute("SELECT uid FROM posts WHERE body IS NOT NULL")}
        have_cmt = {r[0] for r in conn.execute("SELECT DISTINCT uid FROM comments")}

    # 1단계: 본문
    todo = [r for r in targets if r["uid"] not in have_body]
    if skip_done:
        log.info("본문 단계: %d건 (이미 받은 %d건 건너뜀)", len(todo), len(targets) - len(todo))
    bodies = 0
    batch = []
    for n, r in enumerate(todo, 1):
        try:
            detail = client.fetch_detail(r["uid"])
        except RuntimeError as e:
            client.budget_hit = client.budget_hit or isinstance(e, TimeBudgetExceeded)
            log.error("본문 수집 중단 (%d/%d): %s", n, len(todo), e)
            break
        if detail is not None:
            batch.append({
                "uid": detail["uid"], "title": r["title"], "author": r["author"],
                "author_level": r.get("author_level"), "category": r.get("category"),
                "posted_at": detail["posted_at"], "time_source": "detail",
                "views": r.get("views", 0),
                "recommends": (detail["recommends"]
                               if detail["recommends"] is not None
                               else r.get("recommends", 0)),
                "comment_count": r.get("comment_count", 0),
                "body": detail["body"], "has_image": r.get("has_image"),
            })
        if len(batch) >= CHUNK or n == len(todo):
            if batch:
                store.upsert_posts(conn, batch)
                conn.commit()
                bodies += len(batch)
                batch = []
            if n % 25 == 0 or n == len(todo):
                log.info("본문 진행 %d/%d (요청 %d, %.0f초)", n, len(todo),
                         client.stats.requests, time.monotonic() - t0)
    if batch:      # 중단으로 루프를 빠져나온 경우의 남은 분량
        store.upsert_posts(conn, batch)
        conn.commit()
        bodies += len(batch)

    # 2단계: 댓글
    comments = new_comments = 0
    if with_comments and not client.budget_hit:
        todo = [r for r in targets if r["uid"] not in have_cmt]
        if client.SKIP_EMPTY_COMMENTS:
            # 목록의 댓글 수가 0 이면 댓글 요청을 하지 않는다 (글당 요청 1회 절약)
            before = len(todo)
            todo = [r for r in todo if r.get("comment_count", 0) > 0]
            log.info("댓글 0건 글 %d건은 댓글 요청을 건너뛴다", before - len(todo))
        if skip_done:
            log.info("댓글 단계: %d건 (이미 받은 %d건 건너뜀)",
                     len(todo), len(targets) - len(todo))
        batch = []
        for n, r in enumerate(todo, 1):
            try:
                batch.extend(client.fetch_comments(r["uid"]))
            except RuntimeError as e:
                client.budget_hit = client.budget_hit or isinstance(e, TimeBudgetExceeded)
                log.error("댓글 수집 중단 (%d/%d): %s", n, len(todo), e)
                break
            if n % CHUNK == 0 or n == len(todo):
                new_comments += store.upsert_comments(conn, batch)
                conn.commit()
                comments += len(batch)
                batch = []
                log.info("댓글 진행 %d/%d (요청 %d, %.0f초)", n, len(todo),
                         client.stats.requests, time.monotonic() - t0)
        if batch:
            new_comments += store.upsert_comments(conn, batch)
            conn.commit()
            comments += len(batch)

    log.info("심층 결과: 본문 %d건, 댓글 %d건 (신규 %d)", bodies, comments, new_comments)
    return new_comments


# --------------------------------------------------------------- analyze

def _add_reaction_context(conn, queue, posts, cmts) -> None:
    """반어 판정 단서: 글엔 추천·댓글 수와 공감 댓글 2개, 댓글엔 추천/비추와 원글 제목."""
    pmap = {p["uid"]: p for p in posts}
    cmap = {c["cmt_idx"]: c for c in cmts}
    puids = [q["id"] for q in queue if q["kind"] == "post"]
    replies = {}
    for c in store.comments_for_posts(conn, puids):
        replies.setdefault(c["uid"], []).append(c)
    cuids = {cmap[q["id"]]["uid"] for q in queue if q["kind"] == "comment"}
    titles = dict(conn.execute(
        "SELECT uid, title FROM posts WHERE uid IN (%s)" % ",".join("?" * len(cuids)),
        list(cuids))) if cuids else {}
    for q in queue:
        if q["kind"] == "post":
            p = pmap[q["id"]]
            top = sorted(replies.get(p["uid"], []),
                         key=lambda c: -((c["recommends"] or 0) - (c["not_recommends"] or 0)))[:2]
            q["ctx"] = "추천 %d, 댓글 %d%s" % (
                p["recommends"] or 0, p["comment_count"] or 0,
                "".join(", 댓글 '%s'" % (c["body"] or "")[:40] for c in top if c["body"]))
        else:
            c = cmap[q["id"]]
            q["ctx"] = "추천 %d/비추 %d, 원글 '%s'" % (
                c["recommends"] or 0, c["not_recommends"] or 0,
                (titles.get(c["uid"]) or "")[:30])


def person_terms(cfg) -> dict:
    """인물 중점 주제(report.focus_topics 의 person: true)의 표현 → 인물 이름."""
    return {t: f["label"] for f in (cfg.get("report") or {}).get("focus_topics") or []
            if f.get("person") for t in f.get("terms") or []}


def do_analyze(conn, cfg, *, start, end, reanalyze=False, use_llm=True,
               do_learn=True):
    import sentiment
    import learn as learn_mod

    s, e = start.strftime(TS_FMT), end.strftime(TS_FMT)
    lex = sentiment.Lexicon.load()

    posts = store.unanalyzed_posts(conn, s, e, reanalyze)
    cmts = store.unanalyzed_comments(conn, s, e, reanalyze)
    log.info("감성 판정 대상: 글 %d, 댓글 %d (재분석=%s)",
             len(posts), len(cmts), reanalyze)

    # 제목에 인물 이름이 든 글은 본문까지 읽혀 LLM 이 늘 다시 본다. 인물을 빌린 비꼼, 인물과
    # 무관한 글이 인물 부정으로 잡히지 않게, 그 글이 실제로 그 인물 이야기인지(person_rel)도 받는다
    persons = person_terms(cfg)
    seen = {p["uid"] for p in posts}
    recheck = [p for p in store.person_recheck_posts(conn, s, e, list(persons)) if p["uid"] not in seen]
    if recheck:
        log.info("인물 확인 재판정: 이미 판정한 글 %d건 (제목에 인물 이름, 인물 확인 전)", len(recheck))
    recheck_ids = {p["uid"] for p in recheck}
    posts = list(posts) + recheck
    p_chars = cfg["sentiment"].get("person_body_chars", 600)

    results = []
    llm_queue = []
    for p in posts:
        person = next((lab for t, lab in persons.items() if t in (p["title"] or "")), None)
        text = p["title"] or ""
        if p["body"]:
            n = p_chars if person else cfg["sentiment"]["body_excerpt_chars"]
            text = "%s %s" % (text, p["body"][:n])
        v = sentiment.score_text(text, lex, cfg)
        off = sentiment.is_offtopic(p["title"], cfg)  # 본문은 "롤+로아" 같은 곁가지 언급이 많아 제목만 본다
        results.append({"target_type": "post", "target_id": p["uid"],
                        "label": v.label, "score": v.score, "engine": "lexicon",
                        "confidence": v.confidence, "offtopic": off,
                        "matched": ",".join(v.matched) or None,
                        "_recheck": p["uid"] in recheck_ids})
        if (v.needs_llm or person) and not off:
            q = {"id": p["uid"], "text": text, "kind": "post"}
            if person:
                q.update(person=person, excerpt=p_chars + 60)
            llm_queue.append(q)

    for c in cmts:
        v = sentiment.score_text(c["body"] or "", lex, cfg)
        up, down = c["recommends"] or 0, c["not_recommends"] or 0
        conf = v.confidence
        if up + down >= 3:
            # 비추천이 압도적인 댓글은 커뮤니티 여론과 반대일 수 있다
            conf = min(1.0, conf * (0.6 + 0.4 * ((up - down) / (up + down) + 1) / 2))
        results.append({"target_type": "comment", "target_id": c["cmt_idx"],
                        "label": v.label, "score": v.score, "engine": "lexicon",
                        "confidence": round(conf, 3),
                        "matched": ",".join(v.matched) or None})
        if v.needs_llm:
            llm_queue.append({"id": c["cmt_idx"], "text": c["body"] or "",
                              "kind": "comment"})

    _add_reaction_context(conn, llm_queue, posts, cmts)

    stats = {"lexicon": len(results), "llm": 0, "llm_calls": 0, "llm_cost": 0.0,
             "degraded_reason": None, "llm_failures": None, "terms_promoted": 0}

    cap = cfg["sentiment"].get("llm_max_per_run", 600)
    if use_llm and len(llm_queue) > cap:
        # 미판정 글이 몰리면(backfill 직후 등) 정시 run 이 스케줄러 시간 제한(40분)에 걸려
        # 강제 종료되고 판정 결과까지 잃는다 — 상한을 넘는 건은 사전 결과로 확정한다
        llm_queue.sort(key=lambda q: (q["kind"] != "post", not q.get("person")))
        log.warning("LLM 재판정 대상 %d건이 상한 %d건을 넘는다 — 글 우선 %d건만 재판정하고 "
                    "나머지 %d건은 사전 결과로 확정한다",
                    len(llm_queue), cap, cap, len(llm_queue) - cap)
        llm_queue = llm_queue[:cap]
    if use_llm and llm_queue:
        stats.update(_run_llm(conn, cfg, llm_queue, results, do_learn))
    elif llm_queue:
        stats["degraded_reason"] = "llm_disabled_by_flag"
        log.warning("--no-llm 이므로 애매한 %d건을 사전 결과로 확정한다", len(llm_queue))

    # 인물 확인 재판정 글은 LLM 이 실제로 다시 본 것만 저장한다 (실패하면 기존 판정을 둔다)
    results = [r for r in results if not r.pop("_recheck", False) or r["engine"] == "llm"]
    store.save_sentiment(conn, results)
    log.info("감성 저장 완료: %d건 (사전 %d, LLM %d)",
             len(results), len(results) - stats["llm"], stats["llm"])

    if do_learn and stats["llm"]:
        try:
            counts = learn_mod.promote(conn, cfg)
            stats["terms_promoted"] = (counts["learned"] + counts["candidates"]
                                       + counts["discovered"])
        except (OSError, ValueError) as ex:
            log.error("학습 승격 실패 — 사전은 변경되지 않았다: %s", ex, exc_info=True)
            stats["degraded_reason"] = (stats["degraded_reason"]
                                        or "learn_promote_failed")
    return stats


def _run_llm(conn, cfg, queue, results, do_learn) -> dict:
    import sentiment
    import learn as learn_mod

    out = {"llm": 0, "llm_calls": 0, "llm_cost": 0.0,
           "degraded_reason": None, "llm_failures": None}
    try:
        cli = sentiment.ClaudeCLI(cfg)
    except sentiment.CLIUnavailable as e:
        out["degraded_reason"] = "cli_not_found"
        log.warning("CLI 를 쓸 수 없다 (%s) — 애매한 %d건을 사전 결과로 확정하고 "
                    "사전 전용 모드로 강등한다", e, len(queue))
        return out

    log.info("LLM 재판정: %d건 (사전 판정의 %.0f%%)",
             len(queue), 100 * len(queue) / max(1, len(results)))
    try:
        verdicts = cli.classify(queue)
    except sentiment.CLIUnavailable as e:
        out.update(llm_calls=cli.stats.calls, llm_cost=cli.stats.cost,
                   degraded_reason="cli_error",
                   llm_failures=cli.stats.summary() or None)
        log.error("LLM 재판정을 중단한다 (%s) — 남은 건은 사전 결과를 유지한다", e)
        return out

    by_key = {(r["target_type"], r["target_id"]): r for r in results}
    kind_of = {q["id"]: q["kind"] for q in queue}
    person_ids = {q["id"] for q in queue if q.get("person")}
    applied = {}
    buckets = {}
    for target_id, v in verdicts.items():
        key = (kind_of.get(target_id, "post"), target_id)
        row = by_key.get(key)
        if row is None:
            continue
        row.update(label=v["label"], score=v["score"], engine="llm",
                   confidence=0.9, offtopic=v["offtopic"])
        if target_id in person_ids and key[0] == "post":
            row["person_rel"] = None if v.get("about") is None else int(v["about"])
        applied[target_id] = v

    unapplied = {q["id"] for q in queue} - set(verdicts)
    for target_id in unapplied:
        key = (kind_of.get(target_id, "post"), target_id)
        row = by_key.get(key)
        if row is not None:
            row["engine"] = "lexicon_fallback"

    if unapplied:
        log.warning("LLM 미적용 %d건은 engine='lexicon_fallback' 로 표시한다",
                    len(unapplied))

    out.update(llm=len(applied), llm_calls=cli.stats.calls,
               llm_cost=cli.stats.cost,
               llm_failures=cli.stats.summary() or None)

    if do_learn and applied:
        post_ids = [i for i in applied if kind_of.get(i) == "post"]
        rows = conn.execute(
            "SELECT uid, substr(posted_at,1,13) AS b FROM posts WHERE uid IN (%s)"
            % ",".join("?" * len(post_ids)), post_ids) if post_ids else []
        for r in rows:
            buckets[r["uid"]] = r["b"]
        try:
            learn_mod.accumulate(conn, applied, buckets)
        except (OSError, ValueError) as ex:
            log.error("학습 통계 누적 실패: %s", ex, exc_info=True)
    return out


# ---------------------------------------------------------------- report

def _summary_facts(data):
    """헤드라인 생성에 넘길 사실 목록과 번호 붙인 근거 글. 모델은 여기 있는 것만 쓴다."""
    cur, tot = data["current"], data["totals"]
    refs, seen = [], {}

    def ref(p):  # 같은 글은 같은 번호
        k = (p.get("source"), p["uid"])
        if k not in seen:
            refs.append({f: p[f] for f in ("uid", "source", "title", "recommends", "comments")})
            seen[k] = len(refs)
        return "[글%d] " % seen[k]
    f = lambda v: "-" if v is None else "%+.2f" % v
    names = {"inven": "인벤 로아 자유게시판", "arca": "아카라이브 로아 채널",
             "dc": "디시 로아 갤러리"}
    merged = {**names, "inven": "인벤 자유게시판"}
    where = {**names, "all": ", ".join(merged[s] for s in data.get("_sources") or common.SOURCES)
             + " 합산"}.get(
        data.get("source"), "")
    lines = ["대상: " + where,
             "구간: %s ~ %s, 글 %d건, 댓글 %d건" % (
                 data["range"]["start"], data["range"]["end"], tot["posts"], tot["comments"]),
             "구간 여론 지수 %s (긍정 %d / 중립 %d / 부정 %d)" % (
                 f(tot["index"]), tot["pos"], tot["neu"], tot["neg"]),
             "최근 %d시간: 등급 %s, 지수 %s, 직전 %d시간 대비 %s, 긍정 %d / 중립 %d / 부정 %d" % (
                 cur["hours"], cur["grade"] or "판정 불가", f(cur["index"]), cur["hours"],
                 f(cur["delta"]), cur["pos"], cur["neu"], cur["neg"])]
    for t in data.get("focus") or []:
        # 요약은 최근 3시간 분석으로 쓰므로 '최근 n시간 건수'를 따로 주지 않는다 (같은 말이 겹친다)
        if t.get("person"):
            lines.append("[중점 주제] %s (인물 확인): 관련 글 %d건 (구간 글의 %.0f%%), 긍정 %d / 중립 %d / "
                         "부정 %d, 평균 감성 %s. 제목에 이름이 든 글 %d건 중 인물과 무관하거나 다른 대상을 "
                         "비꼰 글 %d건은 뺐다" % (
                             t["label"], t["posts"], 100 * t["posts"] / max(1, tot["posts"]),
                             t["pos"], t["neu"], t["neg"], f(t["avg_sentiment"]),
                             t["titled"], t["excluded"]))
        else:
            lines.append("[중점 주제] %s: 관련 글 %d건, 긍정 %d / 중립 %d / 부정 %d, "
                         "평균 감성 %s" % (t["label"], t["posts"],
                                        t["pos"], t["neu"], t["neg"], f(t["avg_sentiment"])))
        lines += ["  - 대표 글: %s%s (추천 %d, 댓글 %d, %s)" % (
                      ref(h), h["title"], h["recommends"], h["comments"], h["label"] or "미판정")
                  for h in t["hot"]]
    # 분류: 대분류 상위 6개, 각 대분류 아래 언급 많은 중분류 3개까지 ('대분류 › 중분류')
    units = [(k, v) for k, v in data["keywords"].items() if not k.startswith("__") and v["mentions"]]
    tops = sorted((kv for kv in units if not kv[1].get("parent")),
                  key=lambda kv: -kv[1]["mentions"])[:6]
    for k, v in tops:
        lines.append("[분류] %s: 언급 %d, 평균 감성 %s" % (
            v["label"], v["mentions"], f(v["avg_sentiment"])))
        subs = sorted((sv for _, sv in units if sv.get("parent") == k and not sv.get("etc")),
                      key=lambda sv: -sv["mentions"])[:3]
        lines += ["  - %s: 언급 %d, 평균 감성 %s" % (
                      sv.get("path") or sv["label"], sv["mentions"], f(sv["avg_sentiment"]))
                  for sv in subs]
    for it in (data.get("spikes") or {}).get("items", [])[:5]:
        lines.append("[급등 키워드] %s: 글 %d건, 평소 기대 %s건의 %s배 (z %.1f)" % (
            it["term"], it.get("posts_n", it["count"]), it.get("expected", "-"), it["lift"], it["z"]))
        lines += ["  - 대표 글: %s%s (추천 %d, 댓글 %d, %s)" % (
                      ref(h), h["title"], h["recommends"], h["comments"], h["label"] or "미판정")
                  for h in it.get("reps") or []]
    lines.append("반복 표현: " + ", ".join(
        "%s(%d)" % (t["term"], t["count"]) for t in data["top_terms"][:10]))
    hot = sorted(data["top_posts"],
                 key=lambda p: -p.get("heat", p["recommends"] * 2 + p["comments"]))[:5]
    lines += ["인기글: %s%s (추천 %d, 댓글 %d, %s)" % (
                  ref(p), p["title"], p["recommends"], p["comments"], p["label"] or "미판정")
              for p in hot]
    return "\n".join(lines), refs


def _summarize(data, cfg) -> dict:
    """헤드라인 + 근거. Haiku 가 실패하면 템플릿으로 대체하고 그 사실을 남긴다."""
    import sentiment
    cur = data["current"]
    facts, refs = _summary_facts(data)
    try:
        out = sentiment.ClaudeCLI(cfg).summarize(facts)
    except sentiment.CLIUnavailable as e:
        log.warning("요약 생성 불가 (%s) — 템플릿 요약으로 대체한다", e)
        out = None
    if out:
        bad = sorted({n for ns in out["refs"] for n in ns if not 1 <= n <= len(refs)})
        if bad:
            log.warning("요약 근거 번호 %s 는 없는 글이다 — 해당 링크는 뺀다", bad)
        out["refs"] = [[refs[n - 1] for n in ns if 1 <= n <= len(refs)] for ns in out["refs"]]
        return {**out, "engine": "llm"}
    # 인물 주제는 구간 글의 15% 이상일 때만 제목 주어가 된다 (요약 프롬프트와 같은 기준)
    share = lambda t: t["posts"] / max(1, data["totals"]["posts"])
    focus = sorted((t for t in data.get("focus") or []
                    if t["posts"] and (not t.get("person") or share(t) >= 0.15)),
                   key=lambda t: -t["posts"])
    if focus:
        t = focus[0]
        lean = ("부정 우세" if t["neg"] > t["pos"] else
                "긍정 우세" if t["pos"] > t["neg"] else "반응 엇갈려")
        head = "%s 관련 글 %d건, %s" % (t["label"], t["posts"], lean)
    else:
        top = data["top_terms"][0]["term"] if data["top_terms"] else None
        head = "자게 여론 '%s'" % (cur["grade"] or "판정 불가")
        if top:
            head += ", '%s' 언급 최다" % top
    reasons = ["%s 관련 글은 %d건으로, 긍정 %d건, 부정 %d건이었다." % (
        t["label"], t["posts"], t["pos"], t["neg"]) for t in focus[:3]]
    key = lambda p: (p.get("source"), p["uid"])
    ref_of = [[r for r in refs if key(r) in {key(h) for h in t["hot"]}] for t in focus[:3]]
    reasons.append("최근 %d시간 글 %d건, 긍정 %d, 중립 %d, 부정 %d" % (
        cur["hours"], cur["posts"], cur["pos"], cur["neu"], cur["neg"]))
    if cur["delta"] is not None:
        reasons.append("여론 지수 %+.2f, 직전 %d시간 대비 %+.2f" % (
            cur["index"], cur["hours"], cur["delta"]))
    ref_of += [[] for _ in range(len(reasons) - len(ref_of))]
    return {"headline": head, "reasons": reasons, "refs": ref_of, "engine": "template"}


def _analysis_for(conn, cfg, source, start, end):
    import analyze
    data = analyze.build_analysis(conn, start, end, cfg)
    data["source"] = source
    last = store.last_runs(conn, 1) if source != "all" else []
    data["last_run"] = dict(last[0]) if last else None
    data["llm_cost_total"] = store.llm_cost_total(conn) if source != "all" else None
    return data


SUMMARY_WINDOW = timedelta(hours=3)   # 헤드라인은 최근 3시간 글로 쓴다
SUMMARY_CACHE = common.DATA_DIR / "summary_cache.json"


def _mark_deleted(cfg, datas, shown) -> None:
    """리포트에 보이는 대표 글이 지워졌는지 매 실행 다시 확인하고, 지워진 글을 DB 에 적는다.
    결과는 datas[*]["_deleted"] = {(소스, 글번호)} 로 리포트에 넘긴다. 확인이 실패해도 리포트는 그린다."""
    rcfg = cfg.get("report") or {}
    deleted = set()
    by_src = {}
    for src, uid in shown:
        by_src.setdefault(src, []).append(uid)
    clients = {"inven": InvenClient, "dc": DcClient, "arca": ArcaClient}
    for src, uids in by_src.items():
        path = common.db_path(cfg, src) if src in common.SOURCES else None
        if path is None or not path.exists():
            continue
        try:
            with store.connect(path) as conn:
                store.init_db(conn)
                known = store.deleted_uids(conn, uids)
                todo = [u for u in dict.fromkeys(uids) if u not in known][:rcfg.get("check_deleted_max", 40)]
                gone = []
                if rcfg.get("check_deleted", True) and todo:
                    client = clients[src](cfg)
                    unknown = 0
                    for u in todo:
                        alive = client.check_alive(u)
                        if alive is False:
                            gone.append(u)
                        elif alive is None:
                            unknown += 1
                            if unknown >= 3:   # 차단(디시 Cloudflare 등)이면 나머지는 묻지 않는다
                                log.warning("%s 삭제 확인: 판단 불가 응답이 이어져 멈춘다", src)
                                break
                    store.mark_deleted(conn, gone)
                    log.info("%s 삭제 확인: %d건 중 삭제 %d건, 판단 불가 %d건", src, len(todo), len(gone), unknown)
                deleted |= {(src, u) for u in known | set(gone)}
        except Exception:
            log.error("%s 삭제 확인 실패 — 삭제 표시 없이 리포트를 그린다", src, exc_info=True)
    for d in datas.values():
        d["_deleted"] = deleted


def _report_sources(cfg) -> tuple:
    """리포트에 넣을 소스와 뺄 소스. 마지막 정시 실행에서 수집이 막힌(collect=blocked) 소스는 뺀다.
    막힌 동안 그 소스의 DB 는 그대로 두고, 수집이 다시 되면 다음 리포트부터 들어간다."""
    keep, blocked = [], []
    for src in common.SOURCES:
        path = common.db_path(cfg, src)
        row = None
        if path.exists():
            try:
                with store.connect(path) as conn:
                    store.init_db(conn)
                    row = conn.execute(
                        "SELECT error_summary FROM runs WHERE command='run' AND ended_at IS NOT NULL "
                        "ORDER BY run_id DESC LIMIT 1").fetchone()
            except Exception:
                log.error("%s 실행 기록을 읽지 못했다. 리포트에 넣는다", src, exc_info=True)
        if src != "inven" and row and "collect=blocked" in (row["error_summary"] or ""):
            blocked.append(src)
        else:
            keep.append(src)
    if blocked:
        log.warning("수집이 막힌 소스를 리포트에서 뺀다: %s", ", ".join(blocked))
    return tuple(keep), tuple(blocked)


def do_report(cfg, *, start, end, out_path=None, mask_authors=False):
    """소스별 분석 + 켜진 소스의 DB 를 합친 '전체' 분석을 한 리포트로 그린다."""
    import report as report_mod

    datas, recent = {}, {}   # recent: 헤드라인 전용 최근 3시간 분석
    sources, blocked = _report_sources(cfg)
    for src in sources:
        path = common.db_path(cfg, src)
        if not path.exists():
            log.warning("%s DB 가 없다 (%s) — 리포트에서 빈 칸으로 둔다", src, path)
            continue
        with store.connect(path) as conn:
            store.init_db(conn)
            datas[src] = _analysis_for(conn, cfg, src, start, end)
            recent[src] = _analysis_for(conn, cfg, src, end - SUMMARY_WINDOW, end)
    mem = store.merged_copy({s: common.db_path(cfg, s) for s in sources})
    try:
        datas["all"] = _analysis_for(mem, cfg, "all", start, end)
        recent["all"] = _analysis_for(mem, cfg, "all", end - SUMMARY_WINDOW, end)
    finally:
        mem.close()
    datas["all"]["llm_cost_total"] = sum(d["llm_cost_total"] or 0 for s, d in datas.items()
                                         if s != "all")
    # 헤드라인은 3시간 칸(0~2시, 3~5시 ...)마다 한 번만 새로 쓴다. 템플릿 대체본은 다시 시도한다
    slot = "%s %02d시" % (end.strftime("%Y-%m-%d"), end.hour // 3 * 3)
    cache = {}
    if SUMMARY_CACHE.exists():
        try:
            cache = json.loads(SUMMARY_CACHE.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.warning("헤드라인 캐시를 읽지 못했다 (%s) — 새로 쓴다", e)
    for src, d in datas.items():
        d["generated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        d["mask_authors"] = mask_authors
        hit = cache.get(src)
        # '전체'는 합친 소스가 달라졌으면 다시 쓴다 (꺼진 소스의 글이 헤드라인에 남지 않게)
        d["_sources"], d["_blocked"] = list(sources), list(blocked)
        same = src != "all" or (hit or {}).get("sources") == list(sources)
        if hit and same and hit.get("slot") == slot and hit.get("engine") == "llm":
            d["summary"] = hit
            log.info("%s 헤드라인: %s 칸에 쓴 것을 다시 쓴다", src, slot)
            continue
        r = recent[src]
        r["current"] = d["current"]   # 직전 3시간 대비는 긴 구간 분석에만 있다
        d["summary"] = {**_summarize(r, cfg), "slot": slot}
        if src == "all":
            d["summary"]["sources"] = list(sources)
        cache[src] = d["summary"]
    try:
        SUMMARY_CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log.error("헤드라인 캐시 저장 실패 (%s): %s — 다음 실행에서 새로 쓴다", SUMMARY_CACHE, e)

    _mark_deleted(cfg, datas, report_mod.displayed_posts(datas))

    html = report_mod.render(datas, cfg)
    common.ensure_dirs()
    archive = REPORTS_DIR / ("report_%s.html" % end.strftime("%Y%m%d_%H"))
    latest = Path(out_path) if out_path else REPORTS_DIR / "latest.html"
    for target in {archive, latest}:
        try:
            target.write_text(html, encoding="utf-8")
        except OSError as e:
            log.error("리포트 쓰기 실패 (%s): %s", target, e)
            raise
    kw_page = latest.parent / "keywords.html"   # 승인 대기 키워드 대시보드
    kw_page.write_text(report_mod.render_keywords(datas["all"], report_mod.keyword_flags(datas)),
                       encoding="utf-8")
    # 여론조사는 메인 페이지 종합 요약 아래로 옮겼다. 예전 주소는 그 자리로 보낸다
    (latest.parent / "query.html").write_text(report_mod.render_query(datas["all"]), encoding="utf-8")
    log.info("리포트 생성: %s (아카이브 %s, 키워드 대시보드 %s, 여론조사는 메인 #kq)",
             latest, archive.name, kw_page.name)
    return latest


def do_publish(cfg, html_path: Path) -> str | None:
    """latest.html 을 Cloudflare Pages 에 index.html 로 올린다. 꺼져 있으면 None."""
    import shutil
    import subprocess
    pub = cfg.get("publish") or {}
    if not pub.get("enabled"):
        log.info("웹 게시 꺼짐 (config publish.enabled=false), 건너뜀")
        return None
    npx = shutil.which("npx")
    if not npx:
        raise RuntimeError("npx 를 찾을 수 없다 (Node.js 설치 필요)")
    stage = common.DATA_DIR / "publish"
    stage.mkdir(exist_ok=True)
    shutil.copyfile(html_path, stage / "index.html")
    for extra in ("keywords.html", "query.html"):
        page = html_path.parent / extra
        if page.exists():
            shutil.copyfile(page, stage / extra)
    r = subprocess.run([npx, "--yes", "wrangler", "pages", "deploy", str(stage),
                        "--project-name", pub["project"], "--branch", "main",
                        "--commit-dirty=true"],
                       cwd=str(common.BASE_DIR),   # wrangler 는 cwd 의 functions/ 를 함께 올린다
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=300)
    if r.returncode:
        tail = (r.stderr or r.stdout or "").strip()[-800:]
        log.error("웹 게시 실패 (exit %d): %s", r.returncode, tail)
        raise RuntimeError("wrangler exit %d" % r.returncode)
    import re
    found = re.findall(r"https://\S+\.pages\.dev", r.stdout or "")
    url = pub.get("url") or "https://%s.pages.dev" % pub["project"]
    log.info("웹 게시 완료: %s (이번 배포 %s)", url, found[-1] if found else "URL 출력 없음")
    return url


def cmd_publish(args, cfg):
    url = do_publish(cfg, REPORTS_DIR / "latest.html")
    print("게시: %s" % (url or "꺼짐 (config publish.enabled)"))


# ---------------------------------------------------------------- 명령

def cmd_collect(args, cfg):
    start, end = resolve_period(args, cfg)
    incremental = start is None
    if incremental:
        end = datetime.now()
        log.info("기간 미지정 — 증분 수집 모드")
    src = cfg["sources"][args.source]
    with store.connect(common.db_path(cfg, args.source)) as conn:
        store.init_db(conn)
        run_id = store.start_run(conn, "collect")
        try:
            res = do_collect(conn, cfg, start=start, end=end or datetime.now(),
                             max_pages=(args.max_pages or src.get("max_pages")
                                        or cfg["collect"]["max_pages"]),
                             source=args.source,
                             body_mode=args.body or src.get("body", "hot"), with_comments=not args.no_comments,
                             delay=args.delay, incremental=incremental,
                             hot_limit=args.hot_limit, max_seconds=args.max_seconds)
        except Exception:
            store.finish_run(conn, run_id, status="failed", errors=1,
                             error_summary="collect_crashed")
            raise
        store.finish_run(
            conn, run_id, pages=res["pages"], new_posts=res["new_posts"],
            new_comments=res["new_comments"], requests=res["requests"],
            skipped=res["skipped"], errors=res["errors"],
            error_summary=res["error_summary"], status=res["status"])
    _print_collect(res)
    return res


def _print_collect(res):
    print("수집 완료 — 상태 %s (중단 사유: %s)" % (res["status"], res["stop_reason"]))
    print("  페이지 %d / 요청 %d / 글 %d (신규 %d) / 댓글 신규 %d"
          % (res["pages"], res["requests"], res["collected"],
             res["new_posts"], res["new_comments"]))
    print("  추정 시각 %d건 / 건너뜀 %d / 삭제·블라인드 %d / 오류 %d"
          % (res["interpolated"], res["skipped"], res["deleted"], res["errors"]))
    if res["error_summary"]:
        print("  오류 내역: %s" % res["error_summary"])
    if res["skipped_uids"]:
        shown = ", ".join(str(u) for u in res["skipped_uids"][:15])
        more = "" if len(res["skipped_uids"]) <= 15 else " ..."
        print("  건너뛴 글번호: %s%s" % (shown, more))
    if res["markup_error"]:
        print("  [중단] 마크업 변경: %s" % res["markup_error"])


def cmd_analyze(args, cfg):
    start, end = resolve_period(args, cfg,
                               default_hours=cfg["report"]["default_hours"])
    with store.connect(common.db_path(cfg, args.source)) as conn:
        store.init_db(conn)
        run_id = store.start_run(conn, "analyze")
        try:
            res = do_analyze(conn, cfg, start=start, end=end,
                             reanalyze=args.reanalyze, use_llm=not args.no_llm,
                             do_learn=not args.no_learn)
        except Exception:
            store.finish_run(conn, run_id, status="failed", errors=1,
                             error_summary="analyze_crashed")
            raise
        store.finish_run(
            conn, run_id, llm_calls=res["llm_calls"], llm_cost=res["llm_cost"],
            terms_promoted=res["terms_promoted"],
            error_summary=res["llm_failures"],
            degraded_reason=res["degraded_reason"],
            status="partial" if res["degraded_reason"] else "ok")
    print("감성 판정 완료 — 사전 %d건, LLM 재판정 %d건 (호출 %d, $%.5f)"
          % (res["lexicon"], res["llm"], res["llm_calls"], res["llm_cost"]))
    if res["terms_promoted"]:
        print("  학습 승격 %d건 (review-learned 로 확인)" % res["terms_promoted"])
    if res["degraded_reason"]:
        print("  [강등] %s — 리포트에 사전 전용 배지가 표시된다"
              % res["degraded_reason"])
    if res["llm_failures"]:
        print("  LLM 실패 내역: %s" % res["llm_failures"])
    return res


def cmd_report(args, cfg):
    start, end = resolve_period(args, cfg,
                               default_hours=cfg["report"]["default_hours"])
    path = do_report(cfg, start=start, end=end, out_path=args.out,
                     mask_authors=args.mask_authors)
    print("리포트: %s" % path)
    if args.open:
        webbrowser.open(path.resolve().as_uri())
    return path


def cmd_run(args, cfg):
    """스케줄러 진입점. 소스마다 수집·분석하고(각자 runs 행), 마지막에 통합 리포트를
    만든다. 어떤 단계가 실패해도 다음 단계를 진행하고, 실패를 기록한 뒤 종료코드 0으로
    끝낸다. 실패를 삼키는 것이 아니라 기록한 뒤 스케줄러에만 성공으로 보고하는 것이다."""
    hours = args.hours or cfg["report"]["default_hours"]
    end = datetime.now()
    start = end - timedelta(hours=hours)
    all_problems = []

    _sync_decisions(cfg)   # 웹에서 보낸 키워드 결정을 먼저 적용한다. 실패해도 계속한다

    for src in reversed(common.SOURCES):   # 인벤을 마지막에: 리포트 결과를 인벤 run 에 적는다
        problems = []
        with store.connect(common.db_path(cfg, src)) as conn:
            store.init_db(conn)
            run_id = store.start_run(conn, "run")
            conn.commit()
            fields = {"status": "ok"}
            _run_collect_analyze(conn, cfg, src, start, end, fields, problems)
            if src == "inven":
                conn.commit()   # 리포트가 다른 연결로 같은 DB 에 쓴다 (keyword_hits)
                try:
                    html = do_report(cfg, start=start, end=end)
                except Exception as e:
                    html = None
                    problems.append("report_crashed:%s" % type(e).__name__)
                    log.error("리포트 생성이 실패했다", exc_info=True)
                if html:
                    try:
                        do_publish(cfg, html)
                    except Exception as e:
                        problems.append("publish_failed:%s" % type(e).__name__)
                        log.error("웹 게시가 실패했다", exc_info=True)
            if problems:
                # 단계가 failed 를 보고했으면 run 도 failed 다. 낮춰 적지 않는다
                fields["status"] = "failed" if any(
                    ("crashed" in p) or ("=failed" in p) for p in problems) else "partial"
                fields["error_summary"] = "; ".join(problems)[:500]
                fields["errors"] = fields.get("errors", 0) + len(problems)
            store.finish_run(conn, run_id, **fields)
        all_problems += ["%s:%s" % (src, p) for p in problems]

    if all_problems:
        log.error("run 요약: 문제 %s", "; ".join(all_problems))
        print("run 완료(문제 있음): %s" % "; ".join(all_problems))
    else:
        log.info("run 요약: 상태 ok, 문제 없음")
        print("run 완료: 정상")
    return 0


def _sync_decisions(cfg) -> None:
    try:
        import decisions
        res = decisions.sync(cfg)
        if res["fetched"]:
            log.info("웹 결정 동기화: %s", res)
    except Exception:
        log.error("웹 결정 동기화가 실패했다. 기존 실행은 계속한다", exc_info=True)


def cmd_sync_decisions(args, cfg):
    import decisions
    res = decisions.sync(cfg)
    print("결정 동기화: 받음 %(fetched)d, 적용 %(applied)d, 실패 %(failed)d, 중복 %(skipped)d, 회신 %(acked)d" % res)
    return 0


def _run_collect_analyze(conn, cfg, src, start, end, fields, problems):
    scfg = cfg["sources"][src]
    incremental = store.max_uid(conn) is not None
    if not incremental:
        # 빈 DB 를 증분으로 훑으면 목록 끝까지 가서 시간 제한에 걸린다
        log.warning("%s DB 가 비어 있다. 최근 3시간만 받는다 (과거는 backfill 로)", src)
    try:
        res = do_collect(conn, cfg, start=None if incremental else end - timedelta(hours=3),
                         end=end, source=src,
                         max_pages=scfg.get("max_pages") or cfg["collect"]["max_pages"],
                         body_mode=scfg.get("body", "hot"), with_comments=True,
                         incremental=incremental)
        fields.update(pages=res["pages"], new_posts=res["new_posts"],
                      new_comments=res["new_comments"], requests=res["requests"],
                      skipped=res["skipped"], errors=res["errors"])
        if res["status"] != "ok":
            st = res["status"]
            if not res["new_posts"] and "http_403" in (res["error_summary"] or ""):
                # 디시 Cloudflare 확인 화면처럼 사이트가 막았다. 실행 실패로 보지 않고, 막힌 동안
                # 이 소스는 리포트에서 뺀다 (_report_sources). 다음 실행이 성공하면 다시 넣는다
                st = "blocked"
                log.warning("%s 수집이 막혔다 (HTTP 403). 이 소스를 리포트에서 뺀다", src)
            problems.append("collect=%s(%s)" % (st, res["error_summary"] or "-"))
    except Exception as e:
        problems.append("collect_crashed:%s" % type(e).__name__)
        log.error("%s 수집 단계가 실패했다. 기존 DB 로 계속한다", src, exc_info=True)

    try:
        ares = do_analyze(conn, cfg, start=start, end=end)
        fields.update(llm_calls=ares["llm_calls"], llm_cost=ares["llm_cost"],
                      terms_promoted=ares["terms_promoted"])
        if ares["degraded_reason"]:
            fields["degraded_reason"] = ares["degraded_reason"]
            problems.append("analyze_degraded=%s" % ares["degraded_reason"])
    except Exception as e:
        problems.append("analyze_crashed:%s" % type(e).__name__)
        log.error("%s 감성 분석 단계가 실패했다. 리포트는 계속 만든다", src, exc_info=True)


def cmd_backfill(args, cfg):
    """과거 구간 수집. collect 와 같은 경로를 쓰지만 기간을 반드시 요구한다 —
    기간 없는 backfill 은 증분 수집과 구분되지 않아 의도를 알 수 없다."""
    if not (args.days or args.hours or args.from_):
        raise SystemExit(
            "backfill 은 기간이 필요하다: --days 7 / --hours 12 / --from ... --to ...")
    return cmd_collect(args, cfg)


def _run_state(r) -> str:
    """종료 기록 없이 50분 넘은 running 은 강제 종료된 것이다 (스케줄러 시간 제한 등)."""
    if r["status"] == "running" and r["ended_at"] is None:
        started = common.parse_ts(r["started_at"])
        if started and datetime.now() - started > timedelta(minutes=50):
            return "중단됨"
    return r["status"]


def cmd_status(args, cfg):
    import analyze
    end = datetime.now()
    start = end - timedelta(hours=cfg["report"]["default_hours"])
    s, e = start.strftime(TS_FMT), end.strftime(TS_FMT)

    with store.connect(common.db_path(cfg, args.source)) as conn:
        store.init_db(conn)
        total_posts = store.count_posts(conn)
        total_cmts = store.count_comments(conn)
        oldest = conn.execute("SELECT MIN(posted_at) AS m FROM posts").fetchone()["m"]
        newest = conn.execute("SELECT MAX(posted_at) AS m FROM posts").fetchone()["m"]
        tsrc = store.time_source_counts(conn, "0000", "9999")
        engines = store.engine_counts(conn, s, e)
        hit, scored = store.lexicon_coverage(conn, s, e)
        cost = store.llm_cost_total(conn)
        runs = store.last_runs(conn, 5)
        lex = common.load_json(common.LEXICON_PATH, "lexicon.json")
        import learn as learn_mod
        review = learn_mod.review(conn, cfg)

    print("== DB 현황 ==")
    print("  글 %d / 댓글 %d" % (total_posts, total_cmts))
    print("  기간 %s ~ %s" % (oldest or "-", newest or "-"))
    print("  시각 출처: %s" % (", ".join("%s=%d" % kv for kv in sorted(tsrc.items()))
                            or "-"))
    print("\n== 최근 %d시간 품질 ==" % cfg["report"]["default_hours"])
    print("  사전 커버리지: %s" % (("%.1f%% (%d/%d)" % (100 * hit / scored, hit, scored))
                              if scored else "판정된 글 없음"))
    print("  LLM 재판정 비율: %s"
          % (("%.1f%%" % (100 * engines.get("llm", 0) / scored)) if scored else "-"))
    print("  엔진 분포: %s" % (", ".join("%s=%d" % kv for kv in sorted(engines.items()))
                           or "-"))
    print("\n== 학습 현황 ==")
    print("  learned %d / ambiguous %d / 반어마커 %d"
          % (len(lex.get("learned") or {}), len(lex.get("ambiguous") or {}),
             len(lex.get("irony_markers") or [])))
    print("  승인 대기: candidates %d, discovered %d"
          % (len(review["candidates"]), len(review["discovered"])))
    print("  승격 대기(통계 미달): %d" % review["pending_terms"])
    print("  누적 LLM 비용: $%.4f" % cost)
    print("\n== 최근 실행 ==")
    for r in runs:
        print("  #%d %-8s %s  상태=%-7s 글+%d 댓글+%d 요청%d 오류%d %s"
              % (r["run_id"], r["command"] or "-", r["started_at"], _run_state(r),
                 r["new_posts"] or 0, r["new_comments"] or 0, r["requests"] or 0,
                 r["errors"] or 0,
                 ("[%s]" % r["error_summary"]) if r["error_summary"] else ""))
        if r["degraded_reason"]:
            print("        강등: %s" % r["degraded_reason"])
    if not runs:
        print("  (실행 기록 없음)")
    return 0


def cmd_review_learned(args, cfg):
    import learn as learn_mod
    with store.connect(common.db_path(cfg, args.source)) as conn:
        store.init_db(conn)
        r = learn_mod.review(conn, cfg)

    print("== learned (사전에 반영됨, %d건) ==" % len(r["learned"]))
    for term, info in r["learned"][:args.limit]:
        print("  %-12s %+6.2f  n=%-4d agree=%.2f  %s ~ %s"
              % (term, info["score"], info.get("n", 0), info.get("agree", 0),
                 info.get("first_seen", "-")[:16], info.get("last_seen", "-")[:16]))
    print("\n== ambiguous (극성 상충, 사전 미반영 — LLM 으로 보내는 신호, %d건) =="
          % len(r["ambiguous"]))
    for term, info in r["ambiguous"][:args.limit]:
        print("  %-12s n=%-4d pos=%-3d neg=%-3d  %s"
              % (term, info.get("n", 0), info.get("pos", 0), info.get("neg", 0),
                 info.get("note", "")))
    print("\n== 승인 대기 candidates (집계 미반영, %d건) ==" % len(r["candidates"]))
    for gid, term in r["candidates"][:args.limit]:
        print("  %-12s → 그룹 %s" % (term, gid))
    print("\n== 승인 대기 discovered (집계 미반영, %d건) ==" % len(r["discovered"]))
    for d in r["discovered"][:args.limit]:
        print("  %-12s n=%-4d 평균감성 %+.2f  최초 %s"
              % (d.get("term"), d.get("n", 0), d.get("avg_sentiment", 0),
                 (d.get("first_seen") or "-")[:16]))
    print("\n승격 대기(통계 미달): %d건" % r["pending_terms"])
    print("\n승격: promote-terms <표현...> / promote-keyword <주제어> --group <id>")
    print("거절: reject-term <표현...> / reject-topic <주제어...>, 이동: move-keyword <주제어> --group <id>")
    return 0


def cmd_promote_terms(args, cfg):
    import learn as learn_mod
    moved = learn_mod.promote_terms(cfg, args.terms)
    print("%d건을 사람 편집 사전으로 승격했다" % moved)
    return 0


def cmd_promote_keyword(args, cfg):
    import learn as learn_mod
    ok = learn_mod.promote_keyword(cfg, args.term, args.group)
    print("승격 %s" % ("완료 — 다음 analyze 부터 집계에 반영된다" if ok else "실패"))
    return 0


def cmd_remove_keyword(args, cfg):
    import learn as learn_mod
    ok = learn_mod.remove_keyword(cfg, args.term)
    print("제거 %s" % ("완료 — 다음 analyze 부터 집계에서 빠진다" if ok else "실패"))
    return 0 if ok else 1


def cmd_move_keyword(args, cfg):
    import learn as learn_mod
    ok = learn_mod.move_keyword(cfg, args.term, args.group)
    print("이동 %s" % ("완료" if ok else "실패"))
    return 0 if ok else 1


def cmd_reject_topic(args, cfg):
    import learn as learn_mod
    n = learn_mod.reject(cfg, args.topics, kind="topics")
    print("%d건을 주제어 거절 목록에 넣고 승인 대기에서 뺐다" % n)
    return 0


def cmd_reject_term(args, cfg):
    import learn as learn_mod
    n = learn_mod.reject(cfg, args.terms, kind="terms")
    print("%d건을 거절 목록에 넣었다" % n)
    return 0


TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>로스트아크 인벤 자유게시판 여론 분석 (매시간)</Description>
    <Author>%(author)s</Author>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>%(start)s</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
      <Repetition>
        <Interval>PT1H</Interval>
        <Duration>P1D</Duration>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </CalendarTrigger>
  </Triggers>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT40M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <StartWhenAvailable>true</StartWhenAvailable>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>%(python)s</Command>
      <Arguments>%(script)s run</Arguments>
      <WorkingDirectory>%(workdir)s</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def cmd_make_task_xml(args, cfg):
    import getpass
    tomorrow = (datetime.now() + timedelta(days=1)).replace(
        hour=0, minute=5, second=0, microsecond=0)
    xml = TASK_XML % {
        "author": getpass.getuser(),
        "start": tomorrow.strftime("%Y-%m-%dT%H:%M:%S"),
        "python": sys.executable,
        "script": str(common.BASE_DIR / "loa_opinion.py"),
        "workdir": str(common.BASE_DIR),
    }
    out = Path(args.out) if args.out else common.BASE_DIR / "작업스케줄러_등록.xml"
    try:
        out.write_text(xml, encoding="utf-16")
    except OSError as e:
        log.error("작업 스케줄러 XML 쓰기 실패 (%s): %s", out, e)
        raise
    print("작업 스케줄러 XML 생성: %s" % out)
    print("등록:  schtasks /Create /TN \"로아여론분석\" /XML \"%s\"" % out)
    print("\n주의: claude -p 가 OAuth 자격증명을 읽어야 하므로 현재 사용자 계정")
    print("컨텍스트로 등록된다. 비대화형 실행에서 인증이 안 되면 수집·리포트는")
    print("그대로 돌고 감성만 사전 전용으로 강등된다 (로그와 리포트 배지로 드러남).")
    return 0


# ----------------------------------------------------------------- main

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="loa_opinion",
        description="로스트아크 인벤 자유게시판 여론 분석")
    p.add_argument("--verbose", action="store_true", help="DEBUG 로그까지 출력")
    p.add_argument("--source", choices=common.ALL_SOURCES, default="inven",
                   help="collect/analyze/status 대상 (run/report 는 켜진 소스 전부)")
    sub = p.add_subparsers(dest="command", required=True)

    def add_period(sp):
        sp.add_argument("--hours", type=int, help="최근 N시간")
        sp.add_argument("--days", type=int, help="최근 N일")
        sp.add_argument("--from", dest="from_", metavar="YYYY-MM-DD[ HH]")
        sp.add_argument("--to", metavar="YYYY-MM-DD[ HH]")

    c = sub.add_parser("collect", help="게시판 수집 (기간 미지정 시 증분)")
    add_period(c)
    c.add_argument("--max-pages", type=int)
    c.add_argument("--body", choices=["hot", "all", "none"], default=None,
                   help="본문·댓글 심층 수집 범위 (기본: 인벤 hot, 아카·디시 all)")
    c.add_argument("--no-comments", action="store_true")
    c.add_argument("--delay", type=float, help="요청 간 지연(초)")
    c.add_argument("--max-seconds", type=int,
                   help="수집 전체 시간 상한(초). 기본 config collect.max_seconds")
    c.add_argument("--hot-limit", type=int,
                   help="심층 수집 시간당 상한 (기본 config.collect.hot_max_per_hour)")
    c.set_defaults(func=cmd_collect)

    b = sub.add_parser("backfill", help="과거 구간 수집 (앵커 보간)")
    add_period(b)
    b.add_argument("--max-pages", type=int)
    b.add_argument("--body", choices=["hot", "all", "none"], default=None)
    b.add_argument("--no-comments", action="store_true")
    b.add_argument("--delay", type=float)
    b.add_argument("--hot-limit", type=int)
    b.add_argument("--max-seconds", type=int, default=0,
                   help="시간 상한(초). backfill 은 기본 무제한(0)")
    b.set_defaults(func=cmd_backfill)

    a = sub.add_parser("analyze", help="감성 판정 + 학습 승격")
    add_period(a)
    a.add_argument("--reanalyze", action="store_true", help="이미 판정된 것도 다시")
    a.add_argument("--no-llm", action="store_true", help="사전 전용")
    a.add_argument("--no-learn", action="store_true", help="학습 환류 끄기")
    a.set_defaults(func=cmd_analyze)

    r = sub.add_parser("report", help="HTML 리포트 생성")
    add_period(r)
    r.add_argument("--out", help="출력 경로 (기본 reports/latest.html)")
    r.add_argument("--mask-authors", action="store_true", help="작성자 닉네임 마스킹")
    r.add_argument("--open", action="store_true", help="생성 후 브라우저로 열기")
    r.set_defaults(func=cmd_report)

    rn = sub.add_parser("run", help="스케줄러 진입점 (수집→분석→리포트)")
    rn.add_argument("--hours", type=int)
    rn.set_defaults(func=cmd_run)

    s = sub.add_parser("status", help="DB·품질·학습 현황")
    s.set_defaults(func=cmd_status)

    rl = sub.add_parser("review-learned", help="학습 항목 검토")
    rl.add_argument("--limit", type=int, default=25)
    rl.set_defaults(func=cmd_review_learned)

    pt = sub.add_parser("promote-terms", help="learned → 사람 편집 사전")
    pt.add_argument("terms", nargs="+")
    pt.set_defaults(func=cmd_promote_terms)

    pk = sub.add_parser("promote-keyword", help="승인 대기 주제어 → 그룹 terms")
    pk.add_argument("term")
    pk.add_argument("--group", required=True)
    pk.set_defaults(func=cmd_promote_keyword)
    rk = sub.add_parser("remove-keyword", help="그룹 terms 에서 제거 (이력에 기록)")
    rk.add_argument("term")
    rk.set_defaults(func=cmd_remove_keyword)

    mk = sub.add_parser("move-keyword", help="승인 대기 주제어 → 다른 그룹 후보")
    mk.add_argument("term")
    mk.add_argument("--group", required=True)
    mk.set_defaults(func=cmd_move_keyword)

    rp = sub.add_parser("reject-topic", help="주제어 거절 (승인 대기에서 삭제)")
    rp.add_argument("topics", nargs="+")
    rp.set_defaults(func=cmd_reject_topic)

    rt = sub.add_parser("reject-term", help="거절 목록에 추가")
    rt.add_argument("terms", nargs="+")
    rt.set_defaults(func=cmd_reject_term)

    mt = sub.add_parser("make-task-xml", help="작업 스케줄러 XML 생성")
    mt.add_argument("--out")
    mt.set_defaults(func=cmd_make_task_xml)

    sd = sub.add_parser("sync-decisions", help="웹에서 보낸 키워드 결정을 받아 적용")
    sd.set_defaults(func=cmd_sync_decisions)

    pb = sub.add_parser("publish", help="latest.html 을 Cloudflare Pages 에 게시")
    pb.set_defaults(func=cmd_publish)

    return p


def main(argv=None) -> int:
    # 파이프·스케줄러로 나가면 cp949 가 기본이라 '—' 같은 문자에서 print 가 죽는다
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    common.setup_logging(verbose=args.verbose)
    try:
        cfg = common.load_config()
    except Exception:
        log.error("설정을 읽을 수 없어 시작할 수 없다", exc_info=True)
        return 2
    if args.source not in common.SOURCES:
        log.error("%s 소스는 꺼져 있다 (config.json 의 sources.%s.enabled)", args.source, args.source)
        return 2

    # run 은 스케줄러가 실패를 누적하지 않도록 항상 0 으로 끝낸다.
    # 그 외 명령은 실패를 종료코드로 알린다.
    try:
        result = args.func(args, cfg)
    except SystemExit:
        raise
    except KeyboardInterrupt:
        log.warning("사용자 중단 (Ctrl+C)")
        return 130
    except Exception as e:
        log.error("%s 명령이 실패했다: %s", args.command, e, exc_info=True)
        if args.command == "run":
            print("run 실패 — 로그를 확인해라 (logs/collect.log)")
            return 0
        traceback.print_exc(limit=0)
        return 1
    return result if isinstance(result, int) else 0


if __name__ == "__main__":
    sys.exit(main())
