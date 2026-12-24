"""The sweep: pull every reachable client's live ad data, diagnose it, store it.

Deliberate choices:
"""
from __future__ import annotations

import logging
import os
import socket
import time
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from app import config, meta_live, monday, snapshots
from app import targets as client_targets
from app import verdict_engine
from app.engine.models import stored_reason

log = logging.getLogger("refresh")

LEASE = "meta_sweep"

#: Board platform labels this sweep covers. Meta data belongs on a Meta row; putting
#: a Facebook cost-per-lead on a client's YouTube row would attribute a number to the
#: wrong service, which is the one-field-two-owners failure with extra steps.
#: Defined in snapshots so the sweep and the board count the same population.
META_PLATFORMS = snapshots.META_PLATFORMS


def _run_id(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def _holder() -> str:
    try:
        return f"{socket.gethostname()}:{os.getpid()}"
    except Exception:                                  # pragma: no cover
        return f"pid:{os.getpid()}"


def _num(v):
    """None stays None. A missing metric must never be stored as 0 - zero leads and
    unknown leads lead to opposite decisions."""
    return None if v is None else float(v)


def targets(rows: Iterable, platforms: Optional[set[str]] = None) -> list:
    """Active board rows to sweep, one per client.

    A client on two service boards is still ONE Meta account, and the snapshot is
    keyed by client, so sweeping both rows would just have the second overwrite the
    first. Prefer the row that carries an ad-account number; it is the only row that
    can match by id rather than by name.
    """
    platforms = META_PLATFORMS if platforms is None else platforms
    best: dict[str, object] = {}
    for r in rows:
        if not r.is_active:
            continue
        plat = (getattr(r, "platform", None) or "").strip().lower()
        if platforms and plat not in platforms:
            continue
        key = snapshots.client_key(getattr(r, "client", None))
        if not key:
            continue
        prev = best.get(key)
        if prev is None or (not getattr(prev, "account_id", None)
                            and getattr(r, "account_id", None)):
            best[key] = r
    return sorted(best.values(), key=lambda r: (r.client or "").lower())


#: The platforms swept besides Meta, in the order their clients join the plan.
SECONDARY_PLATFORMS = ("google_ads", "tiktok")


def platform_due(pkey: str, window_days: int, now: Optional[datetime] = None) -> bool:
    """Whether a paced platform is due a pull this pass. Only Google is paced: its Cloud
    project's access level allows 2,880 operations a day and a pull costs ~17 per
    account, so it runs every GOOGLE_ADS_PULL_INTERVAL_HOURS. Never pulled = due."""
    hours = config.GOOGLE_ADS_PULL_INTERVAL_HOURS if pkey == "google_ads" else 0
    if not hours:
        return True
    last = snapshots.last_platform_capture(pkey, window_days)
    if last is None:
        return True
    due_at = last + timedelta(hours=hours)
    if (now or datetime.now(timezone.utc)) >= due_at:
        return True
    log.info("refresh: %s pulled %s - next due %s (every %gh)", pkey, last.isoformat(timespec="minutes"),
             due_at.isoformat(timespec="minutes"), hours)
    return False


def rows_by_platform(rows: Iterable) -> dict[str, list]:
    out: dict[str, list] = {}
    for pkey in ("meta", "google_ads", "tiktok"):
        labels = {label for label, k in snapshots.PLATFORM_KEYS.items() if k == pkey}
        picked = targets(rows, platforms=labels)
        if picked:
            out[pkey] = picked
    return out


def _account_row(row, live, window_days: int, evals: Optional[dict] = None, platform: str = "meta") -> dict:
    """One `account_snapshot` row. Status says WHY there is no data, never just null."""
    key = snapshots.client_key(row.client)
    base = {
        "client_key": key,
        "platform": platform,
        "window_days": window_days,
        "client": (row.client or "").strip()[:200],
        "account_id": live.account_id,
        "account_name": (live.account_name or None),
        "confidence": live.confidence,
        "captured_at": datetime.now(timezone.utc).isoformat(),
    }
    if not live.ok:
        # A matched account with nothing running is PAUSED, not broken. Filing it as
        # an error puts a benign client in the same count as a real failure, and the
        # banner then reports failures the team would go looking for.
        if live.reason_code == "no_ads":
            base["status"] = "no_ads"
        elif live.account_id is None:
            base["status"] = "unmatched"
        else:
            base["status"] = "error"
        base["detail"] = (live.error or "")[:300] or None
        return base
    t = live.totals
    base.update({
        "status": "ok",
        "detail": None,
        "spend": _num(t["spend"]), "leads": t["leads"],
        "impressions": sum(a.ad.metrics.impressions for a in live.ads),
        "clicks": sum(a.ad.metrics.clicks for a in live.ads),
        "cpl": _num(t["cpl"]), "cpm": _num(t["cpm"]),
        "ctr": _num(t["ctr"]), "opt_in": _num(t["opt_in"]),
        "ads": t["ads"], "delivering": t["delivering"],
        "needs_action": len(live.needs_action),
        # counts() now carries the action alongside the label; store label -> n, which
        # is what the board renders.
        "verdicts": {label: n for label, n, _action in live.counts()},
    })
    if evals:
        base.update(verdict_engine.account_fields(evals))
    return base


def _current_ad_rows(row, live, window_days: int, run_id: str, evals: Optional[dict] = None,
                     platform: str = "meta") -> list[dict]:
    """Every ACTIVE ad for one client, for the ad-level board.

    Unlike the history rows this keeps ads with no delivery. On the client board a
    silent ad is noise; on the AD board it is the thing an ads manager is deciding
    about - "this one never got going" is a decision, not an absence.
    """
    key = snapshots.client_key(row.client)
    stamp = datetime.now(timezone.utc).isoformat()
    out = []
    for av in live.ads:
        m = av.ad.metrics
        ev = (evals or {}).get(str(av.ad.id))
        out.append({
            **(ev.row_fields() if ev is not None else {}),
            "ad_id": str(av.ad.id)[:120], "window_days": window_days, "platform": platform,
            "run_id": run_id, "captured_at": stamp,
            "client_key": key, "client": (row.client or "").strip()[:200],
            "account_id": live.account_id,
            "ads_manager": (getattr(row, "ads_manager", None) or "")[:120] or None,
            "ad_name": (av.ad.name or "")[:300],
            "campaign_id": av.ad.campaign_id,
            "campaign_name": (av.ad.campaign_name or "")[:300] or None,
            "adset_id": av.ad.adset_id,
            "adset_name": (av.ad.adset_name or "")[:300] or None,
            "adset_budget": _num(av.ad.adset_budget),
            "adset_budget_kind": av.ad.adset_budget_kind,
            "adset_start_at": av.ad.adset_start_at.isoformat() if av.ad.adset_start_at else None,
            "adset_end_at": av.ad.adset_end_at.isoformat() if av.ad.adset_end_at else None,
            "campaign_stop_at": av.ad.campaign_stop_at.isoformat() if av.ad.campaign_stop_at else None,
            "adset_scheduled": bool(av.ad.adset_scheduled),
            "adset_status": av.ad.adset_status,
            "adset_budget_remaining": _num(av.ad.adset_budget_remaining),
            "approval_status": av.ad.approval_status,
            "action": av.verdict.action.value,
            "reason": stored_reason(av.verdict.reason),
            "confidence": av.verdict.confidence,
            "secondary_action": av.verdict.secondary.action.value if av.verdict.secondary else None,
            "secondary_reason": stored_reason(av.verdict.secondary.reason) if av.verdict.secondary else None,
            "owner": av.owner,
            "rank": av.rank,
            "spend": _num(m.spend), "leads": m.leads,
            "impressions": m.impressions, "clicks": m.clicks,
            "cpl": _num(m.cpl), "cpm": _num(m.cpm),
            "ctr": _num(m.ctr), "opt_in": _num(m.opt_in_rate),
            "frequency": _num(av.ad.frequency),
            "created_at": av.ad.created_at.isoformat() if av.ad.created_at else None,
            # The 48h edit gate decides on this, so the board has to be able to show it.
            "last_edited_at": (av.ad.last_edited_at.isoformat()
                               if av.ad.last_edited_at else None),
            "clicks_all": m.clicks_all,
            "reach": m.reach,
            "landing_page_views": m.landing_page_views,
            "objective": av.ad.objective,
            "objective_family": av.ad.objective_family,
            "destination": av.ad.destination,
            "season": av.ad.season,
            "offer": av.ad.offer,
            "spend_band": av.ad.spend_band,
            "audience_type": av.ad.audience_type,
            "vertical": av.ad.account.vertical,
            "region": av.ad.account.region,
            "climate": av.ad.account.climate,
            "market_size": av.ad.account.market_size,
            "vertical_source": "keyword" if av.ad.account.vertical else None,
            # --- creative identity. The post-pass keys its per-creative cache on
            # instagram_media_id / image_hash and diffs copy on body / title / cta. ---
            "creative_id": av.ad.creative_id,
            "phash": av.ad.phash,
            "instagram_media_id": av.ad.instagram_media_id,
            "image_hash": av.ad.image_hash,
            "thumbnail_url": getattr(av.ad, "thumbnail_url", None),
            "video_id": av.ad.video_id,
            "body": (av.ad.body or "")[:2000] or None,
            "title": (av.ad.title or "")[:300] or None,
            "cta_type": av.ad.cta_type,
            "lead_gen_form_id": av.ad.lead_gen_form_id,
            "link_url": (av.ad.link_url or "")[:1000] or None,
            "is_dynamic": bool(av.ad.is_dynamic),
            "cta_dynamic": bool(av.ad.cta_dynamic),
        })
    return out


_V2_HISTORY = ("v2_action", "v2_reason", "v2_reason_code", "v2_confidence",
               "v2_secondary_action", "v2_secondary_reason", "v2_explanation")


def _ad_rows(row, live, window_days: int, run_id: str, evals: Optional[dict] = None,
             platform: str = "meta") -> list[dict]:
    """Shadow-history rows for one client - DELIVERING ads only."""
    key = snapshots.client_key(row.client)
    stamp = datetime.now(timezone.utc).isoformat()
    out = []
    for av in live.ads:
        m = av.ad.metrics
        if m.impressions <= 0:
            continue
        ev = (evals or {}).get(str(av.ad.id))
        v2_cols = {k: v for k, v in ev.row_fields().items() if k in _V2_HISTORY} if ev is not None else {}
        out.append({
            **v2_cols,
            "run_id": run_id, "captured_at": stamp, "platform": platform,
            "client_key": key, "client": (row.client or "").strip()[:200],
            "account_id": live.account_id, "window_days": window_days,
            "ad_id": str(av.ad.id)[:120], "ad_name": (av.ad.name or "")[:300],
            "action": av.verdict.action.value,
            "reason": stored_reason(av.verdict.reason),
            "confidence": av.verdict.confidence,
            "secondary_action": av.verdict.secondary.action.value if av.verdict.secondary else None,
            "secondary_reason": stored_reason(av.verdict.secondary.reason) if av.verdict.secondary else None,
            "spend": _num(m.spend), "leads": m.leads,
            "impressions": m.impressions, "clicks": m.clicks,
            "cpl": _num(m.cpl), "cpm": _num(m.cpm),
            "ctr": _num(m.ctr), "opt_in": _num(m.opt_in_rate),
            "frequency": _num(av.ad.frequency),
        })
    return out


#: What we can tell apart between two sweeps WITHOUT looking at a metric. Every one
#: of these is a thing a person did to the ad account, which is what the history is
#: for - a click-through that drifted is not an action anybody took.
CHANGE_TYPES: tuple[tuple[str, str], ...] = (
    ("stopped",     "Stopped"),
    ("relaunched",  "Relaunched"),
    ("budget_increased", "Budget increased"),
    ("budget_decreased", "Budget decreased"),
    ("creative_changed", "Creative changed"),
    ("destination_changed", "Destination changed"),
    ("created",     "New ad"),
    ("renamed",     "Renamed"),
    ("edited",      "Edited"),
    ("moved",       "Moved"),
    ("reassigned",  "Ads manager changed"),
)


def _iso(v):
    return None if v in (None, "") else str(v)


def annotate_north_star(rows: list[dict], window_days: int) -> dict:
    """Called once per sweep with EVERY client's ads, because that is the only point at
    which a cross-account benchmark can exist. Rebuilds lightweight Ad objects from the
    stored rows rather than holding the originals across the whole pass - the sweep
    already carries a hundred accounts' worth of data and doubling that to save a
    reconstruction is a bad trade.

    Writes `ns_*` fields and never touches `action` or `reason`. The account median
    remains the authority for every verdict; this is a second column beside it.
    """
    from app.engine import northstar
    from app.postpass import ads_from_rows
    pop, by_id = ads_from_rows(rows, window_days)

    stats = {"total": len(pop), "with_bucket": 0, "no_bucket": 0,
             "relaxed": 0, "median_n": 0}
    sizes: list[int] = []
    for ad in pop:
        ns = northstar.build_north_star(ad, pop, window_days)
        row = by_id[ad.id]
        if not ns.is_usable:
            stats["no_bucket"] += 1
            # Recorded, not left blank. A missing value and a value of zero lead to
            # opposite readings and the board has to be able to tell them apart.
            row["ns_note"] = "no comparable group"
            continue
        stats["with_bucket"] += 1
        sizes.append(ns.n)
        if ns.relaxation:
            stats["relaxed"] += 1
        row.update({
            "ns_cpm": ns.cpm, "ns_ctr": ns.ctr,
            "ns_ctr_all": ns.ctr_all, "ns_opt_in": ns.opt_in,
            "ns_cpl": ns.cpl, "ns_n": ns.n,
            "ns_relaxation": ns.relaxation, "ns_note": ns.describe(),
        })
    if sizes:
        sizes.sort()
        stats["median_n"] = sizes[len(sizes) // 2]
    # An ad that arrived twice (two client rows on one account) must carry its North
    # Star on BOTH copies, or the copy the upsert keeps may be the bare one.
    from app.postpass import mirror_duplicates
    stats["mirrored"] = mirror_duplicates(rows)
    log.info("refresh: North Star %s", stats)
    return stats


def _now_dt():
    from app.engine.models import utcnow
    return utcnow()


def detect_changes(rows: list[dict], prior: dict[str, dict], ok_keys: set,
                   run_id: str) -> tuple[list[dict], list[dict]]:
    """Diff this pass against the last one. Returns (change rows, new state rows).

    `verdict_before` comes off the state row being REPLACED, never off this pass. An
    ad that was cut has no verdict this pass, so reading the detecting sweep would
    always answer "gone" - and the question the history exists to answer is "did the
    engine say cut before somebody cut it".
    """
    now = datetime.now(timezone.utc).isoformat()
    deduped: list[dict] = []
    taken: set = set()
    for r in rows:
        if str(r["ad_id"]) in taken:
            continue
        taken.add(str(r["ad_id"]))
        deduped.append(r)
    if len(deduped) != len(rows):
        log.info("refresh: %d duplicate ad rows collapsed before change detection "
                 "(shared or duplicated roster rows)", len(rows) - len(deduped))
    rows = deduped
    seen = {str(r["ad_id"]) for r in rows}
    changes: list[dict] = []
    state: list[dict] = []

    def base(src: dict, ad_id: str) -> dict:
        return {
            "run_id": run_id, "detected_at": now, "ad_id": ad_id, "platform": src.get("platform") or "meta",
            "account_id": src.get("account_id"), "client_key": src.get("client_key"),
            "client": src.get("client"), "ads_manager": src.get("ads_manager"),
            "campaign_id": src.get("campaign_id"),
            "campaign_name": src.get("campaign_name"),
            "ad_name": src.get("ad_name"),
        }

    def carry(old: dict) -> dict:
        return {"verdict_before": (old or {}).get("action"),
                "verdict_before_reason": (old or {}).get("reason"),
                "verdict_before_confidence": (old or {}).get("confidence"),
                "v2_verdict_before": (old or {}).get("v2_action"),
                "v2_verdict_before_reason": (old or {}).get("v2_reason")}

    for r in rows:
        ad_id = str(r["ad_id"])
        old = prior.get(ad_id)
        if old is None:
            changes.append({**base(r, ad_id), "change_type": "created",
                            "status_before": None, "status_after": "active",
                            **carry(None)})
        else:
            was_active = bool(old.get("active"))
            if not was_active:
                changes.append({**base(r, ad_id), "change_type": "relaunched",
                                "status_before": "stopped", "status_after": "active",
                                **carry(old)})
            # Each of these is independent - an ad can be renamed AND moved in one
            # pass, and collapsing them into "changed" would lose the thing the
            # history is read for.
            if (old.get("ad_name") or "") != (r.get("ad_name") or ""):
                changes.append({**base(r, ad_id), "change_type": "renamed",
                                "status_before": "active", "status_after": "active",
                                "detail": f'{old.get("ad_name") or "?"} -> {r.get("ad_name") or "?"}',
                                **carry(old)})
            if (old.get("campaign_id") or "") != (r.get("campaign_id") or "") or                (old.get("adset_id") or "") != (r.get("adset_id") or ""):
                changes.append({**base(r, ad_id), "change_type": "moved",
                                "status_before": "active", "status_after": "active",
                                "detail": f'{old.get("campaign_name") or "?"} -> {r.get("campaign_name") or "?"}',
                                **carry(old)})
            # Meta's updated_time. It only moves forward, so a later value is an edit;
            # an equal one is not. First observation of the field is not an edit
            # either - last_edited_at was added to the schema after these rows existed.
            oe, ne = _iso(old.get("last_edited_at")), _iso(r.get("last_edited_at"))
            if oe and ne and ne > oe:
                changes.append({**base(r, ad_id), "change_type": "edited",
                                "status_before": "active", "status_after": "active",
                                **carry(old)})
            ob, nb = _num(old.get("adset_budget")), _num(r.get("adset_budget"))
            if ob is not None and nb is not None and nb != ob:
                changes.append({**base(r, ad_id), "change_type": "budget_increased" if nb > ob else "budget_decreased",
                                "status_before": "active", "status_after": "active",
                                "detail": f"${ob:,.2f} -> ${nb:,.2f} {r.get('adset_budget_kind') or ''}".strip(),
                                **carry(old)})
            for kind, fields in (("creative_changed", ("creative_id", "video_id", "image_hash")),
                                 ("destination_changed", ("link_url", "lead_gen_form_id"))):
                moved = [(f, old.get(f), r.get(f)) for f in fields
                         if old.get(f) and r.get(f) and str(old.get(f)) != str(r.get(f))]
                if moved:
                    f, a, b = moved[0]
                    changes.append({**base(r, ad_id), "change_type": kind,
                                    "status_before": "active", "status_after": "active",
                                    "detail": f"{f}: {str(a)[:80]} -> {str(b)[:80]}",
                                    **carry(old)})
            if (old.get("ads_manager") or "") != (r.get("ads_manager") or "") and                     (old.get("ads_manager") or r.get("ads_manager")):
                changes.append({**base(r, ad_id), "change_type": "reassigned",
                                "status_before": "active", "status_after": "active",
                                "detail": f'{old.get("ads_manager") or "unassigned"} -> {r.get("ads_manager") or "unassigned"}',
                                **carry(old)})

        state.append({
            "ad_id": ad_id, "last_seen_at": now, "last_seen_run": run_id,
            "active": True,
            "first_seen_at": (old or {}).get("first_seen_at") or now,
            "account_id": r.get("account_id"), "client_key": r.get("client_key"),
            "client": r.get("client"), "ads_manager": r.get("ads_manager"),
            "campaign_id": r.get("campaign_id"), "campaign_name": r.get("campaign_name"),
            "adset_id": r.get("adset_id"), "adset_name": r.get("adset_name"),
            "ad_name": r.get("ad_name"), "created_at": r.get("created_at"),
            # Post-pass cache. Next sweep seeds from these instead of spending a call.
            "phash": r.get("phash"), "vertical_llm": r.get("vertical_llm"),
            "instagram_media_id": r.get("instagram_media_id"), "image_hash": r.get("image_hash"),
            "creative_hook": r.get("creative_hook"), "creative_format": r.get("creative_format"),
            "creative_concept": r.get("creative_concept"), "creative_offer": r.get("creative_offer"),
            "creative_main": r.get("creative_main"), "creative_transcript": r.get("creative_transcript"),
            "creative_desc_v": r.get("creative_desc_v"),
            "llm_latest": r.get("llm_latest"), "phash2": r.get("phash2"),
            "suggestions": r.get("suggestions"),      # so the next sweep can hold them still (17.29)
            "last_edited_at": r.get("last_edited_at"),
            "platform": r.get("platform") or "meta",
            "adset_budget": r.get("adset_budget"), "adset_budget_kind": r.get("adset_budget_kind"),
            "creative_id": r.get("creative_id"), "video_id": r.get("video_id"),
            "link_url": r.get("link_url"), "lead_gen_form_id": r.get("lead_gen_form_id"),
            "action": r.get("action"), "reason": r.get("reason"),
            "confidence": r.get("confidence"),
            "secondary_action": r.get("secondary_action"), "secondary_reason": r.get("secondary_reason"),
            "v2_action": r.get("v2_action"), "v2_reason": r.get("v2_reason"),
            "v2_confidence": r.get("v2_confidence"),
            "v2_secondary_action": r.get("v2_secondary_action"),
            "v2_secondary_reason": r.get("v2_secondary_reason"),
            "v2_flags": r.get("v2_flags"),
        })

    # Gone this pass. Only for clients we actually reached, and only for ads we
    # last saw as active - otherwise every sweep would re-report the same stop.
    for ad_id, old in prior.items():
        if ad_id in seen or not old.get("active"):
            continue
        if f"{old.get('platform') or 'meta'}:{old.get('client_key')}" not in ok_keys:
            continue
        changes.append({**base(old, ad_id), "change_type": "stopped",
                        "status_before": "active", "status_after": "stopped",
                        **carry(old)})
        state.append({**{k: old.get(k) for k in (
            "ad_id", "first_seen_at", "account_id", "client_key", "client",
            "ads_manager", "campaign_id", "campaign_name", "adset_id", "adset_name",
            "ad_name", "created_at", "last_edited_at", "action", "reason",
            "confidence", "secondary_action", "secondary_reason",
            "v2_action", "v2_reason", "v2_confidence", "v2_secondary_action",
            "v2_secondary_reason", "v2_flags",
            "adset_budget", "adset_budget_kind", "platform",
            "creative_id", "video_id", "link_url", "lead_gen_form_id")},
            "active": False, "last_seen_at": old.get("last_seen_at"),
            "last_seen_run": old.get("last_seen_run")})
    return changes, state


def empty_summary() -> dict:
    """The zeroed outcome shape. Shared so a skipped cycle and a completed one report
    the SAME keys - a caller checking `accounts_written` must not get a KeyError just
    because the cycle stopped at a missing credential."""
    return {
        "clients_total": 0, "clients_ok": 0, "clients_unmatched": 0,
        "clients_no_ads": 0, "clients_error": 0,
        "ads_seen": 0, "verdicts_written": 0, "accounts_written": 0,
        "ads_written": 0, "changes_written": 0, "state_written": 0,
        "skipped": {}, "detail": None, "run_id": None, "history": False,
    }


def wait_after_blocked(now, last_finished_at, interval: int, retry: int) -> tuple[int, str]:
    """Two gunicorn workers each ran an hourly cycle; the loser retried every three minutes
    and, the moment the winner released the lease, ran a full cycle of its own - 13 cycles
    in 9.3 hours, a sweep executing two-thirds of the day. Now the loser sleeps until one
    interval after the last FINISHED sweep. The short retry stays for the case it was
    written for: no finished sweep inside the interval, which is what a deploy that killed
    a sweep mid-run looks like.
    """
    if last_finished_at is None:
        return retry, "no finished sweep on record"
    age = (now - last_finished_at).total_seconds()
    if age >= interval:
        return retry, "the last finished sweep is older than the interval"
    return max(60, int(interval - age)), "waiting for one interval after the last finished sweep"


def testing_marks(open_items: dict) -> dict[str, Optional[str]]:
    out: dict[str, Optional[str]] = {}
    for it in open_items.values():
        if (it.get("reject_reason") or "") != "testing":
            continue
        aid = str(it.get("ad_id"))
        at = it.get("status_at") or None
        prev = out.get(aid)
        if aid not in out or (at and (prev is None or str(at) < str(prev))):
            out[aid] = at
    return out


def verified_tracking(open_items: dict) -> set[str]:
    return {str(it.get("ad_id")) for it in open_items.values()
            if (it.get("action") or "") == "check_tracking"
            and (it.get("status") or "") in ("done", "rejected")}


def phase2_inputs(window_days: int) -> dict:
    """{"targets", "flags", "changes", "testing", "prior"}; `prior` is the (state, complete)
    pair the sweep reuses, None when the read failed.
    """
    out: dict = {"targets": {}, "flags": {}, "changes": {}, "testing": {}, "verified_tracking": set(),
                 "prior": None}
    if not snapshots.is_configured():
        return out
    out["targets"] = client_targets.load_all()
    try:
        prior_state, complete = snapshots.all_ad_state()
        out["prior"] = (prior_state, complete)
        out["flags"] = {aid: (st.get("v2_flags") or {}) for aid, st in prior_state.items()
                        if isinstance(st.get("v2_flags"), dict)}
    except Exception:
        log.warning("refresh: ad_state read failed - Phase 2 runs without persistence flags",
                    exc_info=True)
    try:
        since = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
        for c in snapshots.changes_since(since):
            out["changes"].setdefault(str(c.get("ad_id")), []).append(c)
    except Exception:
        log.warning("refresh: recent changes read failed - Phase 2 runs without change history",
                    exc_info=True)
    try:
        open_items, _c = snapshots.open_verdict_status()
        out["testing"] = testing_marks(open_items)
        out["verified_tracking"] = verified_tracking(open_items)
    except Exception:
        log.warning("refresh: open status items read failed - Phase 2 runs without Testing guards",
                    exc_info=True)
    return out


def run_cycle(windows: Optional[tuple] = None, pace: Optional[float] = None,
              limit: Optional[int] = None) -> list[dict]:
    """Every configured window, under ONE lease."""
    windows = windows or config.SNAPSHOT_WINDOWS
    pace = config.SNAPSHOT_PACE_SECONDS if pace is None else pace
    holder = _holder()
    ttl = config.SNAPSHOT_LEASE_SECONDS
    if not snapshots.acquire_lease(LEASE, holder, ttl):
        s = empty_summary()
        s["skipped"]["lease_held"] = 1
        s["detail"] = "another process is sweeping"
        log.info("refresh: cycle skipped - the lease is held elsewhere")
        return [s]
    out = []
    try:
        for window in windows:
            summary = run_once(window_days=window, pace=pace, limit=limit,
                               own_lease=False, lease_holder=holder)
            out.append(summary)
            if {"lease_lost"} & set(summary.get("skipped") or {}):
                break
    finally:
        snapshots.release_lease(LEASE, holder)
    return out


def run_once(window_days: int = 30, limit: Optional[int] = None,
             pace: float = 0.35, lease_seconds: Optional[int] = None,
             dry_run: bool = False, store_history: Optional[bool] = None,
             own_lease: bool = True, lease_holder: Optional[str] = None) -> dict:
    """One sweep. Never raises. Returns the outcome, not the attempt."""
    summary = empty_summary()

    def skip(reason: str, detail: str = "") -> dict:
        summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1
        summary["detail"] = detail or reason
        log.warning("refresh: sweep skipped - %s %s", reason, detail)
        return summary

    if not config.ENABLE_SNAPSHOT_REFRESH:
        return skip("flag_disabled",
                    "ENABLE_SNAPSHOT_REFRESH is false on this service")
    if not meta_live.is_configured():
        return skip("no_credentials:meta", ", ".join(config.missing("meta")))
    if not monday.is_configured():
        return skip("no_credentials:monday", ", ".join(config.missing("monday")))
    if not snapshots.is_configured() and not dry_run:
        return skip("no_credentials:supabase", ", ".join(config.missing("supabase")))

    holder = lease_holder or _holder()
    lease_seconds = lease_seconds or config.SNAPSHOT_LEASE_SECONDS
    if own_lease and not dry_run and not snapshots.acquire_lease(LEASE, holder, lease_seconds):
        return skip("lease_held", "another process is sweeping")

    run_id = _run_id()
    summary["run_id"] = run_id
    started = time.time()
    try:
        rows = monday.fetch_all() or []
        by_platform = rows_by_platform(rows)
        todo = by_platform.get("meta", [])
        extra: dict[str, list] = {}
        for pkey in SECONDARY_PLATFORMS:
            rows_p = by_platform.get(pkey, []) if meta_live.is_configured(pkey) else []
            summary[pkey] = {"clients": len(rows_p), "pulled": False}
            if rows_p and not dry_run and snapshots.is_configured() and not platform_due(pkey, window_days):
                summary["skipped"][f"{pkey}_not_due"] = 1
                continue
            if rows_p:
                extra[pkey] = rows_p
        unswept = {k: len(v) for k, v in by_platform.items()
                   if k != "meta" and not meta_live.is_configured(k)}
        if unswept:
            # Named, not silent: these clients have no connected platform, and that is
            # different from "the sweep could not reach them".
            log.info("refresh: active rows on platforms with no connection - not swept: %s", unswept)
            summary["skipped"]["not_a_connected_platform"] = sum(unswept.values())
        if limit:
            todo = todo[:limit]
            extra = {k: v[:limit] for k, v in extra.items()}
            log.info("refresh: limited to the first %d clients per platform", limit)
        plan = [("meta", r) for r in todo] + [(k, r) for k, v in extra.items() for r in v]
        summary["clients_total"] = len(plan)
        for pkey, rows_p in extra.items():
            summary[pkey] = {"clients": len(rows_p), "pulled": True}
        if not plan:
            return skip("no_clients", "no active rows on a connected platform")

        if not dry_run:
            snapshots.start_run(run_id, window_days, holder)

        # Decide ONCE, before the loop, whether this pass also appends shadow history.
        if store_history is None:
            last = snapshots.last_history_at(window_days) if not dry_run else None
            gap = config.SNAPSHOT_HISTORY_HOURS
            store_history = (
                last is None
                or (datetime.now(timezone.utc) - last).total_seconds() >= gap * 3600)
            if not store_history:
                log.info("refresh: shadow history skipped - last sample %s is under "
                         "the %gh gap; account totals still refresh", last, gap)
                summary["skipped"]["history_too_recent"] = 1
        summary["history"] = bool(store_history)

        portfolios = {"meta": meta_live.portfolio(force=True)}
        for pkey in extra:
            portfolios[pkey] = meta_live.portfolio(force=True, platform=pkey)
        log.info("refresh: run %s - %d clients (%d Meta%s), %d Meta ad accounts visible, window %dd, "
                 "history=%s", run_id, len(plan), len(todo),
                 "".join(f", {len(v)} {meta_live.PLATFORM_NAME.get(k, k)}" for k, v in extra.items()),
                 len(portfolios["meta"]), window_days, store_history)

        inputs = (phase2_inputs(window_days) if not dry_run
                  else {"targets": {}, "flags": {}, "changes": {}, "testing": {}, "verified_tracking": set(),
                        "prior": None})
        shared_prior = inputs["prior"]
        v2_targets: dict = inputs["targets"]
        v2_flags: dict = inputs["flags"]
        v2_changes: dict = inputs["changes"]
        v2_testing: dict = inputs["testing"]
        v2_evals_all: list[dict] = []

        acct_rows: list[dict] = []
        ad_rows: list[dict] = []
        current_rows: list[dict] = []
        ok_keys: set = set()
        for i, (pkey, row) in enumerate(plan, 1):
            ckey = snapshots.client_key(row.client)
            v2_t = client_targets.resolve(ckey, row.cpl, v2_targets.get(ckey) if pkey == "meta" else None)
            try:
                live = meta_live.fetch(
                    client=(row.client or "").strip(),
                    board_account_id=row.account_id,
                    accounts=portfolios[pkey],
                    days=window_days,
                    target_cpl=row.cpl,
                    region=getattr(row, "region", None),
                    force=True,
                    # Only the sweep pays for this - see meta_live.fetch. Meta only.
                    check_comments=(pkey == "meta"),
                    # The period to date, only when there is a lead target to hold it to.
                    lead_period_days=v2_t.lead_period_days if v2_t.has_volume else None,
                    platform=pkey,
                )
            except Exception:
                # meta_live.fetch is written not to raise; if it ever does, one bad
                # client must not end the sweep for the other hundred.
                log.exception("refresh: unexpected failure on %s (%s)", row.client, pkey)
                summary["clients_error"] += 1
                continue

            evals: dict = {}
            if live.ok and pkey == "meta":
                evals = verdict_engine.evaluate_live(
                    live, v2_t, window_days,
                    flags_by_ad=v2_flags, changes_by_ad=v2_changes, testing_ids=v2_testing,
                    verified_tracking=inputs["verified_tracking"], period=live.period)
                if evals:
                    v2_evals_all.append(evals)
            acct = _account_row(row, live, window_days, evals, pkey)
            acct_rows.append(acct)
            status = acct["status"]
            summary["clients_" + ("ok" if status == "ok" else
                                  "unmatched" if status == "unmatched" else
                                  "no_ads" if status == "no_ads" else "error")] += 1
            if status == "ok":
                # Reached and answered. Only these clients are eligible for a
                # "stopped" - see detect_changes on why that gate matters.
                ok_keys.add(f"{pkey}:{acct['client_key']}")
                these = _ad_rows(row, live, window_days, run_id, evals, pkey)
                summary["ads_seen"] += len(these)
                if store_history:
                    ad_rows.extend(these)
                # The ad-level board always gets a full refresh - it is "what is
                # running right now", not a history, so it is never sampled.
                current_rows.extend(_current_ad_rows(row, live, window_days, run_id, evals, pkey))

            if i % 20 == 0:
                log.info("refresh: %d/%d clients", i, len(plan))
                # Keep the lease alive while we are demonstrably still working. If
                # it has been taken from us, STOP - continuing would mean two
                # processes writing the same rows, which is the thing the lease
                # exists to prevent.
                if not dry_run and not snapshots.renew_lease(LEASE, holder, lease_seconds):
                    summary["skipped"]["lease_lost"] = 1
                    summary["detail"] = f"lease lost after {i} clients - stopping"
                    log.error("refresh: lease lost after %d/%d clients - stopping so "
                              "two processes do not write the same rows", i, len(plan))
                    break
            # Only a real API call earns the pause. Unmatched clients never touch the platform.
            if pace and live.account_id and i < len(plan):
                time.sleep(pace)
        for pkey in extra:
            # Each adapter counts its own API calls; Google's quota is the one that matters.
            try:
                summary[pkey]["operations"] = meta_live._platform(pkey).operations
            except Exception:
                pass
        meta_rows = [r for r in current_rows if (r.get("platform") or "meta") == "meta"]

        def heartbeat() -> bool:
            if dry_run:
                return True
            return snapshots.renew_lease(LEASE, holder, lease_seconds)

        lease_ok = heartbeat()
        if not lease_ok:
            summary["skipped"]["lease_lost"] = 1
            summary["detail"] = "lease lost before the cross-account pass - stopping"
            log.error("refresh: %s", summary["detail"])

        if lease_ok and config.ENABLE_NORTH_STAR and meta_rows:
            try:
                ns_stats = annotate_north_star(meta_rows, window_days)
                summary["north_star"] = ns_stats
                if ns_stats["with_bucket"] == 0 and len(meta_rows) > 50:
                    log.error("refresh: North Star ran over %d ads and placed NONE in "
                              "a bucket - check that verticals are being classified",
                              len(current_rows))
            except Exception:
                log.exception("refresh: North Star pass failed - the sweep continues "
                              "and rows keep their account-median verdicts")
                summary["skipped"]["north_star_failed"] = 1

        summary["v2"] = verdict_engine.summary(v2_evals_all)
        if current_rows and not summary["v2"].get("evaluated"):
            log.error("refresh: %d live ads collected and the Phase 2 engine evaluated NONE - "
                      "the v2 columns will be empty while the sweep reports success", len(current_rows))
        # --- Post-pass: pHash, LLM vertical residue, creative analysis, suggestions.
        # Reads the previous sweep's ad_state as its cache so nothing is re-fetched or
        # re-classified every hour. Each step is flag-gated and counted inside.
        if lease_ok and current_rows and (config.ENABLE_CREATIVE_ASSETS
                                          or config.ENABLE_LLM_ANALYSIS
                                          or config.ENABLE_NORTH_STAR):
            try:
                from app import postpass
                from app.llm import LLM, DbStore
                if shared_prior is None:
                    prior_state, _complete = snapshots.all_ad_state()
                    shared_prior = (prior_state, _complete)
                else:
                    prior_state, _complete = shared_prior
                llm = None
                if config.ENABLE_LLM_ANALYSIS:
                    # Seed the spend guard with what the last 24 hours already cost.
                    # None (read failed) makes the layer refuse every call, counted.
                    llm = LLM(day_spent_usd=snapshots.llm_usd_last_24h(), store=DbStore(),
                              run_id=run_id, window_days=window_days)
                summary["postpass"] = postpass.run(
                    meta_rows, prior_state, window_days,
                    platform=meta_live._platform() if meta_live.is_configured() else None,
                    llm=llm, heartbeat=heartbeat)
                if summary["postpass"].get("stopped"):
                    summary["skipped"]["lease_lost"] = 1
                if llm is not None:
                    summary["llm_usd"] = round(llm.usd, 4)
                    summary["llm_calls"] = llm.calls
                    if llm.stats.get("capped_usd") or llm.stats.get("breaker"):
                        summary["skipped"]["llm_spend_guard"] = (
                            llm.stats.get("capped_usd", 0) + llm.stats.get("breaker", 0))
            except Exception:
                log.exception("refresh: post-pass failed - rows keep their verdicts")
                summary["skipped"]["postpass_failed"] = 1

        if dry_run:
            summary["detail"] = "dry run - nothing written"
            log.info("refresh: DRY RUN %s", summary)
            return summary

        summary["accounts_written"] = snapshots.upsert_accounts(acct_rows)
        summary["verdicts_written"] = snapshots.insert_ad_verdicts(ad_rows)
        try:
            from app import suggestion_history
            hist = suggestion_history.rows_for(current_rows, window_days, run_id, datetime.now(timezone.utc).isoformat())
            summary["suggestions_history"] = {"offered": len(hist), "written": snapshots.upsert_ad_suggestions(hist)}
            if hist and not summary["suggestions_history"]["written"]:
                log.error("refresh: suggestion history had %d rows and stored none", len(hist))
        except Exception:
            log.exception("refresh: suggestion history write failed for run %s", run_id)
            summary["suggestions_history"] = {"error": 1}
        write_report: dict = {}
        summary["ads_written"] = snapshots.upsert_current_ads(current_rows, write_report)
        summary["write"] = {"offered": len(current_rows), "written": summary["ads_written"],
                            **{k: write_report.get(k, 0) for k in ("duplicates_collapsed", "rows_failed", "non_finite_replaced")}}
        if write_report.get("rows_failed"):
            summary["skipped"]["ad_rows_failed"] = write_report["rows_failed"]
            log.error("refresh: %d ad rows were NOT stored this sweep - they keep the previous "
                      "sweep's values", write_report["rows_failed"])
        if write_report.get("columns_dropped"):
            # The outcome, not the attempt: rows landed but these fields did not.
            # Without this, ads_written reads green while North Star never stores.
            summary["skipped"]["columns_dropped"] = write_report["columns_dropped"]
            log.error("refresh: ad rows stored WITHOUT %s - run "
                      "`python scripts/migrate_snapshots.py --apply`",
                      ", ".join(write_report["columns_dropped"]))

        # The change history. Once per CYCLE, on the primary window only: the 7- and
        # 30-day passes see the same ads, so running this twice would record every
        # action twice.
        if window_days == config.SNAPSHOT_WINDOWS[0] and current_rows:
            prior, complete = shared_prior if shared_prior else snapshots.all_ad_state()
            if not complete:
                # A truncated read of prior state looks exactly like "those ads are
                # new", and would write hundreds of false rows. Refuse, and say so.
                log.error("refresh: ad_state read was truncated (%d rows) - change "
                          "detection SKIPPED for run %s", len(prior), run_id)
                summary["skipped"]["ad_state_truncated"] = 1
            else:
                chg, state = detect_changes(current_rows, prior, ok_keys, run_id)
                summary["changes_written"] = snapshots.insert_ad_changes(chg)
                summary["state_written"] = snapshots.upsert_ad_state(state)
                if config.ENABLE_VERDICT_STATUS:
                    try:
                        from app import status as verdict_status
                        summary["status"] = verdict_status.sync_and_write(state, chg, run_id)
                    except Exception:
                        log.exception("refresh: verdict status sync failed for run %s", run_id)
                        summary["status"] = {"error": 1}
                if config.ENABLE_SUGGESTION_STATUS:
                    try:
                        from app import suggestion_status
                        summary["suggestion_status"] = suggestion_status.sync_and_write(meta_rows, run_id)
                    except Exception:
                        log.exception("refresh: suggestion status sync failed for run %s", run_id)
                        summary["suggestion_status"] = {"error": 1}
                if chg and not summary["changes_written"]:
                    log.error("refresh: detected %d changes and stored NONE - the "
                              "history will read as a quiet week", len(chg))
        summary["detail"] = f"{time.time() - started:.0f}s"

        # The outcome check, stated rather than implied. Visiting clients is the
        # attempt; rows landing in the table is the result.
        if acct_rows and not summary["accounts_written"]:
            log.error("refresh: %d clients swept and NOTHING stored - the sweep is "
                      "green and the board will show no live data", len(acct_rows))
        if current_rows and not summary["ads_written"]:
            log.error("refresh: %d live ads collected and NONE stored - the ad board "
                      "will be empty while the sweep reports success", len(current_rows))
        if store_history and summary["ads_seen"] and not summary["verdicts_written"]:
            log.error("refresh: %d delivering ads and no verdict rows were written - "
                      "shadow history is not accumulating", summary["ads_seen"])
        log.info("refresh: run %s complete %s", run_id, summary)
        return summary
    except Exception as exc:
        log.exception("refresh: sweep failed")
        summary["detail"] = f"sweep failed: {exc}"[:300]
        return summary
    finally:
        if not dry_run:
            snapshots.finish_run(run_id, summary)
            if own_lease:
                snapshots.release_lease(LEASE, holder)


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Sweep live Meta data into the store.")
    ap.add_argument("--days", type=int, default=30, choices=(7, 30))
    ap.add_argument("--limit", type=int, default=None, help="first N clients only")
    ap.add_argument("--pace", type=float, default=0.35, help="seconds between accounts")
    ap.add_argument("--dry-run", action="store_true", help="fetch but store nothing")
    ap.add_argument("--history", dest="history", action="store_true", default=None,
                    help="force appending shadow history this pass")
    ap.add_argument("--no-history", dest="history", action="store_false",
                    help="refresh account totals only")
    args = ap.parse_args()

    logging.basicConfig(level=config.LOG_LEVEL,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    s = run_once(window_days=args.days, limit=args.limit, pace=args.pace,
                 dry_run=args.dry_run, store_history=args.history)
    print("\n--- sweep ---")
    for k in ("run_id", "clients_total", "clients_ok", "clients_unmatched",
              "clients_no_ads", "clients_error", "ads_seen", "history",
              "accounts_written", "ads_written", "verdicts_written", "detail"):
        print(f"  {k:18} {s.get(k)}")
    if s.get("skipped"):
        print("  skipped           ", s["skipped"])
    return 0 if s.get("clients_ok") or args.dry_run else 1


if __name__ == "__main__":
    raise SystemExit(main())
