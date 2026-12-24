from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

PAGE = 100

#: (job, label), in the order categories are shown under an ad.
JOBS: list[tuple[str, str]] = [
    ("vertical", "Vertical"),
    ("describe", "Creative description"),
    ("fit_check", "Fit check"),
    ("transfer_element", "Transfer element"),
]
JOB_LABEL = dict(JOBS)

#: One shared answer is shown under at most this many ads. A client's vertical under
#: a hundred ads is a hundred copies of one fact; the rest are counted, not printed.
MAX_FAN_OUT = 40


def _words(v) -> str:
    return str(v or "").replace("_", " ")


def when(iso) -> str:
    """'4 Sep, 14:03' from a stored UTC timestamp; '' when there is none."""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return str(iso)[:16]
    return f"{dt.day} {dt.strftime('%b')}, {dt.strftime('%H:%M')}"


def lines(row: dict) -> list[tuple[str, str]]:
    """One answer as label/value pairs, in a fixed order per job, in plain words."""
    resp = row.get("response")
    if not isinstance(resp, dict):
        return [("answer", str(resp))] if resp is not None else []
    job = row.get("job")
    if job == "vertical":
        return [("trade", _words(resp.get("vertical")) or "other")]
    if job == "describe":
        return [(k, (_words(resp[f]) if f == "format" else str(resp[f])))
                for k, f in (("hook", "hook"), ("format", "format"),
                             ("concept", "concept"), ("on screen", "on_screen_offer"))
                if resp.get(f)]
    if job == "fit_check":
        out = [("fits", "yes" if resp.get("fits") is True else "no")]
        if resp.get("why"):
            out.append(("why", str(resp["why"])))
        return out
    if job == "transfer_element":
        out = [("element", _words(resp.get("element")))]
        for k in ("quote", "apply", "detail"):
            if resp.get(k):
                out.append((k, str(resp[k])))
        return out
    return [(str(k), str(v)) for k, v in resp.items()]


def group_by_ad(rows: Iterable[dict], ads: Iterable[dict]) -> list[dict]:
    """Rows newest-first -> groups, one per ad, each holding categories of answers.

    `ads` are the current stored ad rows, used to fan a client or creative answer out to
    every ad it applies to and to name the ads. Without them an answer falls back to
    its subject ad, or to a client-level group when it has no subject.
    """
    from app.postpass import creative_key

    by_client: dict[str, list[str]] = {}
    by_creative: dict[str, list[str]] = {}
    name_of: dict[str, tuple[Optional[str], Optional[str]]] = {}
    for a in ads:
        ad_id = str(a.get("ad_id"))
        name_of[ad_id] = (a.get("client"), a.get("ad_name"))
        if a.get("client_key"):
            by_client.setdefault(str(a["client_key"]), []).append(ad_id)
        ck = creative_key(a)
        if ck:
            by_creative.setdefault(ck, []).append(ad_id)

    groups: dict[str, dict] = {}

    def add(key: str, ad_id: Optional[str], client, ad_name, row: dict, shared: int,
            more: int) -> None:
        g = groups.setdefault(key, {"ad_id": ad_id, "ad_name": ad_name, "client": client,
                                    "categories": {}})
        entry = {**row, "job_label": JOB_LABEL.get(row.get("job"), _words(row.get("job"))),
                 "shared": shared, "more": more, "lines": lines(row),
                 "when": when(row.get("created_at"))}
        g["categories"].setdefault(row.get("job") or "other", []).append(entry)

    for r in rows:
        scope, sk = r.get("scope"), r.get("scope_key")
        targets: list[str] = []
        if scope == "client" and sk in by_client:
            targets = by_client[sk]
        elif scope == "creative" and sk in by_creative:
            targets = by_creative[sk]
        elif r.get("subject_ad_id"):
            targets = [str(r["subject_ad_id"])]
        if not targets:
            add(f"client:{r.get('client_key') or '?'}", None, r.get("client"), None, r, 0, 0)
            continue
        shown, hidden = targets[:MAX_FAN_OUT], max(0, len(targets) - MAX_FAN_OUT)
        for ad_id in shown:
            client, ad_name = name_of.get(ad_id, (r.get("client"), r.get("ad_name")))
            add(f"ad:{ad_id}", ad_id, client, ad_name, r, len(targets) - 1, hidden)

    def newest(g: dict) -> str:
        return max((e.get("created_at") or "") for c in g["categories"].values() for e in c)

    out = sorted(groups.values(), key=newest, reverse=True)
    for g in out:
        g["categories"] = dict(sorted(
            g["categories"].items(),
            key=lambda kv: [j for j, _ in JOBS].index(kv[0]) if kv[0] in JOB_LABEL else 99))
    return out


# --------------------------------------------------------------------------- #
# Spend
# --------------------------------------------------------------------------- #

def _ts(iso) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def cost_summary(rows: Iterable[dict], now: Optional[datetime] = None,
                 day_cap: Optional[float] = None, run_cap: Optional[float] = None,
                 spent_24h: Optional[float] = None) -> dict:
    """What the model has cost, from the stored answers. Pure.

    Today (UTC), the rolling 24 hours the guard measures (`spent_24h` when the caller
    has the guard's own figure, else computed here), 7 and 30 days; by kind, by client,
    and by day for the last 14 days. Every number is a sum of real calls billed from
    Gemini's own token counts - the same rows the guard reads, so the two agree.
    """
    from app import config
    now = now or datetime.now(timezone.utc)
    day_cap = config.LLM_MAX_USD_PER_DAY if day_cap is None else day_cap
    run_cap = config.LLM_MAX_USD_PER_RUN if run_cap is None else run_cap
    parsed = [(t, r) for t, r in ((_ts(r.get("created_at")), r) for r in rows) if t]

    def usd(r) -> float:
        try:
            return float(r.get("usd") or 0)
        except (TypeError, ValueError):
            return 0.0

    def window(**delta) -> dict:
        cutoff = now - timedelta(**delta)
        sel = [r for t, r in parsed if t >= cutoff]
        return {"usd": round(sum(map(usd, sel)), 4), "calls": len(sel)}

    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today = [r for t, r in parsed if t >= start]
    out = {"today": {"usd": round(sum(map(usd, today)), 4), "calls": len(today)},
           "day": window(hours=24), "week": window(days=7), "month": window(days=30),
           "caps": {"run": run_cap, "day": day_cap}}
    guard = out["day"]["usd"] if spent_24h is None else float(spent_24h)
    out["day_guard_usd"] = round(guard, 4)
    out["day_pct"] = min(100, int(round(100 * guard / day_cap))) if day_cap else 0

    by_job: dict[str, dict] = {}
    by_client: dict[str, dict] = {}
    for t, r in parsed:
        j = r.get("job") or "other"
        e = by_job.setdefault(j, {"job": j, "label": JOB_LABEL.get(j, _words(j)), "calls": 0, "usd": 0.0})
        e["calls"] += 1
        e["usd"] += usd(r)
        c = r.get("client") or r.get("client_key") or "unknown"
        e = by_client.setdefault(c, {"client": c, "calls": 0, "usd": 0.0})
        e["calls"] += 1
        e["usd"] += usd(r)
    out["by_job"] = sorted(({**e, "usd": round(e["usd"], 4)} for e in by_job.values()),
                           key=lambda e: -e["usd"])
    out["by_client"] = sorted(({**e, "usd": round(e["usd"], 4)} for e in by_client.values()),
                              key=lambda e: -e["usd"])[:8]

    days = [(now - timedelta(days=i)).date() for i in range(13, -1, -1)]
    per = {d: {"day": f"{d.day} {d.strftime('%b')}", "usd": 0.0, "calls": 0} for d in days}
    for t, r in parsed:
        k = t.date()
        if k in per:
            per[k]["usd"] += usd(r)
            per[k]["calls"] += 1
    out["by_day"] = [{**v, "usd": round(v["usd"], 4)} for v in per.values()]
    out["by_day_max"] = max((v["usd"] for v in out["by_day"]), default=0.0)
    return out
