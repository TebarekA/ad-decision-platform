"""Two panels, both built from data already in the store:"""
from __future__ import annotations

import logging
from collections import defaultdict
from statistics import median
from typing import Iterable, Optional

from app.engine import classify

log = logging.getLogger("web.analytics")

#: A "region" built from fewer clients than this is one client's ads wearing a region's
#: name. Grouped into Other rather than shown as a bar somebody would read as a market.
MIN_CLIENTS_PER_REGION = 3

#: Verdicts whose follow-through is worth measuring. HOLD and WATCH are the engine
#: declining to decide, so "did the team act on it" is not a meaningful question.
TRACKED_VERDICTS = ("cut", "new_creative", "rewrite", "soften", "landing_page",
                    "fix_targeting", "broaden_audience", "fix_page_speed", "scale",
                    "improve_image_headline", "improve_copy_offer",
                    "improve_page_speed", "improve_landing_page",
                    "test_creative", "expensive_impressions", "cost_rise_shared", "investigate_audience",
                    "investigate_conversion", "check_arrival", "investigate_economics",
                    "check_delivery", "under_delivery", "check_pacing", "budget_raised_cost",
                    "investigate_cost", "review_budget", "investigate_volume")


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


# --------------------------------------------------------------------------- #
# Panel 1 - regional performance
# --------------------------------------------------------------------------- #
def regional_performance(rows: Iterable[dict], metric: str = "cpm") -> dict:
    """Spend-weighted performance by region, with the sample size beside every bar."""
    by_region: dict[str, dict] = defaultdict(
        lambda: {"clients": set(), "ads": 0, "spend": 0.0, "impressions": 0,
                 "clicks": 0, "leads": 0, "values": []})

    for r in rows:
        region = (r.get("region") or "").strip()
        state = classify.state_from_region(region)
        key = state or (region if region else "Unknown")
        b = by_region[key]
        b["clients"].add(r.get("client_key") or r.get("client"))
        b["ads"] += 1
        b["spend"] += _num(r.get("spend")) or 0.0
        b["impressions"] += int(_num(r.get("impressions")) or 0)
        b["clicks"] += int(_num(r.get("clicks")) or 0)
        b["leads"] += int(_num(r.get("leads")) or 0)

    kept, grouped = [], {"clients": set(), "ads": 0, "spend": 0.0,
                         "impressions": 0, "clicks": 0, "leads": 0}
    for key, b in by_region.items():
        target = kept if (len(b["clients"]) >= MIN_CLIENTS_PER_REGION
                          and key != "Unknown") else None
        if target is None:
            for f in ("ads", "spend", "impressions", "clicks", "leads"):
                grouped[f] += b[f]
            grouped["clients"] |= b["clients"]
            continue
        kept.append((key, b))

    def _shape(key, b):
        impr = b["impressions"]
        return {
            "region": key,
            "clients": len(b["clients"]),
            "ads": b["ads"],
            "spend": round(b["spend"], 2),
            "cpm": round(b["spend"] / impr * 1000, 2) if impr else None,
            "ctr": round(b["clicks"] / impr, 5) if impr else None,
            "cpl": round(b["spend"] / b["leads"], 2) if b["leads"] else None,
            "climate": classify.CLIMATE_BY_STATE.get(key),
        }

    bars = [_shape(k, b) for k, b in kept]
    if grouped["ads"]:
        bars.append({**_shape("Other / too few clients", grouped),
                     "region": "Other / too few clients"})

    ordered = sorted(
        [b for b in bars if b.get(metric) is not None],
        key=lambda b: -(b[metric] or 0))
    missing = [b for b in bars if b.get(metric) is None]

    return {
        "metric": metric,
        "bars": ordered + missing,
        "min_clients": MIN_CLIENTS_PER_REGION,
        # Said on the page, not left to be inferred: this chart is evidence for a future
        # adjustment, not an adjustment. Region is a bucket FILTER until the spread
        # holds across several sweeps.
        "caveat": ("Region is a bucket filter, never a multiplier. This chart is what "
                   "would earn a numeric adjustment once the spread holds across "
                   "several sweeps."),
    }


ACTS_ON: dict[str, frozenset] = {
    "stopped":          frozenset({"cut"}),
    "edited":           frozenset({"rewrite", "soften", "new_creative", "landing_page",
                                   "fix_targeting", "broaden_audience", "fix_page_speed",
                                   "improve_image_headline", "improve_copy_offer",
                                   "improve_page_speed", "improve_landing_page",
                                   # Phase 2: an edit is the team acting on a creative or
                                   # destination investigation.
                                   "test_creative", "expensive_impressions", "cost_rise_shared",
                                   "investigate_audience", "investigate_conversion", "check_arrival",
                                   "investigate_economics", "investigate_cost"}),
    "budget_increased": frozenset({"scale", "scale_pending", "budget_raised_cost", "review_budget",
                                   "check_delivery", "investigate_volume"}),
    "budget_decreased": frozenset({"budget_raised_cost"}),
    "creative_changed": frozenset({"rewrite", "soften", "new_creative", "improve_image_headline",
                                   "improve_copy_offer", "test_creative"}),
    "destination_changed": frozenset({"landing_page", "fix_page_speed", "improve_page_speed",
                                      "improve_landing_page", "check_arrival", "investigate_conversion"}),
}


def acts_on(change_type: Optional[str], verdict: Optional[str]) -> bool:
    """True when a change of this type is the team doing what that verdict asked."""
    return (verdict or "") in ACTS_ON.get(change_type or "", frozenset())


def cut_lag(verdict_rows: Iterable[dict], change_rows: Iterable[dict],
            now=None) -> dict:
    """Did the team act on the engine, and how long did it take.

    `verdict_rows` are append-only shadow history - one row per delivering ad per pass.
    `change_rows` are detected changes. The lag is from the FIRST pass at which the
    engine said something to the moment the team acted.

    Note the limit honestly: `stopped` is INFERRED from an ad leaving the ACTIVE list,
    not observed, so it is quantized to the sweep interval and blind during a gap.
    Meta's activity log carries the real event time and is the better source; this is
    what works today and becomes the cross-check once that is wired up.
    """
    first_seen: dict[tuple, str] = {}
    for r in verdict_rows:
        action = (r.get("action") or "").strip()
        if action not in TRACKED_VERDICTS:
            continue
        key = (str(r.get("ad_id")), action)
        at = r.get("captured_at") or r.get("created_at")
        if not at:
            continue
        if key not in first_seen or str(at) < str(first_seen[key]):
            first_seen[key] = str(at)

    # The first change that ACTS ON each (ad, verdict) - a stop acts on cut, an edit on
    # the change-the-ad verdicts, a relaunch on scale (ACTS_ON). Any change of the acting
    # kinds used to count against any verdict, so a relaunch of a cut ad read as agreement.
    acted: dict[tuple, str] = {}
    for c in change_rows:
        verdicts = ACTS_ON.get(c.get("change_type") or "")
        if not verdicts:
            continue
        ad_id, at = str(c.get("ad_id")), c.get("detected_at")
        if not at:
            continue
        for v in verdicts:
            key = (ad_id, v)
            if key not in acted or str(at) < str(acted[key]):
                acted[key] = str(at)

    from app.snapshots import parse_ts
    per_verdict: dict[str, dict] = defaultdict(
        lambda: {"said": 0, "acted": 0, "lags": []})
    outstanding: list[dict] = []

    for (ad_id, action), said_at in first_seen.items():
        row = per_verdict[action]
        row["said"] += 1
        act_at = acted.get((ad_id, action))
        if not act_at:
            continue
        a, b = parse_ts(said_at), parse_ts(act_at)
        if not a or not b or b < a:
            continue
        row["acted"] += 1
        row["lags"].append((b - a).total_seconds() / 3600.0)

    summary = []
    for action, row in sorted(per_verdict.items(), key=lambda kv: -kv[1]["said"]):
        summary.append({
            "verdict": action,
            "said": row["said"],
            "acted": row["acted"],
            "agreement": round(row["acted"] / row["said"], 3) if row["said"] else None,
            "median_lag_hours": round(median(row["lags"]), 1) if row["lags"] else None,
        })

    return {
        "by_verdict": summary,
        "outstanding": outstanding,
        "source": "our own tables",
        "limit": ("'Stopped' is inferred from an ad leaving the active list, not "
                  "observed, so lag is rounded to the sweep interval and a sweep gap "
                  "is invisible. Meta's activity log carries the real event time."),
        "actor_policy": "Aggregates only. No per-person breakdown in v1.",
    }


def status_figures(items: Iterable[dict], now=None) -> dict:
    """Per verdict: how many are pending (and how many of those for over 48 hours), done
    and not confirmed, done and confirmed, rejected; plus the rejection reasons across
    the lot. Superseded and gone items count under the status they held when closed.
    """
    from datetime import datetime, timezone
    from app.snapshots import parse_ts
    from app.status import REJECT_REASONS
    now = now or datetime.now(timezone.utc)
    per: dict[str, dict] = {}
    reasons: dict[str, int] = {}
    total = 0
    for it in items:
        total += 1
        row = per.setdefault(it.get("action") or "?", {"verdict": it.get("action") or "?", "pending": 0, "stale": 0,
                                                         "done": 0, "confirmed": 0, "rejected": 0, "n": 0})
        row["n"] += 1
        st = it.get("status") or "pending"
        if st == "rejected":
            row["rejected"] += 1
            key = REJECT_REASONS.get(it.get("reject_reason") or "", it.get("reject_reason") or "no reason")
            reasons[key] = reasons.get(key, 0) + 1
        elif st == "done":
            if it.get("confirmed_at"):
                row["confirmed"] += 1
            else:
                row["done"] += 1
        else:
            if it.get("closed_at"):
                continue                     # superseded or gone while pending: not the team's doing
            row["pending"] += 1
            since = parse_ts(it.get("verdict_since"))
            if since is not None and (now - since).total_seconds() > 48 * 3600:
                row["stale"] += 1
    by_verdict = sorted(per.values(), key=lambda r: -r["n"])
    return {"by_verdict": by_verdict, "reasons": sorted(reasons.items(), key=lambda kv: -kv[1]), "total": total}


def disagreements(rows: Iterable[dict], action: str = "cut",
                  min_days: float = 2.0) -> list[dict]:
    """Ads the engine called and the team left running."""
    from app.snapshots import parse_ts
    from app.engine.models import utcnow
    now = utcnow()
    out = []
    for r in rows:
        if (r.get("action") or "") != action:
            continue
        at = parse_ts(r.get("captured_at"))
        if not at:
            continue
        days = (now - at).total_seconds() / 86400.0
        if days < min_days:
            continue
        out.append({
            "ad_id": r.get("ad_id"), "ad_name": r.get("ad_name"),
            "client": r.get("client"), "days": round(days, 1),
            "spend": _num(r.get("spend")), "reason": r.get("reason"),
        })
    return sorted(out, key=lambda r: -(r["spend"] or 0))
