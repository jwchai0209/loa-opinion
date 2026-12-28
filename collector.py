"""인벤 자유게시판 수집.

세션은 반드시 공유한다 — 댓글 JSON API 가 글 페이지 GET 으로 받은 쿠키를 요구한다.
모든 재시도·백오프·건너뜀은 로그로 남긴다 (계획 9번: 조용한 실패 금지).
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

from common import (FAILED_HTML_DIR, TS_FMT, get_logger, save_failed_payload)

log = get_logger("collector")

LEVEL_RE = re.compile(r"/level/\d+/lv(\d+)\.gif")
UID_RE = re.compile(r"/(\d+)(?:\?|$)")
HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
MMDD_RE = re.compile(r"^(\d{1,2})-(\d{1,2})$")
TAG_RE = re.compile(r"<[^>]+>")


class MarkupChanged(Exception):
    """목록 구조가 바뀌어 파싱이 불가능할 때. 조용히 빈 결과를 넘기지 않는다."""


class TimeBudgetExceeded(RuntimeError):
    """전체 시간 상한(collect.max_seconds)을 넘었다. 호출자는 지금까지 받은 것을 저장하고 멈춘다."""


@dataclass
class Stats:
    requests: int = 0
    pages: int = 0
    skipped: int = 0
    errors: int = 0
    error_kinds: dict = field(default_factory=dict)
    skipped_uids: list = field(default_factory=list)

    def note_error(self, kind: str) -> None:
        self.errors += 1
        self.error_kinds[kind] = self.error_kinds.get(kind, 0) + 1

    def note_skip(self, kind: str, uid=None) -> None:
        self.skipped += 1
        self.error_kinds[kind] = self.error_kinds.get(kind, 0) + 1
        if uid is not None and len(self.skipped_uids) < 200:
            self.skipped_uids.append(uid)

    def summary(self) -> str:
        if not self.error_kinds:
            return ""
        return ", ".join("%s=%d" % kv for kv in sorted(self.error_kinds.items()))


class InvenClient:
    PAGE_FMT = "%s?p=%d"
    SKIP_EMPTY_COMMENTS = False   # True 면 목록의 댓글 수가 0 인 글은 댓글 요청을 생략한다

    def __init__(self, cfg: dict):
        board = cfg["board"]
        coll = cfg["collect"]
        self.come_idx = board["come_idx"]
        self.list_url = board["list_url"]
        self.detail_url = board["detail_url"]
        self.comment_api = board["comment_api"]
        self.delay = coll["delay"]
        self.jitter = coll["jitter"]
        self.timeout = coll["timeout"]
        self.max_retries = coll["max_retries"]
        self.max_consecutive_failures = coll["max_consecutive_failures"]
        self.stats = Stats()
        self._consecutive = 0
        self.deadline = None   # time.monotonic() 기준 전체 시간 상한. None 이면 무제한

        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": board["user_agent"],
            "Accept-Language": "ko-KR,ko;q=0.9",
        })

    # ------------------------------------------------------------ fetch

    # 글이 남아 있는지 한 번만 묻는다. 지워진 글은 404/410 이다 (인벤 실측: 없는 글 404).
    # 403 은 디시처럼 Cloudflare 확인 화면일 수 있어 삭제로 보지 않는다.
    GONE_STATUS = (404, 410)
    GONE_TEXT = ("삭제된 게시물", "존재하지 않는 게시물", "게시물이 삭제", "삭제되었습니다")

    def check_alive(self, uid: int):
        """True = 있음, False = 지워짐, None = 알 수 없음 (네트워크 실패, 차단). 재시도하지 않는다."""
        url = self.detail_url.format(uid=uid)
        self._sleep()
        try:
            resp = self.session.get(url, timeout=self.timeout, allow_redirects=True,
                                    headers={"Referer": self.list_url})
        except requests.RequestException as e:
            log.warning("삭제 확인 실패 %s — %s", url, e)
            return None
        if resp.status_code in self.GONE_STATUS:
            return False
        if resp.status_code != 200:
            log.info("삭제 확인: HTTP %d 는 판단하지 않는다 %s", resp.status_code, url)
            return None
        resp.encoding = "utf-8"
        head = resp.text[:6000]
        if len(resp.text) < 6000 and any(t in head for t in self.GONE_TEXT):
            return False
        return True

    def set_budget(self, seconds) -> None:
        self.deadline = time.monotonic() + seconds if seconds else None

    def time_left(self):
        return None if self.deadline is None else self.deadline - time.monotonic()

    def check_budget(self) -> None:
        left = self.time_left()
        if left is not None and left <= 0:
            raise TimeBudgetExceeded("전체 시간 상한을 넘었다")

    def _sleep(self) -> None:
        time.sleep(self.delay + random.uniform(0, self.jitter))

    def _request(self, method: str, url: str, *, what: str,
                 gone_is_normal: bool = False, **kw):
        """재시도·백오프 포함 요청. 최종 실패 시 None 을 돌려주고 반드시 로그를 남긴다.

        gone_is_normal: 404/403 을 오류가 아니라 '삭제·블라인드된 글'로 본다.
        지워진 글 몇 건 때문에 매 실행이 partial 이 되면 상태 신호가 무의미해진다.
        """
        for attempt in range(1, self.max_retries + 1):
            self.check_budget()
            self._sleep()
            self.stats.requests += 1
            left = self.time_left()
            # 남은 시간보다 오래 걸리는 요청은 만들지 않는다
            timeout = self.timeout if left is None else max(1.0, min(self.timeout, left))
            try:
                resp = self.session.request(
                    method, url, timeout=timeout, **kw)
            except requests.Timeout:
                log.warning("%s 타임아웃 (%d/%d) %s",
                            what, attempt, self.max_retries, url)
                self.stats.note_error("timeout")
            except requests.RequestException as e:
                log.warning("%s 요청 실패 (%d/%d) %s — %s",
                            what, attempt, self.max_retries, url, e)
                self.stats.note_error("request_error")
            else:
                if resp.status_code == 200:
                    self._consecutive = 0
                    return resp
                if resp.status_code in (429, 500, 502, 503, 504):
                    backoff = 2 ** attempt
                    log.warning("%s HTTP %d (%d/%d) — %ds 후 재시도 %s",
                                what, resp.status_code, attempt,
                                self.max_retries, backoff, url)
                    self.stats.note_error("http_%d" % resp.status_code)
                    time.sleep(backoff)
                    continue
                if gone_is_normal and resp.status_code in (403, 404, 410):
                    self.stats.note_skip("deleted_or_blinded")
                    log.warning("%s HTTP %d — 삭제·블라인드된 글로 본다 %s",
                                what, resp.status_code, url)
                    self._consecutive = 0
                    return None
                log.error("%s HTTP %d — 재시도하지 않는다 %s",
                          what, resp.status_code, url)
                self.stats.note_error("http_%d" % resp.status_code)
                break

        self._consecutive += 1
        log.error("%s 최종 실패 (연속 실패 %d/%d) %s",
                  what, self._consecutive, self.max_consecutive_failures, url)
        if self._consecutive >= self.max_consecutive_failures:
            raise RuntimeError(
                "연속 %d회 요청 실패 — 수집을 중단한다 (마지막: %s)"
                % (self._consecutive, url))
        return None

    # ------------------------------------------------------- list parse

    def fetch_list_page(self, page: int):
        """목록 한 페이지를 파싱해 글 dict 리스트를 돌려준다."""
        url = self.PAGE_FMT % (self.list_url, page)
        resp = self._request("GET", url, what="목록 p%d" % page)
        if resp is None:
            return None
        resp.encoding = "utf-8"
        html = resp.text
        try:
            rows = self._parse_list(html, page)
        except MarkupChanged:
            save_failed_payload(
                FAILED_HTML_DIR,
                "list_p%d_%s.html" % (page, _url_hash(url)), html)
            raise
        self.stats.pages += 1
        return rows

    def _parse_list(self, html: str, page: int) -> list:
        soup = BeautifulSoup(html, "lxml")
        table = soup.select_one("div.board-list table tbody")
        if table is None:
            raise MarkupChanged(
                "목록 테이블(div.board-list table tbody)을 찾을 수 없다 — "
                "마크업이 바뀐 것으로 보인다 (p%d)" % page)

        trs = table.find_all("tr", recursive=False)
        rows = []
        notices = 0
        for tr in trs:
            classes = tr.get("class") or []
            if "notice" in classes:
                notices += 1
                continue
            row = self._parse_row(tr, page)
            if row is not None:
                rows.append(row)

        if not rows:
            raise MarkupChanged(
                "p%d 에서 공지 %d건 외 일반 글이 0건 파싱됐다 — "
                "마크업 변경 또는 차단 가능성" % (page, notices))
        return rows

    def _parse_row(self, tr, page: int):
        """한 행 파싱. 필수 필드가 비면 None 을 돌려주고 건너뜀을 기록한다."""
        link = tr.select_one("td.tit a.subject-link")
        num = tr.select_one("td.num span")
        user = tr.select_one("td.user span.layerNickName")
        date_td = tr.select_one("td.date")

        # 글번호를 먼저 읽는다 — 건너뛸 때 어떤 글이 빠졌는지 남길 수 있어야 한다
        uid = None
        if num is not None and num.get_text(strip=True).isdigit():
            uid = int(num.get_text(strip=True))
        elif link is not None:
            m = UID_RE.search(link.get("href") or "")
            if m:
                uid = int(m.group(1))

        missing = [n for n, v in (("글번호", num), ("제목링크", link),
                                  ("작성자", user), ("시각", date_td)) if v is None]
        if missing:
            self.stats.note_skip("row_missing_field", uid)
            log.warning("p%d 행 파싱 건너뜀 — uid=%s, 없는 필드: %s",
                        page, uid if uid is not None else "불명",
                        ", ".join(missing))
            return None

        if uid is None:
            self.stats.note_skip("row_bad_uid")
            log.warning("p%d 행 건너뜀 — 글번호를 읽을 수 없음 (href=%s)",
                        page, link.get("href") or "")
            return None

        cat_el = link.select_one("span.category")
        category = None
        if cat_el is not None:
            category = cat_el.get_text(strip=True).strip("[]")
            cat_el.extract()
        title = link.get_text(" ", strip=True)
        if not title:
            self.stats.note_skip("row_empty_title", uid)
            log.warning("p%d uid=%d 건너뜀 — 제목이 비었다", page, uid)
            return None

        author = user.get_text(strip=True)
        if not author:
            self.stats.note_skip("row_empty_author", uid)
            log.warning("p%d uid=%d 건너뜀 — 작성자가 비었다", page, uid)
            return None

        level = None
        lv_img = tr.select_one("td.user img[src*='/level/']")
        if lv_img is not None:
            m = LEVEL_RE.search(lv_img.get("src") or "")
            if m:
                level = int(m.group(1))

        cmt_el = tr.select_one("span.con-comment")
        comment_count = 0
        if cmt_el is not None:
            raw = cmt_el.get("data-opinion-bbs-opi")
            if raw and raw.strip().isdigit():
                comment_count = int(raw.strip())

        return {
            "uid": uid,
            "category": category,
            "title": title,
            "author": author,
            "author_level": level,
            "date_text": date_td.get_text(strip=True),
            "views": _int_or_zero(tr.select_one("td.view")),
            "recommends": _int_or_zero(tr.select_one("td.reco")),
            "comment_count": comment_count,
            "has_image": tr.select_one("span.con-icon.photo") is not None,
        }

    # ----------------------------------------------------- detail parse

    def fetch_detail(self, uid: int):
        """상세 페이지에서 정확한 시각과 본문을 읽는다. 실패 시 None."""
        url = self.detail_url.format(uid=uid)
        resp = self._request("GET", url, what="상세 %d" % uid,
                             gone_is_normal=True,
                             headers={"Referer": self.list_url})
        if resp is None:
            return None
        resp.encoding = "utf-8"
        soup = BeautifulSoup(resp.text, "lxml")

        date_el = soup.select_one("div.articleDate")
        posted_at = None
        if date_el is not None:
            posted_at = _norm_ts(date_el.get_text(strip=True))
        if posted_at is None:
            self.stats.note_skip("detail_no_date", uid)
            log.warning("uid=%d 상세에서 작성시각을 읽지 못했다 (div.articleDate)", uid)
            save_failed_payload(
                FAILED_HTML_DIR, "detail_%d_%s.html" % (uid, _url_hash(url)),
                resp.text)
            return None

        body_el = soup.select_one("#powerbbsContent")
        body = _clean_text(body_el.get_text("\n", strip=True)) if body_el else None

        reco = None
        reco_el = soup.select_one("#bbsRecommendNum1")
        if reco_el is not None:
            txt = reco_el.get_text(strip=True).replace(",", "")
            if txt.lstrip("-").isdigit():
                reco = int(txt)

        return {"uid": uid, "posted_at": posted_at, "body": body,
                "recommends": reco}

    # --------------------------------------------------------- comments

    def fetch_comments(self, uid: int) -> list:
        """댓글 JSON API. 글 페이지 GET 으로 세션 쿠키를 먼저 확보해야 한다."""
        referer = self.detail_url.format(uid=uid)
        if not self.session.cookies:
            warm = self._request("GET", referer, what="쿠키 확보 %d" % uid,
                                 gone_is_normal=True)
            if warm is None:
                self.stats.note_skip("comment_cookie_failed", uid)
                return []

        resp = self._request(
            "POST", self.comment_api, what="댓글 %d" % uid,
            headers={"Referer": referer, "X-Requested-With": "XMLHttpRequest"},
            gone_is_normal=True,
            data={"comeidx": self.come_idx, "articlecode": uid,
                  "sortorder": "date", "act": "list", "page": 1,
                  "iskin": "", "commentPos": "m"})
        if resp is None:
            return []

        try:
            payload = resp.json()
        except json.JSONDecodeError:
            self.stats.note_skip("comment_bad_json", uid)
            log.warning("uid=%d 댓글 응답이 JSON 이 아니다", uid)
            save_failed_payload(FAILED_HTML_DIR, "comment_%d.txt" % uid, resp.text)
            return []

        if payload.get("message") != 1:
            self.stats.note_skip("comment_rejected", uid)
            log.warning("uid=%d 댓글 API 거부: %r", uid, payload.get("message"))
            return []

        rows = []
        for block in payload.get("commentlist") or []:
            for item in block.get("list") or []:
                parsed = _parse_comment(uid, item)
                if parsed is None:
                    self.stats.note_skip("comment_row_bad", uid)
                    continue
                rows.append(parsed)
        return rows


class ArcaClient(InvenClient):
    """아카라이브 채널. 목록에 초 단위 시각이 있어 보간이 필요 없고, 글 페이지 한 번에
    본문·추천·댓글이 다 들어 있다. 목록은 100 페이지(약 4일)에서 막힌다."""

    ARCA_UID_RE = re.compile(r"^/b/[^/]+/(\d+)")

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        a = cfg["sources"]["arca"]
        self.list_url = a["list_url"]
        self.detail_url = a["list_url"] + "/{uid}"
        self.delay = a["delay"]
        self._comments = {}   # fetch_detail 이 같은 페이지에서 읽어 둔 댓글

    def _parse_list(self, html: str, page: int) -> list:
        soup = BeautifulSoup(html, "lxml")
        table = soup.select_one("div.list-table")
        if table is None:
            raise MarkupChanged("목록(div.list-table)을 찾을 수 없다 (p%d)" % page)
        rows, notices = [], 0
        for a in table.select("a.vrow.column"):
            if "notice" in (a.get("class") or []):
                notices += 1
                continue
            m = self.ARCA_UID_RE.match(a.get("href") or "")
            if not m:
                continue   # 광고 행은 글 링크가 아니다
            uid = int(m.group(1))
            title_el = a.select_one("span.title")
            user = a.select_one("span.col-author [data-filter]")
            t_el = a.select_one("span.col-time time[datetime]")
            missing = [n for n, v in (("제목", title_el), ("작성자", user), ("시각", t_el))
                       if v is None]
            if missing:
                self.stats.note_skip("row_missing_field", uid)
                log.warning("아카 p%d uid=%d 건너뜀 — 없는 필드: %s",
                            page, uid, ", ".join(missing))
                continue
            posted_at = _utc_to_kst(t_el["datetime"])
            if posted_at is None:
                self.stats.note_skip("date_unparsable", uid)
                log.warning("아카 uid=%d 시각을 해석할 수 없다: %r", uid, t_el["datetime"])
                continue
            cmt = a.select_one("span.comment-count")
            badge = a.select_one("span.badges .badge")
            rows.append({
                "uid": uid,
                "category": badge.get_text(strip=True) if badge else None,
                "title": title_el.get_text(" ", strip=True),
                "author": user["data-filter"],
                "author_level": None,
                "posted_at": posted_at,
                "views": _int_or_zero(a.select_one("span.col-view")),
                "recommends": _int_or_zero(a.select_one("span.col-rate")),
                "comment_count": _as_int((cmt.get_text(strip=True) if cmt else "0").strip("[]")),
                "has_image": a.select_one(".media-icon") is not None,
            })
        if not rows:
            raise MarkupChanged("아카 p%d 에서 공지 %d건 외 일반 글이 0건이다" % (page, notices))
        return rows

    def fetch_detail(self, uid: int):
        url = self.detail_url.format(uid=uid)
        resp = self._request("GET", url, what="아카 상세 %d" % uid, gone_is_normal=True,
                             headers={"Referer": self.list_url})
        if resp is None:
            return None
        resp.encoding = "utf-8"
        soup = BeautifulSoup(resp.text, "lxml")
        t_el = soup.select_one(".article-info time[datetime]")
        posted_at = _utc_to_kst(t_el["datetime"]) if t_el else None
        if posted_at is None:
            self.stats.note_skip("detail_no_date", uid)
            log.warning("아카 uid=%d 상세에서 작성시각을 읽지 못했다", uid)
            save_failed_payload(FAILED_HTML_DIR, "arca_%d.html" % uid, resp.text)
            return None
        body_el = soup.select_one("div.article-content")
        reco_el = soup.select_one("#ratingUp")
        self._comments[uid] = [c for c in (_parse_arca_comment(uid, el) for el in
                                           soup.select("div.comment-item")) if c]
        return {"uid": uid, "posted_at": posted_at,
                "body": _clean_text(body_el.get_text("\n", strip=True)) if body_el else None,
                "recommends": _int_or_zero(reco_el) if reco_el else None}

    def fetch_comments(self, uid: int) -> list:
        if uid not in self._comments:
            self.fetch_detail(uid)
        return self._comments.pop(uid, [])


class DcClient(InvenClient):
    """디시 갤러리. 목록에 초 단위 시각(td.gall_date title)이 있고, 댓글은 글 페이지의
    e_s_n_o 토큰을 실어 POST /board/comment/ 로 받는다(JSON, 100개씩)."""

    PAGE_FMT = "%s&page=%d"
    SKIP_EMPTY_COMMENTS = True
    COMMENT_API = "https://gall.dcinside.com/board/comment/"

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        d = cfg["sources"]["dc"]
        self.gall_id = d["gall_id"]
        self.list_url = d["list_url"]
        self.detail_url = d["post_url"]
        self.delay = d["delay"]
        self._esno = None        # 목록·글 페이지마다 실리는 토큰. 댓글 API 가 요구한다
        self._posted = {}        # uid → 작성시각. 연도 없는 댓글 시각을 해석할 때 쓴다

    def _grab_token(self, soup) -> None:
        el = soup.select_one("#e_s_n_o")
        if el and el.get("value"):
            self._esno = el["value"]

    def _parse_list(self, html: str, page: int) -> list:
        soup = BeautifulSoup(html, "lxml")
        self._grab_token(soup)
        trs = soup.select("table.gall_list tr.ub-content")
        if not trs:
            raise MarkupChanged("디시 목록(tr.ub-content)을 찾을 수 없다 (p%d)" % page)
        rows, notices = [], 0
        for tr in trs:
            no = tr.get("data-no") or ""
            subj = tr.select_one("td.gall_subject")
            if (not no.isdigit() or "notice" in (tr.get("data-type") or "")
                    or (subj and subj.get_text(strip=True) in ("공지", "설문", "AD"))):
                notices += 1   # 공지·광고·설문
                continue
            uid = int(no)
            a = tr.select_one("td.gall_tit a[href*='no=']")
            writer = tr.select_one("td.gall_writer")
            date_el = tr.select_one("td.gall_date[title]")
            missing = [n for n, v in (("제목", a), ("작성자", writer), ("시각", date_el))
                       if v is None]
            if missing:
                self.stats.note_skip("row_missing_field", uid)
                log.warning("디시 p%d uid=%d 건너뜀 — 없는 필드: %s",
                            page, uid, ", ".join(missing))
                continue
            posted_at = _norm_ts(date_el["title"])
            if posted_at is None:
                self.stats.note_skip("date_unparsable", uid)
                log.warning("디시 uid=%d 시각을 해석할 수 없다: %r", uid, date_el["title"])
                continue
            # 유동은 '닉(IP앞자리)', 고닉은 '닉#아이디'로 구분한다
            nick, ip, wid = (writer.get(k) or "" for k in ("data-nick", "data-ip", "data-uid"))
            cmt = tr.select_one("span.reply_num")
            rows.append({
                "uid": uid,
                "category": subj.get_text(strip=True) if subj else None,
                "title": a.get_text(" ", strip=True),
                "author": "%s#%s" % (nick, wid) if wid else "%s(%s)" % (nick, ip),
                "author_level": None,
                "posted_at": posted_at,
                "views": _int_or_zero(tr.select_one("td.gall_count")),
                "recommends": _int_or_zero(tr.select_one("td.gall_recommend")),
                "comment_count": _as_int((cmt.get_text(strip=True) if cmt else "0").strip("[]")),
                "has_image": "pic" in (tr.get("data-type") or ""),
            })
        if not rows:
            raise MarkupChanged("디시 p%d 에서 공지 %d건 외 일반 글이 0건이다" % (page, notices))
        return rows

    def fetch_detail(self, uid: int):
        url = self.detail_url.format(uid=uid)
        resp = self._request("GET", url, what="디시 상세 %d" % uid, gone_is_normal=True,
                             headers={"Referer": self.list_url})
        if resp is None:
            return None
        resp.encoding = "utf-8"
        soup = BeautifulSoup(resp.text, "lxml")
        self._grab_token(soup)
        date_el = soup.select_one(".gallview_head .gall_date") or soup.select_one(".gall_date")
        posted_at = _norm_ts(date_el.get("title") or date_el.get_text()) if date_el else None
        if posted_at is None:
            self.stats.note_skip("detail_no_date", uid)
            log.warning("디시 uid=%d 상세에서 작성시각을 읽지 못했다", uid)
            save_failed_payload(FAILED_HTML_DIR, "dc_%d.html" % uid, resp.text)
            return None
        self._posted[uid] = posted_at
        body_el = soup.select_one("div.write_div")
        reco_el = soup.select_one("p.up_num")
        return {"uid": uid, "posted_at": posted_at,
                "body": _clean_text(body_el.get_text("\n", strip=True)) if body_el else None,
                "recommends": _int_or_zero(reco_el) if reco_el else None}

    def fetch_comments(self, uid: int) -> list:
        if self._esno is None or uid not in self._posted:
            if self.fetch_detail(uid) is None:
                return []
        url = self.detail_url.format(uid=uid)
        out, seen = [], set()
        for page in range(1, 51):   # 100개씩, 5천 개면 충분하다
            resp = self._request(
                "POST", self.COMMENT_API, what="디시 댓글 %d p%d" % (uid, page),
                gone_is_normal=True,
                headers={"X-Requested-With": "XMLHttpRequest", "Referer": url},
                data={"id": self.gall_id, "no": uid, "cmt_id": self.gall_id, "cmt_no": uid,
                      "e_s_n_o": self._esno, "comment_page": page, "sort": "D",
                      "_GALLTYPE_": "G"})
            if resp is None:
                break
            try:
                data = resp.json()
            except ValueError:
                self.stats.note_error("comment_bad_json")
                log.warning("디시 uid=%d 댓글 응답이 JSON 이 아니다", uid)
                save_failed_payload(FAILED_HTML_DIR, "dc_cmt_%d.txt" % uid, resp.text)
                break
            items = data.get("comments") or []
            new = [c for c in (_parse_dc_comment(uid, x, self._posted.get(uid)) for x in items)
                   if c and c["cmt_idx"] not in seen]
            seen.update(c["cmt_idx"] for c in new)
            out += new
            if not items or len(seen) >= _as_int(data.get("total_cnt")):
                break
        self._posted.pop(uid, None)
        return out


def _parse_dc_comment(uid: int, x: dict, post_ts):
    """디시 댓글 JSON 한 건. 댓글돌이(광고)와 삭제 댓글은 버린다."""
    no = str(x.get("no") or "")
    if not no.isdigit() or x.get("is_delete") not in ("0", 0, None) or x.get("del_yn") == "Y":
        return None
    if x.get("name") == "댓글돌이":
        return None
    # reg_date: 올해 글은 'MM.DD HH:MM:SS', 지난해 글은 'YYYY.MM.DD HH:MM:SS'
    rd = (x.get("reg_date") or "").replace(".", "-")
    if re.match(r"^\d{2}-\d{2} ", rd):
        year = int((post_ts or datetime.now().strftime(TS_FMT))[:4])
        rd = "%d-%s" % (year, rd)
        if post_ts and rd[5:10] < post_ts[5:10]:   # 12월 글에 1월 댓글: 해가 넘어갔다
            rd = "%d-%s" % (year + 1, rd[5:])
    parent = x.get("c_no") if x.get("depth") else None
    wid = x.get("user_id") or ""
    name = x.get("name") or ""
    return {"cmt_idx": int(no), "uid": uid,
            "parent_idx": int(parent) if str(parent or "").isdigit() else None,
            "author": "%s#%s" % (name, wid) if wid else "%s(%s)" % (name, x.get("ip") or ""),
            "author_level": None,
            "posted_at": _norm_ts(rd),
            "body": _unescape_comment(x.get("memo") or ""),
            "recommends": 0, "not_recommends": 0}


def _utc_to_kst(iso: str):
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt.astimezone(timezone.utc) + timedelta(hours=9)).strftime(TS_FMT)


def _parse_arca_comment(uid: int, el):
    m = re.match(r"c_(\d+)$", el.get("id") or "")
    user = el.select_one(".user-info [data-filter]")
    t_el = el.select_one("time[datetime]")
    if not m or t_el is None:
        log.warning("아카 uid=%d 댓글 행을 읽지 못했다 (id=%s)", uid, el.get("id"))
        return None
    parent = el.select_one('.info-row a[href*="#c_"]')
    pm = re.search(r"#c_(\d+)", parent["href"]) if parent else None
    text = el.select_one(".message")
    return {"cmt_idx": int(m.group(1)), "uid": uid,
            "parent_idx": int(pm.group(1)) if pm else None,
            "author": user["data-filter"] if user else None, "author_level": None,
            "posted_at": _utc_to_kst(t_el["datetime"]),
            "body": _clean_text(text.get_text(" ", strip=True).replace("펼쳐보기▼", ""))
            if text else "",
            "recommends": 0, "not_recommends": 0}


# ------------------------------------------------------------- helpers

def _url_hash(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]


def _int_or_zero(el) -> int:
    if el is None:
        return 0
    txt = el.get_text(strip=True).replace(",", "")
    return int(txt) if txt.isdigit() else 0


def _clean_text(text) -> str:
    if not text:
        return ""
    text = TAG_RE.sub(" ", text)
    text = text.replace("\xa0", " ").replace("&nbsp;", " ")
    return re.sub(r"[ \t]+", " ", text).strip()


def _norm_ts(text: str):
    """'2026-11-06 21:32' / ':SS' 포함 형식을 'YYYY-MM-DD HH:MM' 으로."""
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})\s+(\d{1,2}):(\d{2})", text or "")
    if not m:
        return None
    y, mo, d, h, mi = (int(g) for g in m.groups())
    try:
        return datetime(y, mo, d, h, mi).strftime(TS_FMT)
    except ValueError:
        return None


def _parse_comment(uid: int, item: dict):
    attr = item.get("__attr__") or {}
    cmt_idx = attr.get("cmtidx")
    if not isinstance(cmt_idx, int):
        return None
    body = _unescape_comment(item.get("o_comment") or "")
    level = None
    lv = item.get("o_level")
    if isinstance(lv, str) and lv.startswith("lv") and lv[2:].isdigit():
        level = int(lv[2:])
    return {
        "cmt_idx": cmt_idx,
        "uid": uid,
        "parent_idx": attr.get("cmtpidx"),
        "author": item.get("o_name"),
        "author_level": level,
        "posted_at": _norm_ts(item.get("o_date") or ""),
        "body": body,
        "recommends": _as_int(item.get("o_recommend")),
        "not_recommends": _as_int(item.get("o_notrecommend")),
    }


def _unescape_comment(raw: str) -> str:
    """댓글 본문은 HTML 이스케이프된 마크업이다. 스티커/이미지는 텍스트가 없다."""
    import html as html_mod
    text = html_mod.unescape(html_mod.unescape(raw))
    return _clean_text(text)


def _as_int(v) -> int:
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v.strip())
    return 0


def resolve_list_time(date_text: str, now: datetime):
    """목록의 td.date 를 (시각, time_source) 로 해석한다.

    'HH:MM' = 오늘. 단 현재 시각보다 미래면 전날로 보정한다 (자정 경계).
    'MM-DD' = 과거 날짜로 시각 정보가 없다 → (None, 'interpolated') 로 알려
    호출자가 앵커 보간을 쓰게 한다.
    """
    text = (date_text or "").strip()

    m = HHMM_RE.match(text)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if h > 23 or mi > 59:
            return None, "invalid"
        stamp = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        if stamp > now + timedelta(minutes=2):
            stamp -= timedelta(days=1)
        return stamp, "list"

    m = MMDD_RE.match(text)
    if m:
        return None, "interpolated"

    return None, "invalid"


def interpolate_times(rows: list, anchors: list):
    """글번호 선형보간으로 추정 시각을 채운다.

    anchors: [(uid, 'YYYY-MM-DD HH:MM'), ...] 오름차순.
    두 앵커 사이는 선형보간, 바깥은 가장 가까운 두 앵커의 기울기로 외삽한다.
    앵커가 2개 미만이면 추정 불가 — 호출자가 건너뜀으로 기록한다.
    """
    if len(anchors) < 2:
        return {}
    pts = []
    for uid, ts in anchors:
        dt = datetime.strptime(ts, TS_FMT) if len(ts) == 16 else None
        if dt is None:
            try:
                dt = datetime.strptime(ts[:16], TS_FMT)
            except ValueError:
                continue
        pts.append((uid, dt))
    pts.sort()
    if len(pts) < 2:
        return {}

    out = {}
    for row in rows:
        uid = row["uid"]
        lo = hi = None
        for i in range(len(pts) - 1):
            if pts[i][0] <= uid <= pts[i + 1][0]:
                lo, hi = pts[i], pts[i + 1]
                break
        if lo is None:
            lo, hi = (pts[0], pts[1]) if uid < pts[0][0] else (pts[-2], pts[-1])
        span_uid = hi[0] - lo[0]
        if span_uid == 0:
            out[uid] = lo[1].strftime(TS_FMT)
            continue
        ratio = (uid - lo[0]) / span_uid
        delta = (hi[1] - lo[1]).total_seconds() * ratio
        out[uid] = (lo[1] + timedelta(seconds=delta)).strftime(TS_FMT)
    return out
