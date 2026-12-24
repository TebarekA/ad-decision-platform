"""One item per CLIENT per suggestion identity - the identity the client page merges on
(kind + reference client), so the item survives a reference-ad change within the same
client and the day's re-roll (17.29). The sweep opens an item when a suggestion appears
for a client and closes it when it is gone; the person sets pending / testing / done /
rejected, with who and when. The sweep never touches the person's fields.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Iterable, Optional

from app import snapshots
from app.engine.identity import tip_identity
from app.status import REJECT_REASONS  # noqa: F401  (the same list as verdicts)

log = logging.getLogger(__name__)

STATUSES = ("pending", "testing", "done", "rejected")
LABELS = {"pending": "Pending", "testing": "Testing", "done": "Done", "rejected": "Rejected"}


def item_key(client_key, identity) -> str:
    return f"{client_key}|{identity}"


def _tips(row: dict) -> list[dict]:
    s = row.get("suggestions")
    if isinstance(s, str):
        try:
            s = json.loads(s)
        except ValueError:
            s = None
    return [t for t in (s or []) if isinstance(t, dict) and t.get("action")]


def items_from_rows(rows: Iterable[dict]) -> dict[str, dict]:
    """What this sweep says: (client|identity) -> the suggestion as it stands, with the
    ads it applies to."""
    out: dict[str, dict] = {}
    for r in rows:
        ck = str(r.get("client_key") or "")
        if not ck:
            continue
        for t in _tips(r):
            ev = t.get("evidence") or {}
            ident = tip_identity(t["action"], t.get("key"), ev)
            it = out.setdefault(item_key(ck, ident), {
                "client_key": ck, "client": r.get("client"), "ads_manager": r.get("ads_manager"),
                "identity": ident, "kind": t["action"], "source_client": ev.get("source_client"),
                "source_ad_id": str(ev.get("source_ad_id") or "") or None, "source_ad_name": ev.get("source_ad_name"),
                "suggested_since": ev.get("since"), "ad_ids": []})
            ad_id = str(r.get("ad_id"))
            if ad_id not in it["ad_ids"]:
                it["ad_ids"].append(ad_id)
    return out


def sync(rows: Iterable[dict], open_items: dict[str, dict], now: str, run_id: str) -> dict:
    """Decide what the store should look like after this sweep: open what appeared,
    refresh what stayed (the ads it applies to, the reference), close what is gone.
    Returns {"insert": [...], "update": {id: fields}}. Never the person's fields."""
    present = items_from_rows(rows)
    insert: list[dict] = []
    update: dict = {}
    for k, cur in present.items():
        item = open_items.get(k)
        if item is None:
            insert.append({**cur, "opened_run": run_id, "opened_at": now, "status": "pending",
                           "status_at": None, "status_by": None, "reject_reason": None, "reject_note": None,
                           "closed_at": None, "closed_reason": None, "last_seen_at": now})
        elif item.get("id") is not None:
            update[item["id"]] = {"last_seen_at": now, "ad_ids": cur["ad_ids"],
                                  "source_ad_id": cur["source_ad_id"], "source_ad_name": cur["source_ad_name"]}
    for k, item in open_items.items():
        if k not in present and item.get("id") is not None:
            update[item["id"]] = {"closed_at": now, "closed_reason": "gone"}
    return {"insert": insert, "update": update}


def sync_and_write(rows: list[dict], run_id: str, now: Optional[str] = None) -> dict:
    """Read the open items, decide, write. Counts are the outcome, not the attempt."""
    now = now or datetime.now(timezone.utc).isoformat()
    open_items, complete = snapshots.open_suggestion_status()
    if not complete:
        log.error("suggestion status: open items read was truncated - sync SKIPPED for run %s", run_id)
        return {"skipped": "truncated"}
    plan = sync(rows, open_items, now, run_id)
    inserted = snapshots.insert_suggestion_status(plan["insert"])
    updated = snapshots.update_suggestion_status(plan["update"])
    out = {"opened": inserted, "updated": updated,
           "offered_open": len(plan["insert"]), "offered_update": len(plan["update"])}
    if (plan["insert"] and not inserted) or (plan["update"] and not updated):
        log.error("suggestion status: sync had work and stored none of it: %s", out)
    return out


def figures(items: Iterable[dict]) -> dict:
    """Per kind: how many items, and what the team marked - the analytics panel."""
    by: dict[str, dict] = {}
    total = 0
    for it in items:
        k = str(it.get("kind") or "?")
        row = by.setdefault(k, {"kind": k.replace("_", " "), "n": 0, "pending": 0, "testing": 0, "done": 0, "rejected": 0})
        row["n"] += 1
        total += 1
        st = it.get("status") or "pending"
        if st in row:
            row[st] += 1
    return {"by_kind": sorted(by.values(), key=lambda r: -r["n"]), "total": total}
