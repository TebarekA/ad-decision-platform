"""Runtime settings - the switches that must flip WITHOUT a redeploy.

Every ENABLE_* flag in app/config.py is read from the process environment, and on
Railway a variable change redeploys both services and kills the running sweep
(memory: railway-variable-change-redeploys). That is fine for a flag set once; it is
the wrong shape for a switch somebody clicks. This module is the other shape: one
row per key in the `app_setting` table, read over PostgREST with a short in-process
cache, written by a POST from the page.

The sweep computes and stores BOTH engines on every pass regardless; the choice
decides which columns a page reads. Choosing Current again restores the current
verdicts, their history and every status item untouched, because nothing was
overwritten.

Fail-safe in one direction only: anything unreadable, unset or unrecognised is the
engine the team has been using. Nothing can surprise the board with the new verdicts.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Optional

import requests

from app import config  # noqa: F401  - loads .env

log = logging.getLogger("settings")

_TIMEOUT = 8
#: How long a read is trusted before the table is asked again. A flip shows on every
#: process within this many seconds; a second gunicorn worker is the only reason it is
#: not immediate.
TTL_SECONDS = 30.0

ENGINES = ("v1", "v2")
ENGINE_LABEL = {"v1": "Current", "v2": "Phase 2"}
#: What a viewer sees before they choose, and what every new session starts on.
DEFAULT_ENGINE = "v1"

_cache: dict[str, tuple[float, Optional[str]]] = {}
_lock = threading.Lock()


def _base() -> Optional[tuple[str, str]]:
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not url or not key:
        return None
    return url, key


def is_configured() -> bool:
    return _base() is not None


def _headers(key: str, extra: Optional[dict] = None) -> dict:
    h = {"apikey": key, "Authorization": f"Bearer {key}",
         "Content-Type": "application/json"}
    if extra:
        h.update(extra)
    return h


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def get(key: str, default: Optional[str] = None, *, ttl: float = TTL_SECONDS) -> Optional[str]:
    """The stored value for `key`, or `default` when there is none or the store is
    unreachable. Cached for `ttl` seconds per key. Never raises."""
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1] if hit[1] is not None else default
    b = _base()
    if b is None:
        return default
    url, k = b
    try:
        r = requests.get(f"{url}/rest/v1/app_setting", headers=_headers(k),
                         params={"select": "key,value", "key": f"eq.{key}", "limit": "1"},
                         timeout=_TIMEOUT)
        r.raise_for_status()
        rows = r.json()
        value = (rows[0].get("value") if rows else None)
        with _lock:
            _cache[key] = (now, value)
        return value if value is not None else default
    except Exception as exc:
        log.warning("settings: read of %r failed (%s) - using default %r", key, exc, default)
        return default


def set(key: str, value: str, by: str = "") -> bool:  # noqa: A001 - mirrors store.set_status
    """Upsert one setting. Returns whether it persisted. The cache is refreshed on
    success so the same process sees the change on its next read."""
    b = _base()
    if b is None:
        log.warning("settings: cannot persist %s - no Supabase credentials", key)
        return False
    url, k = b
    try:
        r = requests.post(
            f"{url}/rest/v1/app_setting",
            headers=_headers(k, {"Prefer": "resolution=merge-duplicates,return=minimal"}),
            json=[{"key": key, "value": value, "updated_by": by or None,
                   "updated_at": "now()"}],
            timeout=_TIMEOUT)
        r.raise_for_status()
        with _lock:
            _cache[key] = (time.time(), value)
        log.info("settings: %s -> %r by %s", key, value, by or "anonymous")
        return True
    except Exception as exc:
        log.warning("settings: write failed for %s (%s)", key, exc)
        return False


def normalize_engine(value) -> Optional[str]:
    """`value` as one of ENGINES, or None when it is anything else - an unknown name,
    a blank, a stale cookie. Callers fall back to `default_engine()`."""
    v = str(value or "").strip().lower()
    return v if v in ENGINES else None


def default_engine() -> str:
    """The engine a viewer who has not chosen one sees: the current verdicts, unless
    this deployment sets VERDICT_ENGINE (a developer running a local copy on Phase 2).

    Deliberately not a stored row. A page load with no choice behind it opens on
    Current; the choice a viewer does make is theirs alone and lasts their session.
    """
    return normalize_engine(os.getenv("VERDICT_ENGINE")) or DEFAULT_ENGINE
