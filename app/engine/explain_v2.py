"""actions       - numbered, imperative, specific to the reason code
    measurements  - one row per figure: value, what it was compared to, the result
    analysis      - the diagnosis sentence, then what was considered and rejected,
                    then what the engine cannot see

Pure: a function of the Evaluation, the ad and its context. It never raises into the
engine - diagnose_v2.evaluate catches and logs, and the verdict stands without it.
This module imports nothing from diagnose_v2 at module level (diagnose_v2 imports the
formatters below); the label map is read lazily.
"""
from __future__ import annotations

from typing import Optional

from app import config
from app.engine.models import Action


# --------------------------------------------------------------------------- #
# formatters, shared with diagnose_v2
# --------------------------------------------------------------------------- #

def money(v: Optional[float]) -> str:
    return "n/a" if v is None else f"${v:,.2f}"


def money0(v: Optional[float]) -> str:
    return "n/a" if v is None else f"${v:,.0f}"


def pct(v: Optional[float], digits: int = 2) -> str:
    return "n/a" if v is None else f"{v * 100:.{digits}f}%"


def ratio_text(value: float, base: float) -> str:
    diff = (value - base) / base
    if round(abs(diff) * 100) == 0:
        return "level with"
    return f"{abs(diff):.0%} {'above' if diff > 0 else 'below'}"


def _label(action_value: Optional[str]) -> str:
    from app.engine.diagnose_v2 import LABEL
    try:
        return LABEL.get(Action(action_value), action_value or "")
    except ValueError:
        return action_value or ""


def _peer_text(peer: dict) -> str:
    if not peer or peer.get("median") in (None, 0):
        return ""
    where = "comparable-peer median" if peer.get("tier") == 1 else "account median"
    return f"{where} {{v}} (n={peer.get('n', 0)})"


# --------------------------------------------------------------------------- #
# 1. actions to be taken
# --------------------------------------------------------------------------- #

ACTIONS: dict[str, list[str]] = {
    # --- volume route -----------------------------------------------------------
    "under_delivery": [
        "Confirm the ad set's schedule covers the full day and week.",
        "Check the audience size estimate; if it reads as narrow, broaden it or remove overlapping exclusions.",
        "Check the bid strategy and any bid or cost cap against the current CPM ({cpm}).",
        "Check delivery restrictions: placements, age, location, learning limited.",
        "Do not add budget - the current budget is not being spent ({util_note}).",
    ],
    "pacing_unmeasured": [
        "Open the ad set or campaign in Ads Manager and read spend to date against the budget and end date.",
        "If pacing is behind: run the under-spending checks (schedule, audience size, bids, restrictions).",
        "If pacing is on track: this ad is fine; the lead shortfall is account-level.",
        "If no budget was recorded here: check whether the budget sits on the campaign (CBO) and note it.",
    ],
    "scale_candidate": [
        "Raise the ad set budget by 10% within approved limits.",
        "Log the change.",
        "Do not touch creative or audience at the same time.",
        "Re-evaluate after the {cooldown_h}h cooldown.",
    ],
    "scale_pending": [
        "No change today.",
        "Re-check at the next evaluation for: {blockers}.",
        "If confirmed, follow Scale: a 10% budget step, logged, then re-evaluate after the cooldown.",
    ],
    "budget_bound_no_headroom": [
        "No change on this ad: it is on target and spending its budget.",
        "The client's lead shortfall ({client_leads} of {expected_leads} expected) needs more or other ads, not more budget here.",
    ],
    "volume_short_not_budget_bound": [
        "No change on this ad.",
        "The client's lead shortfall ({client_leads} of {expected_leads} expected) needs more or other ads.",
    ],
    "scale_needs_target": [
        "Enter the agreed cost-per-lead target for this client on the Targets page.",
        "Once entered, this ad is re-judged for a budget step on the next sweep.",
    ],
    "budget_bound_no_cpl": [
        "Enter the agreed cost-per-lead target for this client on the Targets page.",
        "Until then the engine cannot say whether a budget step is warranted.",
    ],
    # --- gates -----------------------------------------------------------------
    "no_targets": [
        "Enter the agreed cost-per-lead target and the lead target per period on the Targets page.",
        "Until then the engine compares only against the board's 7-day CPL, if any, and will not cut or scale.",
    ],
    "contradictory_data": [
        "Open Ads Manager and compare spend and impressions for the window.",
        "If the figures agree there, the sweep's fetch is wrong - report it.",
        "If they disagree, note the account and date; do not act on either figure.",
    ],
    "no_impressions_active": [
        "Check the ad's and ad set's status: paused, rejected, in review, learning limited.",
        "Check the schedule and end date.",
        "Check the ad set budget is above zero and the payment method is valid.",
    ],
    "schedule_ended": [
        "No action on the ad: its ad set's schedule ended on {ended_on}, so it cannot deliver.",
        "Archive the ad set when tidying the account, so it stops listing as active.",
    ],
    "leads_stopped_account_wide": [
        "Check the account's lead measurement before anything else: the pixel or Conversions API events in "
        "Events Manager, the lead form's status, and the ad set's conversion event.",
        "Compare Meta's lead count with the CRM for the same days.",
        "Mark this item Done (or Rejected) once the measurement is checked: the guard then stands down for the "
        "account and the ordinary verdicts follow. Left alone, it stands until the prior window no longer carries "
        "leads.",
    ],
    "no_delivery_yet": ["No action: delivery is not yet expected at {age_h}h old."],
    "too_young": ["No action until the ad is {min_age_h}h old; day-one figures are noise."],
    "change_cooldown": ["No action for {cooldown_h}h after the recorded change; the ad is re-learning."],
    "insufficient_sample": ["No action. The next evaluation needs: {need}."],
    "nothing_to_judge": ["No action: nothing has been spent and there are no leads."],
    "engine_error": ["Report the ad id ({ad_id}); the sweep log names the failure."],
    # --- working -----------------------------------------------------------------
    "targets_met": ["No action. Both targets are met; leave the ad alone."],
    "targets_met_provisional": [
        "No action. Both targets are met so far; this counts as exempt at {lead_floor} leads ({leads} now).",
    ],
    "targets_met_provisional_target": [
        "No action on the ad. Both targets are met against the board's provisional figure.",
        "Enter the agreed cost-per-lead target on the Targets page, so the ad can count as exempt.",
    ],
    "cpl_met_volume_unknown": ["No action. Cost per lead is on target; volume was not judged."],
    "volume_met_no_cpl": ["No action. The client's lead volume is met; cost per lead was not judged (no target)."],
    # --- cut / fatigue -----------------------------------------------------------
    "zero_leads_after_loss_exposure": [
        "Pause the ad.",
        "Log the pause against the diagnosis kept below.",
        "If the diagnosis names a destination problem, keep that item open for the other ads on the same page.",
    ],
    "persistent_unacceptable_cpl": [
        "Pause the ad.",
        "Log the pause against the diagnosis kept below.",
        "If the diagnosis names a destination problem, keep that item open for the other ads on the same page.",
    ],
    "test_budget_exhausted": [
        "Pause the ad: the test budget ({test_budget}, {test_budget_x}x the target) is spent at over 1.5x the target "
        "per lead.",
        "Log the pause against the diagnosis kept below; this is a spending limit, not a proof the ad cannot work.",
    ],
    "allocation": [
        "Compare cost per lead across the ads sharing the {scope}'s budget: this ad at {cpl_ad}, the {scope} as a "
        "whole at {owner_cpl}.",
        "Move budget to this ad: isolate it in its own {scope}, or pause the weaker ads sharing the budget.",
        "Do not raise the {scope}'s budget as it stands; re-evaluate after the cooldown.",
    ],
    "fatigue_pattern": [
        "Brief a new asset in the same concept family - the concept worked; the asset is worn.",
        "Launch it as a new ad in the same ad set.",
        "Leave the old ad running until the new one clears the {min_age_h}h / {imp_floor} impression floor.",
    ],
    # --- click -------------------------------------------------------------------
    "low_interaction": [
        "Test a new visual and headline; keep the offer and copy.",
        "Launch as a variant, not an edit.",
    ],
    "weak_link_click": [
        "Test the offer statement and the call to action; keep the visual.",
        "Launch as a variant, not an edit.",
    ],
    "low_ctr_no_allclick": [
        "Test one creative variation.",
        "Note that the all-click comparison was unavailable, so it is not known whether people stop or merely do not click.",
    ],
    # --- cost --------------------------------------------------------------------
    "expensive_impressions": [
        "Open the placement breakdown for this ad set; look for low-quality placements taking spend.",
        "Compare frequency to the prior window ({freq_change}).",
        "Check audience overlap with sibling ad sets.",
        "If placements or frequency explain it: restrict placements or refresh the audience.",
        "Leave the creative alone - it is clicked and converts.",
    ],
    "own_cost_rise": [
        "Open the placement breakdown for this ad set; look for low-quality placements taking spend.",
        "Compare frequency to the prior window ({freq_change}); CPM rose {cpm_prior} -> {cpm}.",
        "Check audience overlap with sibling ad sets.",
        "If placements or frequency explain it: restrict placements or refresh the audience.",
        "Leave the creative alone - it is clicked and converts.",
    ],
    "shared_cost": [
        "Compare account CPM to the prior window and to the same weeks last year.",
        "Check for a placement-mix shift across the account.",
        "Check the auction overview for competition changes.",
        "Treat this ad as not the cause; do not change it on this basis.",
    ],
    "budget_then_cost": [
        "Step the budget back to the pre-increase level, or hold it.",
        "Re-evaluate after {cooldown_h}h.",
        "If CPM falls back: increase in smaller steps.",
    ],
    # --- economics ---------------------------------------------------------------
    "economics": [
        "Compute the affordable click cost: target CPL {target} x conversion rate {conversion} = {affordable_cpc}.",
        "Compare to this ad's actual cost per link click ({cpc}).",
        "Raise with the client: the target, the offer, or both.",
        "Never relax the target in the system without agreement.",
    ],
    "economics_neutral": [
        "Compute the affordable click cost: target CPL {target} x conversion rate {conversion} = {affordable_cpc}.",
        "Compare to this ad's actual cost per link click ({cpc}).",
        "Raise with the client: the target, the offer, or both.",
        "Never relax the target in the system without agreement.",
    ],
    # --- destination -------------------------------------------------------------
    "arrival_loss": [
        "Load the landing page on mobile over a cellular connection; time it.",
        "Check redirects and the URL in the ad.",
        "Check the Meta pixel PageView fires.",
        "Compare the landing-page view rate ({lpv}) to the other ads on the same URL.",
    ],
    "poor_conversion": [
        "Check the ad's promise against the page or form.",
        "Check the form or page on mobile.",
        "Check the offer matches.",
        "If other ads on the same destination also convert poorly ({shared_destination}), fix the destination once.",
    ],
    # --- watch -------------------------------------------------------------------
    "expensive_clicked_pending": ["No action. The next evaluation needs: {need_conversion}."],
    "cheap_clicked_pending": ["No action. The next evaluation needs: {need_conversion}."],
    "cheap_clicked_no_baseline": [
        "No action on the ad.",
        "Compare the conversion rate ({conversion}) by hand against the account before pointing at the page; the engine has no baseline.",
    ],
    "no_peer_comparison": ["No action. Fewer than 3 account ads have {imp_floor} impressions; nothing to compare against yet."],
    "watch_neutral": ["No action. Not enough separated evidence yet to name a cause."],
}

#: Fallbacks by VERDICT, for secondaries and any reason code not listed above. A separate
#: table: several verdict values are also reason codes ("expensive_impressions",
#: "under_delivery", "scale_pending"), and one dict let the short fallback overwrite the
#: full checklist.
ACTIONS_BY_VERDICT: dict[str, list[str]] = {
    Action.CUT.value: ["Pause the ad.", "Log the pause against the diagnosis kept below."],
    Action.SCALE.value: ["Raise the ad set budget by 10% within approved limits.", "Re-evaluate after the cooldown."],
    Action.SCALE_PENDING.value: ["No change today; re-check at the next evaluation."],
    Action.KEEP.value: ["No action."],
    Action.WATCH.value: ["No action; wait for the next evaluation."],
    Action.HOLD.value: ["No action yet."],
    Action.NOT_EVALUATED.value: ["Report the ad id; the sweep log names the failure."],
    Action.CONFIGURE_TARGETS.value: ["Enter the client's targets on the Targets page."],
    Action.CHECK_TRACKING.value: ["Check Meta's figures and the lead measurement for this ad in Ads Manager and "
                                  "Events Manager; report a fetch mismatch."],
    Action.CHECK_DELIVERY.value: ["Check the ad's and ad set's status, schedule and budget."],
    Action.ENDED.value: ["No action; the ad set's schedule has ended. Archive it when tidying the account."],
    Action.UNDER_DELIVERY.value: ["Check schedule, audience size, bids and delivery restrictions before adding budget."],
    Action.CHECK_PACING.value: ["Check pacing by hand in Ads Manager."],
    Action.NEW_CREATIVE.value: ["Brief a new asset in the same concept family; launch as a new ad."],
    Action.IMPROVE_IMAGE_HEADLINE.value: ["Test a new visual and headline as a variant."],
    Action.IMPROVE_COPY_OFFER.value: ["Test the offer statement and call to action as a variant."],
    Action.TEST_CREATIVE.value: ["Test one creative variation."],
    Action.EXPENSIVE_IMPRESSIONS.value: ["Check this ad set's placements, frequency and audience overlap."],
    Action.COST_RISE_SHARED.value: ["Compare account CPM to the prior window; check placement mix and the auction; not this ad's cause."],
    Action.BUDGET_RAISED_COST.value: ["Step the budget back or hold it; re-evaluate after the cooldown."],
    Action.REVIEW_ALLOCATION.value: ["Compare cost per lead across the ads sharing the budget; move budget to the "
                                     "stronger ad rather than raising the scope's budget."],
    Action.INVESTIGATE_ECONOMICS.value: ["Compute the affordable click cost from the conversion rate; review target and offer with the client."],
    Action.CHECK_ARRIVAL.value: ["Load the landing page on mobile; check redirects, the URL and the pixel."],
    Action.INVESTIGATE_CONVERSION.value: ["Check the promise against the page or form, the offer, and mobile usability."],
    Action.INVESTIGATE_AUDIENCE.value: ["Check frequency and reach for the ad set; broaden or refresh the audience if both are climbing."],
}


class _Facts(dict):
    """format_map helper: a missing field reads as n/a rather than raising."""

    def __missing__(self, key):
        return "n/a"


def _facts(ev, ad, ctx) -> _Facts:
    e = ev.evidence or {}
    m = ad.metrics
    conv = e.get("conversion")
    target = e.get("target_cpl")
    cpc = (m.spend / m.clicks) if m.clicks else None
    affordable = (target * conv) if (target and conv) else None
    need_conv = (f"{e.get('entries', 0)} of {config.V2_ENTRY_FLOOR} {str(e.get('entry_basis', '')).replace('_', ' ')}"
                 if e.get("entries") is not None else "a conversion sample")
    shared = next((f for f in (ev.findings or []) if f.rule_id == "poor_conversion" and f.scope == "destination"), None)
    return _Facts({
        "ad_id": ad.id, "leads": m.leads, "cpm": money(m.cpm), "cpc": money(cpc),
        "cpm_prior": money((e.get("prior") or {}).get("cpm")),
        "freq_change": (f"{ad.prior_frequency:.1f} -> {ad.frequency:.1f}" if ad.prior_frequency and ad.frequency
                        else f"{ad.frequency:.1f} now; no prior window to compare" if ad.frequency
                        else "frequency not reported"),
        "util_note": e.get("utilization_note") or "n/a",
        "blockers": "; ".join(ev.blockers) if ev.blockers else "the listed blockers",
        "client_leads": e.get("client_leads"),
        "expected_leads": f"{e['expected_leads']:,.1f}" if e.get("expected_leads") is not None else "n/a",
        "age_h": f"{e.get('age_hours', 0):.0f}", "min_age_h": f"{config.V2_MIN_AGE_HOURS:.0f}",
        "cooldown_h": f"{config.V2_COOLDOWN_HOURS:.0f}", "imp_floor": f"{config.V2_IMPRESSION_FLOOR:,}",
        "lead_floor": config.V2_LEAD_FLOOR,
        "need": (ev.reason.split(": ", 1)[1].rstrip(".") if ev.reason_code == "insufficient_sample" and ": " in ev.reason
                 else "more data"),
        "need_conversion": need_conv,
        "target": money0(target), "conversion": pct(conv, 1) if conv is not None else "n/a",
        "affordable_cpc": money(affordable),
        "lpv": pct(e.get("lpv_rate"), 0) if e.get("lpv_rate") is not None else "n/a",
        "shared_destination": ("yes - see the analysis" if shared else "none found"),
        "ended_on": (ad.schedule_end().date().isoformat() if getattr(ad, "schedule_end", None) and ad.schedule_end()
                     else "n/a"),
        "test_budget": money0(config.V2_TEST_BUDGET_X * target) if target else "n/a",
        "test_budget_x": f"{config.V2_TEST_BUDGET_X:.0f}",
        "scope": (e.get("owner") or {}).get("scope") or "ad set",
        "owner_cpl": money((e.get("owner") or {}).get("cpl")),
        "cpl_ad": money((e.get("mature") or {}).get("cpl", m.cpl)),
    })


def actions_for(code: Optional[str], action_value: Optional[str], facts: _Facts) -> list[str]:
    steps = ACTIONS.get(code or "") or ACTIONS_BY_VERDICT.get(action_value or "") or ["No action."]
    return [s.format_map(facts) for s in steps]


# --------------------------------------------------------------------------- #
# 2. measurements
# --------------------------------------------------------------------------- #

def _row(label: str, value: str, compare: str = "", result: str = "", band: str = "", detail=None) -> dict:
    row = {"label": label, "value": value, "compare": compare, "result": result, "band": band}
    if detail:
        row["detail"] = detail
    return row


def _vs_peer(label: str, value: Optional[float], peer: dict, band: str, fmt, floor_note: str,
             ready: bool, wilson: bool = False,
             pool_note: str = "fewer than 3 account ads with the metric") -> dict:
    """One metric against its peer median: value, the median it was held to, the band.
    `pool_note` says why no baseline existed - the pool rule differs by metric."""
    shown = fmt(value) if value is not None else "n/a"
    usable = bool(peer and peer.get("median"))
    if not ready:
        return _row(label, shown, "", f"not compared: {floor_note}", "unknown")
    if not usable or value is None or band == "unknown":
        why = (pool_note if not usable else floor_note)
        return _row(label, shown, "", f"not compared: {why}", "unknown")
    med = peer["median"]
    compare = _peer_text(peer).format(v=fmt(med))
    rel = ratio_text(value, med)
    res = f"{rel} - {band.replace('_', ' ')}"
    if wilson:
        res += " (upper 95% bound below peers, under the click floor)"
    return _row(label, shown, compare, res, band)


def measurements(ev, ad, ctx, now=None) -> list[dict]:
    e = ev.evidence or {}
    m = ad.metrics
    t = ctx.targets
    ready = e.get("ready") or {}
    rows: list[dict] = []
    w = ctx.window_days
    rows.append(_row("Spend", money(m.spend), "", f"last {w} days"))
    rows.append(_row("Impressions", f"{m.impressions:,}", f"floor {config.V2_IMPRESSION_FLOOR:,}",
                     "CPM and CTR can be judged" if ready.get("cost") else
                     f"{m.impressions:,} of {config.V2_IMPRESSION_FLOOR:,} needed before CPM or CTR is judged",
                     "ok" if ready.get("cost") else "unknown"))
    rows.append(_row("Link clicks", f"{m.clicks:,}", f"floor {config.V2_CLICK_FLOOR}",
                     "CTR can be judged" if ready.get("click") else
                     f"{m.clicks} of {config.V2_CLICK_FLOOR} needed before CTR is judged",
                     "ok" if ready.get("click") else "unknown"))
    if m.leads > 0:
        target = e.get("target_cpl")
        budget = money0(config.V2_TEST_BUDGET_X * target) if target else "the test budget"
        lead_res = (f"{config.V2_LEAD_FLOOR}+: economics can be judged" if m.leads >= config.V2_LEAD_FLOOR
                    else f"{m.leads} of {config.V2_LEAD_FLOOR} needed before economics or scale; "
                    + ("the test budget is spent, so the loss policy runs" if e.get("test_budget_exhausted")
                       else f"the loss policy runs once {budget} ({config.V2_TEST_BUDGET_X:.0f}x target) is spent "
                            f"at over {config.V2_CUT_CPL_X:.1f}x target"))
    else:
        lead_res = ("no leads; spend has passed 3x the target CPL, so the loss counts" if e.get("exposure_ok")
                    else "no leads; the loss counts once spend passes 3x the target CPL")
    rows.append(_row("Leads", str(m.leads), f"floor {config.V2_LEAD_FLOOR}", lead_res,
                     "ok" if ready.get("economics") else "unknown"))
    # cost per lead against the TARGET, never against peers
    if t.has_cpl:
        if m.cpl is not None:
            res = ratio_text(m.cpl, t.target_cpl)
            state = e.get("cpl_state", "unknown")
            rows.append(_row("Cost per lead", f"{money(m.cpl)} on {m.leads} leads", t.describe(),
                             f"{res} the target - {state}", state))
        else:
            rows.append(_row("Cost per lead", f"no leads on {money0(m.spend)}", t.describe(),
                             e.get("cpl_state", "unknown"), e.get("cpl_state", "unknown")))
    else:
        rows.append(_row("Cost per lead", money(m.cpl) if m.cpl is not None else "no leads", "no target",
                         "not judged: no cost-per-lead target", "unknown"))
    mat = e.get("mature") or {}
    if mat:
        if mat.get("excluded_days"):
            rows.append(_row("Mature data", f"through {mat.get('through')}: {money(mat.get('spend'))} for "
                             f"{mat.get('leads')} leads ({money(mat.get('cpl'))} a lead)",
                             f"{mat.get('lag_hours', 0):.0f}h conversion lag",
                             f"the last {mat['excluded_days']} day(s) are left out of the economics above", "ok"))
        elif mat.get("available"):
            rows.append(_row("Mature data", "the whole window", f"{mat.get('lag_hours', 0):.0f}h conversion lag",
                             "every day is past the lag", "ok"))
        else:
            rows.append(_row("Mature data", "the whole window", "", "no daily rows; every day counted as mature",
                             "unknown"))
    rows.append(_vs_peer("CPM", m.cpm, e.get("cpm_peer") or {}, e.get("cpm_band", "unknown"), money,
                         f"{m.impressions:,} of {config.V2_IMPRESSION_FLOOR:,} impressions", bool(ready.get("cost"))))
    ctr_ready = bool(ready.get("cost")) and (bool(ready.get("click")) or bool(e.get("ctr_wilson")))
    rows.append(_vs_peer("Link CTR", m.ctr, e.get("ctr_peer") or {}, e.get("ctr_band", "unknown"), pct,
                         (f"{m.clicks} of {config.V2_CLICK_FLOOR} clicks" if ready.get("cost")
                          else f"{m.impressions:,} of {config.V2_IMPRESSION_FLOOR:,} impressions"),
                         ctr_ready, wilson=bool(e.get("ctr_wilson"))))
    rows.append(_vs_peer("All-click CTR", m.ctr_all, e.get("ctr_all_peer") or {}, e.get("ctr_all_band", "unknown"), pct,
                         f"{m.clicks} of {config.V2_CLICK_FLOOR} clicks", bool(ready.get("cost") and ready.get("click"))))
    basis = str(e.get("entry_basis", "link_clicks")).replace("_", " ")
    conv = e.get("conversion")
    conv_row = _vs_peer("Conversion", conv, e.get("conv_peer") or {}, e.get("conversion_label", "unknown"),
                        lambda v: pct(v, 1), f"{e.get('entries', 0)} of {config.V2_ENTRY_FLOOR} {basis}",
                        bool(ready.get("conversion")),
                        pool_note=(f"fewer than {config.V2_PEER_MIN} comparable ads across {config.V2_PEER_ADSETS} "
                                   "ad sets have the metric; conversion is never pooled across destinations"))
    if conv is not None:
        conv_row["value"] = f"{pct(conv, 1)} of {basis} ({m.leads} of {e.get('entries', 0)})"
    rows.append(conv_row)
    if ad.destination == "landing_page":
        rows.append(_vs_peer("Landing-page view rate", e.get("lpv_rate"), e.get("lpv_peer") or {},
                             ("low" if any(f.rule_id == "arrival_gap" for f in ev.findings) else
                              ("measured" if e.get("lpv_rate") is not None else "unknown")),
                             lambda v: pct(v, 0), "landing-page views not recorded or under 30 clicks",
                             bool(ready.get("arrival"))))
    else:
        rows.append(_row("Landing-page view rate", "n/a", "", f"not applicable: {ad.destination or 'no landing page'}", "unknown"))
    if ad.frequency is not None:
        if ad.prior_frequency:
            rows.append(_row("Frequency", f"{ad.frequency:.1f}", f"prior window {ad.prior_frequency:.1f}",
                             ratio_text(ad.frequency, ad.prior_frequency) + " the prior window"))
        else:
            rows.append(_row("Frequency", f"{ad.frequency:.1f}", "", "no prior window to compare"))
    # the client's volume
    exp = e.get("expected_leads")
    p = e.get("volume_period") or {}
    if exp is not None and p:
        when = ("so far this month" if p.get("kind") == "calendar_month"
                else f"in the last {p.get('days_in_period')} days")
        rows.append(_row("Client leads", f"{e.get('client_leads', 0)} {when} ({p.get('since')} to {p.get('until')}, "
                         "every ad incl. paused)",
                         f"{exp:,.1f} expected by day {p.get('days_elapsed')} of {p.get('days_in_period')} "
                         f"(target {t.lead_target}/{t.lead_period_days}d)",
                         e.get("volume_state", "unknown"), e.get("volume_state", "unknown")))
    elif exp is not None:
        rows.append(_row("Client leads", f"{e.get('client_leads', 0)} across every active ad this window",
                         f"{exp:,.1f} expected over {w} days (rate of {t.lead_target}/{t.lead_period_days}d; "
                         "no period-to-date pull, so the window's rate stands in)",
                         e.get("volume_state", "unknown"), e.get("volume_state", "unknown")))
    else:
        rows.append(_row("Client leads", f"{e.get('client_leads', 0)} across every ad", "no lead-volume target",
                         "not judged", "unknown"))
    util = e.get("utilization")
    if util is not None:
        band = ("under-delivering" if util < config.V2_UTIL_LOW else
                "budget-bound" if util >= config.V2_UTIL_HIGH else "between the bands")
        rows.append(_row("Budget utilisation", f"{util:.0%}", e.get("utilization_note") or "",
                         f"{band} ({config.V2_UTIL_LOW:.0%} / {config.V2_UTIL_HIGH:.0%})", band))
    else:
        rows.append(_row("Budget utilisation", "not measurable", "", e.get("utilization_note") or "", "unknown"))
    o = e.get("owner") or {}
    if o.get("ads", 0) > 1 and t.has_cpl:
        rows.append(_row(f"The {o.get('scope')} that owns the budget",
                         f"{o.get('leads', 0)} leads at {money(o.get('cpl'))} across {o.get('ads')} ads",
                         f"headroom {money(config.V2_SCALE_HEADROOM * t.target_cpl)}",
                         ("under headroom: a budget step buys leads like this ad's" if o.get("headroom_ok")
                          else "over headroom: a budget step buys mostly the weaker ads' leads"),
                         "ok" if o.get("headroom_ok") else "unknown"))
    prior = e.get("prior")
    if prior:
        parts = [f"{prior.get('leads', 0)} leads at {money(prior.get('cpl'))}", f"CPM {money(prior.get('cpm'))}",
                 f"CTR {pct(prior.get('ctr'))}"]
        change = []
        if prior.get("cpl") and m.cpl is not None:
            change.append(f"CPL {ratio_text(m.cpl, prior['cpl'])}")
        if prior.get("cpm") and m.cpm is not None:
            change.append(f"CPM {ratio_text(m.cpm, prior['cpm'])}")
        if prior.get("ctr") and m.ctr is not None:
            change.append(f"CTR {ratio_text(m.ctr, prior['ctr'])}")
        rows.append(_row("Prior window", "; ".join(parts), f"the {w} days before", "; ".join(change) or "no change measured"))
    else:
        rows.append(_row("Prior window", "none", "", "the ad had no row in the previous window"))
    age_h = e.get("age_hours") or 0
    rows.append(_row("Age", f"{age_h / 24:.1f} days", f"floor {config.V2_MIN_AGE_HOURS:.0f}h",
                     "old enough to judge" if age_h >= config.V2_MIN_AGE_HOURS else "under the age floor",
                     "ok" if age_h >= config.V2_MIN_AGE_HOURS else "unknown"))
    ch = e.get("changes") or {}
    notes = []
    if ch.get("cooldown"):
        notes.append("budget, move or relaunch inside 48h - cooldown")
    if ch.get("unverified_edit"):
        notes.append("edited inside 48h, type unknown")
    if ch.get("budget_increase_in_window"):
        notes.append("a budget increase in this window")
    elif ch.get("budget_change_in_window"):
        notes.append("a budget decrease in this window")
    rows.append(_row("Changes", "; ".join(notes) if notes else "none recorded", "last 48h / this window",
                     "blocks cut and scale" if (ch.get("cooldown") or ch.get("unverified_edit")) else ""))
    if e.get("testing_detail") not in (None, "", "none"):
        rows.append(_row("Testing mark", e["testing_detail"], f"lapses after {config.V2_TESTING_MAX_DAYS:.0f} days",
                         "blocks cut and scale" if e.get("testing") else "lapsed; no longer blocks",
                         "unknown" if e.get("testing") else "ok"))
    for key, label in (("cut_checks", "Cut requirements"), ("scale_checks", "Scale requirements")):
        checks = e.get(key)
        if checks:
            ok = sum(1 for c in checks if c.get("ok"))
            rows.append(_row(label, f"{ok} of {len(checks)} hold", "",
                             "all hold" if ok == len(checks) else "; ".join(
                                 f"{c['check']} ({c.get('detail', '')})" for c in checks if not c.get("ok")),
                             "ok" if ok == len(checks) else "unknown",
                             detail=[{"check": c["check"], "ok": bool(c.get("ok")), "detail": c.get("detail", "")}
                                     for c in checks]))
    return rows


# --------------------------------------------------------------------------- #
# 3. analysis
# --------------------------------------------------------------------------- #

def analysis(ev, ad, ctx) -> list[str]:
    """Paragraphs: the diagnosis sentence (business state, checks, the deciding pattern
    and the cut clause, as the engine wrote it), then what was considered and rejected,
    then what the engine cannot see."""
    e = ev.evidence or {}
    out: list[str] = []
    has_cpl = bool(getattr(ctx.targets, "has_cpl", True))
    route = {"volume_only": ("Cost per lead is met and the client is short on leads, so the volume route decided it."
                             if has_cpl else
                             "No cost-per-lead target exists and the client is short on leads, so the volume route "
                             "decided it; cost per lead was not judged."),
             "both": "Cost per lead and the client's volume are both missed; cost leads the way and the volume side "
                     "rides as a finding.",
             "efficiency_only": "Cost per lead is missed, so the efficiency route decided it: CPM, then the click, "
                                "then what happens after the click, each against this account's own ads.",
             "cpl_met": "Cost per lead is met; volume was not judged.",
             "exempt": "Both targets are met; no diagnosis was run.",
             "both_met_provisional": "Both targets are met against the board's provisional figure; no diagnosis "
                                     "was run, and the ad is not counted exempt until the agreed target is entered.",
             "volume_met_no_cpl": "No cost-per-lead target exists; only volume was judged.",
             "unknown": "The data gates decided it before any business judgement."}.get(ev.route, "")
    out.append((route + " " if route else "") + ev.reason)
    considered: list[str] = []
    cut = e.get("cut_checks")
    if cut and ev.action is not Action.CUT and ev.cpl_state == "missed":
        missing = [c["check"] for c in cut if not c.get("ok")]
        if missing:
            considered.append("Cut was considered and is not eligible: " + "; ".join(missing) + ".")
    scale = e.get("scale_checks")
    if (scale and ev.action not in (Action.SCALE, Action.REVIEW_ALLOCATION) and ev.cpl_state == "met"
            and e.get("volume_state") == "missed"):
        missing = [c["check"] for c in scale if not c.get("ok")]
        if missing:
            considered.append("Scale was considered and is not warranted yet: " + "; ".join(missing) + ".")
    others = [f for f in (ev.findings or [])
              if f.proposed_action and f is not ev.secondary and f.proposed_action != ev.action.value
              and (f.suppressed_reason or "").startswith(("not selected", "suppressed under", "superseded"))]
    for f in others:
        considered.append(f"Also found, not the verdict: {_label(f.proposed_action)} - {f.observation}")
    if considered:
        out.append(" ".join(considered))
    unseen = [f.observation for f in (ev.findings or []) if f.suppressed_reason == "unavailable"]
    unseen.append("Placement mix and deduplicated new reach are not fetched, so a placement or saturation cause "
                  "is never more than a hypothesis here.")
    out.append("Not visible to the engine: " + " ".join(unseen))
    return out


# --------------------------------------------------------------------------- #
# the whole thing
# --------------------------------------------------------------------------- #

def build(ev, ad, ctx, now=None) -> dict:
    facts = _facts(ev, ad, ctx)
    out = {
        "actions": actions_for(ev.reason_code, ev.action.value, facts),
        "measurements": measurements(ev, ad, ctx, now),
        "analysis": analysis(ev, ad, ctx),
        "secondary": None,
    }
    if ev.secondary is not None and ev.secondary.proposed_action:
        out["secondary"] = {"action": ev.secondary.proposed_action,
                            "actions": actions_for(None, ev.secondary.proposed_action, facts),
                            "analysis": [ev.secondary.observation]}
    return out
