"""Filtering, grouping and sorting for the change history.

Kept out of app.py so the rules are testable without a request context, same as
views.py and ads_view.py.

The history answers one question: what did somebody DO, and what was the engine
saying at the time. So the verdict on every row is `verdict_before` - the verdict the
ad carried on the sweep before the one that noticed the change. Reading the detecting
sweep instead would answer "gone" for every stop, which is the one case the history
exists for.
"""
from __future__ import annotations

from typing import Iterable, Optional

from app.refresh import CHANGE_TYPES

TYPE_LABEL: dict[str, str] = dict(CHANGE_TYPES)

#: What each column sorts on, and which direction reads as "most interesting first".
SORTS: dict[str, tuple[str, str]] = {
    "when":     ("detected_at", "desc"),
    "type":     ("change_type", "asc"),
    "ad":       ("ad_name", "asc"),
    # Sorting by id groups an ad's own history together, which sorting by name cannot
    # when three ads share a name AND an ad set.
    "adid":     ("ad_id", "asc"),
    "client":   ("client", "asc"),
    "campaign": ("campaign_name", "asc"),
    "manager":  ("ads_manager", "asc"),
}

#: The one grouping control. None turns the page back into a flat list.
GROUPS: dict[str, tuple[str, str]] = {
    "":         ("No grouping", ""),
    "client":   ("Client", "client"),
    "campaign": ("Campaign", "campaign_name"),
    "manager":  ("Ads manager", "ads_manager"),
}


def decorate(rows: Iterable[dict], state: dict[str, dict]) -> list[dict]:
    """Add the display fields a stored change row does not carry.

    `state` is ad_state keyed by ad_id - the CURRENT standing of the ad, which is a
    different question from what it was when the change happened and is why both
    columns exist. An ad we have no state for reads as unknown, never as stopped.
    """
    out = []
    for r in rows:
        st = state.get(str(r.get("ad_id"))) or {}
        row = dict(r)
        row["type_label"] = TYPE_LABEL.get(r.get("change_type") or "", r.get("change_type") or "?")
        row["status_now"] = ("active" if st.get("active") is True
                             else "stopped" if st.get("active") is False else None)
        # The same creative is split-tested across audiences, so the NAME alone shows
        # as identical pairs - two real ads, one per ad set. The ad set is what tells
        # them apart, joined from state because the change row does not carry it.
        row["adset_name"] = st.get("adset_name")
        out.append(row)
    return out


def facets(rows: list[dict]) -> dict[str, list[str]]:
    """Distinct values for the dropdowns, built from the rows on offer."""
    out: dict[str, list[str]] = {}
    for key, field in (("client", "client"), ("campaign", "campaign_name"),
                       ("manager", "ads_manager")):
        vals = {(r.get(field) or "").strip() for r in rows}
        vals.discard("")
        out[key] = sorted(vals, key=str.lower)
    types = {r.get("change_type") for r in rows if r.get("change_type")}
    # Ordered by CHANGE_TYPES rather than alphabetically: "stopped" is the one anybody
    # opens this page for, and an alphabetical list buries it under "created".
    out["type"] = [t for t, _ in CHANGE_TYPES if t in types]
    return out


def apply_filters(rows: list[dict], params) -> list[dict]:
    """Narrow by type, current status, client, campaign, manager, a date window and
    a name search. Runs on DECORATED rows, so status_now is present."""
    out = list(rows)
    for key, field in (("type", "change_type"), ("client", "client"),
                       ("campaign", "campaign_name"), ("manager", "ads_manager")):
        want = (params.get(key) or "").strip()
        if want:
            out = [r for r in out if (r.get(field) or "").strip().lower() == want.lower()]

    # The ad's standing TODAY, not at the time of the change - "show me everything
    # that is still stopped" is the question this answers. "unknown" is an ad we hold
    # no state row for, which is a different fact from stopped.
    status = (params.get("status") or "").strip().lower()
    if status in ("active", "stopped"):
        out = [r for r in out if r.get("status_now") == status]
    elif status == "unknown":
        out = [r for r in out if not r.get("status_now")]

    # Dates are compared as ISO strings, which sorts correctly for a fixed format and
    # avoids parsing 4,000 timestamps to answer "is it in range". `to` is inclusive:
    # a person picking the same day for both means that day, not nothing.
    since = (params.get("from") or "").strip()
    until = (params.get("to") or "").strip()
    if since:
        out = [r for r in out if str(r.get("detected_at") or "")[:10] >= since]
    if until:
        out = [r for r in out if str(r.get("detected_at") or "")[:10] <= until]

    q = (params.get("q") or "").strip().lower()
    if q:
        # ad_id included, so pasting an id from the table (or from Ads Manager) pulls
        # up that one ad's whole history - the only search that can single out one of
        # three ads sharing a name and an ad set.
        out = [r for r in out
               if q in (r.get("ad_name") or "").lower()
               or q in (r.get("client") or "").lower()
               or q in (r.get("campaign_name") or "").lower()
               or q in str(r.get("ad_id") or "").lower()]
    return out


def sort_rows(rows: list[dict], key: Optional[str],
              direction: Optional[str]) -> tuple[list[dict], str, str]:
    """Newest first by default. Unknown values sort last in both directions."""
    if key not in SORTS:
        key, direction = "when", None
    field, default = SORTS[key]
    direction = direction if direction in ("asc", "desc") else default

    def missing(r):
        v = r.get(field)
        return v is None or (isinstance(v, str) and not v.strip())

    known = [r for r in rows if not missing(r)]
    unknown = [r for r in rows if missing(r)]
    known.sort(key=lambda r: str(r.get(field)).strip().lower(),
               reverse=(direction == "desc"))
    return known + unknown, key, direction


def group(rows: list[dict], field: str) -> list[dict]:
    """Sectioned by one field, biggest section first. Order inside a section is kept."""
    if not field:
        return []
    buckets: dict[str, list[dict]] = {}
    for r in rows:
        buckets.setdefault((r.get(field) or "").strip() or "Unassigned", []).append(r)
    out = [{"name": name, "rows": rs, "count": len(rs)} for name, rs in buckets.items()]
    return sorted(out, key=lambda g: (-g["count"], g["name"].lower()))
