from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import requests

from app import config  # noqa: F401  - loads .env

log = logging.getLogger("monday")

API = "https://api.monday.com/v2"
API_VERSION = "2024-10"
_TIMEOUT = 30

#: Board id -> display name, filled in as boards are read, so a page can name its
#: source without spending another API call on it.
BOARD_NAMES: dict[str, str] = {}

#: A full roster is 700+ items over two calls and takes ~10s. Without a cache every
#: page view - and every pagination click - re-pulls the whole board, burns the
#: account's rate limit, and puts a ten-second blocking call on the request path.
_cache: dict[str, tuple[float, list]] = {}
_TTL = 300
_refreshing: set[str] = set()
_lock = threading.Lock()
#: One lock per board, so a cold start does not have the warm thread and the first
#: request both pulling the same 721 items at the same time.
_fetch_locks: dict[str, threading.Lock] = {}


def _lock_for(key: str) -> threading.Lock:
    with _lock:
        return _fetch_locks.setdefault(key, threading.Lock())


def _refresh_async(board_id: str) -> None:
    """Re-pull in the background. Only ever one refresh per board in flight."""
    with _lock:
        if board_id in _refreshing:
            return
        _refreshing.add(board_id)

    def run():
        try:
            fetch_roster(board_id, force=True)
        except Exception:
            log.exception("monday: background refresh failed for %s", board_id)
        finally:
            with _lock:
                _refreshing.discard(board_id)

    threading.Thread(target=run, name=f"monday-refresh-{board_id}", daemon=True).start()


def warm(board_id: str = "") -> None:
    """Populate the cache off the request path, at process start.

    Warms every configured board - warming only the primary one left the first
    visitor paying the full pull for the other two.
    """
    if not is_configured():
        return
    ids = [board_id] if board_id else [b for b, _ in configured_boards()]
    for bid in ids:
        if bid:
            _refresh_async(str(bid))


def is_configured() -> bool:
    return bool(os.getenv("MONDAY_API_TOKEN", "").strip())


def _query(query: str, variables: Optional[dict] = None) -> Optional[dict]:
    token = os.getenv("MONDAY_API_TOKEN", "").strip()
    if not token:
        log.warning("monday: no MONDAY_API_TOKEN - skipping call")
        return None
    try:
        r = requests.post(API, timeout=_TIMEOUT,
                          headers={"Authorization": token, "API-Version": API_VERSION,
                                   "Content-Type": "application/json"},
                          json={"query": query, "variables": variables or {}})
        body = r.json()
    except Exception as exc:
        log.warning("monday: request failed (%s)", exc)
        return None
    if "errors" in body:
        log.warning("monday: API returned errors: %s", str(body["errors"])[:300])
        return None
    return body.get("data")


def list_boards(limit: int = 50) -> list[dict]:
    data = _query("query($l:Int!){ boards(limit:$l){ id name items_count } }", {"l": limit})
    return (data or {}).get("boards") or []


# --- column mapping ----------------------------------------------------------
# Titles are hand-typed by whoever built the board, so match on intent, not equality.
#: Fields resolve in the order listed and the first matching column wins, so the
#: specific patterns must come first. "Main Status" and "Facebook Status" both contain
#: the word status and mean different things - one is the client, one is the service.
_PATTERNS: dict[str, tuple[str, ...]] = {
    "ads_manager":    (r"ads?\s*manager", r"\b(fb|tt|yt)\s*am\b", r"\bam\b"),
    "csm":            (r"client\s*success", r"\bcsm\b"),
    "spend":          (r"monthly\s*ad\s*spend", r"spend", r"budget"),
    "cpl":            (r"cpl\s*7", r"cost\s*per\s*lead", r"\bcpl\b", r"lead\s*cost"),
    "leads":          (r"^leads?$", r"lead\s*count"),
    "board_priority": (r"^priority$", r"priority"),
    "payment_status": (r"payment",),
    "service_status": (r"(facebook|fb|tiktok|tt|youtube|yt)\s*status",),
    "status":         (r"main\s*status", r"^status$", r"status", r"active"),
    "region":         (r"state", r"region", r"location", r"city", r"market"),
    "platform":       (r"platform", r"channel"),
    "account_id":     (r"ad\s*account\s*(id|number|#)", r"ad\s*account"),
}


def map_columns(columns: list[dict]) -> dict[str, str]:
    """{semantic name -> column id}. Unmatched keys are absent.

    Pattern-major, not column-major: for each field the patterns are tried in order
    and each is checked against every column before moving on. Column-major ordering
    let board layout beat pattern specificity - on the YouTube board "Youtube Status"
    sits above "Main Status", so the generic `status` pattern claimed the service
    column and the client's real status was never read.
    """
    out: dict[str, str] = {}
    for field_name, patterns in _PATTERNS.items():
        for pattern in patterns:
            hit = next((c for c in columns
                        if re.search(pattern, (c.get("title") or "").strip().lower())), None)
            if hit is not None:
                out[field_name] = hit["id"]
                break
    missing = [k for k in _PATTERNS if k not in out]
    if missing:
        log.info("monday: no column matched for %s - those fields will read as unknown",
                 ", ".join(missing))
    return out


#: Items on the service boards are named "FB - Client Name" / "Main - Client Name".
#: The prefix is board bookkeeping, not part of the client's name.
_PREFIX = re.compile(r"^\s*(FB|TT|YT|Main|SMM|AI)\s*-\s*", re.I)


def _clean_name(name: str) -> str:
    return _PREFIX.sub("", (name or "").strip()).strip()


_MONEY = re.compile(r"[^0-9.\-]")


def _num(text: Optional[str]) -> Optional[float]:
    """Parse a board cell into a number. Blank and unparseable both mean unknown."""
    if not text:
        return None
    cleaned = _MONEY.sub("", text)
    if cleaned in ("", "-", "."):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


#: A service board carries its OWN status - "Facebook Status" - separate from the
#: client's overall "Main Status". A client can be a live customer whose Facebook ads
#: are switched off, and putting that row in a Facebook triage queue is wrong: there is
#: nothing to triage.
_DEAD_SERVICE = re.compile(r"^\s*(off|paused?|cancell?ed|n/?a|inactive)\s*$", re.I)
_DEAD_GROUP = re.compile(r"onboard|paused|cancell?ed|archiv|churn|new group|lost", re.I)
#: Hard-dead overall states. "Cancel Request" and "Pause Request" are deliberately NOT
#: here - those clients are still running and still spending today, and they are
#: arguably the ones most worth looking at.
_DEAD_MAIN = re.compile(
    r"cancell?ed|\bpaused\b|ghosted|churn|lost|inactive|revoked|do not use", re.I)


@dataclass
class ClientRow:
    id: str
    client: str
    ads_manager: Optional[str] = None
    csm: Optional[str] = None
    spend: Optional[float] = None
    cpl: Optional[float] = None
    leads: Optional[float] = None
    status: Optional[str] = None
    service_status: Optional[str] = None
    payment_status: Optional[str] = None
    board_priority: Optional[str] = None
    board_group: Optional[str] = None
    region: Optional[str] = None
    platform: Optional[str] = None
    account_id: Optional[str] = None
    unmapped: dict = field(default_factory=dict)

    @property
    def inactive_reason(self) -> Optional[str]:
        """Why this row is not in the queue, or None if it is. Never silent.

        Board group first: it is the team's own filing and it is right where the
        status columns are blank.
        """
        if self.board_group and _DEAD_GROUP.search(self.board_group):
            return self.board_group.strip().lower()
        if self.service_status and _DEAD_SERVICE.match(self.service_status):
            return f"service {self.service_status.lower()}"
        if self.status and _DEAD_MAIN.search(self.status):
            return self.status.strip().lower()
        return None

    @property
    def is_active(self) -> bool:
        """Absent status counts as active - dropping a client from the board because
        nobody ticked a box is a silent loss."""
        return self.inactive_reason is None


#: The column fragment is repeated across the first page and every continuation.
_CELLS = """group { title }
          column_values {
            id text
            ... on MirrorValue { display_value }
            ... on BoardRelationValue { display_value }
          }"""


def fetch_roster(board_id: str, limit: int = 500, max_pages: int = 12,
                 force: bool = False) -> Optional[list[ClientRow]]:
    key = str(board_id)
    hit = _cache.get(key)
    if hit and not force:
        age = time.time() - hit[0]
        if age < _TTL:
            return hit[1]
        # Stale-while-revalidate: hand back the slightly old roster now and refresh
        # behind the request. A ten-second wait is worse than a five-minute-old CPL.
        log.info("monday: roster for %s is %.0fs old - serving stale, refreshing behind", key, age)
        _refresh_async(key)
        return hit[1]

    with _lock_for(key):
        # Re-check: another thread may have filled the cache while we waited.
        hit = _cache.get(key)
        if hit and not force and (time.time() - hit[0]) < _TTL:
            return hit[1]
        return _fetch_uncached(board_id, limit, max_pages)


def _fetch_uncached(board_id: str, limit: int, max_pages: int) -> Optional[list[ClientRow]]:
    """The actual network pull. Callers hold the board's lock."""
    key = str(board_id)

    # Mirror and board-relation columns return an EMPTY `text` - their value lives in
    # display_value behind an inline fragment. On this account the ads manager, CSM and
    # state columns are all mirrors, so without these two fragments the roster comes
    # back with every assignment blank and nothing says why.
    data = _query("""
      query($ids:[ID!], $l:Int!){
        boards(ids:$ids){
          id name
          columns { id title type }
          items_page(limit:$l){ cursor items { id name group { title } column_values {
            id text
            ... on MirrorValue { display_value }
            ... on BoardRelationValue { display_value }
          } } }
        }
      }""", {"ids": [str(board_id)], "l": limit})
    if not data or not data.get("boards"):
        return None
    board = data["boards"][0]
    if board.get("name"):
        BOARD_NAMES[str(board_id)] = board["name"]
    colmap = map_columns(board.get("columns") or [])
    titles = {c["id"]: c.get("title", c["id"]) for c in board.get("columns") or []}
    rev = {v: k for k, v in colmap.items()}

    page = board.get("items_page", {}) or {}
    items = list(page.get("items") or [])
    cursor = page.get("cursor")
    pages = 1
    while cursor and pages < max_pages:
        nxt = _query("query($c:String!, $l:Int!){ next_items_page(cursor:$c, limit:$l){ cursor items { id name "
                     + _CELLS + " } } }", {"c": cursor, "l": limit})
        if not nxt or not nxt.get("next_items_page"):
            log.warning("monday: cursor page %d failed - roster may be short of %s items",
                        pages + 1, len(items))
            break
        np = nxt["next_items_page"]
        items += np.get("items") or []
        cursor = np.get("cursor")
        pages += 1
    if cursor:
        log.warning("monday: stopped at the %d-page ceiling with a cursor still open", max_pages)

    rows: list[ClientRow] = []
    for item in items:
        cells = {cv["id"]: ((cv.get("text") or cv.get("display_value") or "").strip())
                 for cv in item.get("column_values", [])}
        row = ClientRow(id=item["id"], client=_clean_name(item.get("name", "")),
                        board_group=((item.get("group") or {}).get("title") or "").strip() or None)
        for cid, text in cells.items():
            name = rev.get(cid)
            if name is None:
                if text:
                    row.unmapped[titles.get(cid, cid)] = text
                continue
            if name in ("spend", "cpl", "leads"):
                setattr(row, name, _num(text))
            else:
                setattr(row, name, text or None)
        rows.append(row)
    log.info("monday: board %s -> %d rows over %d page(s), %d columns mapped",
             board.get("name"), len(rows), pages, len(colmap))
    _cache[str(board_id)] = (time.time(), rows)
    return rows


#: The service boards, in the order they should appear. Each is one client-service
#: pair per row - a client running Facebook and YouTube has a row on both.
DEFAULT_BOARDS: tuple[tuple[str, str], ...] = (
    ("1000000001", "Facebook"),
    ("1000000002", "TikTok"),
    ("1000000003", "YouTube"),
)


def configured_boards() -> list[tuple[str, str]]:
    raw = os.getenv("MONDAY_BOARDS", "").strip()
    if raw:
        out = []
        for part in raw.split(","):
            if ":" in part:
                label, bid = part.split(":", 1)
                out.append((bid.strip(), label.strip()))
        if out:
            return out
    single = os.getenv("MONDAY_CLIENT_BOARD_ID", "").strip()
    if single:
        label = BOARD_NAMES.get(single, "").replace(" Service", "") or "Monday"
        return [(single, label)]
    return list(DEFAULT_BOARDS)


def fetch_all(force: bool = False) -> Optional[list[ClientRow]]:
    """Every configured service board, each row tagged with its platform.

    A board that fails is logged and skipped rather than failing the whole page -
    but the caller is told which ones answered, so a half-empty board never reads
    as a small book.
    """
    rows: list[ClientRow] = []
    ok, failed = [], []
    for bid, label in configured_boards():
        got = fetch_roster(bid, force=force)
        if got is None:
            log.warning("monday: board %s (%s) did not answer - omitted from the view", label, bid)
            failed.append(label)
            continue
        for r in got:
            r.platform = r.platform or label
        rows += got
        ok.append(label)
    if not ok:
        return None
    if failed:
        log.warning("monday: showing %s only; %s unavailable", ", ".join(ok), ", ".join(failed))
    return rows


def find_client_board() -> Optional[dict]:
    """Best guess at the triage board when none is configured.

    Prefers a service board by name - those carry cost per lead, which is the whole
    point - before falling back to the largest board on the account.
    """
    boards = list_boards(limit=200)
    if not boards:
        return None
    real = [b for b in boards if not b.get("name", "").lower().startswith("subitems of")]
    for pattern in (r"facebook service", r"\bservice\b", r"main.*active client", r"client|roster"):
        hits = [b for b in real if re.search(pattern, b.get("name", ""), re.I)]
        if hits:
            return max(hits, key=lambda b: b.get("items_count") or 0)
    return max(real or boards, key=lambda b: b.get("items_count") or 0)
