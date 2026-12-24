"""Persistence over Supabase PostgREST.

Why REST and not psycopg: the project's DB password has not been issued yet, but the
service key reaches the same Postgres over HTTPS. This keeps the checklist's state
genuinely shared - two people ticking boxes see each other's work - instead of
per-browser localStorage, which would look like coordination without being it.

The service key bypasses row-level security. It is read here, server-side, and never
reaches a template or a browser.
"""
from __future__ import annotations

import logging
import os
from typing import Optional

import requests

# Import for its side effect: config loads .env. Without it this module's behaviour
# depends on whether something else imported config first - an import-order bug that
# only shows up in whichever entry point happens to skip it.
from app import config  # noqa: F401

log = logging.getLogger("store")

_TIMEOUT = 10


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


def get_status() -> dict[str, bool]:
    """Every item's done flag. Empty dict when unreachable - never raises upward.

    A read failure returns {} and SAYS SO in the log. The page then renders from the
    seeded defaults rather than showing a blank board, and the caller can tell the
    difference by asking is_configured().
    """
    b = _base()
    if b is None:
        log.warning("store: SUPABASE_URL/SERVICE_KEY not set - checklist state is not persisted")
        return {}
    url, key = b
    try:
        r = requests.get(f"{url}/rest/v1/access_status", headers=_headers(key),
                         params={"select": "item_key,done"}, timeout=_TIMEOUT)
        r.raise_for_status()
        return {row["item_key"]: bool(row["done"]) for row in r.json()}
    except Exception as exc:
        log.warning("store: read failed (%s) - falling back to seeded defaults", exc)
        return {}


def set_status(item_key: str, done: bool, by: str = "") -> bool:
    """Upsert one item. Returns whether it actually persisted."""
    b = _base()
    if b is None:
        log.warning("store: cannot persist %s - no Supabase credentials", item_key)
        return False
    url, key = b
    try:
        r = requests.post(
            f"{url}/rest/v1/access_status",
            headers=_headers(key, {"Prefer": "resolution=merge-duplicates,return=minimal"}),
            json=[{"item_key": item_key, "done": done, "updated_by": by or None,
                   "updated_at": "now()"}],
            timeout=_TIMEOUT,
        )
        r.raise_for_status()
        log.info("store: %s -> %s by %s", item_key, done, by or "anonymous")
        return True
    except Exception as exc:
        log.warning("store: write failed for %s (%s)", item_key, exc)
        return False
