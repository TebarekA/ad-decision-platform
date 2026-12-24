"""Normalized shapes the engine reasons over.

Platform adapters translate into these; the engine never sees a platform's vocabulary.
Every derived metric returns None rather than raising or coercing a zero, because a
zero and "we have no data" lead to opposite decisions.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

log = logging.getLogger("engine.models")


class Action(str, Enum):
    """What the engine recommends. Phase 1 never executes these."""

    KEEP = "keep"                      # working, leave it alone
    SCALE = "scale"                    # working well under target, raise budget
    NEW_CREATIVE = "new_creative"      # fatigued, not failed - needs a fresh asset
    CHECK_COMMENTS = "check_comments"  # was good, went bad, negative comments present
    CUT = "cut"                        # bad ad

    SOFTEN = "soften"                  # -> fix_targeting + a secondary improve_landing_page
    REWRITE = "rewrite"                # -> improve_image_headline / improve_copy_offer
    LANDING_PAGE = "landing_page"      # -> improve_landing_page (a SECONDARY verdict)
    FIX_PAGE_SPEED = "fix_page_speed"  # -> improve_page_speed (a SECONDARY verdict)
    WATCH = "watch"                    # signal is real but not separated enough to act
    HOLD = "hold"                      # not enough signal to judge at all

    FIX_TARGETING = "fix_targeting"        # ad is fine, the audience is expensive
    BROADEN_AUDIENCE = "broaden_audience"  # audience exhausted - frequency climbing

    IMPROVE_IMAGE_HEADLINE = "improve_image_headline"  # cheap, and people scroll past
    IMPROVE_COPY_OFFER = "improve_copy_offer"          # people stop, read, do not click
    IMPROVE_PAGE_SPEED = "improve_page_speed"          # they clicked, the page never loaded
    IMPROVE_LANDING_PAGE = "improve_landing_page"      # they clicked, the destination lost them

    COPY_VARIANT = "copy_variant"          # same creative, better copy elsewhere
    TRY_CONCEPT = "try_concept"            # a winning offer absent from this account
    TRANSFER_ELEMENT = "transfer_element"  # cross-vertical element worth borrowing
    CREATIVE_APPROACH = "creative_approach"  # a comparable winner's format / hook / copy

    CONFIGURE_TARGETS = "configure_targets"          # no target to judge against
    CHECK_TRACKING = "check_tracking"                # the numbers contradict each other
    CHECK_DELIVERY = "check_delivery"                # not spending what it could
    INVESTIGATE_VOLUME = "investigate_volume"        # CPL fine, leads short, cause unclear
    REVIEW_BUDGET = "review_budget"                  # budget-bound; no automatic increase
    REVIEW_ALLOCATION = "review_allocation"          # shared budget flowing elsewhere
    TEST_CREATIVE = "test_creative"                  # a creative hypothesis worth a variant
    INVESTIGATE_COST = "investigate_cost"            # costly impressions, conversion fine
    INVESTIGATE_AUDIENCE = "investigate_audience"    # saturation / constraint hypothesis
    INVESTIGATE_ECONOMICS = "investigate_economics"  # peers look fine, target still missed
    CHECK_ARRIVAL = "check_arrival"                  # clicks that never became visits
    INVESTIGATE_CONVERSION = "investigate_conversion"  # the destination converts poorly

    UNDER_DELIVERY = "under_delivery"
    CHECK_PACING = "check_pacing"                    # lifetime / unrecorded budget: pace by hand
    SCALE_PENDING = "scale_pending"                  # would scale; waits on leads / persistence / a change
    EXPENSIVE_IMPRESSIONS = "expensive_impressions"  # THIS ad's CPM is high, clicked and converting
    COST_RISE_SHARED = "cost_rise_shared"            # CPM rose across the account - not this ad
    BUDGET_RAISED_COST = "budget_raised_cost"
    NOT_EVALUATED = "not_evaluated"                  # the engine raised; look at the log

    ENDED = "ended"                                  # the ad set's schedule has ended; nothing to judge


#: Actions that stop an ad running. Only these need the full evidence bar.
DESTRUCTIVE = frozenset({Action.CUT})

RETIRED: dict[str, str] = {
    Action.REWRITE.value: Action.IMPROVE_IMAGE_HEADLINE.value,
    Action.LANDING_PAGE.value: Action.IMPROVE_LANDING_PAGE.value,
    Action.FIX_PAGE_SPEED.value: Action.IMPROVE_PAGE_SPEED.value,
    Action.SOFTEN.value: Action.FIX_TARGETING.value,
}

#: The verdicts that only ever appear as a SECONDARY beside a kept ad (§funnel).
SECONDARY = frozenset({Action.IMPROVE_PAGE_SPEED, Action.IMPROVE_LANDING_PAGE})

RETIRED_V2 = frozenset({Action.INVESTIGATE_VOLUME, Action.REVIEW_BUDGET, Action.INVESTIGATE_COST})

#: Cross-account suggestions. They sit BELOW the ladder: an ad already carrying REWRITE
#: or CUT keeps that verdict and these appear as a second line of guidance. Kept as a
#: set so a future caller cannot accidentally treat one as the primary verdict.
ADVISORY = frozenset({Action.COPY_VARIANT, Action.TRY_CONCEPT, Action.TRANSFER_ELEMENT,
                      Action.CREATIVE_APPROACH})


@dataclass(frozen=True)
class Account:
    """One client's ad account on one platform."""

    id: str
    client_name: str
    platform: str
    target_cpl: Optional[float] = None
    ads_manager: Optional[str] = None
    region: Optional[str] = None
    #: HVAC / roofing / flooring / other. Derived - no source field exists anywhere.
    vertical: Optional[str] = None
    vertical_source: Optional[str] = None
    #: hot-humid / hot-dry / mixed / cold. Derived from region.
    climate: Optional[str] = None
    #: metro / mid / small. Derived from region.
    market_size: Optional[str] = None
    timezone_name: Optional[str] = None


QUIET = frozenset({Action.HOLD, Action.KEEP, Action.WATCH, Action.ENDED})


@dataclass(frozen=True)
class DayMetrics:

    date: str
    spend: float
    impressions: int
    clicks: int
    leads: int
    landing_page_views: Optional[int] = None


@dataclass(frozen=True)
class Metrics:
    """Trailing-window totals for one ad. Raw counts only - ratios are derived."""

    spend: float
    impressions: int
    clicks: int
    leads: int
    clicks_all: Optional[int] = None
    #: People reached, not impressions. impressions/reach is frequency.
    reach: Optional[int] = None
    landing_page_views: Optional[int] = None
    recent_days: Optional[tuple] = None

    @property
    def cpm(self) -> Optional[float]:
        """Cost per 1,000 impressions."""
        if self.impressions <= 0:
            return None
        return self.spend / self.impressions * 1000.0

    @property
    def ctr(self) -> Optional[float]:
        """Click-through rate, as a fraction (0.029 == 2.9%)."""
        if self.impressions <= 0:
            return None
        return self.clicks / self.impressions

    @property
    def opt_in_rate(self) -> Optional[float]:
        """Of the people who clicked, how many became leads."""
        if self.clicks <= 0:
            return None
        return self.leads / self.clicks

    @property
    def cpl(self) -> Optional[float]:
        """Cost per lead. None with zero leads - that is 'unknown', not 'infinite'."""
        if self.leads <= 0:
            return None
        return self.spend / self.leads

    @property
    def ctr_all(self) -> Optional[float]:
        """None rather than falling back to link CTR: the two mean different things and a
        silent substitution would make a 2% KPI read against a number that is not it.
        """
        if self.impressions <= 0 or self.clicks_all is None:
            return None
        return self.clicks_all / self.impressions

    @property
    def lpv_rate(self) -> Optional[float]:
        if self.landing_page_views is None or self.clicks <= 0:
            return None
        return self.landing_page_views / self.clicks

    @property
    def derived_frequency(self) -> Optional[float]:
        """impressions/reach. Only a fallback - Meta's own `frequency` field is
        authoritative and is carried on Ad. See meta.py trap 4."""
        if not self.reach:
            return None
        return self.impressions / self.reach


@dataclass(frozen=True)
class Ad:
    """One ad, with its trailing metrics and the context needed to judge it."""

    id: str
    name: str
    account: Account
    metrics: Metrics
    created_at: datetime
    last_edited_at: Optional[datetime] = None
    frequency: Optional[float] = None
    negative_comments: int = 0
    #: True when this ad has previously performed at or under the client's target.
    #: Distinguishes "went bad" (fatigue / comments) from "never worked" (bad ad).
    was_performing: bool = False
    campaign_id: Optional[str] = None
    campaign_name: Optional[str] = None
    adset_id: Optional[str] = None
    adset_name: Optional[str] = None
    adset_budget: Optional[float] = None
    adset_budget_kind: Optional[str] = None
    adset_start_at: Optional[datetime] = None
    adset_end_at: Optional[datetime] = None
    campaign_stop_at: Optional[datetime] = None
    #: True when the ad set runs a daypart schedule - its daily budget is not a calendar
    #: day's, so utilisation cannot be paced against days.
    adset_scheduled: bool = False
    adset_status: Optional[str] = None
    adset_budget_remaining: Optional[float] = None
    approval_status: Optional[str] = None
    #: False when Meta gave no created_time and the adapter fell back to another clock.
    #: An age of zero used to read as a day-old ad, and one day of budget against a
    #: week of spend.
    created_at_known: bool = True
    window_end: Optional[datetime] = None

    creative_id: Optional[str] = None
    #: Meta's ids. video_id is ACCOUNT-SCOPED - the same video in two accounts gets two
    #: ids, so it never matches across accounts. image_hash is content-derived and may.
    video_id: Optional[str] = None
    image_hash: Optional[str] = None
    #: Meta's thumbnail for the creative - a signed CDN link, refreshed every sweep (17.33).
    thumbnail_url: Optional[str] = None
    instagram_media_id: Optional[str] = None
    #: Perceptual hash of the full-resolution asset. The cross-account matcher.
    phash: Optional[str] = None
    #: Ad text, headline, CTA and destination - for the copy diff.
    body: Optional[str] = None
    title: Optional[str] = None
    cta_type: Optional[str] = None
    link_url: Optional[str] = None
    #: Which lead form this ad opens. Available; its CONTENTS are not.
    lead_gen_form_id: Optional[str] = None
    is_dynamic: bool = False
    cta_dynamic: bool = False

    objective: Optional[str] = None
    #: Normalized family: lead / traffic / conversion / engagement / awareness / messaging.
    objective_family: Optional[str] = None
    #: lead_form / landing_page / message_thread. Inferred, see classify.destination_type.
    destination: Optional[str] = None
    optimization_goal: Optional[str] = None
    #: cooling / heating / year_round / weather_event. Belongs to the AD, not the client -
    #: an HVAC client runs cooling in July and heating in January.
    season: Optional[str] = None
    #: What the ad offers - free estimate, financing, tune-up. A COMPARISON dimension,
    #: never a bucket filter: it is the thing we want to learn from the bucket.
    offer: Optional[str] = None
    #: Order-of-magnitude spend band, for bucket ranking.
    spend_band: Optional[str] = None
    #: open_demo / interest / lla, parsed from the ad set targeting.
    audience_type: Optional[str] = None
    phash2: Optional[str] = None
    screen_offer: Optional[str] = None
    creative_concept: Optional[str] = None
    creative_hook: Optional[str] = None
    creative_format: Optional[str] = None
    creative_main: Optional[str] = None
    transcript: Optional[str] = None
    creative_offer_text: Optional[str] = None
    prior: Optional["Metrics"] = None
    #: Meta's own frequency for that prior window.
    prior_frequency: Optional[float] = None

    def age_hours(self, now: datetime) -> float:
        return (now - self.created_at).total_seconds() / 3600.0

    def hours_since_edit(self, now: datetime) -> Optional[float]:
        if self.last_edited_at is None:
            return None
        return (now - self.last_edited_at).total_seconds() / 3600.0

    def schedule_end(self) -> Optional[datetime]:
        """When delivery stops by schedule: the ad set's end_time or the campaign's
        stop_time, whichever comes first. None when neither is set."""
        ends = [d for d in (self.adset_end_at, self.campaign_stop_at) if d is not None]
        return min(ends) if ends else None


@dataclass(frozen=True)
class Baseline:
    """What 'normal' looks like for one ad account."""

    account_id: str
    cpm_median: Optional[float]
    ctr_median: Optional[float]
    opt_in_median: Optional[float]
    days_history: int = 0
    #: True when this baseline came from vertical fallback, not the account's own history.
    is_fallback: bool = False
    ctr_all_median: Optional[float] = None


@dataclass(frozen=True)
class Verdict:
    """A recommendation plus the evidence behind it.

    `evidence` is not decoration. A recommendation an ads manager cannot audit is a
    recommendation they will not trust, and an untrusted tool gets worked around.
    """

    action: Action
    reason: str
    confidence: str = "high"          # "high" | "low"
    evidence: dict = field(default_factory=dict)
    secondary: Optional["Verdict"] = None

    @property
    def is_destructive(self) -> bool:
        return self.action in DESTRUCTIVE


@dataclass(frozen=True)
class NorthStar:

    cpm: Optional[float] = None
    ctr: Optional[float] = None
    ctr_all: Optional[float] = None
    opt_in: Optional[float] = None
    cpl: Optional[float] = None
    #: How many delivering ads produced these numbers.
    n: int = 0
    #: How many dimensions had to be dropped to reach `n`. 0 is the strictest bucket.
    relaxation: int = 0
    #: The dimensions still in force, in order, so the row can say what it compared to.
    filters: tuple = ()

    @property
    def is_usable(self) -> bool:
        return self.n > 0 and self.cpm is not None

    def describe(self) -> str:
        """One line an ads manager can audit. Never 'the benchmark' with no source."""
        if not self.is_usable:
            return "no comparable group"
        where = ", ".join(self.filters) if self.filters else "book-wide"
        loose = "" if self.relaxation == 0 else f", widened {self.relaxation}x"
        return f"top quarter of {self.n} comparable ads ({where}{loose})"


@dataclass(frozen=True)
class Exemplar:
    """One ad held up as an example for another, on ONE metric.

    Never 'a good ad' in the abstract - the ads that beat you on CPM are usually not
    the ads that beat you on opt-in, so the set is computed per metric and carries the
    metric it was chosen for.
    """

    ad_id: str
    ad_name: str
    account_id: str
    client_name: str
    metric: str
    #: The exemplar's value, the subject's value, and the gap between them.
    value: float
    subject_value: float
    gap: float
    creative_id: Optional[str] = None
    phash: Optional[str] = None
    body: Optional[str] = None
    title: Optional[str] = None
    cta_type: Optional[str] = None
    offer: Optional[str] = None
    vertical: Optional[str] = None
    phash2: Optional[str] = None
    screen_offer: Optional[str] = None
    concept: Optional[str] = None
    hook: Optional[str] = None
    format: Optional[str] = None
    main_content: Optional[str] = None
    transcript: Optional[str] = None
    cta_dynamic: bool = False
    offer_text: Optional[str] = None
    destination: Optional[str] = None
    lead_gen_form_id: Optional[str] = None
    objective: Optional[str] = None
    audience_type: Optional[str] = None
    adset_name: Optional[str] = None
    campaign_name: Optional[str] = None
    spend_band: Optional[str] = None
    is_dynamic: bool = False
    #: True when the twin is in the subject's own account - the common case here.
    same_account: bool = False


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


REASON_MAX = 4000


def stored_reason(text: Optional[str]) -> str:
    """A verdict sentence on its way into the store: whole, unless it is absurd.

    Past the cap it is cut at a word boundary and marked with an ellipsis, never
    mid-word - a sentence that stops mid-word reads as a broken engine rather than a
    long one - and the cut is logged, because at this length it is a bug in whatever
    composed the sentence, not a storage problem.
    """
    s = (text or "").strip()
    if len(s) <= REASON_MAX:
        return s
    cut = s[:REASON_MAX].rsplit(" ", 1)[0].rstrip(",;:- ")
    log.warning("models: a verdict sentence ran to %d characters and was cut at %d - "
                "the sentence is the bug, not the cap: %.120s...", len(s), len(cut), s)
    return cut + "…"
