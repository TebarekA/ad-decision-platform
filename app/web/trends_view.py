"""Reads the verdict history (one row per ad per local day, via the ad_daily view), so no
new data is written. Each daily point is the sweep's 7-day-window reading that day,
aggregated across the chosen ads by totals - spend over impressions, clicks over
impressions, leads over clicks - never by averaging per-ad rates. A weekly point is the
mean of that week's daily points. Kept out of app.py so it is testable without a request.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Iterable, Optional

from app import snapshots
from app.web.analytics_view import acts_on

GRAINS: dict[str, str] = {"daily": "Daily", "weekly": "Weekly"}
METRICS: list[tuple[str, str, str, str, bool]] = [
    ("cpm", "CPM", "$", "usd", True),
    ("ctr", "Click-through", "%", "pct", True),
    ("opt_in", "Opt-in", "%", "pct", True),
    ("cpl", "Cost per lead", "$", "usd", True),
    ("spend", "Spend", "$", "own", False),
    ("impressions", "Impressions", "count", "own", False),
    ("clicks", "Clicks", "count", "own", False),
    ("leads", "Leads", "count", "own", False),
]
DEFAULT_ON = tuple(m[0] for m in METRICS if m[4])
DEFAULT_DAYS = 30


def default_range(today: date) -> tuple[str, str]:
    """The last 30 days, inclusive of today."""
    return (today - timedelta(days=DEFAULT_DAYS - 1)).isoformat(), today.isoformat()


def clean_range(since: Optional[str], until: Optional[str], today: date) -> tuple[str, str]:
    """ISO dates or the default; a reversed pair is swapped rather than rejected."""
    d0, d1 = default_range(today)
    s = (since or "").strip()[:10] or d0
    u = (until or "").strip()[:10] or d1
    for v in (s, u):
        try:
            date.fromisoformat(v)
        except ValueError:
            return d0, d1
    return (u, s) if s > u else (s, u)


def ads_of(rows: Iterable[dict]) -> list[dict]:
    """The distinct ads in the series, latest name kept, sorted by name."""
    seen: dict[str, str] = {}
    for r in rows:
        aid = str(r.get("ad_id") or "")
        if aid:
            seen[aid] = r.get("ad_name") or seen.get(aid) or aid
    return sorted(({"id": k, "name": v} for k, v in seen.items()), key=lambda a: a["name"].lower())


def selected_ads(chosen: Optional[list], all_ids: list[str]) -> list[str]:
    """`chosen` None means the form has not been touched: every ad. A list - even an
    empty one - is exactly what was ticked."""
    if chosen is None:
        return list(all_ids)
    want = {str(c) for c in chosen}
    return [i for i in all_ids if i in want]


def _bucket(day: date, grain: str) -> date:
    return day - timedelta(days=day.weekday()) if grain == "weekly" else day


def _ratio(num: float, den: float, scale: float = 1.0) -> Optional[float]:
    return round(num / den * scale, 4) if den else None


def series(rows: Iterable[dict], ad_ids: Iterable[str], grain: str = "daily") -> list[dict]:
    want = {str(a) for a in ad_ids}
    days: dict[date, dict] = {}
    for r in rows:
        if str(r.get("ad_id") or "") not in want or not r.get("day"):
            continue
        d = date.fromisoformat(str(r["day"])[:10])
        acc = days.setdefault(d, {"spend": 0.0, "impressions": 0, "clicks": 0, "leads": 0, "ads": set()})
        acc["spend"] += float(r.get("spend") or 0)
        acc["impressions"] += int(r.get("impressions") or 0)
        acc["clicks"] += int(r.get("clicks") or 0)
        acc["leads"] += int(r.get("leads") or 0)
        acc["ads"].add(str(r["ad_id"]))
    daily = []
    for d in sorted(days):
        a = days[d]
        daily.append({"date": d.isoformat(), "cpm": _ratio(a["spend"], a["impressions"], 1000.0),
                      "ctr": _ratio(a["clicks"], a["impressions"], 100.0),
                      "opt_in": _ratio(a["leads"], a["clicks"], 100.0),
                      # cost per lead as the board computes it: the day's spend over its leads
                      "cpl": round(a["spend"] / a["leads"], 2) if a["leads"] else None,
                      "spend": round(a["spend"], 2), "impressions": a["impressions"],
                      "clicks": a["clicks"], "leads": a["leads"], "ads": len(a["ads"])})
    if grain != "weekly":
        return daily
    weeks: dict[date, list[dict]] = {}
    for p in daily:
        weeks.setdefault(_bucket(date.fromisoformat(p["date"]), "weekly"), []).append(p)
    out = []
    for w in sorted(weeks):
        pts = weeks[w]
        def mean(k):
            vals = [p[k] for p in pts if p[k] is not None]
            return round(sum(vals) / len(vals), 4) if vals else None
        # rates are the mean of the week's daily points; totals are the week's sum
        out.append({"date": w.isoformat(), "cpm": mean("cpm"), "ctr": mean("ctr"), "opt_in": mean("opt_in"),
                    "cpl": mean("cpl"),
                    "spend": round(sum(p["spend"] for p in pts), 2),
                    "impressions": sum(p["impressions"] for p in pts), "clicks": sum(p["clicks"] for p in pts),
                    "leads": sum(p["leads"] for p in pts),
                    "ads": max(p["ads"] for p in pts), "days": len(pts)})
    return out


def phrase(change_type: str, label: str, n: int) -> str:
    ads = "ad" if n == 1 else "ads"
    if change_type == "created":
        return f"{n} new {ads}"
    if change_type == "reassigned":
        return f"{n} ads manager change{'' if n == 1 else 's'}"
    if change_type == "budget_increased":
        return f"{n} budget{'' if n == 1 else 's'} increased"
    if change_type == "budget_decreased":
        return f"{n} budget{'' if n == 1 else 's'} decreased"
    return f"{n} {ads} {label.lower()}"


def changes_by_bucket(changes: Iterable[dict], client_key: str, since: str, until: str,
                      grain: str, tz, type_label: dict) -> dict[str, dict]:
    raw: dict[str, list[dict]] = {}
    for c in changes:
        if snapshots.client_key(c.get("client")) != client_key and (c.get("client_key") or "") != client_key:
            continue
        at = snapshots.parse_ts(c.get("detected_at"))
        if at is None:
            continue
        local = at.astimezone(tz) if at.tzinfo else at
        d = local.date()
        if not (since <= d.isoformat() <= until):
            continue
        ct = c.get("change_type") or "?"
        suggested = acts_on(ct, c.get("verdict_before"))
        raw.setdefault(_bucket(d, grain).isoformat(), []).append({
            "time": local.strftime("%d %b %H:%M"), "ct": ct, "type": type_label.get(ct, ct),
            "ad": c.get("ad_name") or c.get("ad_id") or "?", "campaign": c.get("campaign_name") or "",
            "verdict": c.get("verdict_before") or "", "suggested": suggested})
    order = list(type_label)
    out: dict[str, dict] = {}
    for key, items in raw.items():
        sections = {}
        for side in ("suggested", "other"):
            mine = [i for i in items if i["suggested"] == (side == "suggested")]
            by_type: dict[str, list] = {}
            for i in mine:
                by_type.setdefault(i["ct"], []).append(i)
            types = [{"ct": ct, "type": type_label.get(ct, ct), "n": len(v),
                      "phrase": phrase(ct, type_label.get(ct, ct), len(v)),
                      "ads": sorted(({"ad": i["ad"], "campaign": i["campaign"], "time": i["time"], "verdict": i["verdict"]}
                                     for i in v), key=lambda x: x["time"])}
                     for ct, v in sorted(by_type.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 99)]
            sections[side] = {"n": len(mine), "types": types}
        out[key] = {"n": len(items), "suggested": sections["suggested"], "other": sections["other"]}
    return out
