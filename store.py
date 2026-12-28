"""SQLite 스키마와 접근 계층.

감성 결과는 캐시다 — 이미 판정된 글은 재분류하지 않는다.
term_stats/topic_stats 는 미성숙 통계를 설정 파일에 쓰지 않기 위한 버퍼다.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Iterable, Iterator, Sequence

from common import DB_PATH, TS_SEC_FMT, ensure_dirs, get_logger

log = get_logger("store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    uid           INTEGER PRIMARY KEY,
    category      TEXT,
    title         TEXT NOT NULL,
    author        TEXT NOT NULL,
    author_level  INTEGER,
    posted_at     TEXT NOT NULL,
    time_source   TEXT NOT NULL,
    views         INTEGER DEFAULT 0,
    recommends    INTEGER DEFAULT 0,
    comment_count INTEGER DEFAULT 0,
    body          TEXT,
    has_image     INTEGER DEFAULT 0,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_posts_posted  ON posts(posted_at);
CREATE INDEX IF NOT EXISTS idx_posts_author  ON posts(author);
CREATE INDEX IF NOT EXISTS idx_posts_tsource ON posts(time_source);

CREATE TABLE IF NOT EXISTS post_metrics_history (
    uid           INTEGER NOT NULL,
    observed_at   TEXT NOT NULL,
    views         INTEGER,
    recommends    INTEGER,
    comment_count INTEGER,
    PRIMARY KEY (uid, observed_at)
);

CREATE TABLE IF NOT EXISTS comments (
    cmt_idx         INTEGER PRIMARY KEY,
    uid             INTEGER NOT NULL,
    parent_idx      INTEGER,
    author          TEXT,
    author_level    INTEGER,
    posted_at       TEXT,
    body            TEXT,
    recommends      INTEGER DEFAULT 0,
    not_recommends  INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_comments_uid    ON comments(uid);
CREATE INDEX IF NOT EXISTS idx_comments_posted ON comments(posted_at);

CREATE TABLE IF NOT EXISTS sentiment (
    target_type TEXT NOT NULL,
    target_id   INTEGER NOT NULL,
    label       TEXT NOT NULL,
    score       REAL NOT NULL,
    engine      TEXT NOT NULL,
    confidence  REAL,
    matched     TEXT,
    analyzed_at TEXT NOT NULL,
    offtopic    INTEGER DEFAULT 0,
    person_rel  INTEGER,
    PRIMARY KEY (target_type, target_id)
);
CREATE INDEX IF NOT EXISTS idx_sentiment_engine ON sentiment(engine);

CREATE TABLE IF NOT EXISTS keyword_hits (
    target_type TEXT NOT NULL,
    target_id   INTEGER NOT NULL,
    keyword_id  TEXT NOT NULL,
    hour_bucket TEXT NOT NULL,
    PRIMARY KEY (target_type, target_id, keyword_id)
);
CREATE INDEX IF NOT EXISTS idx_khits_bucket ON keyword_hits(hour_bucket, keyword_id);

CREATE TABLE IF NOT EXISTS time_anchors (
    uid       INTEGER PRIMARY KEY,
    posted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS term_stats (
    term        TEXT PRIMARY KEY,
    n           INTEGER DEFAULT 0,
    pos_count   INTEGER DEFAULT 0,
    neg_count   INTEGER DEFAULT 0,
    score_sum   REAL DEFAULT 0,
    scores_json TEXT DEFAULT '[]',
    irony_count INTEGER DEFAULT 0,
    first_seen  TEXT,
    last_seen   TEXT,
    promoted    INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS topic_stats (
    topic        TEXT PRIMARY KEY,
    n            INTEGER DEFAULT 0,
    mapped_group TEXT,
    buckets_json TEXT DEFAULT '[]',
    score_sum    REAL DEFAULT 0,
    first_seen   TEXT,
    last_seen    TEXT,
    promoted     INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS runs (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    command         TEXT,
    started_at      TEXT NOT NULL,
    ended_at        TEXT,
    pages           INTEGER DEFAULT 0,
    new_posts       INTEGER DEFAULT 0,
    new_comments    INTEGER DEFAULT 0,
    requests        INTEGER DEFAULT 0,
    skipped         INTEGER DEFAULT 0,
    llm_calls       INTEGER DEFAULT 0,
    llm_cost        REAL DEFAULT 0,
    terms_promoted  INTEGER DEFAULT 0,
    errors          INTEGER DEFAULT 0,
    error_summary   TEXT,
    degraded_reason TEXT,
    status          TEXT DEFAULT 'ok'
);
"""

# posts.time_source 우선순위: 실측(detail) > 목록(list) > 추정(interpolated).
# 약한 출처가 강한 출처를 덮어쓰지 않는다 — 추정이 실측을 지우면 안 된다.
TIME_SOURCE_RANK = {"detail": 3, "list": 2, "interpolated": 1}


@contextmanager
def connect(path=None) -> Iterator[sqlite3.Connection]:
    ensure_dirs()
    conn = sqlite3.connect(str(path or DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        yield conn
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        log.error("DB 트랜잭션 실패 — 롤백했다", exc_info=True)
        raise
    finally:
        conn.close()


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sentiment)")}
    if "offtopic" not in cols:  # 구 DB 이관: 잡담·타게임·시사 표시 열
        conn.execute("ALTER TABLE sentiment ADD COLUMN offtopic INTEGER DEFAULT 0")
    if "person_rel" not in cols:  # 인물 이름이 제목에 든 글이 실제로 그 인물 이야기인지 (1, 0, NULL=미확인)
        conn.execute("ALTER TABLE sentiment ADD COLUMN person_rel INTEGER")
    pcols = {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
    if "deleted_at" not in pcols:  # 리포트에 보인 글이 지워졌는지 확인한 시각. 합친 DB 에는 싣지 않는다
        conn.execute("ALTER TABLE posts ADD COLUMN deleted_at TEXT")
    log.info("스키마 초기화 완료 (%s)", conn.execute("PRAGMA database_list").fetchone()[2])


def merged_copy(paths: dict) -> sqlite3.Connection:
    """소스별 DB 를 메모리 DB 하나로 합친다 ('전체' 분석용).
    posts 에 source 열을 붙이고, 인벤 외 소스의 닉네임엔 접두어를 달아
    사이트가 다른 같은 닉네임을 다른 사람으로 센다."""
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    mem.executescript(SCHEMA)
    mem.execute("ALTER TABLE posts ADD COLUMN source TEXT")
    ccols = ("cmt_idx, uid, parent_idx, author, author_level, posted_at, body,"
             " recommends, not_recommends")
    for src, path in paths.items():
        if not path.exists():
            log.warning("전체 분석: %s DB 가 없다 (%s) — 빼고 합친다", src, path)
            continue
        pre = "" if src == "inven" else src + ":"
        mem.commit()
        mem.execute("ATTACH DATABASE ? AS s", (str(path),))
        n_src = mem.execute("SELECT COUNT(*) FROM s.posts").fetchone()[0]
        cur = mem.execute(
            "INSERT OR IGNORE INTO posts SELECT uid, category, title, ? || author,"
            " author_level, posted_at, time_source, views, recommends, comment_count,"
            " body, has_image, first_seen, last_seen, ? FROM s.posts", (pre, src))
        if cur.rowcount != n_src:
            log.warning("전체 분석: %s 글 %d건이 글번호 충돌로 빠졌다", src, n_src - cur.rowcount)
        n_src = mem.execute("SELECT COUNT(*) FROM s.comments").fetchone()[0]
        cur = mem.execute(
            "INSERT OR IGNORE INTO comments (%s) SELECT cmt_idx, uid, parent_idx,"
            " ? || author, author_level, posted_at, body, recommends,"
            " not_recommends FROM s.comments" % ccols, (pre,))
        if cur.rowcount != n_src:
            log.warning("전체 분석: %s 댓글 %d건이 번호 충돌로 빠졌다", src, n_src - cur.rowcount)
        for t in ("sentiment", "keyword_hits", "topic_stats"):
            mem.execute("INSERT OR IGNORE INTO %s SELECT * FROM s.%s" % (t, t))
        mem.commit()
        mem.execute("DETACH DATABASE s")
    return mem


def now_str() -> str:
    return datetime.now().strftime(TS_SEC_FMT)


def _placeholders(n: int) -> str:
    return ",".join("?" * n)


# ---------------------------------------------------------------- posts

def upsert_posts(conn: sqlite3.Connection, rows: Sequence[dict]) -> int:
    """글을 저장한다. 반환값은 새로 들어온 건수."""
    if not rows:
        return 0
    ts = now_str()
    uids = [r["uid"] for r in rows]
    existing = {
        r["uid"]: r["time_source"]
        for r in conn.execute(
            "SELECT uid, time_source FROM posts WHERE uid IN (%s)"
            % _placeholders(len(uids)), uids)
    }
    new_count = 0
    for r in rows:
        prev_source = existing.get(r["uid"])
        if prev_source is None:
            new_count += 1
            conn.execute(
                "INSERT INTO posts (uid, category, title, author, author_level,"
                " posted_at, time_source, views, recommends, comment_count,"
                " body, has_image, first_seen, last_seen)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["uid"], r.get("category"), r["title"], r["author"],
                 r.get("author_level"), r["posted_at"], r["time_source"],
                 r.get("views", 0), r.get("recommends", 0),
                 r.get("comment_count", 0), r.get("body"),
                 int(bool(r.get("has_image"))), ts, ts))
            continue

        # 같은 등급이면 새로 읽은 값이 최신이므로 갱신한다.
        # 더 약한 등급(추정)만 기존 시각을 건드리지 못한다.
        authoritative = (TIME_SOURCE_RANK.get(r["time_source"], 0)
                         >= TIME_SOURCE_RANK.get(prev_source, 0))
        if authoritative:
            conn.execute(
                "UPDATE posts SET posted_at=?, time_source=?, views=?,"
                " recommends=?, comment_count=?, body=COALESCE(?, body),"
                " last_seen=? WHERE uid=?",
                (r["posted_at"], r["time_source"], r.get("views", 0),
                 r.get("recommends", 0), r.get("comment_count", 0),
                 r.get("body"), ts, r["uid"]))
        else:
            conn.execute(
                "UPDATE posts SET views=?, recommends=?, comment_count=?,"
                " body=COALESCE(?, body), last_seen=? WHERE uid=?",
                (r.get("views", 0), r.get("recommends", 0),
                 r.get("comment_count", 0), r.get("body"), ts, r["uid"]))
    return new_count


def record_metrics(conn: sqlite3.Connection, rows: Sequence[dict]) -> None:
    if not rows:
        return
    ts = now_str()
    conn.executemany(
        "INSERT OR REPLACE INTO post_metrics_history"
        " (uid, observed_at, views, recommends, comment_count) VALUES (?,?,?,?,?)",
        [(r["uid"], ts, r.get("views", 0), r.get("recommends", 0),
          r.get("comment_count", 0)) for r in rows])


def existing_uids(conn: sqlite3.Connection, uids: Iterable[int]) -> set:
    uids = list(uids)
    if not uids:
        return set()
    rows = conn.execute(
        "SELECT uid FROM posts WHERE uid IN (%s)" % _placeholders(len(uids)), uids)
    return {r["uid"] for r in rows}


def max_uid(conn: sqlite3.Connection):
    row = conn.execute("SELECT MAX(uid) AS m FROM posts").fetchone()
    return row["m"] if row and row["m"] is not None else None


def count_posts(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) AS c FROM posts").fetchone()["c"]


# '민심테스트' 글은 본문이 아니라 추천 수가 찬성 투표다. 추천이 많으면 긍정으로 본다
VOTE_TITLE = "%민심%테스트%"
VOTE_MIN_REC = 30


def posts_in_range(conn: sqlite3.Connection, start: str, end: str) -> list:
    vote = "p.title LIKE '%s' AND p.recommends >= %d" % (VOTE_TITLE, VOTE_MIN_REC)
    return list(conn.execute(
        "SELECT p.*,"
        " CASE WHEN " + vote + " THEN '긍정' ELSE s.label END AS label,"
        " CASE WHEN " + vote + " THEN 0.6 ELSE s.score END AS score,"
        " s.engine, s.matched, s.person_rel"
        " FROM posts p LEFT JOIN sentiment s"
        "   ON s.target_type='post' AND s.target_id=p.uid"
        " WHERE p.posted_at >= ? AND p.posted_at < ? AND COALESCE(s.offtopic, 0) = 0"
        " ORDER BY p.posted_at", (start, end)))


def refreshable_posts(conn: sqlite3.Connection, since: str) -> list:
    rows = conn.execute(
        "SELECT uid FROM posts WHERE posted_at >= ? ORDER BY uid DESC", (since,))
    return [r["uid"] for r in rows]


def time_source_counts(conn: sqlite3.Connection, start: str, end: str) -> dict:
    rows = conn.execute(
        "SELECT time_source, COUNT(*) AS c FROM posts"
        " WHERE posted_at >= ? AND posted_at < ? GROUP BY time_source",
        (start, end))
    return {r["time_source"]: r["c"] for r in rows}


# ------------------------------------------------------------- comments

def upsert_comments(conn: sqlite3.Connection, rows: Sequence[dict]) -> int:
    if not rows:
        return 0
    before = conn.execute("SELECT COUNT(*) AS c FROM comments").fetchone()["c"]
    conn.executemany(
        "INSERT OR REPLACE INTO comments (cmt_idx, uid, parent_idx, author,"
        " author_level, posted_at, body, recommends, not_recommends)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        [(r["cmt_idx"], r["uid"], r.get("parent_idx"), r.get("author"),
          r.get("author_level"), r.get("posted_at"), r.get("body"),
          r.get("recommends", 0), r.get("not_recommends", 0)) for r in rows])
    after = conn.execute("SELECT COUNT(*) AS c FROM comments").fetchone()["c"]
    return after - before


def count_comments(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) AS c FROM comments").fetchone()["c"]


def comments_in_range(conn: sqlite3.Connection, start: str, end: str) -> list:
    return list(conn.execute(
        "SELECT c.*, s.label, s.score, s.engine FROM comments c"
        " LEFT JOIN sentiment s"
        "   ON s.target_type='comment' AND s.target_id=c.cmt_idx"
        " WHERE c.posted_at >= ? AND c.posted_at < ? AND COALESCE(s.offtopic, 0) = 0"
        "   AND c.uid NOT IN (SELECT target_id FROM sentiment"
        "                     WHERE target_type='post' AND offtopic=1)", (start, end)))


def comments_for_posts(conn: sqlite3.Connection, uids: Sequence[int]) -> list:
    if not uids:
        return []
    return list(conn.execute(
        "SELECT c.*, s.label, s.score FROM comments c"
        " LEFT JOIN sentiment s"
        "   ON s.target_type='comment' AND s.target_id=c.cmt_idx"
        " WHERE c.uid IN (%s)" % _placeholders(len(uids)), list(uids)))


# ------------------------------------------------------------ sentiment

def save_sentiment(conn: sqlite3.Connection, rows: Sequence[dict]) -> None:
    if not rows:
        return
    ts = now_str()
    conn.executemany(
        "INSERT OR REPLACE INTO sentiment (target_type, target_id, label,"
        " score, engine, confidence, matched, analyzed_at, offtopic, person_rel)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(r["target_type"], r["target_id"], r["label"], r["score"], r["engine"],
          r.get("confidence"), r.get("matched"), ts, int(bool(r.get("offtopic"))),
          r.get("person_rel"))
         for r in rows])


def person_recheck_posts(conn: sqlite3.Connection, start: str, end: str, terms: Sequence[str]) -> list:
    """제목에 인물 이름이 있는데 인물 확인(person_rel)을 아직 안 한 판정 끝난 글. 다시 판정한다."""
    if not terms:
        return []
    like = " OR ".join("p.title LIKE ?" for _ in terms)
    return list(conn.execute(
        "SELECT p.uid, p.title, p.body, p.recommends, p.comment_count FROM posts p"
        " JOIN sentiment s ON s.target_type='post' AND s.target_id=p.uid"
        " WHERE p.posted_at >= ? AND p.posted_at < ? AND s.person_rel IS NULL"
        " AND COALESCE(s.offtopic, 0) = 0 AND (" + like + ")",
        [start, end] + ["%%%s%%" % t for t in terms]))


def mark_deleted(conn: sqlite3.Connection, uids: Iterable[int]) -> None:
    conn.executemany("UPDATE posts SET deleted_at=? WHERE uid=? AND deleted_at IS NULL",
                     [(now_str(), u) for u in uids])


def deleted_uids(conn: sqlite3.Connection, uids: Iterable[int]) -> set:
    uids = list(uids)
    if not uids:
        return set()
    return {r[0] for r in conn.execute(
        "SELECT uid FROM posts WHERE deleted_at IS NOT NULL AND uid IN (%s)" % _placeholders(len(uids)),
        uids)}


def unanalyzed_posts(conn: sqlite3.Connection, start: str, end: str,
                     reanalyze: bool = False) -> list:
    if reanalyze:
        return list(conn.execute(
            "SELECT uid, title, body, recommends, comment_count FROM posts"
            " WHERE posted_at >= ? AND posted_at < ?", (start, end)))
    return list(conn.execute(
        "SELECT p.uid, p.title, p.body, p.recommends, p.comment_count FROM posts p"
        " LEFT JOIN sentiment s ON s.target_type='post' AND s.target_id=p.uid"
        " WHERE p.posted_at >= ? AND p.posted_at < ? AND s.target_id IS NULL",
        (start, end)))


def unanalyzed_comments(conn: sqlite3.Connection, start: str, end: str,
                        reanalyze: bool = False) -> list:
    if reanalyze:
        return list(conn.execute(
            "SELECT cmt_idx, uid, body, recommends, not_recommends FROM comments"
            " WHERE posted_at >= ? AND posted_at < ? AND body IS NOT NULL",
            (start, end)))
    return list(conn.execute(
        "SELECT c.cmt_idx, c.uid, c.body, c.recommends, c.not_recommends FROM comments c"
        " LEFT JOIN sentiment s"
        "   ON s.target_type='comment' AND s.target_id=c.cmt_idx"
        " WHERE c.posted_at >= ? AND c.posted_at < ? AND c.body IS NOT NULL"
        "   AND s.target_id IS NULL", (start, end)))


def engine_counts(conn: sqlite3.Connection, start: str, end: str) -> dict:
    """사전 커버리지와 LLM 재판정 비율 계산용. 글만 센다."""
    rows = conn.execute(
        "SELECT s.engine, COUNT(*) AS c FROM sentiment s"
        " JOIN posts p ON p.uid = s.target_id"
        " WHERE s.target_type='post' AND p.posted_at >= ? AND p.posted_at < ?"
        " GROUP BY s.engine", (start, end))
    return {r["engine"]: r["c"] for r in rows}


def lexicon_coverage(conn: sqlite3.Connection, start: str, end: str) -> tuple:
    """(매칭어가 있는 글 수, 판정된 글 수)."""
    row = conn.execute(
        "SELECT SUM(CASE WHEN s.matched IS NOT NULL AND s.matched != ''"
        "            THEN 1 ELSE 0 END) AS hit, COUNT(*) AS total"
        " FROM sentiment s JOIN posts p ON p.uid = s.target_id"
        " WHERE s.target_type='post' AND p.posted_at >= ? AND p.posted_at < ?",
        (start, end)).fetchone()
    return (row["hit"] or 0, row["total"] or 0)


# --------------------------------------------------------- keyword hits

def save_keyword_hits(conn: sqlite3.Connection, rows: Sequence[tuple]) -> None:
    if not rows:
        return
    conn.executemany(
        "INSERT OR REPLACE INTO keyword_hits"
        " (target_type, target_id, keyword_id, hour_bucket) VALUES (?,?,?,?)", rows)


def clear_keyword_hits(conn: sqlite3.Connection, start: str, end: str) -> None:
    """keywords.json 이 바뀌면 재계산해야 하므로 범위 단위로 지운다."""
    conn.execute(
        "DELETE FROM keyword_hits WHERE hour_bucket >= ? AND hour_bucket < ?",
        (start[:13], end[:13]))


def keyword_hits_in_range(conn: sqlite3.Connection, start: str, end: str) -> list:
    return list(conn.execute(
        "SELECT * FROM keyword_hits WHERE hour_bucket >= ? AND hour_bucket < ?",
        (start[:13], end[:13])))


# ----------------------------------------------------------------- runs

def start_run(conn: sqlite3.Connection, command: str) -> int:
    cur = conn.execute(
        "INSERT INTO runs (command, started_at, status) VALUES (?,?,'running')",
        (command, now_str()))
    return cur.lastrowid


def finish_run(conn: sqlite3.Connection, run_id: int, **fields) -> None:
    fields["ended_at"] = now_str()
    cols = ", ".join("%s=?" % k for k in fields)
    conn.execute("UPDATE runs SET %s WHERE run_id=?" % cols,
                 [*fields.values(), run_id])


def last_runs(conn: sqlite3.Connection, limit: int = 10) -> list:
    return list(conn.execute(
        "SELECT * FROM runs ORDER BY run_id DESC LIMIT ?", (limit,)))


def llm_cost_total(conn: sqlite3.Connection) -> float:
    row = conn.execute("SELECT SUM(llm_cost) AS s FROM runs").fetchone()
    return row["s"] or 0.0


# --------------------------------------------------------------- anchors

def save_anchors(conn: sqlite3.Connection, rows: Sequence[tuple]) -> None:
    if not rows:
        return
    conn.executemany(
        "INSERT OR REPLACE INTO time_anchors (uid, posted_at) VALUES (?,?)", rows)


def all_anchors(conn: sqlite3.Connection) -> list:
    return [(r["uid"], r["posted_at"]) for r in conn.execute(
        "SELECT uid, posted_at FROM time_anchors ORDER BY uid")]
