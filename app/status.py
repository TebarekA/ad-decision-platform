"""One ITEM per verdict streak on an ad: opened the first sweep an actionable verdict
appears, closed when the verdict changes (superseded) or the ad is gone. A person sets
Pending, Done or Rejected on the open item; the sweep alone sets confirmation, by the
one acting rule shared with the analytics tab and the trend chart (analytics_view.ACTS_ON):
a stop confirms Cut, an edit confirms the change-the-ad verdicts, a budget increase
confirms Scale. Two writers, two different fields; neither overwrites the other.

Pure functions here; the store is touched only in sync_and_write.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Iterable, Optional

from app import snapshots

log = logging.getLogger(__name__)

ACTIONABLE = frozenset({"cut", "rewrite", "soften", "new_creative", "landing_page",
                        "fix_targeting", "broaden_audience", "fix_page_speed", "scale",
                        "check_comments",
                        "improve_image_headline", "improve_copy_offer",
                        "improve_page_speed", "improve_landing_page",
                        "configure_targets", "check_tracking", "check_delivery", "under_delivery",
                        "check_pacing", "scale_pending", "test_creative", "expensive_impressions",
                        "cost_rise_shared", "budget_raised_cost", "investigate_audience",
                        "investigate_economics", "check_arrival", "investigate_conversion",
                        "not_evaluated",
                        "investigate_volume", "review_budget", "review_allocation", "investigate_cost"})
STATUSES = ("pending", "done", "rejected")
ROLES = ("primary", "secondary", "v2_primary", "v2_secondary")
#: (role, the state-row column that carries its action), in sync order.
ROLE_COLUMNS = (("primary", "action"), ("secondary", "secondary_action"),
                ("v2_primary", "v2_action"), ("v2_secondary", "v2_secondary_action"))


def item_key(ad_id, role: str = "primary") -> str:
    return str(ad_id) if role == "primary" else f"{ad_id}#{role}"
REJECT_REASONS: dict[str, str] = {
    "disagree": "Disagree with the verdict",
    "client": "Client instruction",
    "testing": "Testing",
    "other": "Other",
}


def _acts_on(change_type, verdict) -> bool:
    from app.web.analytics_view import acts_on
    return acts_on(change_type, verdict)


def new_item(row: dict, now: str, run_id: str, role: str = "primary",
             action: Optional[str] = None) -> dict:
    return {
        "ad_id": str(row.get("ad_id")), "ad_name": row.get("ad_name"),
        "client_key": row.get("client_key"), "client": row.get("client"),
        "account_id": row.get("account_id"), "ads_manager": row.get("ads_manager"),
        "campaign_name": row.get("campaign_name"),
        "platform": row.get("platform") or "meta",
        "role": role,
        "action": action or row.get("action"), "verdict_since": now, "opened_run": run_id,
        "status": "pending", "status_at": None, "status_by": None,
        "reject_reason": None, "reject_note": None,
        "confirmed_at": None, "confirmed_type": None,
        "closed_at": None, "closed_reason": None, "last_seen_at": now,
    }


def sync(state_rows: Iterable[dict], changes: Iterable[dict], open_items: dict[str, dict],
         now: str, run_id: str) -> dict:
    """Decide what the store should look like after this sweep.

    Returns {"insert": [new items], "update": {id: {fields}}}. Never touches status,
    status_by, reject_* - those belong to the person.
    """
    insert: list[dict] = []
    update: dict = {}
    live: dict[str, dict] = {}          # open item per ad after this pass (for confirmation)

    def patch(item: dict, **fields):
        item.update(fields)
        if item.get("id") is not None:
            update.setdefault(item["id"], {}).update(fields)

    for r in state_rows:
        ad_id = str(r.get("ad_id"))
        active = bool(r.get("active", True))
        for role, column in ROLE_COLUMNS:
            action = r.get(column)
            key = item_key(ad_id, role)
            item = open_items.get(key)
            if not active:
                if item is not None:
                    # the ad is gone; a Cut item is confirmed below by its stop, then closed
                    live[key] = item
                    patch(item, closed_at=now, closed_reason="gone", last_seen_at=item.get("last_seen_at"))
                continue
            actionable = action in ACTIONABLE
            if item is not None and item.get("action") != action:
                patch(item, closed_at=now, closed_reason="superseded")
                item = None
            if item is None and actionable:
                item = new_item(r, now, run_id, role=role, action=action)
                insert.append(item)
            if item is not None:
                live[key] = item

    for c in changes:
        for role in ROLES:
            item = live.get(item_key(c.get("ad_id"), role))
            if item is None or item.get("confirmed_at"):
                continue
            if _acts_on(c.get("change_type"), item.get("action")):
                patch(item, confirmed_at=c.get("detected_at") or now, confirmed_type=c.get("change_type"))
    return {"insert": insert, "update": update}


def sync_and_write(state_rows: list[dict], changes: list[dict], run_id: str,
                   now: Optional[str] = None) -> dict:
    """Read the open items, decide, write. Counts are the outcome, not the attempt."""
    now = now or datetime.now(timezone.utc).isoformat()
    open_items, complete = snapshots.open_verdict_status()
    if not complete:
        log.error("status: open items read was truncated - status sync SKIPPED for run %s", run_id)
        return {"skipped": "truncated"}
    plan = sync(state_rows, changes, open_items, now, run_id)
    inserted = snapshots.insert_verdict_status(plan["insert"])
    updated = snapshots.update_verdict_status(plan["update"])
    out = {"opened": inserted, "updated": updated,
           "offered_open": len(plan["insert"]), "offered_update": len(plan["update"])}
    if (plan["insert"] and not inserted) or (plan["update"] and not updated):
        log.error("status: sync had work and stored none of it: %s", out)
    return out


def hours_text(since, now: datetime) -> str:
    """'Pending for 31 hours' under two days, 'Pending for 4 days' after."""
    at = snapshots.parse_ts(since) if isinstance(since, str) else since
    if at is None:
        return "Pending"
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    hours = max(0, int((now - at).total_seconds() // 3600))
    if hours < 48:
        return f"Pending for {hours} hour{'' if hours == 1 else 's'}"
    return f"Pending for {hours // 24} days"


def describe(item: Optional[dict], action: Optional[str], now: datetime) -> tuple[Optional[str], str, Optional[str]]:
    """(key, note, hint) for a row: key in pending / done / confirmed / rejected, or None
    when the verdict asks for nothing. An actionable ad with no item yet (the sweep has
    not opened one) reads as Pending."""
    if item is None:
        return ("pending", "Pending", None) if action in ACTIONABLE else (None, "", None)
    st = item.get("status") or "pending"
    conf = item.get("confirmed_at")
    when = ""
    if conf:
        at = snapshots.parse_ts(conf)
        when = at.strftime(" %d %b") if at else ""
    if st == "done":
        if conf:
            return "confirmed", f"Done and confirmed{when}", None
        return "done", "Done, not confirmed", None
    if st == "rejected":
        why = REJECT_REASONS.get(item.get("reject_reason") or "", item.get("reject_reason") or "")
        note = f"Rejected: {why}" if why else "Rejected"
        return "rejected", note, (item.get("reject_note") or None)
    return "pending", hours_text(item.get("verdict_since"), now), (f"Changed in Meta{when}, not marked" if conf else None)
