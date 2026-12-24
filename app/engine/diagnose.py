"""The decision engine.

Evaluation order matters and is deliberate:

The standing bias is HOLD. Killing a winner costs audience learning and is hard to
notice afterwards; keeping a loser costs roughly one more spend-gate of budget and is
obvious. Every ambiguous case therefore resolves toward leaving the ad running.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime
from typing import Optional

from app import config
from app.engine.models import Action, Ad, Baseline, Verdict, utcnow

log = logging.getLogger("engine.diagnose")


def diagnose(ad: Ad, baseline: Baseline, now: Optional[datetime] = None) -> Verdict:
    """Return a recommendation for one ad. Never raises; never acts."""
    now = now or utcnow()

    verdict = (
        _signal_gate(ad, baseline, now)
        or _overrides(ad, baseline, now)
        or _quadrant(ad, baseline)
    )
    verdict = _soften_unjustified_cut(ad, verdict)
    secondary = _funnel(ad, baseline, verdict)
    if secondary is not None:
        verdict = replace(verdict, secondary=secondary)

    # Every path logs. A skip that says nothing is a silent-loss generator, and this
    # is the exact surface where one would hide.
    log.info(
        "diagnose ad=%s account=%s action=%s secondary=%s confidence=%s reason=%s",
        ad.id, ad.account.id, verdict.action.value,
        secondary.action.value if secondary else None, verdict.confidence, verdict.reason,
    )
    return verdict


# --------------------------------------------------------------------------- #
# 1. signal gates
# --------------------------------------------------------------------------- #

PLATFORM_NAME = {"meta": "Meta", "google_ads": "Google", "tiktok": "TikTok"}
#: An enabled ad this old with no impressions is not new - the platform is not serving it
#: (TikTok's auction leaves most ads in a group unserved; Google's, a few). The reason says
#: so rather than "yet", which reads as "give it a day".
NOT_SERVING_HOURS = 72.0


def _who(ad: Ad) -> str:
    return PLATFORM_NAME.get(getattr(ad.account, "platform", None) or "meta", "The platform")


def _signal_gate(ad: Ad, baseline: Baseline, now: datetime) -> Optional[Verdict]:
    """Is there enough data to judge? Returns a HOLD verdict, or None to continue."""
    m = ad.metrics
    ev = {"spend": m.spend, "age_hours": round(ad.age_hours(now), 1)}

    if m.impressions <= 0:
        if ad.age_hours(now) >= NOT_SERVING_HOURS:
            age = f" at {ad.age_hours(now) / 24:.0f} days old" if ad.created_at_known else ""
            return Verdict(Action.HOLD, f"Enabled but not serving: no impressions in the window{age}. "
                                        f"{_who(ad)} is not showing it; nothing to judge.", evidence=ev)
        return Verdict(Action.HOLD, "No impressions yet.", evidence=ev)

    if ad.age_hours(now) < config.MIN_AGE_HOURS and not _is_catastrophic(ad, baseline):
        return Verdict(
            Action.HOLD,
            f"Under {config.MIN_AGE_HOURS:.0f}h old - day-one performance is noise.",
            evidence=ev,
        )

    if m.spend < config.SPEND_HOLD_USD:
        return Verdict(
            Action.HOLD,
            f"Only ${m.spend:,.0f} spent - under the ${config.SPEND_HOLD_USD:,.0f} "
            "gate. Too early to judge.",
            evidence=ev,
        )

    return None


def _is_catastrophic(ad: Ad, baseline: Baseline) -> bool:
    """Bad enough to judge before the age gate: CTR floor AND CPM ceiling, together.

    Both conditions, never either - one alone is common and recoverable.
    """
    ctr, cpm = ad.metrics.ctr, ad.metrics.cpm
    if ctr is None or cpm is None:
        return False
    if baseline.ctr_median is None or baseline.cpm_median is None:
        return False
    return ctr < baseline.ctr_median * 0.4 and cpm > baseline.cpm_median * 2.0


# --------------------------------------------------------------------------- #
# 2. overrides - the parts a metrics-only rule gets wrong
# --------------------------------------------------------------------------- #

def _overrides(ad: Ad, baseline: Baseline, now: datetime) -> Optional[Verdict]:
    since_edit = ad.hours_since_edit(now)
    if since_edit is not None and since_edit < config.RECENT_EDIT_HOURS:
        return Verdict(
            Action.HOLD,
            f"Edited {since_edit:.0f}h ago - still re-learning.",
            evidence={"hours_since_edit": round(since_edit, 1)},
        )

    # A previously-good ad that went bad is usually fatigued or comment-poisoned, not
    # a bad ad. Both produce a different instruction to the content team than "cut".
    if ad.was_performing:
        if ad.frequency is not None and ad.frequency >= config.FATIGUE_FREQUENCY:
            return Verdict(
                Action.NEW_CREATIVE,
                f"Was performing; frequency {ad.frequency:.1f} at or above "
                f"{config.FATIGUE_FREQUENCY:.1f}. Fatigued, not failed - needs a fresh "
                "asset in the same concept family.",
                evidence={"frequency": ad.frequency, "was_performing": True},
            )
        if ad.negative_comments > 0:
            return Verdict(
                Action.CHECK_COMMENTS,
                f"Was performing, now is not, and has {ad.negative_comments} negative "
                "comment(s) with no fatigue signal. Delete them and re-observe before "
                "cutting.",
                evidence={"negative_comments": ad.negative_comments,
                          "frequency": ad.frequency},
            )

    return None


# --------------------------------------------------------------------------- #
# 3. the CPM x CTR quadrant
# --------------------------------------------------------------------------- #

def _vs(label: str, value: float, median: float, unit: str) -> str:
    def fmt(v: float) -> str:
        if unit == "money":
            return f"${v:,.2f}"
        return f"{v * 100:.1f}%" if unit == "rate1" else f"{v * 100:.2f}%"
    if not median:
        return f"{label} is {fmt(value)} with no account median to compare against"
    diff = (value - median) / median
    side = "higher" if diff > 0 else "lower"
    if fmt(value) == fmt(median):
        rel = "level with it"                 # the two figures PRINT the same
    elif round(abs(diff) * 100) == 0:
        rel = f"{side} by under 1%"           # they print apart, the gap rounds to nothing
    else:
        rel = f"{side} by {abs(diff):.0%}"
    return f"{label} is {fmt(value)} against this account's median {fmt(median)} ({rel})"


def _quadrant(ad: Ad, baseline: Baseline) -> Verdict:

    cpm, ctr = ad.metrics.cpm, ad.metrics.ctr
    confidence = "low" if baseline.is_fallback or baseline.days_history < config.BASELINE_MIN_DAYS else "high"

    if cpm is None or ctr is None or not baseline.cpm_median or not baseline.ctr_median:
        return Verdict(
            Action.WATCH,
            "No usable account baseline to compare against yet.",
            confidence="low",
            evidence={"cpm": cpm, "ctr": ctr, "baseline_days": baseline.days_history},
        )

    cpm_ratio = cpm / baseline.cpm_median
    ctr_ratio = ctr / baseline.ctr_median
    hi, lo = 1 + config.MARGIN, 1 - config.MARGIN

    cpm_high, cpm_low = cpm_ratio >= hi, cpm_ratio <= lo
    ctr_high, ctr_low = ctr_ratio >= hi, ctr_ratio <= lo

    ev = {
        "cpm": round(cpm, 2), "cpm_median": round(baseline.cpm_median, 2),
        "cpm_ratio": round(cpm_ratio, 2),
        "ctr": round(ctr, 4), "ctr_median": round(baseline.ctr_median, 4),
        "ctr_ratio": round(ctr_ratio, 2),
        "cpl": ad.metrics.cpl, "target_cpl": ad.account.target_cpl,
        "ctr_all": ad.metrics.ctr_all,
        "lpv_rate": ad.metrics.lpv_rate,
        "reach": ad.metrics.reach,
        "frequency": ad.frequency,
    }

    if cpm_low and ctr_high:
        return _keep_or_scale(ad, baseline, ev, confidence)

    if cpm_high and ctr_low:
        return Verdict(
            Action.CUT,
            f"{_vs('CPM', cpm, baseline.cpm_median, 'money')}, and "
            f"{_vs('CTR', ctr, baseline.ctr_median, 'rate2')}. Costs more to show "
            "and gets clicked less than the account's own average.",
            confidence=confidence, evidence=ev,
        )

    if cpm_high and ctr_high:
        return _expensive_but_working(ad, baseline, cpm, ctr, cpm_ratio, ctr_ratio,
                                      ev, confidence)

    if cpm_low and ctr_low:
        return _cheap_but_unclicked(ad, baseline, cpm, ctr, ev, confidence)

    inside = [name for name, r in (("CPM", cpm_ratio), ("CTR", ctr_ratio)) if lo < r < hi]
    which = "both are" if len(inside) == 2 else f"{inside[0]} is" if inside else "neither is far enough"
    return Verdict(
        Action.WATCH,
        f"{_vs('CPM', cpm, baseline.cpm_median, 'money')} and "
        f"{_vs('CTR', ctr, baseline.ctr_median, 'rate2')} - {which} inside the "
        f"{config.MARGIN:.0%} band, so not separated enough to act on.",
        confidence=confidence, evidence=ev,
    )


def _expensive_but_working(ad: Ad, baseline: Baseline, cpm: float, ctr: float,
                           cpm_ratio: float, ctr_ratio: float,
                           ev: dict, confidence: str) -> Verdict:
    """High CPM with a healthy click rate. Three different problems wear this shape.

      * frequency at or above the saturation line -> the audience is exhausted;
      * frequency normal and conversion healthy   -> the audience is simply expensive;
      * frequency normal and conversion poor      -> Meta is taxing the creative.

    The discriminators are frequency, which Meta gives us directly, and opt-in rate,
    which the engine already computes. Fatigue is NOT handled here - an ad that was
    performing and has gone frequency-heavy is caught earlier, in the overrides, and
    gets NEW_CREATIVE. What reaches this branch never worked well in the first place,
    so a high frequency means the pool was too small, not that the creative wore out.
    """
    freq = ad.frequency if ad.frequency is not None else ad.metrics.derived_frequency
    facts = (f"{_vs('CTR', ctr, baseline.ctr_median, 'rate2')}, so the creative "
             f"works - but {_vs('CPM', cpm, baseline.cpm_median, 'money')}")

    if freq is not None and freq >= config.SATURATION_FREQUENCY:
        reach_txt = (f" It has reached {ad.metrics.reach:,} people"
                     if ad.metrics.reach else "")
        return Verdict(
            Action.BROADEN_AUDIENCE,
            f"{facts}. Each person has already seen it {freq:.1f} times.{reach_txt} "
            f"The audience is too small for the budget, so {_who(ad)} is re-showing the same "
            "people at a rising price. Widen the targeting or lower the spend.",
            confidence=confidence,
            evidence={**ev, "frequency": freq, "reach": ad.metrics.reach},
        )

    opt_in, opt_median = ad.metrics.opt_in_rate, baseline.opt_in_median
    converting = (opt_in is None or not opt_median
                  or opt_in >= opt_median * config.OPTIN_FLOOR_RATIO)
    conv = (f", and {_vs('opt-in', opt_in, opt_median, 'rate1')}"
            if opt_in is not None and opt_median else "")
    tail = ("People click it and convert normally, so this is not a creative problem - "
            "it is the price of this audience."
            if converting else
            "People click it, so the creative is not the problem - the price is this "
            "audience, and the conversion is judged beside this verdict.")
    return Verdict(
        Action.FIX_TARGETING,
        f"{facts}{conv}. {tail} Test a broader or different audience before touching "
        "the ad.",
        confidence=confidence,
        evidence={**ev, "frequency": freq, "opt_in_rate": opt_in,
                  "opt_in_median": opt_median},
    )


def _cheap_but_unclicked(ad: Ad, baseline: Baseline, cpm: float, ctr: float,
                         ev: dict, confidence: str) -> Verdict:
    """Low CPM and low link CTR: Meta shows it cheaply and people do not click the link.

      * CTR (all) low too  -> nobody stopped scrolling: Image, Headline;
      * CTR (all) fine     -> they stopped and read it and did not click: Ad Copy, Offer.
    """
    facts = (f"{_vs('CPM', cpm, baseline.cpm_median, 'money')}, but "
             f"{_vs('CTR', ctr, baseline.ctr_median, 'rate2')}")
    ctr_all, all_median = ad.metrics.ctr_all, baseline.ctr_all_median
    if ctr_all is None or not all_median:
        return Verdict(
            Action.IMPROVE_IMAGE_HEADLINE,
            f"{facts}. {_who(ad)} shows it cheaply and people click the link less than the "
            "account's average. No all-clicks click-through to compare, so start with "
            "what stops the scroll: change the image or the headline, relaunch as a "
            "variant.",
            confidence=confidence, evidence={**ev, "ctr_all_median": None},
        )
    ratio = ctr_all / all_median
    ev = {**ev, "ctr_all_median": round(all_median, 4), "ctr_all_ratio": round(ratio, 2)}
    if ratio <= 1 - config.MARGIN:
        return Verdict(
            Action.IMPROVE_IMAGE_HEADLINE,
            f"{facts}, and {_vs('CTR (all)', ctr_all, all_median, 'rate2')}. People "
            f"scroll past it: the image or the headline is not stopping anyone, and {_who(ad)} "
            "shows it cheaply because it is inoffensive. Change the image or the "
            "headline, relaunch as a variant.",
            confidence=confidence, evidence=ev,
        )
    return Verdict(
        Action.IMPROVE_COPY_OFFER,
        f"{facts}, while {_vs('CTR (all)', ctr_all, all_median, 'rate2')}. People stop "
        "and read it, then do not click the link: the image and headline are doing their "
        "job, the copy or the offer is not. Rewrite the copy or change the offer.",
        confidence=confidence, evidence=ev,
    )


def _keep_or_scale(ad: Ad, baseline: Baseline, ev: dict, confidence: str) -> Verdict:
    """Cheap to show AND clicked more than the account's average. The only question
    left is whether it is cheap enough per lead to deserve more budget.

    Like every other reason, this one states the real rates rather than "low CPM,
    high CTR" - a phrase that cannot be checked against the ad it describes.
    """
    cpl, target = ad.metrics.cpl, ad.account.target_cpl
    m = ad.metrics
    facts = (f"{_vs('CPM', m.cpm, baseline.cpm_median, 'money')} and "
             f"{_vs('CTR', m.ctr, baseline.ctr_median, 'rate2')}")
    if cpl is not None and target and cpl <= target * config.SCALE_CPL_RATIO:
        return Verdict(
            Action.SCALE,
            f"{facts}, at ${cpl:,.0f} per lead against a ${target:,.0f} target. "
            "Cheap to show, clicked more than average, and converting under target - "
            "candidate to raise budget.",
            confidence=confidence, evidence=ev,
        )
    return Verdict(
        Action.KEEP,
        f"{facts}. Cheap to show and clicked more than the account's average - "
        "working, leave it alone.",
        confidence=confidence, evidence=ev,
    )


# --------------------------------------------------------------------------- #
# 4. spend softening
# --------------------------------------------------------------------------- #

def _soften_unjustified_cut(ad: Ad, verdict: Verdict) -> Verdict:
    """Between the hold gate and the decide gate, a cut becomes a watch."""
    if not verdict.is_destructive:
        return verdict
    if ad.metrics.spend >= config.SPEND_DECIDE_USD:
        return verdict

    return Verdict(
        Action.WATCH,
        f"{verdict.reason} Only ${ad.metrics.spend:,.0f} spent, under the "
        f"${config.SPEND_DECIDE_USD:,.0f} decide gate - watch rather than cut.",
        confidence=verdict.confidence,
        evidence={**verdict.evidence, "softened_from": Action.CUT.value},
    )


# --------------------------------------------------------------------------- #
# 5. the funnel - what happens after the click, on an ad that earned the click
# --------------------------------------------------------------------------- #

#: The primaries a funnel verdict can ride on: every quadrant outcome that keeps the
#: ad. A hold has not been judged; a cut is leaving; the content verdicts failed the
#: click rung and are judged there.
FUNNEL_PRIMARIES = frozenset({Action.KEEP, Action.SCALE, Action.WATCH,
                              Action.FIX_TARGETING, Action.BROADEN_AUDIENCE})


def _funnel(ad: Ad, baseline: Baseline, primary: Verdict) -> Optional[Verdict]:
    if primary.action not in FUNNEL_PRIMARIES:
        return None
    ctr, ctr_median = ad.metrics.ctr, baseline.ctr_median
    if ctr is None or not ctr_median or ctr < ctr_median * (1 + config.MARGIN):
        return None

    lpv = ad.metrics.lpv_rate
    if (ad.destination == "landing_page" and lpv is not None
            and lpv < config.SANITY_LPV_MIN):
        return Verdict(
            Action.IMPROVE_PAGE_SPEED,
            f"{_vs('CTR', ctr, ctr_median, 'rate2')}, so the ad earns the click - but "
            f"only {ad.metrics.landing_page_views:,} of {ad.metrics.clicks:,} link clicks "
            f"became a landing page view ({lpv * 100:.0f}%, against the "
            f"{config.SANITY_LPV_MIN * 100:.0f}% the process expects). They are leaving "
            "before the page loads - this is page speed, not the ad.",
            confidence=primary.confidence,
            evidence={"lpv_rate": round(lpv, 3),
                      "landing_page_views": ad.metrics.landing_page_views,
                      "link_clicks": ad.metrics.clicks, "ctr": ctr},
        )

    # b. Good click, poor opt-in: the ad did its job and the destination lost them.
    opt_in, median = ad.metrics.opt_in_rate, baseline.opt_in_median
    if opt_in is not None and median and opt_in < median * config.OPTIN_FLOOR_RATIO:
        # Name the destination the ad actually has - most have no landing page.
        where = {
            "lead_form": "the lead form is not",
            "landing_page": "the landing page is not",
            "message_thread": "the conversation is not",
        }.get(ad.destination or "", "the landing page or form is not")
        return Verdict(
            Action.IMPROVE_LANDING_PAGE,
            f"{_vs('CTR', ctr, ctr_median, 'rate2')} - but "
            f"{_vs('opt-in', opt_in, median, 'rate1')}. The ad is working; "
            f"{where}.",
            confidence=primary.confidence,
            evidence={"opt_in_rate": opt_in, "opt_in_median": median, "ctr": ctr,
                      "destination": ad.destination},
        )
    return None
