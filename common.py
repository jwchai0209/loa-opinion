"""공통 유틸: 로깅, 설정 로드, 원자적 JSON 쓰기.

실패 처리 원칙(계획 9번): 조용한 실패를 만들지 않는다.
모든 예외는 구체 타입으로 좁혀 잡고, 최소 한 줄의 로그를 남긴다.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import tempfile
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_DIR = BASE_DIR / "config"
DATA_DIR = BASE_DIR / "data"
REPORTS_DIR = BASE_DIR / "reports"
LOGS_DIR = BASE_DIR / "logs"
FAILED_HTML_DIR = LOGS_DIR / "failed_html"
FAILED_LLM_DIR = LOGS_DIR / "failed_llm"
BACKUP_DIR = CONFIG_DIR / "backups"

DB_PATH = DATA_DIR / "loa.db"
ALL_SOURCES = ("inven", "arca", "dc")


def _enabled_sources() -> tuple:
    """config.sources.<이름>.enabled 가 false 인 소스는 뺀다. 값이 없으면 켜진 것이다."""
    with open(BASE_DIR / "config" / "config.json", encoding="utf-8") as f:
        sources = json.load(f)["sources"]
    return tuple(s for s in ALL_SOURCES if sources[s].get("enabled", True))


SOURCES = _enabled_sources()   # 켜진 소스만


def db_path(cfg: dict, source: str) -> Path:
    """소스별 DB. 인벤은 기존 loa.db 를 그대로 쓴다."""
    return DATA_DIR / cfg["sources"][source]["db"]
CONFIG_PATH = CONFIG_DIR / "config.json"
LEXICON_PATH = CONFIG_DIR / "lexicon.json"
KEYWORDS_PATH = CONFIG_DIR / "keywords.json"
REJECTED_PATH = CONFIG_DIR / "rejected.json"

HOUR_FMT = "%Y-%m-%d %H"
TS_FMT = "%Y-%m-%d %H:%M"
TS_SEC_FMT = "%Y-%m-%d %H:%M:%S"

_LOG_CONFIGURED = False


def ensure_dirs() -> None:
    for d in (CONFIG_DIR, DATA_DIR, REPORTS_DIR, LOGS_DIR,
              FAILED_HTML_DIR, FAILED_LLM_DIR, BACKUP_DIR):
        d.mkdir(parents=True, exist_ok=True)


def setup_logging(verbose: bool = False) -> logging.Logger:
    """파일(회전) + stderr 양쪽으로 보낸다. 수동 실행 시 바로 보이도록."""
    global _LOG_CONFIGURED
    root = logging.getLogger("loa")
    if _LOG_CONFIGURED:
        return root

    ensure_dirs()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.propagate = False
    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-5s | %(name)-18s | %(message)s",
        datefmt=TS_SEC_FMT,
    )

    fh = RotatingFileHandler(
        LOGS_DIR / "collect.log", maxBytes=5 * 1024 * 1024, backupCount=5,
        encoding="utf-8",
    )
    fh.setLevel(logging.DEBUG if verbose else logging.INFO)
    fh.setFormatter(fmt)
    root.addHandler(fh)

    # Windows 콘솔은 기본 cp949라 한글 로그가 깨진다. UTF-8로 맞춘다.
    stream = sys.stderr
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            # 리다이렉트된 스트림 등 재설정이 불가능한 경우. 로그는 파일에 남으므로
            # 치명적이지 않지만, 조용히 넘기지 않고 기록한다.
            root.addHandler(fh)
            root.warning("stderr를 UTF-8로 재설정할 수 없어 콘솔 한글이 깨질 수 있다")
            root.removeHandler(fh)
    sh = logging.StreamHandler(stream)
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    _LOG_CONFIGURED = True
    return root


def get_logger(name: str) -> logging.Logger:
    setup_logging()
    return logging.getLogger(f"loa.{name}")


def load_json(path: Path, what: str) -> dict:
    """설정 파일 로드. 실패는 조용히 넘기지 않고 예외를 올린다."""
    log = get_logger("config")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        log.error("%s 파일이 없습니다: %s", what, path)
        raise
    except json.JSONDecodeError as e:
        log.error("%s JSON 파싱 실패 (%s): line %d col %d — %s",
                  what, path, e.lineno, e.colno, e.msg)
        raise
    except OSError as e:
        log.error("%s 읽기 실패 (%s): %s", what, path, e)
        raise


def load_config() -> dict:
    return load_json(CONFIG_PATH, "config.json")


def atomic_write_json(path: Path, data: dict, *, backup_keep: int = 24,
                      validator=None) -> None:
    """원자적 쓰기 + 쓰기 전 백업 + 쓰기 전후 스키마 검증.

    설정 파일을 자동으로 고치는 구조라 손상 방지가 필수다.
    검증 실패 시 쓰지 않고 예외를 올린다 — 원본은 그대로 남는다.
    """
    log = get_logger("io")

    if validator is not None:
        problem = validator(data)
        if problem:
            log.error("%s 쓰기 전 스키마 검증 실패: %s — 쓰지 않음", path.name, problem)
            raise ValueError(f"{path.name} pre-write validation failed: {problem}")

    ensure_dirs()
    if path.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = BACKUP_DIR / f"{path.stem}_{stamp}{path.suffix}"
        try:
            shutil.copy2(path, backup)
            log.info("%s 백업 생성: %s", path.name, backup.name)
        except OSError as e:
            log.error("%s 백업 실패: %s — 쓰기를 중단한다", path.name, e)
            raise
        _prune_backups(path.stem, backup_keep)

    tmp_fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.stem}_", suffix=".tmp")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except OSError as e:
        log.error("%s 원자적 쓰기 실패: %s", path.name, e)
        try:
            os.unlink(tmp_name)
        except OSError as cleanup_err:
            log.warning("임시 파일 삭제 실패 (%s): %s", tmp_name, cleanup_err)
        raise

    # 쓰기 후 재검증: 디스크에서 다시 읽어 실제로 유효한지 확인한다.
    try:
        reread = load_json(path, path.name)
    except (OSError, json.JSONDecodeError):
        log.error("%s 쓰기 후 재검증 실패 — 파일이 손상되었을 수 있다. "
                  "백업은 %s 에 있다", path.name, BACKUP_DIR)
        raise
    if validator is not None:
        problem = validator(reread)
        if problem:
            log.error("%s 쓰기 후 스키마 검증 실패: %s — 백업은 %s",
                      path.name, problem, BACKUP_DIR)
            raise ValueError(f"{path.name} post-write validation failed: {problem}")
    log.info("%s 저장 완료", path.name)


def _prune_backups(stem: str, keep: int) -> None:
    log = get_logger("io")
    try:
        files = sorted(BACKUP_DIR.glob(f"{stem}_*.json"))
    except OSError as e:
        log.warning("백업 목록 조회 실패: %s", e)
        return
    for old in files[:-keep] if keep > 0 else files:
        try:
            old.unlink()
        except OSError as e:
            log.warning("오래된 백업 삭제 실패 (%s): %s", old.name, e)


def save_failed_payload(directory, name: str, content: str) -> None:
    """파싱 실패한 원문을 보존한다. 사후에 원인을 볼 수 있어야 한다."""
    log = get_logger("io")
    ensure_dirs()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = directory / f"{stamp}_{name}"
    try:
        target.write_text(content, encoding="utf-8", errors="replace")
        log.warning("실패 원문 보존: %s", target)
    except OSError as e:
        log.error("실패 원문 보존 자체가 실패했다 (%s): %s", target, e)


def hour_bucket(ts: datetime) -> str:
    return ts.strftime(HOUR_FMT)


def parse_ts(text: str):
    """'YYYY-MM-DD HH:MM' 또는 ':SS' 포함 형식을 파싱. 실패 시 None."""
    for fmt in (TS_SEC_FMT, TS_FMT, HOUR_FMT):
        try:
            return datetime.strptime(text.strip(), fmt)
        except (ValueError, AttributeError):
            continue
    return None
