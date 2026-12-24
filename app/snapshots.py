"""Stored live-platform metrics and per-ad verdicts.

Why this exists: the drill-down fetches one client on demand in about two seconds.
The BOARD needs all ~150 at once, which is ~300 Meta calls and cannot happen inside a
request. So a sweep writes here on a schedule and every reader gets the stored answer.

Every function fails soft and says so. A dashboard that silently shows a week-old
number as if it were live is the exact failure this project exists to remove, so the
read path carries `captured_at` and the UI is expected to render staleness.
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

from app import config  # noqa: F401  - loads .env

log = logging.getLogger("snapshots")

_TIMEOUT = 20
#: PostgREST refuses very large bodies; ad rows are written in chunks this size.
_CHUNK = 200

#: A snapshot older than this is shown as stale rather than as current truth.
STALE_AFTER = timedelta(hours=6)

_PUNCT = re.compile(r"[^a-z0-9]+")

#: Board service labels that a Meta snapshot can legitimately belong to. Lives here
#: rather than in the sweep because the READER needs it too: counting coverage
#: against every active row would report "5 of 183" when 73 of those rows are TikTok
#: and YouTube clients that Meta could never have data for. That reads as a broken
#: sweep instead of a complete one.
META_PLATFORMS = frozenset({"facebook", "meta", "fb", "instagram"})
PLATFORM_KEYS: dict[str, str] = {
    "facebook": "meta", "meta": "meta", "fb": "meta", "instagram": "meta",
    "youtube": "google_ads", "google": "google_ads", "google ads": "google_ads", "yt": "google_ads",
    "tiktok": "tiktok",
}


def platform_key(label: Optional[str]) -> Optional[str]:
    """"Facebook" -> "meta", "YouTube" -> "google_ads"; None for an unknown or empty
    label, never a guess. A stored platform key passes through unchanged."""
    k = (label or "").strip().lower()
    return PLATFORM_KEYS.get(k) or (k if k in set(PLATFORM_KEYS.values()) else None)


def is_meta_platform(label: Optional[str]) -> bool:
    return (label or "").strip().lower() in META_PLATFORMS


def client_key(name: Optional[str]) -> str:
    """Board names are hand-typed and drift in case, spacing and punctuation. Separators
    are DELETED rather than collapsed to a space, because collapsing splits "A/C" into
    "a c" while the same client typed as "AC" stays "ac" - two keys that never join,
    for a client the board lists once. Writer and reader MUST derive this the same
    way, so there is exactly one implementation and both call it.
    """
    return _PUNCT.sub("", (name or "").strip().lower())


def _base() -> Optional[tuple[str, str]]:
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    return (url, key) if url and key else None


def is_configured() -> bool:
    return _base() is not None


def _headers(key: str, extra: Optional[dict] = None) -> dict:
    h = {"apikey": key, "Authorization": f"Bearer {key}",
         "Content-Type": "application/json"}
    if extra:
        h.update(extra)
    return h


def _now() -> datetime:
    return datetime.now(timezone.utc)


_PAGE = 1000

_ORDER: dict[str, str] = {
    "ad_current": "ad_id.asc,window_days.asc",
    "ad_verdict": "id.asc",
    "ad_state": "ad_id.asc",
    "ad_change": "id.asc",
    "verdict_status": "id.asc",
    "suggestion_status": "id.asc",
    "email_subscription": "id.asc",
    "ad_suggestion": "id.asc",
    "llm_response": "id.asc",
    "account_snapshot": "client_key.asc,window_days.asc",
    "snapshot_run": "run_id.asc",
    "ad_verdict_first": "ad_id.asc,action.asc",
    "ad_verdict_first_v2": "ad_id.asc,action.asc",
    "ad_daily": "ad_id.asc,day.asc",
}

BOOK_HEAVY_COLUMNS = ("v2_explanation",)
_COLUMNS_TTL = 600.0
_columns_cache: dict[str, tuple[float, list]] = {}


def _columns(table: str) -> list[str]:
    """The table's column names from a one-row probe, cached ten minutes. Empty when the
    probe fails or the table is empty; callers then fall back to select=*."""
    hit = _columns_cache.get(table)
    if hit and time.time() - hit[0] < _COLUMNS_TTL:
        return hit[1]
    b = _base()
    if b is None:
        return []
    url, key = b
    try:
        r = requests.get(f"{url}/rest/v1/{table}", headers=_headers(key),
                         params={"select": "*", "limit": "1"}, timeout=_TIMEOUT)
        r.raise_for_status()
        rows = r.json()
        cols = list(rows[0].keys()) if rows else []
    except Exception as exc:
        log.warning("snapshots: column probe of %s failed (%s) - reading every column", table, exc)
        cols = []
    if cols:
        _columns_cache[table] = (time.time(), cols)
    return cols


def select_except(table: str, exclude: tuple) -> str:
    """A PostgREST select list of every column but `exclude`, or "*" when the columns
    cannot be learned. PostgREST has no "all but one", so the list is spelled out."""
    cols = [c for c in _columns(table) if c not in exclude]
    return ",".join(cols) if cols else "*"


def campaigns_for(ad_ids: list, window_days: int) -> dict:
    ids = [str(i) for i in ad_ids if i]
    if not ids:
        return {}
    out: dict = {}
    for start in range(0, len(ids), 100):
        chunk = ",".join(ids[start:start + 100])
        rows, _ = _get_all("ad_current", {"select": "ad_id,campaign_name,account_id",
                                          "window_days": f"eq.{window_days}", "ad_id": f"in.({chunk})"})
        for r in rows:
            out[str(r["ad_id"])] = {"campaign": r.get("campaign_name") or "", "account_id": r.get("account_id") or ""}
    return out


def offer_details_for(ad_ids: list, window_days: int) -> dict:
    ids = [str(i) for i in ad_ids if i]
    if not ids:
        return {}
    out: dict = {}
    for start in range(0, len(ids), 100):
        chunk = ",".join(ids[start:start + 100])
        rows, _ = _get_all("ad_current", {"select": "ad_id,creative_offer,title,body",
                                          "window_days": f"eq.{window_days}", "ad_id": f"in.({chunk})"})
        for r in rows:
            out[str(r["ad_id"])] = {"creative_offer": r.get("creative_offer"), "title": r.get("title"),
                                   "body": r.get("body")}
    return out


def _get_all(path: str, params: dict, cap: int = 20_000) -> tuple[list, bool]:

    """Every row of a PostgREST query. Returns (rows, complete).

    `complete` is False when the cap was reached, so a caller can SAY it is showing
    a partial list rather than presenting a truncated one as the whole thing.
    """
    b = _base()
    if b is None:
        return [], True
    url, key = b
    params = dict(params)
    if "order" not in params and path in _ORDER:
        params["order"] = _ORDER[path]
    out: list = []
    start = 0
    while start < cap:
        headers = _headers(key, {"Range-Unit": "items",
                                 "Range": f"{start}-{start + _PAGE - 1}"})
        r = requests.get(f"{url}/rest/v1/{path}", headers=headers,
                         params=params, timeout=_TIMEOUT)
        # 206 Partial Content is the normal answer to a Range request.
        if r.status_code not in (200, 206):
            r.raise_for_status()
        batch = r.json()
        out += batch
        if len(batch) < _PAGE:
            return out, True
        start += _PAGE
    log.error("snapshots: %s hit the %d-row cap - the list shown is INCOMPLETE",
              path, cap)
    return out, False


# --- writes ------------------------------------------------------------------
def _align(rows: list[dict]) -> list[dict]:
    """Give every row in a batch the same key set, filling gaps with None.

    PostgREST rejects a bulk body whose objects have different keys - "All object
    keys must match", HTTP 400, the whole batch. Rows here are legitimately ragged:
    a matched client carries the full metric ladder, an unmatched one carries a
    status and a reason and nothing else.

    This is why the first test of the write path passed on five clients and the real
    sweep stored nothing: all five happened to be matched, so the sample was
    homogeneous and never exercised the mixed shape that is normal at full size.
    """
    if not rows:
        return rows
    keys: set[str] = set()
    for r in rows:
        keys.update(r)
    return [{k: r.get(k) for k in keys} for r in rows]


def _post_tolerant(url: str, key: str, table: str, chunk: list[dict], prefer: str,
                   dropped: set, params: Optional[dict] = None) -> tuple[bool, str]:
    def send(rows):
        r = requests.post(f"{url}/rest/v1/{table}", headers=_headers(key, {"Prefer": prefer}),
                          params=params, json=rows, timeout=_TIMEOUT)
        r.raise_for_status()
    body = ""
    for _attempt in range(10):
        try:
            send(_without(chunk, dropped) if dropped else chunk)
            return True, ""
        except Exception as exc:
            body = getattr(getattr(exc, "response", None), "text", "") or str(exc)
        missing = _missing_column(body)
        if not missing or missing in dropped:
            break
        dropped.add(missing)
        log.error("snapshots: %s has no column %r - RUN `python scripts/migrate_snapshots.py --apply`. "
                  "Storing the remaining columns without it for now.", table, missing)
    return False, body[:300]


def upsert_accounts(rows: list[dict]) -> int:
    """Upsert account snapshots. Returns how many actually persisted, not how many
    were offered - the difference is the whole point of instrumenting outcomes."""
    if not rows:
        return 0
    b = _base()
    if b is None:
        log.warning("snapshots: no Supabase credentials - %d account rows dropped", len(rows))
        return 0
    url, key = b
    rows = _align(rows)
    written = 0
    dropped: set = set()
    for i in range(0, len(rows), _CHUNK):
        chunk = rows[i:i + _CHUNK]
        ok, err = _post_tolerant(url, key, "account_snapshot", chunk,
                                 "resolution=merge-duplicates,return=minimal", dropped)
        if ok:
            written += len(chunk)
        else:
            log.warning("snapshots: account upsert failed for %d rows %s", len(chunk), err)
    return written


def insert_ad_verdicts(rows: list[dict]) -> int:
    """Append shadow-mode history. Returns rows actually written."""
    if not rows:
        return 0
    b = _base()
    if b is None:
        log.warning("snapshots: no Supabase credentials - %d ad verdicts dropped", len(rows))
        return 0
    url, key = b
    rows = _align(rows)
    written = 0
    dropped: set = set()
    for i in range(0, len(rows), _CHUNK):
        chunk = rows[i:i + _CHUNK]
        ok, err = _post_tolerant(url, key, "ad_verdict", chunk, "return=minimal", dropped)
        if ok:
            written += len(chunk)
        else:
            log.warning("snapshots: ad verdict insert failed for %d rows %s", len(chunk), err)
    return written


def upsert_current_ads(rows: list[dict], report: Optional[dict] = None) -> int:
    """Replace the current ad list. Returns rows actually written.

    Upserted rather than appended: this table answers "what is running right now",
    which is the unit the actual work happens in - an ads manager cuts and scales
    ADS, not accounts. ad_verdict stays the once-a-day history.
    """
    if not rows:
        return 0
    b = _base()
    if b is None:
        log.warning("snapshots: no Supabase credentials - %d ad rows dropped", len(rows))
        return 0
    url, key = b
    rows, collapsed = _collapse_duplicates(rows)
    nonfinite = [0]
    rows = [_finite(r, nonfinite) for r in rows]
    if nonfinite[0]:
        log.warning("snapshots: %d non-finite numbers (inf/nan) replaced with null before the "
                    "ad upsert", nonfinite[0])
    if report is not None:
        report["duplicates_collapsed"] = collapsed
        report["non_finite_replaced"] = nonfinite[0]
        report["rows_failed"] = 0
    rows = _align(rows)
    written = 0
    dropped: set = set()
    for i in range(0, len(rows), _CHUNK):
        chunk = rows[i:i + _CHUNK]
        if dropped:
            chunk = _without(chunk, dropped)
        try:
            r = requests.post(
                f"{url}/rest/v1/ad_current",
                headers=_headers(key, {"Prefer": "resolution=merge-duplicates,return=minimal"}),
                json=chunk, timeout=_TIMEOUT)
            r.raise_for_status()
            written += len(chunk)
            continue
        except Exception as first:
            # Bound to a name that outlives the except block. Python unbinds the
            # `as` target on exit, and the log line below needs it - a plain timeout
            # raised UnboundLocalError here before the test for it existed.
            exc = first
            body = getattr(getattr(first, "response", None), "text", "")

        missing = _missing_column(body)
        if missing and missing not in dropped:
            dropped.add(missing)
            log.error("snapshots: ad_current has no column %r - RUN "
                      "`python scripts/migrate_snapshots.py --apply`. Storing the "
                      "remaining columns without it for now.", missing)
            try:
                r = requests.post(
                    f"{url}/rest/v1/ad_current",
                    headers=_headers(key, {"Prefer": "resolution=merge-duplicates,return=minimal"}),
                    json=_without(chunk, dropped), timeout=_TIMEOUT)
                r.raise_for_status()
                written += len(chunk)
                continue
            except Exception as second:
                body = getattr(getattr(second, "response", None), "text", "")
                exc = second

        log.error("snapshots: ad upsert FAILED for %d rows (%s) %s",
                  len(chunk), exc, body[:300])
        if report is not None:
            report["rows_failed"] = report.get("rows_failed", 0) + len(chunk)
    if dropped:
        log.error("snapshots: %d column(s) were dropped from every ad row this sweep "
                  "because the table does not have them: %s", len(dropped),
                  ", ".join(sorted(dropped)))
    if report is not None:
        report["columns_dropped"] = sorted(dropped)
    return written


def _finite(value, counter: list):
    """inf and nan become None, recursively. json.dumps writes them as `Infinity` / `NaN`,
    which is not JSON: PostgREST answered 400 and a whole 200-row chunk was lost for one
    tip whose subject sat at 0% (run 20260907T180714Z: 600 rows in three chunks)."""
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            counter[0] += 1
            return None
        return value
    if isinstance(value, dict):
        return {k: _finite(v, counter) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v, counter) for v in value]
    return value


def _collapse_duplicates(rows: list[dict]) -> tuple[list[dict], int]:
    """One row per (ad_id, window_days) - the table's primary key - first copy kept."""
    seen: set = set()
    out: list[dict] = []
    dropped_clients: dict = {}
    for r in rows:
        k = (r.get("ad_id"), r.get("window_days"))
        if k in seen:
            c = r.get("client") or "?"
            dropped_clients[c] = dropped_clients.get(c, 0) + 1
            continue
        seen.add(k)
        out.append(r)
    n = len(rows) - len(out)
    if n:
        log.warning("snapshots: %d duplicate ad rows collapsed before the upsert (same ad "
                    "under two client rows): %s", n, dropped_clients)
    return out, n


#: PostgREST names the offending column in its message, e.g.
#: "Could not find the 'ns_cpm' column of 'ad_current' in the schema cache".
_MISSING_COL = re.compile(
    r"""could\s+not\s+find\s+the\s+['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?\s+column""",
    re.IGNORECASE)


def _missing_column(body: str) -> Optional[str]:
    """The column name PostgREST rejected, or None if this was some other failure.

    Only ever used to DROP a field from a write. It must not match loosely - silently
    discarding a column that does exist would lose real data while looking healthy.
    """
    if not body:
        return None
    m = _MISSING_COL.search(body)
    return m.group(1) if m else None


def _without(rows: list[dict], keys: set) -> list[dict]:
    return [{k: v for k, v in r.items() if k not in keys} for r in rows]


def current_ads(window_days: int = 30, run_id: Optional[str] = None,
                limit: int = 5000, *, strict: bool = False, platform: Optional[str] = "meta") -> list[dict]:
    """Filtering to one run_id is what retires an ad that has since been paused: it
    simply stops being written, and no delete is needed. Without that filter the
    list would accumulate every ad that has ever run.
    """
    b = _base()
    if b is None:
        return []
    url, key = b
    if run_id is None:
        run = book_run(window_days, platform)
        run_id = (run or {}).get("run_id")
        if not run_id:
            return []
    try:
        params = {"select": select_except("ad_current", BOOK_HEAVY_COLUMNS),
                  "window_days": f"eq.{window_days}", "run_id": f"eq.{run_id}"}
        if platform:
            params["platform"] = f"eq.{platform}"
        rows, complete = _get_all("ad_current", params, cap=limit)
    except Exception as exc:
        log.warning("snapshots: current-ads read failed (%s)", exc)
        if strict:
            raise
        return []
    log.info("snapshots: %d live ads from run %s%s", len(rows), run_id,
             "" if complete else " (TRUNCATED)")
    return rows


def explanations_for(ad_ids: list, window_days: int, run_id: Optional[str] = None) -> dict[str, dict]:
    ids = [str(i) for i in ad_ids if i]
    out: dict[str, dict] = {}
    if not ids or _base() is None:
        return out
    for start in range(0, len(ids), 100):
        chunk = ",".join(ids[start:start + 100])
        params = {"select": "ad_id,v2_explanation", "window_days": f"eq.{window_days}",
                  "ad_id": f"in.({chunk})"}
        if run_id:
            params["run_id"] = f"eq.{run_id}"
        try:
            rows, _ = _get_all("ad_current", params)
        except Exception as exc:
            log.warning("snapshots: explanation read failed (%s) - the hover shows the sentence", exc)
            return out
        for r in rows:
            if isinstance(r.get("v2_explanation"), dict):
                out[str(r["ad_id"])] = r["v2_explanation"]
    return out


def ads_for_client(client: str, window_days: int = 30, platform: Optional[str] = "meta") -> list[dict]:
    b = _base()
    if b is None:
        return []
    run = book_run(window_days, platform)
    run_id = (run or {}).get("run_id")
    if not run_id:
        return []
    try:
        params = {"select": "*", "window_days": f"eq.{window_days}", "run_id": f"eq.{run_id}",
                  "client_key": f"eq.{client_key(client)}"}
        if platform:
            params["platform"] = f"eq.{platform}"
        rows, _ = _get_all("ad_current", params, cap=5000)
        return rows
    except Exception as exc:
        log.warning("snapshots: stored-ads read failed for %s (%s)", client, exc)
        return []


def last_finished_run(window_days: int = 30) -> Optional[dict]:
    """The most recent sweep that actually COMPLETED.

    The ad list must not switch to a half-written run mid-sweep, which is what
    last_run() would give during a pass.
    """
    b = _base()
    if b is None:
        return None
    url, key = b
    try:
        r = requests.get(f"{url}/rest/v1/snapshot_run", headers=_headers(key),
                         params={"select": "*", "window_days": f"eq.{window_days}",
                                 "finished_at": "not.is.null",
                                 "order": "started_at.desc", "limit": "1"},
                         timeout=_TIMEOUT)
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None
    except Exception as exc:
        log.warning("snapshots: finished-run lookup failed (%s)", exc)
        return None


def last_finished_any() -> Optional[dict]:
    """Every sweep-written table - ad_change, ad_state, ad_verdict, llm_response - last
    changed no later than this run finished, so the pages that show those tables keep
    what they read until this id changes. Ordered by finished_at, not started_at: the
    7-day and 30-day passes overlap in start order but never in finish order.
    """
    b = _base()
    if b is None:
        return None
    url, key = b
    try:
        r = requests.get(f"{url}/rest/v1/snapshot_run", headers=_headers(key),
                         params={"select": "run_id,window_days,finished_at",
                                 "finished_at": "not.is.null",
                                 "order": "finished_at.desc", "limit": "1"},
                         timeout=_TIMEOUT)
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None
    except Exception as exc:
        log.warning("snapshots: finished-run lookup failed (%s)", exc)
        return None


def llm_usd_last_24h() -> Optional[float]:
    """What every run started in the rolling 24 hours has spent on the LLM.

    None when the read fails - the caller must then refuse to spend, not assume zero.
    A run that has not finished yet carries null and counts as zero here; its own
    spend is bounded by the per-run ceiling.
    """
    b = _base()
    if b is None:
        return None
    url, key = b
    since = (_now() - timedelta(hours=24)).isoformat()
    try:
        r = requests.get(f"{url}/rest/v1/snapshot_run", headers=_headers(key),
                         params={"select": "llm_usd", "started_at": f"gte.{since}",
                                 "limit": "1000"},
                         timeout=_TIMEOUT)
        r.raise_for_status()
        return float(sum(float(row.get("llm_usd") or 0) for row in r.json()))
    except Exception as exc:
        log.warning("snapshots: 24h LLM spend lookup failed (%s) - LLM will not run", exc)
        return None


# --- LLM answers: the cache, the history and the hover all read one table -----------
def llm_cached(input_hash: str) -> Optional[dict]:
    """The newest stored answer to exactly this question, or None.

    None also when the store is unreachable - the caller then asks live, which costs a
    call but never a wrong answer. A negative answer (a fit check that said no) is an
    answer and is returned like any other; not remembering it is what re-asks it hourly.
    """
    b = _base()
    if b is None or not input_hash:
        return None
    url, key = b
    params = {"select": "id,response,created_at,job", "input_hash": f"eq.{input_hash}",
              "order": "created_at.desc", "limit": "1"}
    if config.LLM_CACHE_IGNORE_BEFORE:
        params["created_at"] = f"gte.{config.LLM_CACHE_IGNORE_BEFORE}"
    try:
        r = requests.get(f"{url}/rest/v1/llm_response", headers=_headers(key),
                         params=params, timeout=_TIMEOUT)
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None
    except Exception as exc:
        log.warning("snapshots: llm answer lookup failed (%s) - asking live", exc)
        return None


def insert_llm_response(row: dict) -> bool:
    """Remember one answer. False means it was used this run but will be asked again."""
    b = _base()
    if b is None:
        return False
    url, key = b
    try:
        r = requests.post(f"{url}/rest/v1/llm_response",
                          headers=_headers(key, {"Prefer": "return=minimal"}),
                          json=[row], timeout=_TIMEOUT)
        r.raise_for_status()
        return True
    except Exception as exc:
        log.warning("snapshots: llm_response insert failed (%s) - answer used, not "
                    "remembered", exc)
        return False


def llm_responses(client_key: Optional[str] = None, ad_id: Optional[str] = None,
                  job: Optional[str] = None, run_id: Optional[str] = None,
                  limit: int = 100, offset: int = 0) -> tuple[list[dict], int]:
    """One page of stored answers, newest first, and how many match in total."""
    b = _base()
    if b is None:
        return [], 0
    url, key = b
    params: dict = {"select": "*", "order": "created_at.desc"}
    if client_key:
        params["client_key"] = f"eq.{client_key}"
    if ad_id:
        params["or"] = f"(subject_ad_id.eq.{ad_id},exemplar_ad_id.eq.{ad_id})"
    if job:
        params["job"] = f"eq.{job}"
    if run_id:
        params["run_id"] = f"eq.{run_id}"
    headers = _headers(key, {"Prefer": "count=exact", "Range-Unit": "items",
                             "Range": f"{offset}-{offset + limit - 1}"})
    try:
        r = requests.get(f"{url}/rest/v1/llm_response", headers=headers,
                         params=params, timeout=_TIMEOUT)
        if r.status_code not in (200, 206):
            r.raise_for_status()
        rows = r.json()
        tail = (r.headers.get("Content-Range") or "").split("/")[-1]
        total = int(tail) if tail.isdigit() else len(rows)
        return rows, total
    except Exception as exc:
        log.warning("snapshots: llm_response read failed (%s)", exc)
        return [], 0


def llm_cost_rows(days: int = 30) -> list[dict]:
    """Every stored answer's cost fields for the last `days` days - the cost panel's input.

    The same rows the spend guard is built on, so the panel and the guard cannot show
    two different numbers for the same day.
    """
    b = _base()
    if b is None:
        return []
    since = (_now() - timedelta(days=days)).isoformat()
    rows, complete = _get_all("llm_response", {
        "select": "created_at,job,usd,tokens_in,tokens_out,client,client_key,run_id",
        "created_at": f"gte.{since}", "order": "created_at.desc"})
    if not complete:
        log.warning("snapshots: llm cost rows truncated at %d - the panel understates", len(rows))
    return rows


def start_run(run_id: str, window_days: int, host: str = "") -> bool:
    b = _base()
    if b is None:
        return False
    url, key = b
    try:
        r = requests.post(f"{url}/rest/v1/snapshot_run",
                          headers=_headers(key, {"Prefer": "resolution=merge-duplicates,return=minimal"}),
                          json=[{"run_id": run_id, "window_days": window_days,
                                 "host": host[:120] or None,
                                 "started_at": _now().isoformat()}],
                          timeout=_TIMEOUT)
        r.raise_for_status()
        return True
    except Exception as exc:
        log.warning("snapshots: could not open run %s (%s)", run_id, exc)
        return False


def finish_run(run_id: str, summary: dict) -> bool:
    b = _base()
    if b is None:
        return False
    url, key = b
    payload = {k: summary.get(k) for k in (
        "clients_total", "clients_ok", "clients_unmatched", "clients_no_ads",
        "clients_error", "ads_seen", "verdicts_written", "accounts_written",
        "ads_written", "write", "history", "llm_usd", "llm_calls",
        "postpass", "north_star",
        "v2")}
    payload["finished_at"] = _now().isoformat()
    detail = summary.get("detail")
    if detail:
        payload["detail"] = str(detail)[:500]
    # A column this table does not have yet must not stop the run from closing: an
    # unclosed run reads as "abandoned" on /sweepz. Strip the unknown column and retry,
    # the same way upsert_current_ads does.
    for _attempt in range(4):
        try:
            r = requests.patch(f"{url}/rest/v1/snapshot_run",
                               headers=_headers(key, {"Prefer": "return=minimal"}),
                               params={"run_id": f"eq.{run_id}"},
                               json=payload, timeout=_TIMEOUT)
            if getattr(r, "status_code", None) == 400:
                col = _missing_column(getattr(r, "text", "") or "")
                if col and col in payload:
                    log.warning("snapshots: snapshot_run has no column %r - closing the "
                                "run without it; run scripts/migrate_snapshots.py --apply", col)
                    payload.pop(col)
                    continue
            r.raise_for_status()
            return True
        except Exception as exc:
            log.warning("snapshots: could not close run %s (%s)", run_id, exc)
            return False
    return False


# --- reads -------------------------------------------------------------------
def latest_by_client(window_days: int = 30, platform: Optional[str] = "meta") -> dict[str, dict]:
    """Stored snapshot per client for one window and one platform, keyed by client_key()."""
    b = _base()
    if b is None:
        return {}
    url, key = b
    try:
        params = {"select": "*", "window_days": f"eq.{window_days}"}
        if platform:
            params["platform"] = f"eq.{platform}"
        rows, _complete = _get_all("account_snapshot", params)
    except Exception as exc:
        log.warning("snapshots: read failed (%s) - board falls back to Monday only", exc)
        return {}
    out = {}
    for row in rows:
        k = row.get("client_key")
        if k:
            out[k] = row
    log.info("snapshots: loaded %d stored snapshots for the %dd window (%s)", len(out), window_days,
             platform or "every platform")
    return out


def book_run(window_days: int, platform: Optional[str] = "meta") -> Optional[dict]:
    run = last_finished_run(window_days)
    if platform in (None, "meta") or not run or not run.get("run_id"):
        return run
    b = _base()
    if b is None:
        return run
    url, key = b
    try:
        r = requests.get(f"{url}/rest/v1/ad_current", headers=_headers(key),
                         params={"select": "ad_id", "platform": f"eq.{platform}", "window_days": f"eq.{window_days}",
                                 "run_id": f"eq.{run['run_id']}", "limit": "1"}, timeout=_TIMEOUT)
        r.raise_for_status()
        if r.json():
            return run
        r = requests.get(f"{url}/rest/v1/ad_current", headers=_headers(key),
                         params={"select": "run_id,captured_at", "platform": f"eq.{platform}",
                                 "window_days": f"eq.{window_days}", "order": "captured_at.desc", "limit": "1"},
                         timeout=_TIMEOUT)
        r.raise_for_status()
        rows = r.json()
    except Exception as exc:
        # Unreachable store: the finished run stands, as it did before.
        log.warning("snapshots: book run read failed for %s (%s) - reading the finished run", platform, exc)
        return run
    if not rows or not rows[0].get("run_id"):
        return None
    log.info("snapshots: %s book is run %s (its last pull), not the finished run %s", platform,
             rows[0]["run_id"], run["run_id"])
    return {"run_id": rows[0]["run_id"], "finished_at": rows[0].get("captured_at"), "window_days": window_days,
            "carried": True}


def last_platform_capture(platform: str, window_days: int) -> Optional[datetime]:
    b = _base()
    if b is None:
        return None
    url, key = b
    try:
        r = requests.get(f"{url}/rest/v1/account_snapshot", headers=_headers(key),
                         params={"select": "captured_at", "platform": f"eq.{platform}",
                                 "window_days": f"eq.{window_days}", "status": "eq.ok",
                                 "order": "captured_at.desc", "limit": "1"}, timeout=_TIMEOUT)
        r.raise_for_status()
        rows = r.json()
        return parse_ts(rows[0].get("captured_at")) if rows else None
    except Exception as exc:
        log.warning("snapshots: last capture read failed for %s (%s)", platform, exc)
        return None


def last_run(window_days: Optional[int] = None) -> Optional[dict]:
    """The most recent sweep, for the staleness banner."""
    b = _base()
    if b is None:
        return None
    url, key = b
    params = {"select": "*", "order": "started_at.desc", "limit": "1"}
    if window_days is not None:
        params["window_days"] = f"eq.{window_days}"
    try:
        r = requests.get(f"{url}/rest/v1/snapshot_run", headers=_headers(key),
                         params=params, timeout=_TIMEOUT)
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None
    except Exception as exc:
        log.warning("snapshots: run lookup failed (%s)", exc)
        return None


def last_history_at(window_days: int = 30) -> Optional[datetime]:
    """When shadow history was last appended for this window.

    The board wants fresh account totals often; the shadow record only needs one
    sample a day. Without this check an hourly sweep would append every ad every
    hour - ~5,400 rows a pass - and the history would be 24x larger while saying
    exactly the same thing.
    """
    b = _base()
    if b is None:
        return None
    url, key = b
    try:
        r = requests.get(f"{url}/rest/v1/ad_verdict", headers=_headers(key),
                         params={"select": "captured_at",
                                 "window_days": f"eq.{window_days}",
                                 "order": "captured_at.desc", "limit": "1"},
                         timeout=_TIMEOUT)
        r.raise_for_status()
        rows = r.json()
        return parse_ts(rows[0]["captured_at"]) if rows else None
    except Exception as exc:
        log.warning("snapshots: history timestamp lookup failed (%s)", exc)
        return None


def history(client: str, window_days: int = 30, limit: int = 400,
            platform: Optional[str] = "meta") -> list[dict]:
    """Shadow-mode history for one client on one platform, newest first."""
    b = _base()
    if b is None:
        return []
    url, key = b
    try:
        params = {"select": "*", "client_key": f"eq.{client_key(client)}",
                  "window_days": f"eq.{window_days}", "order": "captured_at.desc", "limit": str(limit)}
        if platform:
            params["platform"] = f"eq.{platform}"
        r = requests.get(f"{url}/rest/v1/ad_verdict", headers=_headers(key), params=params,
                         timeout=_TIMEOUT)
        r.raise_for_status()
        return r.json()
    except Exception as exc:
        log.warning("snapshots: history read failed for %s (%s)", client, exc)
        return []


def verdict_history(days: int = 30, engine: str = "v1", platform: Optional[str] = "meta") -> list[dict]:
    """The append-only shadow history for the last `days` days, oldest first."""
    b = _base()
    if b is None:
        return []
    since = (_now() - timedelta(days=days)).isoformat()
    col = "v2_action" if engine == "v2" else "action"
    params = {"select": f"ad_id,{col},captured_at,client_key,client",
              "captured_at": f"gte.{since}", "order": "captured_at.asc,id.asc"}
    if platform:
        params["platform"] = f"eq.{platform}"
    rows, complete = _get_all("ad_verdict", params, cap=60_000)
    if not complete:
        log.warning("snapshots: verdict history truncated at %d rows", len(rows))
    if engine == "v2":
        rows = [{**r, "action": r.get("v2_action")} for r in rows if r.get("v2_action")]
    return rows


def verdict_first_seen(days: int = 30, engine: str = "v1", platform: Optional[str] = "meta") -> list[dict]:
    """Read from the ad_verdict_first view (scripts/migrate_snapshots.py): a few thousand
    rows instead of the whole once-a-day history, and it does not grow as the history
    deepens. `last_at` keeps the population identical to the history read - an ad whose
    last verdict row is older than the window is out, as before. When the view is
    missing or unreachable the full history is read instead, and the log says so.
    """
    b = _base()
    if b is None:
        return []
    since = (_now() - timedelta(days=days)).isoformat()
    view = "ad_verdict_first_v2" if engine == "v2" else "ad_verdict_first"
    try:
        # A TOTAL order. Rows written in one batch share a timestamp, and pages cut
        # through a run of ties on an unstable order skip and repeat rows.
        params = {"select": "ad_id,action,client_key,client,first_at",
                  "last_at": f"gte.{since}",
                  "order": "first_at.asc,ad_id.asc,action.asc,client_key.asc"}
        if platform:
            params["platform"] = f"eq.{platform}"
        rows, complete = _get_all(view, params, cap=20_000)
    except requests.RequestException as exc:
        log.warning("snapshots: %s view unavailable (%s) - reading the full "
                    "history instead; run scripts/migrate_snapshots.py --apply", view, exc)
        return verdict_history(days, engine, platform)
    if not complete:
        log.warning("snapshots: first-seen verdicts truncated at %d rows", len(rows))
    return [{"ad_id": r.get("ad_id"), "action": r.get("action"),
             "captured_at": r.get("first_at"),
             "client_key": r.get("client_key"), "client": r.get("client")} for r in rows]


def prior_verdicts(rows: list[dict]) -> dict[str, dict]:
    """ad_id -> the most recently STORED verdict for it, plus how often it was seen."""
    out: dict[str, dict] = {}
    for row in rows:
        aid = row.get("ad_id")
        if not aid:
            continue
        seen = parse_ts(row.get("captured_at"))
        cur = out.get(aid)
        if cur is None:
            out[aid] = {"action": row.get("action"), "reason": row.get("reason"),
                        "at": seen, "first": seen, "passes": 1,
                        "cpl": row.get("cpl")}
            continue
        cur["passes"] += 1
        if seen and (cur["at"] is None or seen > cur["at"]):
            cur.update(action=row.get("action"), reason=row.get("reason"),
                       at=seen, cpl=row.get("cpl"))
        if seen and (cur["first"] is None or seen < cur["first"]):
            cur["first"] = seen
    return out


def parse_ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def is_stale(captured_at: Optional[str], now: Optional[datetime] = None) -> bool:
    dt = parse_ts(captured_at)
    if dt is None:
        return True
    return (now or _now()) - dt > STALE_AFTER


# --- single-runner lease -----------------------------------------------------
# --- change history ---------------------------------------------------------
# ad_current is upserted, so it holds one pass and cannot answer "what changed".
# ad_state holds the last known state of every ad we have ever seen, keyed on Meta's
# ad id; ad_change is the append-only record of the differences between passes.

def all_ad_state() -> tuple[dict[str, dict], bool]:
    """Every stored ad state, keyed by ad_id, and whether the read was complete."""
    b = _base()
    if b is None:
        return {}, False
    url, key = b
    rows, complete = _get_all("ad_state", {"select": "*"})
    return {str(r.get("ad_id")): r for r in rows}, complete


def ad_state_slim() -> tuple[dict[str, dict], bool]:
    if _base() is None:
        return {}, False
    rows, complete = _get_all("ad_state", {"select": "ad_id,active,adset_name"})
    return {str(r.get("ad_id")): r for r in rows}, complete


def upsert_ad_state(rows: list[dict]) -> int:
    """Replace the stored state for these ads. Returns rows actually written.

    Defends itself against a duplicate ad_id in the payload: Postgres rejects an
    upsert that touches the same key twice IN ONE STATEMENT, and the rejection takes
    the whole 400-row chunk with it - 399 innocent ads losing their state because one
    account was swept under two roster rows. Last occurrence wins.
    """
    if not rows:
        return 0
    unique: dict = {}
    for r in rows:
        unique[str(r.get("ad_id"))] = r
    if len(unique) != len(rows):
        log.warning("snapshots: %d duplicate ad_ids collapsed in ad_state payload",
                    len(rows) - len(unique))
    rows = list(unique.values())
    b = _base()
    if b is None:
        log.warning("snapshots: no credentials - ad state not written")
        return 0
    url, key = b
    written = 0
    dropped: set = set()
    for i in range(0, len(rows), 400):
        chunk = _align(rows[i:i + 400])
        ok, err = _post_tolerant(url, key, "ad_state", chunk, "resolution=merge-duplicates,return=minimal",
                                 dropped, params={"on_conflict": "ad_id"})
        if ok:
            written += len(chunk)
        else:
            log.error("snapshots: ad_state upsert failed for %d rows %s", len(chunk), err)
    return written


def insert_ad_changes(rows: list[dict]) -> int:
    """Append change rows. Returns rows actually written, not offered."""
    if not rows:
        return 0
    b = _base()
    if b is None:
        log.warning("snapshots: no credentials - %d changes not recorded", len(rows))
        return 0
    url, key = b
    written = 0
    dropped: set = set()
    for i in range(0, len(rows), 400):
        chunk = _align(rows[i:i + 400])
        ok, err = _post_tolerant(url, key, "ad_change", chunk, "return=minimal", dropped)
        if ok:
            written += len(chunk)
        else:
            log.error("snapshots: ad_change insert failed for %d rows %s", len(chunk), err)
    return written


def ad_rows(ad_id: str) -> list[dict]:
    """The ad's stored rows, one per window (the newest run of each)."""
    if _base() is None or not ad_id:
        return []
    rows, _ = _get_all("ad_current", {"select": "*", "ad_id": f"eq.{ad_id}", "order": "window_days.asc"})
    return rows


_VERDICT_COLS = "captured_at,action,reason,confidence,spend,cpm,ctr,opt_in,cpl,run_id"
_VERDICT_COLS_V2 = _VERDICT_COLS + ",v2_action,v2_reason,v2_confidence,v2_secondary_action,v2_secondary_reason"


def ad_verdicts(ad_id: str, window_days: int = 7, limit: int = 800) -> list[dict]:
    if _base() is None or not ad_id:
        return []
    params = {"ad_id": f"eq.{ad_id}", "window_days": f"eq.{window_days}", "order": "captured_at.asc,id.asc"}
    try:
        rows, _ = _get_all("ad_verdict", {"select": _VERDICT_COLS_V2, **params}, cap=limit)
        return rows
    except requests.RequestException as exc:
        log.warning("snapshots: verdict history with v2 columns failed (%s) - reading v1 columns; run "
                    "scripts/migrate_snapshots.py --apply", exc)
        rows, _ = _get_all("ad_verdict", {"select": _VERDICT_COLS, **params}, cap=limit)
        return rows


def changes_since(since_iso: str, cap: int = 20_000) -> list[dict]:
    """Change rows detected at or after `since_iso`, oldest first - the Phase 2 engine's
    cooldown and budget-change inputs, read once per sweep. A total order on the page
    (detected_at, id), per memory postgrest-paging-needs-a-total-order."""
    if _base() is None:
        return []
    try:
        rows, complete = _get_all("ad_change", {"select": "ad_id,change_type,detected_at",
                                                "detected_at": f"gte.{since_iso}",
                                                "order": "detected_at.asc,id.asc"}, cap=cap)
    except Exception as exc:
        log.warning("snapshots: recent-changes read failed (%s) - Phase 2 runs without change history", exc)
        return []
    if not complete:
        log.warning("snapshots: recent changes truncated at %d rows", len(rows))
    return rows


def ad_changes(ad_id: str) -> list[dict]:
    """Every logged change on one ad, newest first."""
    if _base() is None or not ad_id:
        return []
    rows, _ = _get_all("ad_change", {"select": "*", "ad_id": f"eq.{ad_id}", "order": "detected_at.desc"})
    return rows


def verdict_status_for_ad(ad_id: str) -> list[dict]:
    """Every status item ever opened on one ad, newest first, closed ones included."""
    if _base() is None or not ad_id:
        return []
    rows, _ = _get_all("verdict_status", {"select": "*", "ad_id": f"eq.{ad_id}", "order": "verdict_since.desc"})
    return rows


def all_verdict_status(days: int = 30) -> list[dict]:
    """Every status item opened in the last `days`, for the analytics panel."""
    if _base() is None:
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows, _ = _get_all("verdict_status", {"select": "*", "verdict_since": f"gte.{since}"})
    return rows


def open_verdict_status() -> tuple[dict[str, dict], bool]:
    if _base() is None:
        return {}, False
    rows, complete = _get_all("verdict_status", {"select": "*", "closed_at": "is.null"})
    out: dict[str, dict] = {}
    for r in rows:
        role = r.get("role") or "primary"
        out[str(r.get("ad_id")) if role == "primary" else f"{r.get('ad_id')}#{role}"] = r
    return out, complete


def insert_verdict_status(rows: list[dict]) -> int:
    """Open new items. Returns rows written."""
    if not rows:
        return 0
    b = _base()
    if b is None:
        return 0
    url, key = b
    written = 0
    for i in range(0, len(rows), 400):
        chunk = _align(rows[i:i + 400])
        try:
            r = requests.post(f"{url}/rest/v1/verdict_status", headers=_headers(key, {"Prefer": "return=minimal"}),
                              json=chunk, timeout=_TIMEOUT)
            r.raise_for_status()
            written += len(chunk)
        except Exception as exc:
            log.error("snapshots: verdict_status insert failed for %d rows (%s)", len(chunk), exc)
    return written


def update_verdict_status(updates: dict) -> int:
    """PATCH each item by id with only the fields that changed (close, confirm). A
    merge-upsert would null every column it was not given, so it is one PATCH per item;
    there are a handful per sweep."""
    if not updates:
        return 0
    b = _base()
    if b is None:
        return 0
    url, key = b
    written = 0
    for item_id, fields in updates.items():
        try:
            r = requests.patch(f"{url}/rest/v1/verdict_status", headers=_headers(key, {"Prefer": "return=minimal"}),
                               params={"id": f"eq.{item_id}"}, json=fields, timeout=_TIMEOUT)
            r.raise_for_status()
            written += 1
        except Exception as exc:
            log.error("snapshots: verdict_status update failed for id %s (%s)", item_id, exc)
    return written


def set_verdict_status(ad_id: str, fields: dict, role: str = "primary") -> bool:
    """The person's change on the OPEN item of an ad, for one role. Returns whether a
    row was hit."""
    b = _base()
    if b is None:
        return False
    url, key = b
    try:
        r = requests.patch(f"{url}/rest/v1/verdict_status",
                           headers=_headers(key, {"Prefer": "return=representation"}),
                           params={"ad_id": f"eq.{ad_id}", "closed_at": "is.null", "role": f"eq.{role}"},
                           json=fields, timeout=_TIMEOUT)
        r.raise_for_status()
        return bool(r.json())
    except Exception as exc:
        log.error("snapshots: verdict_status set failed for ad %s (%s)", ad_id, exc)
        return False


def daily_series(client_key: str, since: str, until: str, window_days: int = 7,
                 platform: Optional[str] = "meta") -> list[dict]:
    """One row per ad per local day for a client on one platform, from the `ad_daily`
    view: the latest 7-day-window reading that day (spend, impressions, clicks, leads).
    `since`/`until` are ISO dates, inclusive. Empty when the store is unreachable."""
    if _base() is None or not client_key:
        return []
    params = {"select": "ad_id,ad_name,day,spend,impressions,clicks,leads",
              "client_key": f"eq.{client_key}", "window_days": f"eq.{window_days}",
              "and": f"(day.gte.{since},day.lte.{until})", "order": "day.asc"}
    if platform:
        params["platform"] = f"eq.{platform}"
    rows, complete = _get_all("ad_daily", params, cap=20_000)
    if not complete:
        log.warning("snapshots: daily series for %s truncated at %d rows", client_key, len(rows))
    return rows


def changes(limit: int = 4000) -> list[dict]:
    """Recorded changes, newest first. Empty when the store is unreachable."""
    b = _base()
    if b is None:
        return []
    url, key = b
    rows, complete = _get_all("ad_change",
                              {"select": "*", "order": "detected_at.desc"}, cap=limit)
    if not complete:
        log.warning("snapshots: change history truncated at %d rows", len(rows))
    return rows


def acquire_lease(name: str, holder: str, ttl_seconds: int) -> bool:
    """Take the sweep lease, or return False if someone else holds a live one.

    Two gunicorn workers both sweeping would double every Meta call and race the
    writes. The lease EXPIRES rather than being released-only, so a process killed
    mid-sweep does not block the next one forever.
    """
    b = _base()
    if b is None:
        log.warning("snapshots: no store - refusing the sweep lease %r", name)
        return False
    url, key = b
    now = _now()
    expires = now + timedelta(seconds=ttl_seconds)
    try:
        # Only replace a lease that has ALREADY EXPIRED. PostgREST turns the filter
        # into a WHERE, so this is one atomic conditional UPDATE, not read-then-write.
        r = requests.patch(f"{url}/rest/v1/refresh_lease",
                           headers=_headers(key, {"Prefer": "return=representation"}),
                           params={"name": f"eq.{name}",
                                   "expires_at": f"lt.{now.isoformat()}"},
                           json={"holder": holder[:120], "acquired_at": now.isoformat(),
                                 "expires_at": expires.isoformat()},
                           timeout=_TIMEOUT)
        r.raise_for_status()
        if r.json():
            return True
    except Exception as exc:
        log.warning("snapshots: lease update failed for %s (%s)", name, exc)
        return False
    try:
        # No expired row was updated: either nobody has ever held it, or it is live.
        # An insert distinguishes them - the primary key rejects the second case.
        r = requests.post(f"{url}/rest/v1/refresh_lease",
                          headers=_headers(key, {"Prefer": "return=minimal"}),
                          json=[{"name": name, "holder": holder[:120],
                                 "acquired_at": now.isoformat(),
                                 "expires_at": expires.isoformat()}],
                          timeout=_TIMEOUT)
        if r.status_code in (200, 201, 204):
            return True
        if r.status_code == 409:
            log.info("snapshots: lease %s is held elsewhere - skipping this cycle", name)
            return False
        log.warning("snapshots: lease insert returned %s", r.status_code)
        return False
    except Exception as exc:
        log.warning("snapshots: lease insert failed for %s (%s)", name, exc)
        return False


def renew_lease(name: str, holder: str, ttl_seconds: int) -> bool:
    """Extend OUR lease. False means we no longer hold it and must stop.

    Paired with a short TTL this is what makes a killed sweep recoverable. A long
    flat TTL is the alternative and it is worse in both directions: too short and a
    slow sweep loses its own lease mid-run, too long and a container killed at
    minute one blocks every other process for the rest of the window. A live sweep
    keeps renewing; a dead one stops, and the lease frees itself within one TTL.

    The holder filter is the safety: it can only ever extend a lease we still own,
    so a process that already lost it cannot steal it back mid-write.
    """
    b = _base()
    if b is None:
        return False
    url, key = b
    now = _now()
    try:
        r = requests.patch(f"{url}/rest/v1/refresh_lease",
                           headers=_headers(key, {"Prefer": "return=representation"}),
                           params={"name": f"eq.{name}", "holder": f"eq.{holder[:120]}"},
                           json={"expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat()},
                           timeout=_TIMEOUT)
        r.raise_for_status()
        if r.json():
            return True
        log.warning("snapshots: lease %s is no longer ours - another process took it", name)
        return False
    except Exception as exc:
        # A transient network blip must not abort a sweep that is otherwise fine;
        # the lease will simply expire if we really are dead.
        log.warning("snapshots: lease renewal failed for %s (%s) - continuing", name, exc)
        return True


def abandoned_run(run: Optional[dict], lease_holder_live: bool,
                  now: Optional[datetime] = None,
                  grace_seconds: int = 1800) -> bool:
    """True when a run started, never recorded a finish, and nothing is still doing it.

    Without this a container killed mid-sweep leaves a row with finished_at null
    forever, and every reader sees the same shape as a run that completed and stored
    nothing. Those are opposite problems and must not look alike.
    """
    if not run or run.get("finished_at"):
        return False
    if lease_holder_live:
        return False                     # still running, not abandoned
    started = parse_ts(run.get("started_at"))
    if started is None:
        return True
    return ((now or _now()) - started).total_seconds() > grace_seconds


def lease_is_live(lease: Optional[dict], now: Optional[datetime] = None) -> bool:
    """Is this lease still held? Purely 'does it expire in the future'.

    Deliberately NOT is_stale(): that answers "is this snapshot too old to trust"
    against a six-hour window, which has nothing to do with a lease's own expiry.
    An unparseable or missing expiry counts as NOT held - the safe direction, since
    treating a dead lease as live would stall every sweep until someone noticed.
    """
    if not lease:
        return False
    expires = parse_ts(lease.get("expires_at"))
    if expires is None:
        return False
    return expires > (now or _now())


def lease_state(name: str) -> Optional[dict]:
    """The current lease row, or None. Used to tell 'running' from 'died'."""
    b = _base()
    if b is None:
        return None
    url, key = b
    try:
        r = requests.get(f"{url}/rest/v1/refresh_lease", headers=_headers(key),
                         params={"select": "*", "name": f"eq.{name}"}, timeout=_TIMEOUT)
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None
    except Exception as exc:
        log.warning("snapshots: lease lookup failed (%s)", exc)
        return None


def release_lease(name: str, holder: str) -> None:
    """Expire our own lease early so the next cycle need not wait out the TTL."""
    b = _base()
    if b is None:
        return
    url, key = b
    try:
        requests.patch(f"{url}/rest/v1/refresh_lease",
                       headers=_headers(key, {"Prefer": "return=minimal"}),
                       params={"name": f"eq.{name}", "holder": f"eq.{holder[:120]}"},
                       json={"expires_at": _now().isoformat()}, timeout=_TIMEOUT)
    except Exception as exc:
        log.warning("snapshots: lease release failed for %s (%s)", name, exc)


def open_suggestion_status() -> tuple[dict[str, dict], bool]:
    """Every open item keyed client_key|identity, and whether the read was complete."""
    if _base() is None:
        return {}, False
    rows, complete = _get_all("suggestion_status", {"select": "*", "closed_at": "is.null", "order": "id.asc"})
    return {f"{r.get('client_key')}|{r.get('identity')}": r for r in rows}, complete


def all_suggestion_status(days: int = 30) -> list[dict]:
    """Every item opened in the last `days`, for the analytics panel."""
    if _base() is None:
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows, _ = _get_all("suggestion_status", {"select": "*", "opened_at": f"gte.{since}", "order": "id.asc"})
    return rows


def insert_suggestion_status(rows: list[dict]) -> int:
    if not rows:
        return 0
    b = _base()
    if b is None:
        return 0
    url, key = b
    written = 0
    for i in range(0, len(rows), 400):
        chunk = _align(rows[i:i + 400])
        try:
            r = requests.post(f"{url}/rest/v1/suggestion_status", headers=_headers(key, {"Prefer": "return=minimal"}),
                              json=chunk, timeout=_TIMEOUT)
            r.raise_for_status()
            written += len(chunk)
        except Exception as exc:
            log.error("snapshots: suggestion_status insert failed for %d rows (%s)", len(chunk), exc)
    return written


def update_suggestion_status(updates: dict) -> int:
    if not updates:
        return 0
    b = _base()
    if b is None:
        return 0
    url, key = b
    written = 0
    for item_id, fields in updates.items():
        try:
            r = requests.patch(f"{url}/rest/v1/suggestion_status", headers=_headers(key, {"Prefer": "return=minimal"}),
                               params={"id": f"eq.{item_id}"}, json=fields, timeout=_TIMEOUT)
            r.raise_for_status()
            written += 1
        except Exception as exc:
            log.error("snapshots: suggestion_status update failed for id %s (%s)", item_id, exc)
    return written


def set_suggestion_status(client_key: str, identity: str, fields: dict) -> bool:
    """The person's change on the OPEN item of one client's suggestion."""
    b = _base()
    if b is None:
        return False
    url, key = b
    try:
        r = requests.patch(f"{url}/rest/v1/suggestion_status",
                           headers=_headers(key, {"Prefer": "return=representation"}),
                           params={"client_key": f"eq.{client_key}", "identity": f"eq.{identity}", "closed_at": "is.null"},
                           json=fields, timeout=_TIMEOUT)
        r.raise_for_status()
        return bool(r.json())
    except Exception as exc:
        log.error("snapshots: suggestion_status set failed for %s|%s (%s)", client_key, identity, exc)
        return False


def email_subscriptions() -> list[dict]:
    if _base() is None:
        return []
    rows, _ = _get_all("email_subscription", {"select": "*", "order": "id.asc"})
    return rows


def insert_email_subscription(row: dict) -> Optional[int]:
    """Store one subscription; its new id, or None with the failure logged."""
    b = _base()
    if b is None:
        return None
    url, key = b
    try:
        r = requests.post(f"{url}/rest/v1/email_subscription",
                          headers=_headers(key, {"Prefer": "return=representation"}), json=row, timeout=_TIMEOUT)
        r.raise_for_status()
        got = r.json()
        return int(got[0]["id"]) if got else None
    except Exception as exc:
        log.error("snapshots: email_subscription insert failed (%s)", exc)
        return None


def update_email_subscription(sub_id, fields: dict) -> bool:
    b = _base()
    if b is None:
        return False
    url, key = b
    try:
        r = requests.patch(f"{url}/rest/v1/email_subscription", headers=_headers(key, {"Prefer": "return=representation"}),
                           params={"id": f"eq.{sub_id}"}, json=fields, timeout=_TIMEOUT)
        r.raise_for_status()
        return bool(r.json())
    except Exception as exc:
        log.error("snapshots: email_subscription update failed for id %s (%s)", sub_id, exc)
        return False


def delete_email_subscription(sub_id) -> bool:
    b = _base()
    if b is None:
        return False
    url, key = b
    try:
        r = requests.delete(f"{url}/rest/v1/email_subscription", headers=_headers(key, {"Prefer": "return=representation"}),
                            params={"id": f"eq.{sub_id}"}, timeout=_TIMEOUT)
        r.raise_for_status()
        return bool(r.json())
    except Exception as exc:
        log.error("snapshots: email_subscription delete failed for id %s (%s)", sub_id, exc)
        return False


def upsert_ad_suggestions(rows: list[dict]) -> int:
    """Insert new (ad, identity, referenced ad) pairs and refresh the ones seen before; the
    table's trigger keeps each pair's first date. Returns rows actually stored."""
    if not rows:
        return 0
    b = _base()
    if b is None:
        return 0
    url, key = b
    rows = _align(rows)
    written = 0
    for i in range(0, len(rows), _CHUNK):
        chunk = rows[i:i + _CHUNK]
        try:
            r = requests.post(f"{url}/rest/v1/ad_suggestion",
                              headers=_headers(key, {"Prefer": "resolution=merge-duplicates,return=minimal"}),
                              params={"on_conflict": "ad_id,window_days,identity,source_ad_id"},
                              json=chunk, timeout=_TIMEOUT)
            r.raise_for_status()
            written += len(chunk)
        except Exception as exc:
            body = getattr(getattr(exc, "response", None), "text", "")
            log.warning("snapshots: ad_suggestion upsert failed for %d rows (%s) %s", len(chunk), exc, body[:300])
    return written


def ad_suggestions(ad_id: str, window_days: int = 7) -> list[dict]:
    """One ad's suggestion history for one window, newest first."""
    if _base() is None or not ad_id:
        return []
    rows, _ = _get_all("ad_suggestion", {"select": "*", "ad_id": f"eq.{ad_id}", "window_days": f"eq.{window_days}",
                                         "order": "first_at.desc,id.desc"})
    return rows
