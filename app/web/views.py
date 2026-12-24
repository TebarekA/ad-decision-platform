"""Filtering, grouping and pagination for the triage board.

Kept out of app.py so the rules are testable without a request context.

Two rules matter more than the rest.

**Severity is always judged against the whole book's median, never the filtered
subset.** Re-baselining on the filter would mean that narrowing to one ads manager
makes roughly half of *their* clients look bad by construction, no matter how well
they are doing. Filtering changes what you see, not what counts as bad.
"""
from __future__ import annotations

from statistics import median
from typing import Any, Iterable, Optional

# The join key between a board row and a stored snapshot. Imported rather than
# re-implemented: two normalizations that drift apart would silently drop clients
# off the live columns with nothing in the logs to say so.
from app.snapshots import client_key

URGENT_RATIO = 1.5
WATCH_RATIO = 1.15

PAGE_SIZE = 50
#: Rows shown per group in a grouped view before it offers "see all".
GROUP_PREVIEW = 8

MAX_GROUPS = 12

#: Views that list clients. "ads" is deliberately absent: it lists ads.
CLIENT_VIEWS = ("queue", "manager", "csm", "platform", "region")
#: Views the ad-list template renders.
AD_VIEWS = ("ads", "campaign")

#: view key -> (label, row attribute, the filter param that narrows to one group).
#: "queue" is the flat ranked list and groups by nothing.
VIEWS: dict[str, tuple[str, Optional[str], Optional[str]]] = {
    #: Rendered by a different template - it is a list of ADS, not of clients. Only
    #: offered on a platform whose ads we can actually see.
    "ads":      ("Ads", None, None),
    #: Also rendered by the ad-list template, grouped rather than flat.
    "campaign": ("By campaign", None, None),
    "queue":    ("Consolidated", None, None),
    "manager":  ("By ads manager", "ads_manager", "am"),
    "csm":      ("By client success", "csm", "csm"),
    "platform": ("By service", "platform", "platform"),
    "region":   ("By region", "region", "region"),
}

#: query param -> row attribute. Values compare case-insensitively and exactly.
#: Columns that can name more than one person.
PEOPLE_FIELDS = ("ads_manager", "csm")

FILTERS: dict[str, str] = {
    "am": "ads_manager",
    "csm": "csm",
    "region": "region",
    "platform": "platform",
    "priority": "board_priority",
}


#: Live metric columns, in the order the board shows them. Each is
#: (key, label, unit) where unit drives formatting and the direction of "good".
LIVE_METRICS = [
    ("live_cpm", "CPM", "money"),
    ("live_ctr", "Click-thru", "pct"),
    ("live_opt_in", "Opt-in", "pct"),
    ("live_cpl", "Cost / lead", "money"),
]


def split_people(value) -> list[str]:
    """"A, B" -> ["A", "B"]. A single name comes back as a one-item list."""
    return [p.strip() for p in (value or "").split(",") if p.strip()]


def person_matches(value, wanted: str) -> bool:
    """True when `wanted` is any one of the people named in `value`."""
    w = wanted.strip().lower()
    return any(p.lower() == w for p in split_people(value))


def book_median(rows: Iterable) -> Optional[float]:
    """Median CPL across every active row, before any filter is applied."""
    cpls = sorted(r.cpl for r in rows if r.is_active and r.cpl is not None)
    return median(cpls) if cpls else None


def live_median(view_rows: Iterable[dict], field: str = "live_cpl") -> Optional[float]:
    """Median of one live metric across display rows that actually have it.

    Separate from book_median on purpose: this one is computed from Meta's numbers
    only. See the module docstring - the two are never pooled.
    """
    vals = sorted(r[field] for r in view_rows
                  if r.get(field) is not None)
    return median(vals) if vals else None


def live_book_stats(rows: Iterable, snaps: dict) -> dict:
    """Whole-book medians of every live metric, plus how many clients feed them."""
    return {
        "book_cpl": live_book_median(rows, snaps, "cpl"),
        "book_cpm": live_book_median(rows, snaps, "cpm"),
        "book_ctr": _pct(live_book_median(rows, snaps, "ctr")),
        "book_optin": _pct(live_book_median(rows, snaps, "opt_in")),
        "book_covered": sum(
            1 for r in rows if r.is_active
            and (snaps.get(client_key(getattr(r, "client", None))) or {}).get("status") == "ok"),
    }


def live_book_median(rows: Iterable, snaps: dict, field: str = "cpl") -> Optional[float]:
    """Median of one LIVE metric across every active row that has a snapshot.

    Computed over the whole book before filtering, for the same reason board_median
    is: a per-filter baseline would make half of any manager's clients look bad by
    construction.
    """
    vals = []
    for r in rows:
        if not r.is_active:
            continue
        snap = snaps.get(client_key(getattr(r, "client", None)))
        if snap and snap.get("status") == "ok" and snap.get(field) is not None:
            vals.append(float(snap[field]))
    return median(sorted(vals)) if vals else None


def _pct(v: Optional[float]) -> Optional[float]:
    return None if v is None else v * 100.0


def live_fields(snap: Optional[dict]) -> dict:
    """Flatten one stored snapshot into the display fields the board renders.

    A row with no snapshot gets every field as None and `live_status` "none" - which
    the template renders as an em dash. It must never render as zero: "we have not
    looked at this client" and "this client spent nothing" are opposite findings.
    """
    if not snap:
        return {"live_status": "none", "live_cpl": None, "live_cpm": None,
                "live_ctr": None, "live_opt_in": None, "live_spend": None,
                "live_leads": None, "live_impressions": None, "live_clicks": None,
                "live_ads": None, "live_delivering": None,
                "live_needs_action": None, "live_verdicts": None,
                "live_volume_state": None, "live_client_leads": None, "live_expected_leads": None,
                "live_lead_target": None, "live_lead_period_days": None,
                "live_volume_basis": None, "live_period_since": None, "live_period_until": None,
                "live_captured_at": None, "live_stale": False,
                "live_account_id": None, "live_confidence": None,
                "live_detail": None}
    status = snap.get("status") or "none"
    ok = status == "ok"
    return {
        "live_status": status,
        "live_cpl": snap.get("cpl") if ok else None,
        "live_cpm": snap.get("cpm") if ok else None,
        "live_ctr": _pct(snap.get("ctr")) if ok else None,
        "live_opt_in": _pct(snap.get("opt_in")) if ok else None,
        "live_spend": snap.get("spend") if ok else None,
        "live_leads": snap.get("leads") if ok else None,
        "live_impressions": snap.get("impressions") if ok else None,
        "live_clicks": snap.get("clicks") if ok else None,
        "live_ads": snap.get("ads") if ok else None,
        "live_delivering": snap.get("delivering") if ok else None,
        "live_needs_action": snap.get("needs_action") if ok else None,
        "live_verdicts": snap.get("verdicts") if ok else None,
        "live_volume_state": snap.get("volume_state") if ok else None,
        "live_client_leads": snap.get("client_leads") if ok else None,
        "live_expected_leads": snap.get("expected_leads") if ok else None,
        "live_lead_target": snap.get("lead_target") if ok else None,
        "live_lead_period_days": snap.get("lead_period_days") if ok else None,
        "live_volume_basis": snap.get("volume_basis") if ok else None,
        "live_period_since": snap.get("period_since") if ok else None,
        "live_period_until": snap.get("period_until") if ok else None,
        "live_captured_at": snap.get("captured_at"),
        "live_stale": False,          # filled by the caller, which knows "now"
        "live_account_id": snap.get("account_id"),
        "live_confidence": snap.get("confidence"),
        "live_detail": snap.get("detail"),
    }


def classify(cpl: Optional[float], baseline: Optional[float]) -> tuple[str, str]:
    if cpl is None or not baseline:
        return "none", "no data"
    ratio = cpl / baseline
    if ratio >= URGENT_RATIO:
        return "bad", "needs work"
    if ratio >= WATCH_RATIO:
        return "warn", "watch"
    return "good", "healthy"


def classify_row(row, baseline: Optional[float], snaps: Optional[dict] = None,
                 live_baseline: Optional[float] = None) -> tuple[str, str]:
    """Severity for one board row, live-first, board as fallback."""
    if snaps:
        snap = snaps.get(client_key(getattr(row, "client", None)))
        if snap and snap.get("status") == "ok" and snap.get("cpl") is not None and live_baseline:
            return classify(float(snap["cpl"]), live_baseline)
    return classify(getattr(row, "cpl", None), baseline)


def apply_filters(rows: list, params: dict) -> list:
    """Narrow by the FILTERS map plus a free-text `q` on the client name."""
    out = rows
    for key, attr in FILTERS.items():
        wanted = (params.get(key) or "").strip()
        if not wanted:
            continue
        if attr in PEOPLE_FIELDS:
            out = [r for r in out if person_matches(getattr(r, attr, None), wanted)]
        else:
            out = [r for r in out
                   if (getattr(r, attr, None) or "").strip().lower() == wanted.lower()]

    flag = (params.get("flag") or "").strip().lower()
    if flag:
        baseline = params.get("_baseline")
        snaps = params.get("_snaps")
        live_baseline = params.get("_live_baseline")
        out = [r for r in out
               if classify_row(r, baseline, snaps, live_baseline)[0] == flag]

    q = (params.get("q") or "").strip().lower()
    if q:
        out = [r for r in out if q in (r.client or "").lower()]
    return out


def facets(rows: list) -> dict[str, list[str]]:
    """Distinct values per filterable field, for the dropdowns.

    Built from the ACTIVE rows only - offering a filter that can only ever return
    an empty table is a dead control.
    """
    active = [r for r in rows if r.is_active]
    out: dict[str, list[str]] = {}
    for key, attr in FILTERS.items():
        if attr in PEOPLE_FIELDS:
            vals = {p for r in active for p in split_people(getattr(r, attr, None))}
        else:
            vals = {(getattr(r, attr, None) or "").strip() for r in active}
        vals.discard("")
        if key == "priority":
            order = {"high": 0, "med": 1, "medium": 1, "low": 2}
            out[key] = sorted(vals, key=lambda v: (order.get(v.lower(), 3), v.lower()))
        else:
            out[key] = sorted(vals, key=str.lower)
    return out


def to_view(rows: list, baseline: Optional[float], snaps: Optional[dict] = None,
            live_baseline: Optional[float] = None, stale_fn=None) -> list[dict]:
    """Rows as display dicts, worst cost-per-lead first.

    Rows with no CPL sort last, never first - unknown is not the same as bad. With no
    CPL anywhere the order falls back to alphabetical rather than implying that
    arbitrary API order is a priority order.

    When `snaps` is given, each row also carries Meta's live numbers, and severity is
    judged on the LIVE cost per lead against the LIVE median wherever one exists,
    falling back to the board's against the board's. `priority_source` records which,
    so the page can say so rather than presenting a mixed ranking as one thing.
    """
    snaps = snaps or {}
    have_cpl = any(r.cpl is not None for r in rows)
    if have_cpl:
        ordered = sorted(rows, key=lambda r: (r.cpl is None, -(r.cpl or 0)))
    else:
        ordered = sorted(rows, key=lambda r: (r.client or "").lower())

    view = []
    for r in ordered:
        live = live_fields(snaps.get(client_key(r.client)))
        if live["live_captured_at"] and stale_fn:
            live["live_stale"] = bool(stale_fn(live["live_captured_at"]))
        # Live beats board: it is the platform's own number for a stated window,
        # against a median built the same way. Each is only ever compared to its own.
        # classify_row is shared with the status filter so the two cannot disagree.
        cls, label = classify_row(r, baseline, snaps, live_baseline)
        if live["live_cpl"] is not None and live_baseline:
            source = "meta"
        else:
            source = "monday" if r.cpl is not None else "none"
        spread = None
        raw = r.unmapped.get("_spread")
        if raw:
            lo, mid, hi = raw
            pos = 0 if hi == lo else round((mid - lo) / (hi - lo) * 100)
            spread = {"lo": float(lo), "mid": float(mid), "hi": float(hi),
                      "pos": max(4, min(96, pos))}
        view.append({
            "client": r.client, "ads_manager": r.ads_manager, "csm": r.csm,
            "region": r.region, "platform": r.platform, "spend": r.spend, "cpl": r.cpl,
            "priority": label, "priority_class": cls, "board_priority": r.board_priority,
            "payment": r.payment_status, "spread": spread,
            "priority_source": source,
            "contact": r.unmapped.get("Contact") or r.unmapped.get("Email"),
            # carried so the drill-down can resolve the Meta account without
            # re-reading the board
            "account_id": r.account_id,
            **live,
        })
    return view


#: sort key -> (row field, default direction on first click).
#: Money and severity open worst-first because that is what the page is for; names
#: and places open A-Z because that is how you look something up.
SORTS: dict[str, tuple[str, str]] = {
    "client":   ("client", "asc"),
    "cpl":      ("cpl", "desc"),
    "spend":    ("spend", "desc"),
    "manager":  ("ads_manager", "asc"),
    "csm":      ("csm", "asc"),
    "region":   ("region", "asc"),
    "platform": ("platform", "asc"),
    "priority": ("board_priority", "asc"),
    # Live columns. Cost and spend open worst-first; rate columns open LOWEST-first,
    # because a low click-through or a low opt-in is the problem, not a high one.
    "live_cpl":   ("live_cpl", "desc"),
    "live_cpm":   ("live_cpm", "desc"),
    "live_ctr":   ("live_ctr", "asc"),
    "live_optin": ("live_opt_in", "asc"),
    "live_spend": ("live_spend", "desc"),
    "action":     ("live_needs_action", "desc"),
}

_PRIORITY_ORDER = {"high": 0, "med": 1, "medium": 1, "low": 2}


def row_totals(rows) -> dict:
    """Footer totals for a list of CLIENT display rows."""
    rows = list(rows)
    live_spend = sum(float(r.get("live_spend") or 0) for r in rows)
    leads = sum(int(r.get("live_leads") or 0) for r in rows)
    impressions = sum(int(r.get("live_impressions") or 0) for r in rows)
    clicks = sum(int(r.get("live_clicks") or 0) for r in rows)
    board_spend = sum(float(r.get("spend") or 0) for r in rows)
    live = live_spend > 0 or leads > 0
    return {
        "rows": len(rows),
        "live": live,
        "spend": (live_spend or None) if live else (board_spend or None),
        "leads": leads or None,
        "cpl": (live_spend / leads) if leads else None,
        # live_ctr / live_opt_in are already scaled to percentages upstream, so these
        # scale too - a footer two orders of magnitude off its own column is worse
        # than no footer.
        "cpm": (live_spend / impressions * 1000) if impressions else None,
        "ctr": (clicks / impressions * 100) if impressions else None,
        "opt_in": (leads / clicks * 100) if clicks else None,
        "needs_action": sum(int(r.get("live_needs_action") or 0) for r in rows) or None,
    }


def priority_class(value) -> str:
    """The board's free-text priority mapped to one of three known buckets.

    Interpolating the raw value into a class name injected spaces - "Ad Launched -
    Waiting for Results" became four classes, none defined, so the pill rendered
    unstyled. One of the injected words was `on`, which is a live selector elsewhere
    in the stylesheet.
    """
    v = (value or "").strip().lower()
    if not v:
        return "none"
    if v.startswith("high") or "needs work" in v:
        return "high"
    if v.startswith(("med", "watch")):
        return "med"
    if v.startswith("low"):
        return "low"
    return "other"


def _is_missing(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def sort_view(rows: list[dict], key: Optional[str], direction: Optional[str]) -> tuple[list[dict], str, str]:
    """Sort display rows. Returns (rows, key, direction) after defaulting.

    Rows with no value sort LAST in both directions, never first. Ascending by cost
    per lead otherwise leads with every client that has no cost per lead - which
    reads as "cheapest" and is the opposite of true.
    """
    if key not in SORTS:
        # No explicit choice: worst cost-per-lead first, or A-Z when nothing has one.
        key = "cpl" if any(r.get("cpl") is not None for r in rows) else "client"
        direction = None
    field, default_dir = SORTS[key]
    direction = direction if direction in ("asc", "desc") else default_dir

    known = [r for r in rows if not _is_missing(r.get(field))]
    unknown = [r for r in rows if _is_missing(r.get(field))]

    def sort_key(r):
        v = r.get(field)
        if field == "board_priority":
            return _PRIORITY_ORDER.get(str(v).strip().lower(), 3)
        return v.strip().lower() if isinstance(v, str) else v

    known.sort(key=sort_key, reverse=(direction == "desc"))
    # Unknown rows keep a stable, readable order of their own rather than API order.
    unknown.sort(key=lambda r: (r.get("client") or "").lower())
    return known + unknown, key, direction


def _median_of(rows: list[dict], field: str) -> Optional[float]:
    vals = [r[field] for r in rows if r.get(field) is not None]
    return median(sorted(vals)) if vals else None


def group(view_rows: list[dict], attr: str) -> list[dict]:
    """Group display rows, worst-median-first where medians exist.

    Each group carries the median of every LIVE metric as well as the board's, which
    is what makes "this region has a better lead cost, this ads manager has a better
    lead cost" answerable from Meta's numbers rather than from a hand-typed column.

    Groups rank on the live median when the view has one, because that is the number
    being compared. Falls back to the board median, then to size - with no performance
    data a ranking would be meaningless, and arbitrary order must not look like one.
    """
    buckets: dict[str, list[dict]] = {}
    for row in view_rows:
        key = (row.get(attr) or "").strip() or "Unassigned"
        buckets.setdefault(key, []).append(row)

    out = []
    for name, rows in buckets.items():
        cpls = [r["cpl"] for r in rows if r["cpl"] is not None]
        live_cpls = [r["live_cpl"] for r in rows if r.get("live_cpl") is not None]
        live_spend = [r["live_spend"] for r in rows if r.get("live_spend") is not None]
        out.append({
            "name": name,
            "rows": rows,
            "count": len(rows),
            "with_cpl": len(cpls),
            "median": median(cpls) if cpls else None,
            "attention": sum(1 for r in rows if r["priority_class"] == "bad"),
            # live roll-ups
            "with_live": len(live_cpls),
            "live_median": median(sorted(live_cpls)) if live_cpls else None,
            "live_cpm": _median_of(rows, "live_cpm"),
            "live_ctr": _median_of(rows, "live_ctr"),
            "live_opt_in": _median_of(rows, "live_opt_in"),
            "live_spend": sum(live_spend) if live_spend else None,
            "live_needs_action": sum(r["live_needs_action"] for r in rows
                                     if r.get("live_needs_action")) or 0,
        })
    if any(g["live_median"] is not None for g in out):
        return sorted(out, key=lambda g: (g["live_median"] is None,
                                          -(g["live_median"] or 0)))
    if any(g["median"] is not None for g in out):
        return sorted(out, key=lambda g: (g["median"] is None, -(g["median"] or 0)))
    return sorted(out, key=lambda g: (-g["count"], g["name"].lower()))


def page_window(current: int, last: int, span: int = 2) -> list:
    """Page numbers to render, with None marking an elision. Always keeps the first
    and last page one click away."""
    if last <= 1:
        return [1]
    pages = {1, last} | {p for p in range(current - span, current + span + 1)
                         if 1 <= p <= last}
    out: list = []
    prev = 0
    for p in sorted(pages):
        if prev and p - prev > 1:
            out.append(None)
        out.append(p)
        prev = p
    return out


def paginate(view_rows: list, page: int, size: int = PAGE_SIZE) -> dict:
    """Slice for display. Stats and roll-ups are computed BEFORE this - a median that
    quietly meant 'this page' would be a number that looks authoritative and is not."""
    total = len(view_rows)
    last = max(1, -(-total // size))
    page = max(1, min(page, last))          # clamp, never 404
    start = (page - 1) * size
    rows = view_rows[start:start + size]
    return {"rows": rows, "page": page, "last": last, "total": total,
            "first_index": start + 1 if rows else 0,
            "last_index": start + len(rows),
            "window": page_window(page, last),
            "has_prev": page > 1, "has_next": page < last}
