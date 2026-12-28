"""웹 결정 동기화. Cloudflare Pages Functions 의 결정 API 에서 키워드 결정을 받아
learn 함수로 적용하고, 적용한 id 를 기록한 뒤 서버에 회신한다.

토큰은 환경변수 LOA_SYNC_TOKEN 에서만 읽는다. 실패해도 예외를 밖으로 내보내지 않는다
(기존 실행을 막지 않는다). 사유는 로그에 남긴다.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

import common
import learn as learn_mod
from common import atomic_write_json, get_logger

log = get_logger(__name__)

APPLIED_PATH = common.DATA_DIR / "decisions_applied.json"
TOKEN_ENV = "LOA_SYNC_TOKEN"
URL_ENV = "LOA_DECISIONS_URL"


def _base_url(cfg: dict) -> str:
    pub = cfg.get("publish") or {}
    base = os.environ.get(URL_ENV) or pub.get("url") or "https://%s.pages.dev" % pub.get("project", "")
    return base.rstrip("/")


def _request(url: str, token: str, payload: dict | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("X-Sync-Token", token)
    if data:
        req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "loa-opinion-sync")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _load_applied() -> dict:
    try:
        return json.loads(APPLIED_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError):
        log.error("결정 적용 기록을 읽지 못했다: %s", APPLIED_PATH, exc_info=True)
        raise


def apply_decision(cfg: dict, d: dict) -> bool:
    kind, term, group = d.get("kind"), d.get("term") or "", d.get("group") or ""
    if kind == "add":
        return learn_mod.promote_keyword(cfg, term, group)
    if kind == "move":
        return learn_mod.move_keyword(cfg, term, group)
    if kind == "delete":
        learn_mod.reject(cfg, [term], kind="topics")   # 이미 거절 목록에 있어도 목표 상태가 같으니 성공
        return True
    if kind == "remove":
        return learn_mod.remove_keyword(cfg, term)
    # 그룹 결정: term 자리에 그룹 이름(label)이, group 자리에 그룹 id 가 온다
    if kind == "group_add":
        # group 이 있으면 그 대분류 아래 중분류. new_id 는 웹이 미리 정한 id (미리 넣은 키워드가 이 id 를 쓴다)
        return learn_mod.add_group(cfg, term, group or None, d.get("new_id") or None)
    if kind == "terms_bulk":
        return learn_mod.bulk_terms(cfg, d.get("op") or "", d.get("terms") or [], group)
    if kind == "group_reparent":   # parent 가 빈 값이면 대분류로 올린다
        return learn_mod.reparent_group(cfg, group, d.get("parent") or None)
    if kind == "terms_move":
        return learn_mod.move_terms(cfg, d.get("moves") or [], group)
    if kind == "group_rename":
        return learn_mod.rename_group(cfg, group, term)
    if kind == "group_delete":
        return learn_mod.delete_group(cfg, group)
    log.error("알 수 없는 결정 종류: %r", kind)
    return False


def sync(cfg: dict) -> dict:
    """결정을 받아 적용하고 회신한다. 반환: {"fetched","applied","failed","skipped","acked"}.
    토큰이 없거나 네트워크가 실패하면 로그만 남기고 빈 결과를 돌려준다."""
    out = {"fetched": 0, "applied": 0, "failed": 0, "skipped": 0, "acked": 0}
    token = os.environ.get(TOKEN_ENV)
    if not token:
        log.info("결정 동기화 건너뜀: 환경변수 %s 가 없다", TOKEN_ENV)
        return out
    base = _base_url(cfg)
    try:
        applied = _load_applied()
        resp = _request(base + "/api/decisions", token)
        decisions = resp.get("decisions") or []
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as e:
        log.error("결정 받기 실패 (기존 실행은 계속한다): %s: %s", type(e).__name__, e)
        return out
    out["fetched"] = len(decisions)
    to_ack, results = [], {}
    for d in decisions:
        did = d.get("id")
        if not did:
            continue
        if did in applied:           # 이미 적용함 — 다시 적용하지 않고 회신만 다시 한다
            out["skipped"] += 1
            to_ack.append(did)
            results[did] = applied[did]["result"]
            continue
        try:
            ok = apply_decision(cfg, d)
        except Exception:
            log.error("결정 적용 중 예외 (id=%s)", did, exc_info=True)
            ok = False
        result = "ok" if ok else "failed"
        applied[did] = {"result": result, "kind": d.get("kind"), "term": d.get("term"),
                        "at": common.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        out["applied" if ok else "failed"] += 1
        to_ack.append(did)
        results[did] = result
        log.info("결정 %s: %s %s %s → %s", did, d.get("kind"), d.get("term"), d.get("group") or "", result)
    if not to_ack:
        return out
    try:   # 회신 전에 기록부터 쓴다. 회신이 실패해도 다음 실행에서 중복 적용되지 않는다
        APPLIED_PATH.parent.mkdir(exist_ok=True)
        atomic_write_json(APPLIED_PATH, applied)
    except Exception:
        log.error("결정 적용 기록 쓰기 실패 — 회신하지 않는다", exc_info=True)
        return out
    try:
        r = _request(base + "/api/decisions/ack", token, {"ids": to_ack, "results": results})
        out["acked"] = r.get("acked", 0)
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as e:
        log.error("적용 회신 실패 (다음 실행에서 다시 회신한다): %s: %s", type(e).__name__, e)
    return out
