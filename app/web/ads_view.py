"""The ad-level board: every live ad, worst first.

Why this exists, in the client's own words: *the job is to shut down the lower
performing ads and keep the higher performing ones* - not accounts. The client board
answers a manager's question ("which client needs attention today"); this one is the
work itself. An ads manager cuts and scales ADS.

The two boards read the same stored sweep, so they cannot disagree: one groups it by
client, this one does not group it at all.
"""
from __future__ import annotations

from typing import Iterable, Optional

import json
import re
from datetime import date, datetime

from app import status as vstatus
from app.engine import sanity
from app.engine.models import Action as _Action
from app.engine.identity import suggestion_key, tip_identity
from app.web.views import person_matches, split_people

#: Action -> (label, owner, urgency rank). Mirrors app/meta_live.py, which is the
#: authority; kept as data here so the page can render without importing the Meta
#: adapter and its credentials on every request.
ACTIONS: dict[str, tuple[str, Optional[str], int]] = {
    "cut":               ("Cut",                          "Ads manager",     0),
    "improve_landing_page": ("Improve landing page content", "Client success", 1),
    "improve_page_speed":   ("Improve page speed",           "Client success", 2),
    "landing_page":      ("Improve landing page content",  "Client success",  1),
    "fix_page_speed":    ("Improve page speed",            "Client success",  2),
    "broaden_audience":  ("Audience too small",            "Ads manager",     3),
    "fix_targeting":     ("Audience is expensive",         "Ads manager",     4),
    "check_comments":    ("Check comments",                "Ads manager",     5),
    "new_creative":      ("Needs a fresh asset",           "Content",         6),
    "improve_image_headline": ("Improve image / headline",  "Content",         7),
    "improve_copy_offer":     ("Improve ad copy / offer",   "Content",         8),
    "rewrite":           ("Improve image / headline",      "Content",         7),
    "soften":            ("Soften the creative",           "Content",         8),
    "scale":             ("Scale",                         "Ads manager",     9),
    # Cross-account suggestions. Advisory, and ranked below every primary verdict -
    # an ad already carrying REWRITE or CUT keeps that verdict and gets one of these
    # as a second line, never instead.
    "copy_variant":      ("Take ideas from same creative elsewhere",   "Content",        10),
    "try_concept":       ("Take winning offer from similar client",   "Ads manager",    11),
    "creative_approach": ("Take winning creative approach",              "Content",        12),
    "transfer_element":  ("Take winning idea from different client",  "Content",        13),
    "check_tracking":         ("Check tracking",                    "Ads manager",     14),
    "not_evaluated":          ("Not evaluated",                     "Ads manager",     15),
    "configure_targets":      ("Configure targets",                 "Account owner",   16),
    "check_delivery":         ("Not delivering",                    "Ads manager",     17),
    "under_delivery":         ("Under-spending its budget",         "Ads manager",     18),
    "check_pacing":           ("Check budget pacing",               "Ads manager",     19),
    "check_arrival":          ("Clicks not reaching the page",      "Client success",  20),
    "investigate_conversion": ("Destination converts poorly",       "Client success",  21),
    "cost_rise_shared":       ("Account-wide cost rise",            "Ads manager",     22),
    "expensive_impressions":  ("Expensive impressions",             "Ads manager",     23),
    "budget_raised_cost":     ("Budget increase raised costs",      "Ads manager",     24),
    "investigate_audience":   ("Investigate audience constraints",  "Ads manager",     25),
    "test_creative":          ("Test creative",                     "Content",         26),
    "investigate_economics":  ("Review target / offer",             "Ads manager",     27),
    "scale_pending":          ("Scale candidate - confirm",         "Ads manager",     28),
    "investigate_cost":       ("Investigate impression costs",      "Ads manager",     29),
    "review_budget":          ("Review budget",                     "Ads manager",     30),
    "review_allocation":      ("Review allocation",                 "Ads manager",     31),
    "investigate_volume":     ("Investigate volume",                "Ads manager",     32),
    "watch":             ("Watch",                         None,             33),
    "keep":              ("Working",                       None,             34),
    "hold":              ("Too early to judge",            None,             35),
    "ended":             ("Ended",                         None,             36),
}

#: The verdicts that mean "leave it": nothing for anybody to do. The one definition is
#: app.engine.models.QUIET; this is it as the strings the stored rows carry, in the
#: order the board lists them (a test keeps the two equal).
QUIET = tuple(a.value for a in (_Action.WATCH, _Action.KEEP, _Action.HOLD, _Action.ENDED))

COLUMN_HELP: dict[str, str] = {
    "Spend": "Money spent on this in the window.",
    "Spend total": "Money spent across all the client's ads in the window.",
    "CPL": "Cost per lead: spend divided by leads, from the ad platform.",
    "Live CPL": "Cost per lead across the client's ads, from the ad platform.",
    "Live CPL blended": "Cost per lead across all the client's ads, from the ad platform.",
    "Board CPL": "Cost per lead typed into the Monday board by hand, once a week.",
    "CPM": "CPM: what the platform charges to show it, per thousand views.",
    "CPM blended": "CPM across all the client's ads.",
    "Click-thru": "Share of people who saw it and clicked the link.",
    "Click-thru blended": "Share of people who saw the client's ads and clicked.",
    "Opt-in": "Share of people who clicked and became a lead.",
    "Opt-in blended": "Share of people who clicked the client's ads and became leads.",
    "Freq": "How many times, on average, the same person has seen it.",
    "All-clicks click-thru": "Share of viewers who clicked anything on the ad, reactions and expands included.",
    "Views + clicks rate": "Share of impressions that became a video view or a click (Google's interactions).",
    "LP views": "Share of link clicks that loaded the landing page; blank when the ad has no landing page.",
    "Impressions": "How many times it was shown.",
    "Impressions total": "How many times the client's ads were shown.",
    "Age": "Days since the ad was created.",
    "Last edited": "When the ad was last changed in Meta.",
    "To act on ads": "Ads in this account whose verdict calls for a change.",
    "Account median CPM": "The middle CPM across this account's own ads; what the verdict is judged against.",
    "Account median click-thru": "The middle click-through rate across this account's own ads; what the verdict is judged against.",
    "Account median opt-in": "The middle opt-in rate across this account's own ads; what the verdict is judged against.",
    "North Star CPM": "The CPM the best quarter of comparable ads across the whole book reach: the level this ad should aim for. A star means this ad is already past it.",
    "North Star click-thru": "The click-through rate the best quarter of comparable ads across the whole book reach: the level this ad should aim for. A star means this ad is already past it.",
    "Ad-level spread": "The range of cost per lead across this client's ads, cheapest to dearest.",
    "Issued": "Verdicts the engine issued in the window.",
    "Acted on": "Verdicts after which the ad was changed in Meta.",
    "Agreement": "Share of verdicts that were acted on.",
    "Median lag": "Typical days between the verdict and the change.",
    "Days": "Days since the verdict was issued.",
    "Spend since": "Money spent on the ad since the verdict, while it waited.",
}


def colhelp(label: str, unit: str = "") -> str:
    """The hover line for a column header, or '' for a text column."""
    label = re.sub(r"\s+", " ", str(label or "")).strip()
    # The live columns are labelled with the tab's platform ("Google CPL"); one entry serves them all.
    label = re.sub(r"^(Meta|Google|TikTok) ", "Live ", label)
    unit = str(unit or "").strip()
    return COLUMN_HELP.get(f"{label} {unit}".strip()) or COLUMN_HELP.get(label) or ""


#: Advisory verdicts - a suggestion drawn from another account, not a diagnosis of
#: this ad. Kept out of the "needs a decision" pile so the daily queue stays the list
#: of things that are actually wrong.
ADVISORY = ("copy_variant", "try_concept", "creative_approach", "transfer_element")

#: The verdicts that are actual work. Everything else is "leave it alone".
ACTIONABLE = tuple(a for a in ACTIONS
                   if a not in QUIET + ADVISORY)

#: Buckets the page offers, in the order an ads manager works them.
BUCKETS: list[tuple[str, str, tuple[str, ...]]] = [
    ("todo",  "Needs a decision", ACTIONABLE),
    ("cut",   "Cut",              ("cut",)),
    ("scale", "Scale",            ("scale",)),
    ("creative", "Creative work", ("new_creative", "improve_image_headline", "improve_copy_offer",
                                   "rewrite", "soften", "test_creative")),
    ("page",  "Landing page",     ("improve_landing_page", "improve_page_speed",
                                   "landing_page", "fix_page_speed",
                                   "check_arrival", "investigate_conversion")),
    ("audience", "Audience",      ("fix_targeting", "broaden_audience",
                                   "expensive_impressions", "cost_rise_shared", "investigate_audience",
                                   "investigate_cost")),
    # Phase 2 only: the delivery, budget, economics and configuration checks. Empty,
    # and so not offered, while the current verdicts are shown.
    ("delivery", "Delivery & budget", ("check_delivery", "under_delivery", "check_pacing", "scale_pending",
                                       "budget_raised_cost", "investigate_economics",
                                       "check_tracking", "configure_targets", "not_evaluated",
                                       "investigate_volume", "review_budget", "review_allocation")),
    ("quiet", "Leave alone",      QUIET),
    ("all",   "Every ad",         tuple(ACTIONS)),
]
BUCKET_BY_KEY = {k: (label, acts) for k, label, acts in BUCKETS}

#: Buckets that list an ad by its funnel SECONDARY as well as its primary. Never the
#: decision pile: a kept ad with a destination problem is not a decision on the ad.
SECONDARY_BUCKETS = frozenset({"page", "creative", "audience", "cut", "scale"})


def in_bucket(r: dict, key: str, acts: tuple) -> bool:
    if r.get("action") in acts:
        if key == "quiet" and (r.get("secondary_action") or "") in ACTIONABLE:
            return False
        return True
    return key in SECONDARY_BUCKETS and (r.get("secondary_action") or "") in acts

SORTS: dict[str, tuple[str, str]] = {
    "urgency": ("rank", "asc"),
    "spend":   ("spend", "desc"),
    "cpl":     ("cpl", "desc"),
    "cpm":     ("cpm", "desc"),
    "ctr":     ("ctr", "asc"),
    "optin":   ("opt_in", "asc"),
    "freq":    ("frequency", "desc"),
    "client":  ("client", "asc"),
    "ad":      ("ad_name", "asc"),
    "campaign": ("campaign_name", "asc"),
    "manager": ("ads_manager", "asc"),
}

PAGE_SIZE = 60


def label(action: str) -> str:
    return ACTIONS.get(action, (action, None, 99))[0]


def owner(action: str) -> Optional[str]:
    return ACTIONS.get(action, (action, None, 99))[1]


def rank(action: str) -> int:
    return ACTIONS.get(action, (action, None, 99))[2]


def _no_routing(reason):
    if reason and "Route to the CSM." in reason:
        return reason.replace(" Route to the CSM.", "").replace("Route to the CSM.", "").strip()
    return reason


def decorate(rows: Iterable[dict]) -> list[dict]:
    """Add the display fields the stored row does not carry."""
    out = []
    rows = list(rows)
    found = book_index(rows)      # for the reference ad's account behind each tip
    for r in rows:
        a = r.get("action") or "hold"
        row = dict(r)
        row["label"] = label(a)
        row["reason"] = _no_routing(r.get("reason"))
        row["secondary_reason"] = _no_routing(r.get("secondary_reason"))
        row["owner"] = r.get("owner") or owner(a)
        row["rank"] = r["rank"] if r.get("rank") is not None else rank(a)
        sa = r.get("secondary_action")
        row["secondary"] = ({"action": sa, "label": label(sa), "owner": owner(sa),
                             "reason": _no_routing(r.get("secondary_reason")) or ""} if sa else None)
        row["ctr"] = None if r.get("ctr") is None else float(r["ctr"]) * 100
        row["opt_in"] = None if r.get("opt_in") is None else float(r["opt_in"]) * 100
        impr, clicks = _f(r.get("impressions")), _f(r.get("clicks"))
        ca, lpv = _f(r.get("clicks_all")), _f(r.get("landing_page_views"))
        row["ctr_all"] = (ca / impr * 100) if (ca is not None and impr) else None
        row["lpv"] = (lpv / clicks * 100) if (lpv is not None and clicks) else None
        row["actionable"] = a in ACTIONABLE
        row.update(north_star_cells(r))
        # Display only. A band never changes `action`; it annotates the row.
        row["sanity"] = sanity.annotate_row(r)
        row["sanity_bad"] = [m for m in row["sanity"] if m["state"] == "bad"]
        tips = tips_of(r)
        row["tips"] = [{"action": t["action"], "label": label(t["action"]), "owner": owner(t["action"]),
                        "reason": reword(t.get("reason") or ""), "rank": (t.get("evidence") or {}).get("rank") or {},
                        "final_text": _tip_final_text(t), "refs": _tip_refs(t, found),
                        "since": _since_text((t.get("evidence") or {}).get("since")),
                        "identity": tip_identity(t["action"], t.get("key"), t.get("evidence"))}
                       for t in tips]
        row["suggestion_label"] = row["tips"][0]["label"] if row["tips"] else None
        row["tips_more"] = max(len(row["tips"]) - 1, 0)
        # The LLM column: everything the model has said about this ad, by category,
        # from the row's own llm_latest. No per-row query - the post-pass wrote it.
        row["llm"] = llm_sections(r.get("llm_latest"))
        # Why there is no tip / no description, from code alone. The post-pass writes
        # the precise reason; rows from an older sweep fall back to what the row itself
        # can say. Never an LLM call.
        row["tip_note"] = r.get("suggestion_note") or tip_note_fallback(r)
        row["creative_note"] = r.get("creative_note") or creative_note_fallback(r)
        out.append(row)
    return out


def attach_status(rows: list[dict], items: dict[str, dict], now: datetime, user=None,
                  role_prefix: str = "") -> list[dict]:
    """Give every decorated row its status item and the words the cell shows."""
    for r in rows:
        item = items.get(vstatus.item_key(r.get("ad_id"), role_prefix + "primary"))
        key, note, hint = vstatus.describe(item, r.get("action"), now)
        r["status_item"] = item
        r["status_key"] = key
        r["status_note"] = note
        r["status_hint"] = hint
        if user is None or getattr(user, "is_admin", False) or not getattr(user, "manager", None):
            r["status_editable"] = True
        else:
            r["status_editable"] = person_matches(r.get("ads_manager"), user.manager)
        sa = r.get("secondary_action")
        r["secondary_status"] = None
        if sa:
            s_item = items.get(vstatus.item_key(r.get("ad_id"), role_prefix + "secondary"))
            s_key, s_note, s_hint = vstatus.describe(s_item, sa, now)
            if s_key:
                r["secondary_status"] = {"ad_id": r.get("ad_id"), "ad_name": r.get("ad_name"),
                                         "ads_manager": r.get("ads_manager"), "status_item": s_item,
                                         "status_key": s_key, "status_note": s_note, "status_hint": s_hint,
                                         "status_editable": r["status_editable"]}
    return rows


#: The statuses the board can filter on, in the order offered.
STATUS_FILTERS: list[tuple[str, str]] = [
    ("pending", "Pending"), ("done", "Done, not confirmed"), ("confirmed", "Done and confirmed"),
    ("rejected", "Rejected"), ("open", "Pending or done, not confirmed")]
CLOSED_STATUSES = frozenset({"done", "confirmed", "rejected"})


def reword(text: str) -> str:
    return (text or "").replace("against your", "against this ad's").replace("against this client's", "against this ad's")


def tips_of(r: dict) -> list[dict]:
    """Every tip on a stored row, ranked. The `suggestions` list when the sweep wrote
    one; the single columns as a one-item list for rows from before it existed."""
    raw = r.get("suggestions")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if isinstance(raw, list):
        return [t for t in raw if isinstance(t, dict) and t.get("action")]
    if r.get("suggestion_action"):
        ev = r.get("suggestion_evidence")
        if isinstance(ev, str):
            try:
                ev = json.loads(ev)
            except ValueError:
                ev = None
        return [{"action": r["suggestion_action"], "reason": r.get("suggestion_reason") or "",
                 "source": r.get("suggestion_source"), "key": r.get("suggestion_key"),
                 "evidence": ev if isinstance(ev, dict) else None}]
    return []


#: The verdicts a tip is ever made for. Mirrors app/postpass.py:_SUGGEST_FOR.
TIP_VERDICTS = frozenset({"cut", "rewrite", "soften", "new_creative", "landing_page",
                          "fix_targeting", "broaden_audience", "fix_page_speed",
                          "improve_image_headline", "improve_copy_offer",
                          "improve_page_speed", "improve_landing_page"})


def tip_note_fallback(r: dict) -> str:
    """Why an ad has no AI tip, from the row alone (older sweeps wrote no note)."""
    a = r.get("action") or "hold"
    if a not in TIP_VERDICTS and (r.get("secondary_action") or "") not in TIP_VERDICTS:
        return (f"The verdict is '{label(a)}'. Tips are only made for ads whose verdict "
                "calls for a change, so there is nothing to suggest here.")
    if not r.get("ns_cpm"):
        return ("No comparable group of ads across the book to learn from - see the "
                "North Star column.")
    return ("No comparable winner had an offer this account lacks, or the fit check "
            "withheld it, on the last sweep that judged this ad.")


def creative_note_fallback(r: dict) -> str:
    """Why an ad has no creative description, from the row alone."""
    if (r.get("platform") or "meta") != "meta":
        return "Creative descriptions are written for Meta ads only so far."
    if not (r.get("instagram_media_id") or r.get("image_hash")):
        return "Meta exposes no image or video asset for this ad - no media id and no image hash."
    try:
        spend = float(r.get("spend") or 0)
    except (TypeError, ValueError):
        spend = 0.0
    if spend < 100:
        return "Under $100 spent in this window. Creatives are described once an ad passes $100."
    return ("Not described yet. Up to 60 new creatives are fetched per sweep, so this one "
            "is in the queue, or its asset could not be fetched on the last sweep.")


def _when(iso) -> str:
    """'4 Sep' from a stored timestamp; '' when there is none."""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return ""
    return f"{dt.day} {dt.strftime('%b')}"


def _words(v) -> str:
    return str(v or "").replace("_", " ")


def llm_sections(latest) -> list[dict]:
    """The hover panel's content: one block per category, only categories with an answer.

    Each block is {key, title, meta, lines: [(label, value)]}. A row with nothing gives
    [] and the template renders a dimmed icon and no panel - never an empty panel.
    """
    if isinstance(latest, str):
        try:
            latest = json.loads(latest)
        except ValueError:
            return []
    if not isinstance(latest, dict) or not latest:
        return []
    out: list[dict] = []

    v = latest.get("vertical") or {}
    if v.get("value"):
        src = {"llm": "from the model", "keyword": "by keyword",
               "monday": "from Monday"}.get(v.get("source"), _words(v.get("source")))
        out.append({"key": "vertical", "title": "Vertical",
                    "meta": ", ".join(x for x in (src, _when(v.get("at"))) if x),
                    "lines": [("trade", _words(v["value"]))]})

    d = latest.get("description") or {}
    if d.get("concept") or d.get("hook"):
        offer = d.get("offer") or d.get("on_screen_offer")
        d2 = {**d, "offer": offer}
        lines = [(k, (_words(d2[f]) if f == "format" else d2[f]))
                 for k, f in (("hook", "hook"), ("main content", "main_content"), ("format", "format"),
                              ("offer", "offer"), ("concept", "concept"))
                 if d2.get(f)]
        out.append({"key": "description", "title": "Creative description",
                    "meta": ("described " + _when(d.get("at"))) if d.get("at") else "described earlier",
                    "lines": lines})

    fc = latest.get("fit_checks") or {}
    if fc:
        lines = []
        for offer, c in sorted(fc.items(), key=lambda kv: (kv[1] or {}).get("at") or "",
                               reverse=True):
            c = c or {}
            who = f" (from {c['exemplar_client']})" if c.get("exemplar_client") else ""
            why = f" - {c['why']}" if c.get("why") else ""
            lines.append((f"{_words(offer)} offer{who}",
                          ("yes" if c.get("fits") else "no") + why))
        out.append({"key": "fit_checks", "title": "Fit checks",
                    "meta": f"{len(fc)} asked", "lines": lines})

    t = latest.get("transfer") or {}
    if t.get("element"):
        lines = [("element", _words(t["element"]))]
        if t.get("quote"):
            lines.append(("quote", f"'{t['quote']}'"))
        if t.get("apply"):
            lines.append(("apply", t["apply"]))
        elif t.get("detail"):
            lines.append(("detail", t["detail"]))
        if t.get("exemplar_client"):
            lines.append(("from", f"{t['exemplar_client']} ({t.get('exemplar_vertical') or 'another trade'})"))
        out.append({"key": "transfer", "title": "Transfer element",
                    "meta": _when(t.get("at")), "lines": lines})

    sgs = latest.get("suggestions") or ([latest["suggestion"]] if latest.get("suggestion") else [])
    if sgs:
        out.append({"key": "suggestion", "title": "Suggestions" if len(sgs) > 1 else "Suggestion",
                    "meta": label(sgs[0]["action"]),
                    "lines": [(f"{i}.", f"{label(s['action'])}\n{reword(s.get('reason') or '')}")
                              for i, s in enumerate([s for s in sgs if s.get("action")], start=1)]})
    return out


def north_star_cells(r: dict) -> dict:
    """Ratios are the ad against its bucket, in the same shape as the account-median
    ratios already on the page: over 1.0 is more than the comparable group.
    """
    ns_cpm, ns_ctr, ns_opt = _f(r.get("ns_cpm")), _f(r.get("ns_ctr")), _f(r.get("ns_opt_in"))
    cpm, ctr, opt = _f(r.get("cpm")), _f(r.get("ctr")), _f(r.get("opt_in"))
    have = ns_cpm is not None or ns_ctr is not None
    note = r.get("ns_note")
    ns = {
        "has": have,
        # An ad with no comparable group says so. Blank would read as zero, and zero
        # against a cost metric is the best possible score.
        "note": note or ("no comparable group" if not have else None),
        "n": r.get("ns_n"),
        "relaxed": bool(r.get("ns_relaxation")),
        "cpm": ns_cpm,
        "ctr": None if ns_ctr is None else ns_ctr * 100,
        "opt_in": None if ns_opt is None else ns_opt * 100,
        "cpl": _f(r.get("ns_cpl")),
        "cpm_ratio": (cpm / ns_cpm) if (cpm and ns_cpm) else None,
        "ctr_ratio": (ctr / ns_ctr) if (ctr and ns_ctr) else None,
    }
    for key, ours, theirs, lower_wins, name, fmt in (
        ("cpm", cpm, ns_cpm, True, "CPM", _money_text),
        ("ctr", ctr, ns_ctr, False, "click-through", _pct_text),
        ("opt_in", opt, ns_opt, False, "opt-in", _pct_text),
    ):
        beats = (ours is not None and theirs is not None
                 and (ours < theirs if lower_wins else ours > theirs))
        ns[f"{key}_beats"] = beats
        ns[f"{key}_beats_note"] = (
            f"This ad is already better than the North Star: its {name} is {fmt(ours)} "
            f"and its North Star {name} is {fmt(theirs)}"
            + (f" ({note})." if note else ".")
        ) if beats else None
    return {"ns": ns}


def _money_text(v: float) -> str:
    return f"${v:,.2f}"


def _pct_text(v: float) -> str:
    return f"{v * 100:,.2f}%"


def _f(v):
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def counts(rows: list[dict]) -> list[tuple[str, str, int, float]]:
    """(key, label, ad count, spend) per bucket, skipping empties."""
    out = []
    for key, lbl, acts in BUCKETS:
        sel = [r for r in rows if in_bucket(r, key, acts)]
        if key == "todo":
            sel = [r for r in sel if r.get("status_key") not in CLOSED_STATUSES]
        if sel:
            out.append((key, lbl, len(sel),
                        sum(float(r["spend"] or 0) for r in sel)))
    return out


def apply_filters(rows: list[dict], params: dict) -> list[dict]:
    """Narrow by bucket, ads manager, client, and a free-text search of ad names."""
    bucket = (params.get("bucket") or "todo").strip().lower()
    if bucket not in BUCKET_BY_KEY:
        bucket = "todo"
    out = [r for r in rows if in_bucket(r, bucket, BUCKET_BY_KEY[bucket][1])]
    status = (params.get("status") or "").strip().lower()
    if status == "open":
        out = [r for r in out if r.get("status_key") in ("pending", "done")]
    elif status in dict(STATUS_FILTERS):
        out = [r for r in out if r.get("status_key") == status]
    # Done and Rejected stay in the list (at the bottom of their verdict, see sort_rows);
    # only the Needs-a-decision COUNT excludes them.

    for key, field in (("am", "ads_manager"), ("client", "client"),
                       ("action", "action"), ("owner", "owner"),
                       ("campaign", "campaign_name")):
        want = (params.get(key) or "").strip()
        if not want:
            continue
        if field == "ads_manager":
            out = [r for r in out if person_matches(r.get(field), want)]
        else:
            out = [r for r in out
                   if (r.get(field) or "").strip().lower() == want.lower()]

    # The AI tips: has any / has none / carries a specific kind at any rank.
    tip = (params.get("tip") or "").strip().lower()
    if tip == "any":
        out = [r for r in out if tips_of(r)]
    elif tip == "none":
        out = [r for r in out if not tips_of(r)]
    elif tip:
        out = [r for r in out if any(t["action"] == tip for t in tips_of(r))]
    # Ad and campaign names only. Client used to be folded in here, which made the
    # one box do two jobs and neither well: typing a client name also matched every
    # ad whose creative happened to carry the word.
    q = (params.get("q") or "").strip().lower()
    if q:
        out = [r for r in out
               if q in (r.get("ad_name") or "").lower()
               or q in (r.get("campaign_name") or "").lower()]

    try:
        floor = float(params.get("min_spend") or 0)
    except ValueError:
        floor = 0
    if floor:
        out = [r for r in out if float(r.get("spend") or 0) >= floor]
    return out


def facets(rows: list[dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for key, field in (("am", "ads_manager"), ("owner", "owner")):
        if field == "ads_manager":
            vals = {p for r in rows for p in split_people(r.get(field))}
        else:
            vals = {(r.get(field) or "").strip() for r in rows}
        vals.discard("")
        out[key] = sorted(vals, key=str.lower)
    acts = {r.get("action") for r in rows if r.get("action")}
    out["action"] = sorted(acts, key=rank)
    camps = {(r.get("campaign_name") or "").strip() for r in rows}
    camps.discard("")
    out["campaign"] = sorted(camps, key=str.lower)
    # Every client with a live ad, for the picker. The free-text box searches ad names
    # only now, so this is the sole way to narrow to one client - it has to list them
    # all rather than the handful a substring happens to match.
    clients = {(r.get("client") or "").strip() for r in rows}
    clients.discard("")
    out["client"] = sorted(clients, key=str.lower)
    # The AI-tip filter: the two states, then every kind present in the rows.
    out["tip"] = ([("any", "Has a suggestion"), ("none", "No suggestion")]
                  + [(k, label(k)) for k in TIP_ORDER])
    return out


#: The four kinds of tip, in the order the client page lists them, with the section
#: header each gets there. The column label is the shorter form in ACTIONS.
TIP_ORDER = ("try_concept", "creative_approach", "transfer_element", "copy_variant")
TIP_HEADERS = {
    "try_concept": "Take winning offer from a client in the same industry",
    "creative_approach": "Take the winning creative approach from a client in the same industry",
    "transfer_element": "Take winning idea from a client in a different industry",
    "copy_variant": "Take ideas from the same creative winning elsewhere",
}


def _fmt_metric(metric: str, value: float, unit: bool = True) -> str:
    from app.engine.recommend import _fmt
    return _fmt(metric, float(value), unit=unit)


def _metric_name(metric: str) -> str:
    from app.engine.recommend import _RATE_NAMES
    return "" if metric in ("cpm", "cpl") else " " + _RATE_NAMES.get(metric, metric.replace("_", " "))


def _span(values: list, metric: str, unit: bool = True) -> str:
    """One figure, or 'low to high' when the ads cited differ. The unit is said once,
    on the last figure, and not at all on the 'your' side of a cost comparison."""
    vals = sorted({round(float(v), 6) for v in values if v is not None})
    if not vals:
        return "?"
    if len(vals) == 1:
        return _fmt_metric(metric, vals[0], unit)
    return f"{_fmt_metric(metric, vals[0], False)} to {_fmt_metric(metric, vals[-1], unit)}"


def _join(parts: list[str]) -> str:
    if len(parts) <= 1:
        return parts[0] if parts else ""
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def _distinct(evs: list[dict], key) -> list[dict]:
    """The evidence rows with a distinct `key(ev)`, first occurrence kept, order kept."""
    seen, out = set(), []
    for ev in evs:
        k = key(ev)
        if k and k not in seen:
            seen.add(k); out.append(ev)
    return out


#: Names, not settings: never listed as a difference, whatever sweep wrote the evidence.
NOT_A_SETTING = frozenset({"the ad set", "the campaign"})
ADVANTAGE_NOTE = "The copy and headline vary automatically (Advantage+), so they were not compared."
BUL = chr(8226)


def _show(label: str, value) -> str:
    return "a different form" if label == "the lead form" else f"'{value}'"


def _referenced(evs: list[dict], limit: int = 1) -> str:
    names = []
    for ev in evs:
        n = ev.get("source_ad_name") or ev.get("source_ad_id")
        if n and n not in names:
            names.append(n)
    if not names:
        return ""
    names = names[:limit]
    who = "" if evs[0].get("same_account") else f" ({evs[0].get('source_client') or 'another client'})"
    label = "Referenced ad" if len(names) == 1 else "Referenced ads"
    return f"{label}: {'; '.join(names)}{who}"


WHAT_HEADER = {
    "try_concept": "Suggestion Details",
    "creative_approach": "Suggestion Details",
    "transfer_element": "Suggestion Details",
    "copy_variant": "Suggestion Details",
}
DETAIL_HEADER = {
    "try_concept": "What is in the reference ad?",
    "creative_approach": "What is in the reference ad?",
    "transfer_element": "What are they saying in the reference ad?",
    "copy_variant": "What's different in the reference ad?",
}


from app.engine.recommend import (VARIANT_LEVER, best_of as _best, metric_gains as _metric_gains,  # noqa: E402,F401
                                  variables_to_test as _variables_to_test)


def _since_text(iso) -> str:
    """'9 Sep' from an ISO date; '' when there is none."""
    if not iso:
        return ""
    try:
        d = date.fromisoformat(str(iso)[:10])
    except ValueError:
        return ""
    return f"{d.day} {d.strftime('%b')}"


def _article(noun: str) -> str:
    return "an" if noun[:1].lower() in "aeiou" else "a"


def _lower_first(s: str) -> str:
    return s[:1].lower() + s[1:] if s else s


def _approach_fallback(theirs: dict) -> str:
    """The Final Suggestion for a winning creative the model gave no hypothesis for: the
    approach itself, named by its format and hook when the evidence has them."""
    parts = []
    if theirs.get("the format"):
        parts.append(_words(theirs["the format"]))
    if theirs.get("the hook"):
        parts.append(f"hook '{theirs['the hook']}'")
    return "Copy the creative approach of the reference ad" + (f": {', '.join(parts)}" if parts else ".")


def _tip_refs(t: dict, found: dict) -> list[dict]:
    ev = t.get("evidence")
    if not isinstance(ev, dict):
        return []
    n = ev.get("source_ad_name") or ev.get("source_ad_id")
    if not n:
        return []
    sid = str(ev.get("source_ad_id") or "")
    acct = ev.get("source_account_id") or (found.get(sid) or {}).get("account_id") or ""
    return [{"ad": n, "id": sid, "account_id": acct, "campaign": ev.get("source_campaign") or "",
             "platform": (found.get(sid) or {}).get("platform")}]


def book_index(rows: Iterable[dict]) -> dict[str, dict]:
    """ad id -> campaign and account, from the stored rows, for filling a reference the
    evidence names but does not carry the account of (fill_campaigns, _tip_refs)."""
    return {str(r.get("ad_id")): {"campaign": r.get("campaign_name") or "", "account_id": r.get("account_id") or ""}
            for r in rows if r.get("ad_id")}


def _tip_final_text(t: dict) -> str:
    ev = t.get("evidence")
    reason = reword(t.get("reason") or "")
    if not isinstance(ev, dict) or not (ev.get("source_client") or ev.get("source_ad_id") or ev.get("offer")
                                         or ev.get("quote") or ev.get("diffs") or ev.get("concept")):
        return reason
    return compose_entry(t.get("action") or "", [ev], reason).get("final_text") or reason


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def _cmps_from_reason(reason: str) -> list[str]:
    first = (reason or "").split(chr(10))[0]
    forms = ("against your", "against this client's", "against this ad's", "against these ads'")
    if ": " not in first or not any(f in first for f in forms):
        return []
    tail = first.split(": ", 1)[1].rstrip(".").strip()
    parts = []
    for chunk in tail.split(", "):
        for p in chunk.split(" and "):
            if any(f in p for f in forms):
                for f in forms:
                    p = p.replace(f, "against these ads'")
                parts.append(p.strip())
    return [p for p in parts if p]


def _most_common(values: list) -> str:
    vals = [str(v).strip() for v in values if v and str(v).strip()]
    if not vals:
        return ""
    counts: dict[str, int] = {}
    for v in vals:
        counts[v] = counts.get(v, 0) + 1
    return max(vals, key=lambda v: (counts[v], -vals.index(v)))


def offer_sources_missing(rows: list[dict]) -> list[str]:
    out: list[str] = []
    for r in rows:
        for t in tips_of(r):
            ev = t.get("evidence")
            if t.get("action") == "try_concept" and isinstance(ev, dict) and ev.get("source_ad_id") \
                    and not (ev.get("offer_text") or ev.get("offer_copy")):
                sid = str(ev["source_ad_id"])
                if sid not in out:
                    out.append(sid)
    return out


def _offer_detail(ev: dict, offer_details: Optional[dict]) -> dict:
    """The offer words for one piece of evidence: its own when the sweep wrote them, else
    from the winner's row when the page could fetch it, else nothing."""
    if ev.get("offer_text") or ev.get("offer_copy"):
        return ev
    row = (offer_details or {}).get(str(ev.get("source_ad_id") or ""))
    if not row:
        return {}
    from app.engine.recommend import offer_lines
    return offer_lines(ev.get("offer"), row.get("body"), row.get("title"), row.get("creative_offer"))


def _basis_ev(kind: str, evs: list[dict], ev0: dict) -> dict:
    if kind == "try_concept":
        key = _most_common([ev.get("offer") for ev in evs]) or ev0.get("offer")
        return next((ev for ev in evs if key and ev.get("offer") == key), ev0)
    if kind == "transfer_element":
        q = _most_common([ev.get("quote") for ev in evs])
        return next((ev for ev in evs if q and ev.get("quote") == q), ev0)
    return ev0


def compose_entry(kind: str, evs: list[dict], fallback: str, offer_details: Optional[dict] = None) -> dict:

    ev0 = evs[0] if evs else {}
    names_all = []
    for ev in evs:
        n = ev.get("source_ad_name") or ev.get("source_ad_id")
        if n and n not in names_all:
            names_all.append(n)
    def compare_lines(listed: list) -> list[str]:
        by_metric: dict[str, dict] = {}
        for ev in evs:
            m = ev.get("metric")
            if m and ev.get("their_value") is not None and ev.get("our_value") is not None:
                d = by_metric.setdefault(m, {"theirs": {}, "all": [], "ours": []})
                n = ev.get("source_ad_name") or ev.get("source_ad_id")
                if n and n not in d["theirs"]:
                    d["theirs"][n] = ev["their_value"]
                d["all"].append(ev["their_value"]); d["ours"].append(ev["our_value"])
        out = []
        for m, _gain in _metric_gains(evs):
            d = by_metric[m]
            shown = [d["theirs"][n] for n in listed if n in d["theirs"]] or list(d["theirs"].values()) or d["all"]
            theirs = _fmt_metric(m, _best(m, [float(v) for v in shown]))
            out.append(f"{theirs}{_metric_name(m)} against these ads' {_span(d['ours'], m, unit=False)}")
        return out
    cmps = compare_lines(names_all[:3]) or _cmps_from_reason(fallback)
    src = ev0.get("source_client") or "another client"
    same = bool(ev0.get("same_account"))
    names, refs = [], []
    for ev in evs:
        n = ev.get("source_ad_name") or ev.get("source_ad_id")
        if n and n not in names:
            names.append(n)
            refs.append({"ad": n, "id": ev.get("source_ad_id"), "campaign": ev.get("source_campaign") or "",
                         "account_id": ev.get("source_account_id") or ""})
    advice_all = [str(ev.get("apply") or "").strip() for ev in evs if str(ev.get("apply") or "").strip()]
    advice: list[str] = []
    for ap in advice_all:
        if ap not in advice:
            advice.append(ap)
    out = {"ref_ads": names[:3], "ref_ad": names[0] if names else "", "ref_client": src,
           "refs": refs[:3], "same_account": same, "what_header": WHAT_HEADER.get(kind, "What differs"),
           "what": [], "why": _cap(_join(cmps)) + ("." if cmps else ""),
           "why_lines": list(cmps), "advice": advice}
    if not cmps and not (ev0.get("offer") or ev0.get("quote") or ev0.get("diffs") or ev0.get("concept")):
        # a row from before the evidence was stored: its own sentence is all there is
        out["what"] = []
        out["final"] = [{"t": fallback}] if fallback else []
        out["final_text"] = fallback or ""
        out["reason"] = fallback
        return out
    lines: list[str] = []
    if kind == "try_concept":
        offer_key = _most_common([ev.get("offer") for ev in evs]) or ev0.get("offer")
        texts: list[str] = []
        heads: list[str] = []
        copies: list[str] = []
        for ev in evs:
            if ev.get("offer") != offer_key:
                continue
            d = _offer_detail(ev, offer_details)
            if d.get("offer_text") and d["offer_text"] not in texts:
                texts.append(d["offer_text"])
            if d.get("offer_headline") and d["offer_headline"] not in heads:
                heads.append(d["offer_headline"])
            for c in d.get("offer_copy") or []:
                if c not in copies:
                    copies.append(c)
        bullets = ([f"In the creative: '{t}'" for t in texts[:3]] + [f"Headline: '{h}'" for h in heads[:2]]
                   + [f"In the copy: '{c}'" for c in copies[:3]])
        cat = _cap(_words(offer_key))
        out["final"] = [{"t": f"Create an ad with {_article(cat)} {cat} offer for this client" if cat
                         else "Create an ad with the winning offer for this client"}]
        out["what"] = [{"h": DETAIL_HEADER[kind]}, {"sp": True}, {"h": "Winning offer:"}, {"t": cat}]
        if bullets:
            out["what"] += [{"sp": True}, {"b": bullets}]
        lines = [f"This account is missing an ad that runs a '{_words(offer_key)}' offer.",
                 f"It is working for {src}: {_join(cmps)}."]
        lines += [f"Their offer: '{t}'" for t in (texts[:2] or copies[:1] or heads[:1])]
        lines += ["Worth testing one.", _referenced(evs)]
    elif kind == "transfer_element":
        quote = _most_common([ev.get("quote") for ev in evs])
        # the advice that came with that quote, else the most common advice
        with_quote = [str(ev.get("apply") or "").strip() for ev in evs if ev.get("quote") == quote and str(ev.get("apply") or "").strip()]
        one_advice = _most_common(with_quote) or _most_common(advice_all)
        if one_advice:
            out["final"] = [{"t": one_advice}]
        else:
            out["final"] = [{"t": f"Take the structure of their idea: '{quote}'" if quote
                             else "Take the structure of their idea."}]
        out["what"] = [{"h": DETAIL_HEADER[kind]}] + ([{"t": f"'{quote}'"}] if quote else []) \
            + [{"t": "Borrow the structure, not the ad."}]
        out["advice"] = [one_advice] if one_advice else []
        lines = [f"{src} ({ev0.get('source_vertical') or 'another trade'}) is winning with a different "
                 f"{_words(ev0.get('element'))}: {_join(cmps)}.", f"Their words: '{quote}'"]
        if one_advice:
            lines.append(one_advice)
        lines += ["Borrow the structure, not the ad.", _referenced(evs)]
    elif kind == "copy_variant":
        where = "in this account" if same else f"for {src}"
        values: dict[str, list] = {}
        for ev in evs:
            for d in ev.get("diffs") or []:
                if d.get("label") in NOT_A_SETTING:
                    continue
                if d.get("label") and d.get("theirs") and d["theirs"] not in values.setdefault(d["label"], []):
                    values[d["label"]].append(d["theirs"])
        lines = [f"The same creative runs {where} with better results: {_join(cmps)}."]
        if values:
            bullets = []
            for label, vals in values.items():
                if label == "the lead form":
                    bullets.append("the lead form: theirs is a different form")
                else:
                    bullets.append(f"{label}: theirs " + " / ".join(_show(label, v) for v in vals[:2]))
            stored = next((ev.get("test_vars") for ev in evs if ev.get("test_vars")), None)
            test = [l for l in (stored or []) if l in values] or _variables_to_test(list(values), evs)
            how = f"{_join(test)} one at a time" if len(test) > 1 else test[0]
            out["final"] = [{"t": f"Keep the same creative but run different A/B tests by changing {how}, "
                                  "based on the reference ad"}]
            out["what"] = [{"h": DETAIL_HEADER[kind]}, {"b": bullets}]
            lines += [f"What differs: {_join(list(values))}."] + [f"{BUL} {x}" for x in bullets]
        else:
            out["final"] = [{"t": "Keep the same creative; nothing we can see differs between the two ads, "
                                  "so test the targeting or the timing."}]
            out["what"] = []
            lines.append("Nothing we can see differs, so the gap is in the targeting or the timing.")
        lines.append(_referenced(evs))
    elif kind == "creative_approach":
        labels: list[str] = []
        for ev in evs:
            for d in ev.get("diffs") or []:
                if d.get("label") and d["label"] not in labels:
                    labels.append(d["label"])
        groups: dict = {}
        for ev in evs:
            theirs = {d["label"]: d["theirs"] for d in ev.get("diffs") or [] if d.get("theirs")}
            k = (str(ev.get("concept") or ""), theirs.get("the hook", ""))
            g = groups.setdefault(k, {"concept": ev.get("concept"), "theirs": {}, "evs": []})
            for l in labels:
                if l in theirs and l not in g["theirs"]:
                    g["theirs"][l] = theirs[l]
            g["evs"].append(ev)
        blocks = list(groups.values())[:3]
        what: list = [{"h": DETAIL_HEADER[kind]}]
        final: list = []
        likelies: list[tuple] = []
        for i, g in enumerate(blocks):
            what.append({"sp": True})
            what.append({"h": f"Creative: '{str(g['concept'])[:140]}':" if g["concept"] else "Creative:"})
            what.append({"sp": True})
            what.append({"b": [f"{l}: '{g['theirs'][l]}'" for l in labels if l in g["theirs"]]})
            lk = next((ev for ev in g["evs"] if ev.get("likely_because")), None)
            if lk:
                likelies.append((lk["likely_because"], lk.get("likely_evidence")))
            if i == 0:
                if lk:
                    hyp = str(lk["likely_because"]).strip()
                    if hyp and hyp[-1] not in ".!?":
                        hyp += "."
                    final = [{"t": "Copy the most likely reason why this ad's creative approach is working, which is "
                                   + _lower_first(hyp)}]
                    if lk.get("likely_evidence"):
                        final.append({"t": f"Evidence: {lk['likely_evidence']}"})
                else:
                    final = [{"t": _approach_fallback(g["theirs"])}]
            elif lk:
                what.append({"sp": True})
                what.append({"t": lk["likely_because"]})
                if lk.get("likely_evidence"):
                    what.append({"t": f"Evidence: {lk['likely_evidence']}"})
        if any(ev.get("dynamic") for ev in evs):
            what.append({"sp": True})
            what.append({"t": ADVANTAGE_NOTE})
        out["what"] = what
        out["final"] = final
        firsts = [g["evs"][0] for g in blocks]
        rnames, rrefs = [], []
        for ev in firsts:
            n = ev.get("source_ad_name") or ev.get("source_ad_id")
            if n and n not in rnames:
                rnames.append(n)
                rrefs.append({"ad": n, "id": ev.get("source_ad_id"), "campaign": ev.get("source_campaign") or "",
                              "account_id": ev.get("source_account_id") or ""})
        out["ref_ads"], out["ref_ad"], out["refs"] = rnames, "; ".join(rnames), rrefs[:3]
        cmps = compare_lines(rnames[:3]) or cmps
        out["why_lines"], out["why"] = list(cmps), _cap(_join(cmps)) + ("." if cmps else "")
        lines = [f"{src} wins with a different creative approach: {_join(cmps)}.",
                 f"What differs: {_join(labels)}."]
        for g in blocks:
            lines.append(f"Their creative '{str(g['concept'])[:140]}':" if g["concept"] else "Their creative:")
            lines += [f"{BUL} {l}: '{g['theirs'][l]}'" for l in labels if l in g["theirs"]]
        for sentence, evidence in likelies:
            lines.append(sentence)
            if evidence:
                lines.append(f"Evidence: {evidence}")
        if any(ev.get("dynamic") for ev in evs):
            lines.append(ADVANTAGE_NOTE)
        lines.append(_referenced(firsts, limit=len(firsts)))
    else:
        out["what"] = []
        out["final"] = [{"t": fallback}] if fallback else []
        out["final_text"] = fallback or ""
        out["reason"] = fallback
        return out
    out["reason"] = chr(10).join(l for l in lines if l)
    basis = _basis_ev(kind, evs, ev0)
    n = basis.get("source_ad_name") or basis.get("source_ad_id")
    if n:
        out["ref_ads"], out["ref_ad"] = [n], n
        out["refs"] = [{"ad": n, "id": basis.get("source_ad_id"), "campaign": basis.get("source_campaign") or "",
                        "account_id": basis.get("source_account_id") or ""}]
    out["final_text"] = chr(10).join(b["t"] for b in out.get("final") or [] if b.get("t"))
    out["since"] = _since_text(min((ev.get("since") for ev in evs if ev.get("since")), default=None))
    out["exact"] = next((ev.get("exact_edit") for ev in evs if ev.get("exact_edit")), "")
    return out


def suggestion_history(rows: list[dict], current: Iterable[str] = ()) -> list[dict]:
    now_ids = set(current)
    out = []
    for r in rows:
        ev = r.get("evidence")
        if isinstance(ev, str):
            try:
                ev = json.loads(ev)
            except ValueError:
                ev = {}
        ev = ev if isinstance(ev, dict) else {}
        kind = r.get("kind") or ""
        tip = {"action": kind, "evidence": ev, "reason": ""}
        out.append({"kind": kind, "label": label(kind), "identity": r.get("identity"),
                    "ref_ad": ev.get("source_ad_name") or r.get("source_ad_id") or "",
                    "ref_client": ev.get("source_client") or "", "ref_campaign": ev.get("source_campaign") or "",
                    "final_text": _tip_final_text(tip), "exact": ev.get("exact_edit") or "",
                    "first_at": r.get("first_at"), "last_at": r.get("last_at"),
                    "current": r.get("identity") in now_ids})
    return out


def attach_suggestion_status(tips: list[dict], client_key, items: dict) -> None:
    for g in tips:
        for e in g.get("entries") or []:
            e["sstatus"] = items.get(f"{client_key}|{e.get('identity')}") if items else None


def with_suggestion_status(rows: list[dict], items: dict) -> None:
    """The board rows' tips with their status - NEW tip dicts, never the cached ones."""
    if not items:
        return
    for r in rows:
        if r.get("tips"):
            r["tips"] = [{**t, "sstatus": items.get(f"{r.get('client_key')}|{t.get('identity')}")} for t in r["tips"]]


def fill_campaigns(tips: list[dict], found: dict) -> None:
    """Give every referenced ad its campaign and its account (for the Meta link) from the
    stored rows when the evidence has none. `found`: ad id -> {"campaign", "account_id"}
    (a bare string is taken as the campaign, for older callers)."""
    for g in tips:
        for e in g["entries"]:
            for r in e.get("refs") or []:
                hit = found.get(str(r.get("id") or ""))
                if not hit:
                    continue
                if isinstance(hit, str):
                    hit = {"campaign": hit}
                if not r.get("campaign") and hit.get("campaign"):
                    r["campaign"] = hit["campaign"]
                if not r.get("account_id") and hit.get("account_id"):
                    r["account_id"] = hit["account_id"]


def referenced_ids(tips: list[dict]) -> list[str]:
    """Every referenced ad id whose campaign the evidence does not carry."""
    out: list[str] = []
    for g in tips:
        for e in g["entries"]:
            for r in e.get("refs") or []:
                if (not r.get("campaign") or not r.get("account_id")) and r.get("id") and str(r["id"]) not in out:
                    out.append(str(r["id"]))
    return out


def _compose(kind: str, evs: list[dict], fallback: str) -> str:
    """The merged tip as one multi-line sentence (the board's client-row hover)."""
    return compose_entry(kind, evs, fallback)["reason"]


def client_tips(rows: list[dict], window_days: int = 7, offer_details: Optional[dict] = None) -> list[dict]:
    """Every distinct tip across one client's ads, grouped by kind, for the client page.

    Reads every ranked tip on every ad (`tips_of`), not only the top one. One entry per
    tip identity (kind, source client, offer or element and quote - never the metric). Ads citing the same tip on different metrics fold into one
    entry whose sentence appends each comparison; the distinct pieces of advice the model
    gave for a transfer tip are listed under it. Rows from a sweep before the evidence was
    stored fall back to their own sentence. Groups follow TIP_ORDER; within a group the tip
    that applies to the most ads comes first.
    """
    groups: dict[str, dict[str, dict]] = {k: {} for k in TIP_ORDER}
    for r in rows:
        name = r.get("ad_name") or str(r.get("ad_id"))
        for t in tips_of(r):
            a = t.get("action")
            if a not in groups:
                continue
            ev = t.get("evidence")
            key = (tip_identity(a, t.get("key"), ev) if (isinstance(ev, dict) and (ev.get("source_client") or ev.get("source_ad_id"))) or t.get("key")
                   else f"{a}|{t.get('source') or ''}|{(t.get('reason') or '')[:160]}")
            e = groups[a].setdefault(key, {"reason": t.get("reason") or "", "evs": [],
                                           "advice": [], "source": t.get("source"), "ads": [],
                                           "identity": key})
            if isinstance(ev, dict):
                e["evs"].append(ev)
                apply = str(ev.get("apply") or "").strip()
                if apply and apply not in e["advice"]:
                    e["advice"].append(apply)
            if name not in e["ads"]:
                e["ads"].append(name)
    out = []
    for k in TIP_ORDER:
        entries = []
        for e in groups[k].values():
            parts = compose_entry(k, e["evs"], e["reason"], offer_details) if e["evs"] else compose_entry(k, [], e["reason"])
            if not e["evs"]:
                parts["ref_ad"] = parts["ref_ad"] or str(e.get("source") or "")
            e.update({kk: v for kk, v in parts.items() if kk != "advice" or v})
            entries.append(e)
        entries.sort(key=lambda e: (-len(e["ads"]), e["reason"]))
        if entries:
            out.append({"key": k, "label": label(k), "title": TIP_HEADERS[k],
                        "what_header": WHAT_HEADER[k], "entries": entries})
    return out


def _csv(header: list[str], lines: list[list]) -> str:
    import csv
    import io as _io
    buf = _io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    for line in lines:
        w.writerow(["" if v is None else v for v in line])
    return buf.getvalue()


def ads_csv(rows: list[dict]) -> str:
    header = ["Ad ID", "Ad", "Client", "Campaign", "Ads manager", "Verdict", "Reason", "Status",
              "Top suggestion", "Exact edit", "Since", "Spend", "Leads", "CPL", "CPM", "Account CPM",
              "CTR %", "Account CTR %", "Opt-in %", "Account opt-in %", "Frequency", "All-clicks CTR %",
              "LP views % of clicks", "North Star CPM", "North Star CTR %", "Platform link"]
    lines = []
    for r in rows:
        tips = r.get("tips") or []
        top = tips[0] if tips else {}
        ev = (tips_of(r)[0].get("evidence") or {}) if tips_of(r) else {}
        ns = (r.get("ns") or {})
        lines.append([r.get("ad_id"), r.get("ad_name"), r.get("client"), r.get("campaign_name"), r.get("ads_manager"),
                      r.get("label"), r.get("reason"), r.get("status_note"),
                      top.get("final_text"), ev.get("exact_edit"), top.get("since"),
                      r.get("spend"), r.get("leads"), r.get("cpl"), r.get("cpm"), r.get("acct_cpm"),
                      r.get("ctr"), r.get("acct_ctr"), r.get("opt_in"), r.get("acct_optin"), r.get("frequency"),
                      r.get("ctr_all"), r.get("lpv"), ns.get("cpm"), ns.get("ctr"),
                      platform_link(r)])
    return _csv(header, lines)


def platform_link(r: dict) -> Optional[str]:
    if (r.get("platform") or "meta") == "google_ads":
        from app.platforms.google_ads import ads_url
        return ads_url(r.get("account_id"), r.get("campaign_id"), r.get("adset_id"))
    if r.get("platform") == "tiktok":
        from app.platforms.tiktok import ads_url as tiktok_url
        return tiktok_url(r.get("account_id"))
    from app.platforms.meta import ads_manager_url
    return ads_manager_url(r.get("account_id"), r.get("ad_id"))


def clients_csv(rows: list[dict], live: bool, platform_name: str = "Meta") -> str:
    header = ["Client", "Service", "Client success", "Ads manager", "Region", f"{platform_name} spend", "Board spend",
              f"{platform_name} CPL", "Board CPL", "CPM", "Click-through %", "Opt-in %", "Impressions", "Leads",
              "To act on", "Priority", f"{platform_name} status"]
    lines = [[r.get("client"), r.get("platform"), r.get("csm"), r.get("ads_manager"), r.get("region"),
              r.get("live_spend") if live else None, r.get("spend"), r.get("live_cpl") if live else None, r.get("cpl"),
              r.get("live_cpm") if live else None, r.get("live_ctr") if live else None, r.get("live_opt_in") if live else None,
              r.get("live_impressions") if live else None, r.get("live_leads") if live else None,
              r.get("live_needs_action") if live else None, r.get("priority"), r.get("live_status") if live else None]
             for r in rows]
    return _csv(header, lines)


def suggestions_csv(groups: list[dict]) -> str:
    """A client's suggestions, one row per entry, as the client page shows them."""
    from app.platforms.meta import ads_manager_url
    header = ["Kind", "Final Suggestion", "Exact edit", "Since", "Reference ad", "Reference client", "Reference campaign",
              "Meta link", "Why", "Applies to (ads)", "Ads"]
    lines = []
    for g in groups:
        for e in g.get("entries") or []:
            refs = e.get("refs") or []
            ref = refs[0] if refs else {}
            lines.append([g.get("title"), e.get("final_text"), e.get("exact"), e.get("since"),
                          "; ".join(str(x.get("ad")) for x in refs), e.get("ref_client"), ref.get("campaign"),
                          ads_manager_url(ref.get("account_id"), ref.get("id")) if ref else None,
                          " | ".join(e.get("why_lines") or []), len(e.get("ads") or []), "; ".join(e.get("ads") or [])])
    return _csv(header, lines)


def sort_rows(rows: list[dict], key: Optional[str],
              direction: Optional[str]) -> tuple[list[dict], str, str]:
    """Sort, with unknown values last in BOTH directions.

    Ascending by cost per lead otherwise leads with every ad that has no cost per
    lead - which reads as "cheapest" and is the exact opposite of true.
    """
    if key not in SORTS:
        key, direction = "urgency", None
    field, default = SORTS[key]
    direction = direction if direction in ("asc", "desc") else default

    def missing(r):
        v = r.get(field)
        return v is None or (isinstance(v, str) and not v.strip())

    known = [r for r in rows if not missing(r)]
    unknown = [r for r in rows if missing(r)]

    def sort_key(r):
        v = r.get(field)
        return v.strip().lower() if isinstance(v, str) else float(v)

    if key == "urgency":
        freq: dict = {}
        for r in known:
            freq[r.get("action")] = freq.get(r.get("action"), 0) + 1
        known.sort(key=lambda r: (freq.get(r.get("action"), 0), r.get("rank", 99),
                                  1 if r.get("status_key") in CLOSED_STATUSES else 0,
                                  -float(r.get("spend") or 0)),
                   reverse=(direction == "desc"))
    else:
        known.sort(key=sort_key, reverse=(direction == "desc"))
    unknown.sort(key=lambda r: (r.get("client") or "").lower())
    return known + unknown, key, direction


CAMPAIGN_SORTS: dict[str, tuple[str, str]] = {
    "spend":  ("spend", "desc"),
    "cpl":    ("cpl", "desc"),
    "todo":   ("needs_action", "desc"),
    "ads":    ("count", "desc"),
    "name":   ("name", "asc"),
}

#: Kept beside the keys, not in the template. The template used to carry its own
#: label dict, so adding a sort key here and forgetting it there raised KeyError
#: mid-render - and the two lists have to agree in three places now: the desktop
#: order-by links, the mobile select, and the header. One source.
CAMPAIGN_SORT_LABELS: dict[str, str] = {
    "spend": "Money at stake",
    "cpl":   "Cost per lead",
    "todo":  "To act on",
    "ads":   "Ads",
    "name":  "Name",
}


def sort_campaigns(groups: list[dict], key, direction) -> tuple[list[dict], str, str]:
    """Order campaigns. Unknown cost per lead sorts LAST, never first."""
    if key not in CAMPAIGN_SORTS:
        key, direction = "spend", None
    field, default = CAMPAIGN_SORTS[key]
    direction = direction if direction in ("asc", "desc") else default
    known = [g for g in groups if g.get(field) is not None]
    unknown = [g for g in groups if g.get(field) is None]
    known.sort(key=lambda g: (g[field].lower() if isinstance(g[field], str) else g[field]),
               reverse=(direction == "desc"))
    unknown.sort(key=lambda g: -(g.get("spend") or 0))
    return known + unknown, key, direction


def _median(vals: list) -> Optional[float]:
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2


def by_client(rows: Iterable[dict]) -> dict[str, dict]:
    """Every ad grouped under its client, keyed by lowercased client name.

    The client-level figures here are deliberately of TWO kinds, and the board labels
    which is which under each number:

    Callers pass the UNFILTERED ad set: a client's totals describe the client, not
    whichever slice of their ads a bucket happens to be showing.
    """
    rows_list = list(rows)
    out: dict[str, dict] = {}
    for r in rows_list:
        key = (r.get("client") or "").strip().lower()
        if not key:
            continue
        g = out.setdefault(key, {"ads": [], "spend": 0.0, "leads": 0,
                                 "impressions": 0, "clicks": 0, "needs_action": 0})
        g["ads"].append(r)
        g["spend"] += float(r.get("spend") or 0)
        g["leads"] += int(r.get("leads") or 0)
        g["impressions"] += int(r.get("impressions") or 0)
        g["clicks"] += int(r.get("clicks") or 0)
        g["clicks"] += int(r.get("clicks") or 0)
        if r.get("action") in ACTIONABLE:
            g["needs_action"] += 1
    acct = account_medians(rows_list)
    found = book_index(rows_list)
    for g in out.values():
        g["count"] = len(g["ads"])
        g["cpl"] = (g["spend"] / g["leads"]) if g["leads"] else None
        g["tips"] = client_tips(g["ads"])
        fill_campaigns(g["tips"], found)
        g["tip_count"] = sum(len(grp["entries"]) for grp in g["tips"])
        a = acct.get(g["ads"][0].get("account_id")) if g["ads"] else None
        g["cpm_median"] = a["cpm"] if a else None
        g["ctr_median"] = a["ctr"] if a else None
        g["optin_median"] = a["opt_in"] if a else None
        g["ads"].sort(key=lambda r: (r.get("rank", 99), -float(r.get("spend") or 0)))
    return out


def account_medians(rows: Iterable[dict]) -> dict[str, dict]:
    """Median CPM, click-through and opt-in per AD ACCOUNT.

    These are the yardsticks the engine used. `app/engine/baselines.build_baseline`
    is keyed on the account id and takes the median across that account's ads, so
    anything the board shows as "the median" has to be grouped the same way or it is
    a different number wearing the same label.
    """
    buckets: dict[str, list[dict]] = {}
    for r in rows:
        aid = r.get("account_id")
        if aid:
            buckets.setdefault(aid, []).append(r)
    return {aid: {
        "cpm": _median([r.get("cpm") and float(r["cpm"]) for r in rs]),
        "ctr": _median([r.get("ctr") and float(r["ctr"]) for r in rs]),
        "opt_in": _median([r.get("opt_in") and float(r["opt_in"]) for r in rs]),
    } for aid, rs in buckets.items()}


def by_campaign(rows) -> list[dict]:
    """Group ads by campaign, worst cost-per-lead first."""
    rows = list(rows)
    groups: dict = {}
    for r in rows:
        key = r.get("campaign_id") or "__none__"
        g = groups.setdefault(key, {
            "id": r.get("campaign_id"),
            "name": r.get("campaign_name") or "No campaign recorded",
            "ads": [], "spend": 0.0, "leads": 0, "impressions": 0, "clicks": 0,
            "needs_action": 0, "client": r.get("client"),
            "account_id": r.get("account_id"),
        })
        g["ads"].append(r)
        g["spend"] += float(r.get("spend") or 0)
        g["leads"] += int(r.get("leads") or 0)
        g["impressions"] += int(r.get("impressions") or 0)
        if r.get("action") in ACTIONABLE:
            g["needs_action"] += 1
    # Same rule as everywhere else: the medians are the AD ACCOUNT's, because that is
    # what the engine judged each of these ads against.
    acct = account_medians(rows)
    out = []
    for g in groups.values():
        g["cpl"] = (g["spend"] / g["leads"]) if g["leads"] else None
        g["count"] = len(g["ads"])
        a = acct.get(g.get("account_id")) or {}
        g["cpm_median"], g["ctr_median"], g["optin_median"] = (
            a.get("cpm"), a.get("ctr"), a.get("opt_in"))
        # The campaign's OWN rates, blended from its summed counts - what this
        # campaign actually bought. Shown beside the account median it was judged
        # against, so the two are never mistaken for each other. ctr and opt_in are
        # scaled to match the already-scaled per-ad columns.
        g["cpm"] = (g["spend"] / g["impressions"] * 1000) if g["impressions"] else None
        g["ctr"] = (g["clicks"] / g["impressions"] * 100) if g["impressions"] else None
        g["opt_in"] = (g["leads"] / g["clicks"] * 100) if g["clicks"] else None
        g["ads"].sort(key=lambda r: (r.get("rank", 99), -float(r.get("spend") or 0)))
        out.append(g)
    # Worst cost per lead first; campaigns with no leads sort last, not first -
    # unknown is not the same as expensive.
    out.sort(key=lambda g: (g["cpl"] is None, -(g["cpl"] or 0)))
    return out


def totals(rows: list[dict]) -> dict:
    """Footer totals for a list of ads.

    Frequency is the exception: it is impressions over reach, we do not hold reach,
    and there is nothing to sum. The median is the honest summary, so it is labelled
    as one in the footer rather than presented as an average.
    """
    spend = sum(float(r["spend"] or 0) for r in rows)
    leads = sum(int(r["leads"] or 0) for r in rows)
    impressions = sum(int(r.get("impressions") or 0) for r in rows)
    clicks = sum(int(r.get("clicks") or 0) for r in rows)
    freqs = sorted(float(r["frequency"]) for r in rows if r.get("frequency"))
    return {
        "ads": len(rows),
        "spend": spend or None,
        "leads": leads or None,
        "cpl": (spend / leads) if leads else None,
        "clients": len({(r.get("client") or "").lower() for r in rows}),
        "impressions": impressions or None,
        "clicks": clicks or None,
        # decorate() has already scaled the per-row ctr/opt_in to percentages, so the
        # footer scales too or the column and its total are two orders apart.
        "cpm": (spend / impressions * 1000) if impressions else None,
        "ctr": (clicks / impressions * 100) if impressions else None,
        "opt_in": (leads / clicks * 100) if clicks else None,
        "freq": (freqs[len(freqs) // 2] if freqs else None),
    }
