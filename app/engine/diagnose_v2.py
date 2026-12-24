"""Read the draft first; this file is its Phase 2 subset. The order is the draft's:

    1. signal gates and business eligibility  - is the data usable, and does the ad
                                                already meet the client's targets?
    2. overrides                              - was performing, has declined, fatigue
    3. business route, then the CPM x CTR x conversion matrix
    4. economic safeguards                    - cut only on persistent loss against a
                                                configured target; scale only with headroom
    5. funnel findings, one secondary         - computed FIRST (two-pass), chosen last

What separates it from app/engine/diagnose.py, in one line each:

The engine never acts and never raises. Given the same inputs it returns the same
Evaluation - persistence is carried IN (`Context.flags`) and OUT (`Evaluation.flags`)
so a rerun on unchanged data does not count as a second observation.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Callable, Iterable, Optional

from app import config
from app.engine.models import Action, Ad, Metrics, Verdict, stored_reason, utcnow
from app.targets import Targets

log = logging.getLogger("engine.v2")

RULE_VERSION = config.V2_RULE_VERSION

LABEL: dict[Action, str] = {
    Action.CONFIGURE_TARGETS: "Configure targets",
    Action.CHECK_TRACKING: "Check tracking",
    Action.CHECK_DELIVERY: "Not delivering",
    Action.ENDED: "Ended",
    Action.UNDER_DELIVERY: "Under-spending its budget",
    Action.CHECK_PACING: "Check budget pacing",
    Action.SCALE_PENDING: "Scale candidate - confirm",
    Action.EXPENSIVE_IMPRESSIONS: "Expensive impressions",
    Action.COST_RISE_SHARED: "Account-wide cost rise",
    Action.BUDGET_RAISED_COST: "Budget increase raised costs",
    Action.TEST_CREATIVE: "Test creative",
    Action.INVESTIGATE_AUDIENCE: "Investigate audience constraints",
    Action.INVESTIGATE_ECONOMICS: "Review target / offer",
    Action.CHECK_ARRIVAL: "Clicks not reaching the page",
    Action.INVESTIGATE_CONVERSION: "Destination converts poorly",
    Action.NOT_EVALUATED: "Not evaluated",
    # shared with the current engine
    Action.CUT: "Cut", Action.SCALE: "Scale", Action.KEEP: "Working", Action.WATCH: "Watch",
    Action.HOLD: "Too early to judge", Action.NEW_CREATIVE: "Needs a fresh asset",
    Action.IMPROVE_IMAGE_HEADLINE: "Improve image / headline", Action.IMPROVE_COPY_OFFER: "Improve ad copy / offer",
    Action.REVIEW_ALLOCATION: "Review allocation",
    Action.INVESTIGATE_VOLUME: "Investigate volume", Action.REVIEW_BUDGET: "Review budget",
    Action.INVESTIGATE_COST: "Investigate impression costs",
}

OWNER: dict[Action, Optional[str]] = {
    Action.CONFIGURE_TARGETS: "Account owner",
    Action.CHECK_TRACKING: "Ads manager",
    Action.CHECK_DELIVERY: "Ads manager",
    Action.UNDER_DELIVERY: "Ads manager",
    Action.CHECK_PACING: "Ads manager",
    Action.SCALE_PENDING: "Ads manager",
    Action.EXPENSIVE_IMPRESSIONS: "Ads manager",
    Action.COST_RISE_SHARED: "Ads manager",
    Action.BUDGET_RAISED_COST: "Ads manager",
    Action.TEST_CREATIVE: "Content",
    Action.INVESTIGATE_AUDIENCE: "Ads manager",
    Action.INVESTIGATE_ECONOMICS: "Ads manager",
    Action.CHECK_ARRIVAL: "Client success",
    Action.INVESTIGATE_CONVERSION: "Client success",
    Action.NOT_EVALUATED: "Ads manager",
    Action.CUT: "Ads manager",
    Action.SCALE: "Ads manager",
    Action.NEW_CREATIVE: "Content",
    Action.IMPROVE_IMAGE_HEADLINE: "Content",
    Action.IMPROVE_COPY_OFFER: "Content",
    Action.REVIEW_ALLOCATION: "Ads manager",
    Action.INVESTIGATE_VOLUME: "Ads manager", Action.REVIEW_BUDGET: "Ads manager",
    Action.INVESTIGATE_COST: "Ads manager",
}

ACTIONABLE: frozenset = frozenset({
    Action.CUT.value, Action.SCALE.value, Action.NEW_CREATIVE.value,
    Action.IMPROVE_IMAGE_HEADLINE.value, Action.IMPROVE_COPY_OFFER.value,
    Action.CONFIGURE_TARGETS.value, Action.CHECK_TRACKING.value, Action.CHECK_DELIVERY.value,
    Action.UNDER_DELIVERY.value, Action.CHECK_PACING.value, Action.SCALE_PENDING.value,
    Action.TEST_CREATIVE.value, Action.EXPENSIVE_IMPRESSIONS.value, Action.COST_RISE_SHARED.value,
    Action.BUDGET_RAISED_COST.value, Action.INVESTIGATE_AUDIENCE.value,
    Action.INVESTIGATE_ECONOMICS.value, Action.CHECK_ARRIVAL.value, Action.INVESTIGATE_CONVERSION.value,
    Action.NOT_EVALUATED.value,
    Action.INVESTIGATE_VOLUME.value, Action.REVIEW_BUDGET.value, Action.INVESTIGATE_COST.value,
    Action.REVIEW_ALLOCATION.value,
})

_CONF_RANK = {"high": 3, "medium": 2, "low": 1, "unknown": 0}

_PROVISIONAL_BLOCKER = "the target is provisional (board 7-day CPL), not an agreed target"


# --------------------------------------------------------------------------- #
# shapes
# --------------------------------------------------------------------------- #

@dataclass
class Finding:
    """One thing the engine observed, and what it would do about it."""

    rule_id: str
    observation: str
    proposed_action: Optional[str] = None
    cause_status: str = "observed"          # observed | hypothesis | verified | unknown
    confidence: str = "medium"              # high | medium | low | unknown
    metrics: dict = field(default_factory=dict)
    baseline: dict = field(default_factory=dict)
    missing_fields: list = field(default_factory=list)
    suppressed_reason: Optional[str] = None
    scope: str = "ad"

    def to_dict(self) -> dict:
        return {"rule_id": self.rule_id, "observation": self.observation,
                "proposed_action": self.proposed_action, "cause_status": self.cause_status,
                "confidence": self.confidence, "metrics": self.metrics, "baseline": self.baseline,
                "missing_fields": list(self.missing_fields),
                "suppressed_reason": self.suppressed_reason, "scope": self.scope}


@dataclass
class Context:
    """Everything about the ad's surroundings the engine needs, gathered by the caller."""

    #: Every ad in the same account this window, the judged ad included.
    peers: list
    targets: Targets
    window_days: int = 30
    #: Persistence flags from the previous evaluation of THIS ad: {code: first_seen_iso}.
    flags: dict = field(default_factory=dict)
    #: ad_change rows for this ad: dicts with change_type and detected_at.
    recent_changes: list = field(default_factory=list)
    #: An open status item on this ad is marked "Testing" - active remediation.
    testing: bool = False
    testing_since: Optional[str] = None
    #: "unavailable" until the comment check is on. Never an invented zero.
    comments_status: str = "unavailable"
    account_leads_stopped: Optional[dict] = None
    period: Optional[dict] = None


@dataclass
class Peer:
    """A peer baseline for one metric: the median, how it was built, how sure it is."""

    median: Optional[float] = None
    n: int = 0
    adsets: int = 0
    tier: int = 0           # 1 comparable peers | 3 wider account | 0 none
    dispersion: Optional[float] = None

    @property
    def usable(self) -> bool:
        return self.median is not None and self.median > 0

    @property
    def confidence(self) -> str:
        if not self.usable:
            return "unknown"
        if self.tier == 1:
            return "medium" if (self.dispersion or 0) > config.V2_DISPERSION_WIDE else "high"
        return "low"

    def describe(self) -> str:
        if not self.usable:
            return "no comparable peers"
        where = "comparable peers" if self.tier == 1 else "the wider account"
        return f"{where}, n={self.n}"

    def to_dict(self) -> dict:
        return {"median": self.median, "n": self.n, "adsets": self.adsets, "tier": self.tier,
                "dispersion": self.dispersion}


@dataclass
class Evaluation:
    """The output contract, Phase 2 subset."""

    action: Action
    reason: str
    reason_code: str
    confidence: str
    eligibility: str
    route: str
    cpl_state: str
    volume_state: str
    target_cpl: Optional[float]
    target_source: str
    findings: list = field(default_factory=list)
    secondary: Optional[Finding] = None
    gates_passed: list = field(default_factory=list)
    gates_failed: list = field(default_factory=list)
    blockers: list = field(default_factory=list)
    flags: dict = field(default_factory=dict)
    evidence: dict = field(default_factory=dict)
    execution: str = "recommendation_only"
    rule_version: str = RULE_VERSION
    #: Actions to be taken / Measurements / Analysis (app/engine/explain_v2.py), attached
    #: by evaluate() once the verdict is final. None only if the builder itself failed.
    explanation: Optional[dict] = None

    @property
    def owner(self) -> Optional[str]:
        return OWNER.get(self.action)

    @property
    def secondary_action(self) -> Optional[str]:
        return self.secondary.proposed_action if self.secondary else None

    def to_verdict(self) -> Verdict:
        """The same shape v1 produces, so every page that renders a Verdict renders this."""
        sec = None
        if self.secondary and self.secondary.proposed_action:
            sec = Verdict(action=Action(self.secondary.proposed_action),
                          reason=self.secondary.observation,
                          confidence=self.secondary.confidence)
        evidence = dict(self.evidence)
        if self.explanation:
            evidence["explanation"] = self.explanation
        return Verdict(action=self.action, reason=self.reason, confidence=self.confidence,
                       evidence=evidence, secondary=sec)

    def row_fields(self) -> dict:
        """The v2_* columns, for ad_current / ad_verdict / ad_state."""
        sec = self.secondary
        return {
            "v2_action": self.action.value,
            "v2_reason": stored_reason(self.reason),
            "v2_reason_code": self.reason_code,
            "v2_confidence": self.confidence,
            "v2_owner": self.owner,
            "v2_secondary_action": sec.proposed_action if sec else None,
            "v2_secondary_reason": stored_reason(sec.observation) if sec else None,
            "v2_secondary_confidence": sec.confidence if sec else None,
            "v2_eligibility": self.eligibility,
            "v2_route": self.route,
            "v2_cpl_state": self.cpl_state,
            "v2_volume_state": self.volume_state,
            "v2_target_cpl": self.target_cpl,
            "v2_target_source": self.target_source,
            "v2_findings": [f.to_dict() for f in self.findings],
            "v2_gates": {"passed": list(self.gates_passed), "failed": list(self.gates_failed)},
            "v2_execution": self.execution,
            "v2_blockers": list(self.blockers),
            "v2_flags": dict(self.flags),
            "v2_rule_version": self.rule_version,
            "v2_explanation": self.explanation,
        }


# --------------------------------------------------------------------------- #
# arithmetic helpers
# --------------------------------------------------------------------------- #

from app.engine.explain_v2 import money as _money, money0 as _money0, pct as _pct, ratio_text as _ratio_text  # noqa: E402


def _min_conf(*levels: str) -> str:
    used = [l for l in levels if l]
    if not used:
        return "low"
    return min(used, key=lambda l: _CONF_RANK.get(l, 0))


def wilson_upper(k: int, n: int, z: float = 1.96) -> Optional[float]:
    if n <= 0:
        return None
    p = k / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre + spread) / denom


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse(value) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _hours_since(value, now: datetime) -> Optional[float]:
    dt = _parse(value)
    if dt is None:
        return None
    return (now - dt).total_seconds() / 3600.0


def _testing_state(ctx: "Context", now: datetime) -> tuple[bool, str]:
    if not ctx.testing:
        return False, "none"
    since = _parse(ctx.testing_since)
    if since is None:
        return True, "an item is marked Testing (date not recorded)"
    days = (now - since).total_seconds() / 86400.0
    if days > config.V2_TESTING_MAX_DAYS:
        return False, (f"a Testing mark from {since.date().isoformat()} lapsed after "
                       f"{config.V2_TESTING_MAX_DAYS:.0f} days and no longer blocks")
    return True, f"an item is marked Testing since {since.date().isoformat()}"


# --------------------------------------------------------------------------- #
# facts about one ad
# --------------------------------------------------------------------------- #

def entries_of(ad: Ad) -> tuple[int, str]:
    """The conversion denominator and what it is: recorded landing-page views for a
    website destination, link clicks otherwise (a labelled, weaker fallback - Meta gives
    no form-open count)."""
    m = ad.metrics
    if ad.destination == "landing_page" and m.landing_page_views is not None:
        return int(m.landing_page_views), "landing_page_views"
    return int(m.clicks or 0), "link_clicks"


def conversion_rate(ad: Ad) -> Optional[float]:
    n, _basis = entries_of(ad)
    if n <= 0:
        return None
    return (ad.metrics.leads or 0) / n


def lag_hours(ad: Ad) -> float:
    return {"lead_form": config.V2_LAG_HOURS_LEAD_FORM,
            "landing_page": config.V2_LAG_HOURS_LANDING_PAGE,
            "message_thread": config.V2_LAG_HOURS_MESSAGE}.get(ad.destination or "", config.V2_LAG_HOURS_LEAD_FORM)


def _comparable(a: Ad, b: Ad) -> bool:
    """Same objective family and destination - website, form and message conversion
    rates are never pooled (draft, Baselines)."""
    return ((a.objective_family or None) == (b.objective_family or None)
            and (a.destination or None) == (b.destination or None))


def peer_stat(ad: Ad, peers: Iterable[Ad], value: Callable[[Ad], Optional[float]],
              ready: Callable[[Ad], bool], comparable: bool = True, fallback: bool = True) -> Peer:
    """The peer median of one metric, excluding the judged ad."""
    others = [p for p in peers if p.id != ad.id]

    def build(pool: list, tier: int) -> Optional[Peer]:
        vals = []
        adsets = set()
        for p in pool:
            if not ready(p):
                continue
            v = value(p)
            if v is None:
                continue
            vals.append(v)
            adsets.add(p.adset_id or p.id)
        if not vals:
            return None
        vals.sort()
        med = median(vals)
        disp = None
        if len(vals) >= 4 and med > 0:
            q1 = vals[len(vals) // 4]
            q3 = vals[(3 * len(vals)) // 4]
            disp = (q3 - q1) / med
        return Peer(median=med, n=len(vals), adsets=len(adsets), tier=tier, dispersion=disp)

    if comparable:
        t1 = build([p for p in others if _comparable(ad, p)], 1)
        if t1 and t1.n >= config.V2_PEER_MIN and t1.adsets >= config.V2_PEER_ADSETS:
            return t1
    if not fallback:
        return Peer()
    t3 = build(others, 3)
    if t3 and t3.n >= 3:
        return t3
    return Peer()


def band(value: Optional[float], peer: Peer) -> str:
    """high (>= 1.15x) | low (<= 0.85x) | neutral | unknown."""
    if value is None or not peer.usable:
        return "unknown"
    r = value / peer.median
    if r >= 1 + config.MARGIN:
        return "high"
    if r <= 1 - config.MARGIN:
        return "low"
    return "neutral"


def conversion_label(value: Optional[float], peer: Peer) -> str:
    """poor / severely_poor / strong / in_band / unknown, against comparable peers."""
    if value is None or not peer.usable:
        return "unknown"
    r = value / peer.median
    if r <= config.V2_SEVERE_RATIO:
        return "severely_poor"
    if r <= 1 - config.MARGIN:
        return "poor"
    if r >= 1 + config.MARGIN:
        return "strong"
    return "in_band"


def cpl_state_of(m: Metrics, t: Targets) -> str:
    if not t.has_cpl:
        return "unknown"
    if (m.leads or 0) > 0:
        return "met" if (m.cpl or 0) <= t.target_cpl else "missed"
    if (m.spend or 0) > 0:
        return "missed"
    return "unknown"


def expected_leads(t: Targets, window_days: int, period: Optional[dict] = None) -> Optional[float]:
    if not t.has_volume or not t.lead_period_days:
        return None
    if period and period.get("days_in_period"):
        return t.lead_target * float(period.get("days_elapsed", 0)) / float(period["days_in_period"])
    return t.lead_target * window_days / float(t.lead_period_days)


def usable_period(t: Targets, period: Optional[dict]) -> Optional[dict]:
    """The period to date, when there is a lead target to hold it to and the pull
    carried a lead count; else None and the window's rate stands in."""
    if not (period and t.has_volume) or period.get("leads") is None or not period.get("days_in_period"):
        return None
    return period


def volume_text(t: Targets, window_days: int, leads: int, expected: Optional[float], state: str,
                period: Optional[dict], form: str = "clause") -> str:
    """The client's volume in words. `form` "clause": "the client's 412 leads so far this
    month meet the 384.0 expected by the 24th (target 480 per month)"; "sentence": "The
    client has 412 leads so far this month against 384.0 expected by the 24th (...)"."""
    exp = f"{(expected or 0):,.1f}"
    verb = "meet" if state == "met" else "fall short of"
    if period:
        if period.get("kind") == "calendar_month":
            when, by = "so far this month", f"by the {_ordinal(int(period.get('days_elapsed', 0)))}"
            target = f"target {t.lead_target} per month"
        else:
            when = f"in the last {period.get('days_in_period')} days"
            by = f"for {period.get('days_in_period')} days"
            target = f"target {t.lead_target}/{t.lead_period_days}d"
        if form == "sentence":
            return f"The client has {leads} leads {when} against {exp} expected {by} ({target})"
        return f"the client's {leads} leads {when} {verb} the {exp} expected {by} ({target})"
    rate = f"rate of {t.lead_target}/{t.lead_period_days}d"
    if form == "sentence":
        return f"The client has {leads} leads against {exp} expected over {window_days} days ({rate})"
    return f"the client's {leads} leads {verb} the {exp} expected over {window_days} days ({rate})"


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def client_leads(peers: Iterable[Ad]) -> int:
    """Leads across every ad in the account this window - the scope a client-level
    volume target belongs to. The draft is explicit: never charge one ad with the
    whole client's quota."""
    return int(sum((p.metrics.leads or 0) for p in peers))


def volume_state_of(leads_at_scope: int, t: Targets, window_days: int, period: Optional[dict] = None) -> str:
    exp = expected_leads(t, window_days, period)
    if exp is None:
        return "unknown"
    if exp <= 0:
        return "not_due"
    return "met" if leads_at_scope >= exp else "missed"


def budget_scope(ad: Ad, peers: Iterable[Ad]) -> tuple[list, str]:
    """The ads that share the budget governing this ad - the campaign's when the budget
    is the campaign's, else the ad set's - and the scope's name."""
    kind = ad.adset_budget_kind or ""
    if kind.startswith("campaign"):
        scope = [p for p in peers if p.campaign_id and p.campaign_id == ad.campaign_id]
        label = "campaign"
    else:
        scope = [p for p in peers if p.adset_id and p.adset_id == ad.adset_id]
        label = "ad set"
    return (scope or [ad]), label


def utilization(ad: Ad, peers: Iterable[Ad], window_days: int, now: Optional[datetime] = None,
                budget_changed: bool = False) -> tuple[Optional[float], Optional[str], str, bool]:
    """Spend against the budget at the scope that OWNS it, over the days it was
    available: (utilisation, scope, note, estimated).
    """
    budget, kind = ad.adset_budget, (ad.adset_budget_kind or "")
    if budget is None or not kind:
        return None, None, "no daily budget recorded on the ad set or campaign", False
    if "lifetime" in kind:
        return None, kind, "lifetime budget - nothing to pace a window against", False
    if ad.adset_scheduled:
        return None, kind, "the ad set runs on a daypart schedule - its budget is not a calendar day's", False
    scope, label = budget_scope(ad, peers)
    spend = sum((p.metrics.spend or 0.0) for p in scope)
    now = now or utcnow()
    starts = [p.created_at for p in scope if p.created_at and p.created_at_known]
    if not starts and ad.adset_start_at is None:
        return None, label, "no creation or start time is known for the scope, so the days available cannot be counted", False
    start = min(starts) if starts else ad.adset_start_at
    since = "the oldest ad's creation"
    if ad.adset_start_at is not None and ad.adset_start_at > start:
        start, since = ad.adset_start_at, "the ad set's scheduled start"
    if start >= now:
        return None, label, "the scope started after the window closed; nothing to pace yet", False
    live_h = (now - start).total_seconds() / 3600.0
    days_live = max(1.0, min(float(window_days), live_h / 24.0))
    available = budget * days_live
    if available <= 0:
        return None, label, "budget reads as zero", False
    note = (f"{label} spent {_money0(spend)} of {_money0(available)} available over {days_live:.0f} day(s) "
            f"from {since}")
    if budget_changed:
        note += "; a budget change was recorded inside the window, so this is an estimate"
    return spend / available, label, note, budget_changed


def owner_economics(ad: Ad, peers: Iterable[Ad]) -> dict:
    scope, label = budget_scope(ad, peers)
    spend = sum((p.metrics.spend or 0.0) for p in scope)
    leads = sum((p.metrics.leads or 0) for p in scope)
    return {"scope": label, "ads": len(scope), "spend": spend, "leads": leads,
            "cpl": (spend / leads) if leads else None}


def mature_view(ad: Ad, now: datetime) -> tuple[Metrics, dict]:
    m = ad.metrics
    lag = lag_hours(ad)
    days = m.recent_days or ()
    excluded = []
    for d in days:
        day = _parse(f"{d.date}T00:00:00+00:00")
        if day is not None and day + timedelta(days=1, hours=lag) > now:
            excluded.append(d)
    note = {"available": bool(days), "lag_hours": lag, "excluded_days": len(excluded),
            "through": None, "spend": m.spend, "leads": m.leads, "cpl": m.cpl}
    if days:
        first_out = min(d.date for d in excluded) if excluded else None
        note["through"] = ((_parse(f"{first_out}T00:00:00+00:00") - timedelta(days=1)).date().isoformat()
                           if first_out else max(d.date for d in days))
    if not excluded:
        return m, note
    spend = max(0.0, m.spend - sum(d.spend for d in excluded))
    leads = max(0, m.leads - sum(d.leads for d in excluded))
    impressions = max(0, m.impressions - sum(d.impressions for d in excluded))
    clicks = max(0, m.clicks - sum(d.clicks for d in excluded))
    lpv = (max(0, m.landing_page_views - sum((d.landing_page_views or 0) for d in excluded))
           if m.landing_page_views is not None else None)
    mm = replace(m, spend=spend, leads=leads, impressions=impressions, clicks=clicks,
                 landing_page_views=lpv, recent_days=None)
    note.update({"spend": mm.spend, "leads": mm.leads, "cpl": mm.cpl})
    return mm, note


# --------------------------------------------------------------------------- #
# the engine
# --------------------------------------------------------------------------- #

def _prior_dict(prior: Optional[Metrics]) -> Optional[dict]:
    if prior is None:
        return None
    return {"spend": prior.spend, "impressions": prior.impressions, "clicks": prior.clicks, "leads": prior.leads,
            "cpl": prior.cpl, "cpm": prior.cpm, "ctr": prior.ctr}


def evaluate(ad: Ad, ctx: Context, now: Optional[datetime] = None) -> Evaluation:
    """One ad, one Evaluation, its explanation attached. Never raises; never acts."""
    now = now or utcnow()
    ev = _evaluate(ad, ctx, now)
    mature = (ev.evidence or {}).get("mature") or {}
    if mature.get("excluded_days") and ev.action not in _NO_SECONDARY:
        ev.reason = stored_reason(
            ev.reason.rstrip() + f" Economics on mature data through {mature.get('through')}: the last "
            f"{mature['excluded_days']} day(s) sit inside the {mature['lag_hours']:.0f}h conversion lag and are "
            "left out.")
    try:
        from app.engine import explain_v2
        ev.explanation = explain_v2.build(ev, ad, ctx, now)
    except Exception:
        # The verdict stands. A failed explanation is a logged gap, never a failed
        # evaluation - the flat sentence still carries the diagnosis.
        log.exception("v2: explanation failed for ad %s", ad.id)
        ev.explanation = None
    return ev


def _evaluate(ad: Ad, ctx: Context, now: datetime) -> Evaluation:
    t = ctx.targets
    m = ad.metrics
    peers = list(ctx.peers) or [ad]
    clock = min(now, ad.window_end) if ad.window_end is not None else now
    findings: list[Finding] = []
    passed: list[str] = []
    failed: list[str] = []
    blockers: list[str] = []
    evidence: dict = {
        "spend": m.spend, "impressions": m.impressions, "clicks": m.clicks, "clicks_all": m.clicks_all,
        "leads": m.leads, "cpl": m.cpl, "cpm": m.cpm, "ctr": m.ctr, "ctr_all": m.ctr_all,
        "frequency": ad.frequency, "prior_frequency": ad.prior_frequency,
        "target_cpl": t.target_cpl, "target_source": t.target_source, "target_text": t.describe(),
        "lead_target": t.lead_target, "lead_period_days": t.lead_period_days,
        "window_days": ctx.window_days, "lag_hours_default": lag_hours(ad),
        "age_hours": round(ad.age_hours(clock), 1), "destination": ad.destination,
        "window_end": _iso(ad.window_end) if ad.window_end is not None else None,
        "prior": _prior_dict(ad.prior),
    }

    mm, mature = mature_view(ad, now)
    evidence["mature"] = mature
    cpl_state = cpl_state_of(mm, t)
    period = usable_period(t, ctx.period)
    window_leads = client_leads(peers)
    scope_leads = int(period["leads"]) if period else window_leads
    volume_state = volume_state_of(scope_leads, t, ctx.window_days, period)
    exp_leads = expected_leads(t, ctx.window_days, period)
    evidence.update({"cpl_state": cpl_state, "volume_state": volume_state, "expected_leads": exp_leads,
                     "client_leads": scope_leads, "window_client_leads": window_leads,
                     "volume_basis": "period" if period else "rate", "volume_period": period})

    entries, entry_basis = entries_of(ad)
    conv = conversion_rate(ad)
    cost_ready = m.impressions >= config.V2_IMPRESSION_FLOOR
    click_ready = m.clicks >= config.V2_CLICK_FLOOR
    conversion_ready = entries >= config.V2_ENTRY_FLOOR
    arrival_ready = (ad.destination == "landing_page" and m.clicks >= config.V2_CLICK_FLOOR
                     and m.landing_page_views is not None)
    exposure_ok = bool(t.has_cpl and mm.spend >= config.V2_LOSS_EXPOSURE_X * t.target_cpl)
    test_budget_exhausted = bool(t.has_cpl and 0 < mm.leads < config.V2_LEAD_FLOOR
                                 and mm.spend >= config.V2_TEST_BUDGET_X * t.target_cpl
                                 and mm.cpl is not None and mm.cpl >= config.V2_CUT_CPL_X * t.target_cpl)
    economics_ready = ((mm.leads >= config.V2_LEAD_FLOOR) or (mm.leads == 0 and mm.spend > 0 and exposure_ok)
                       or test_budget_exhausted)

    imp_floor = config.V2_IMPRESSION_FLOOR
    cpm_peer = peer_stat(ad, peers, lambda p: p.metrics.cpm, lambda p: p.metrics.impressions >= imp_floor)
    ctr_peer = peer_stat(ad, peers, lambda p: p.metrics.ctr, lambda p: p.metrics.impressions >= imp_floor)
    ctr_all_peer = peer_stat(ad, peers, lambda p: p.metrics.ctr_all, lambda p: p.metrics.impressions >= imp_floor)
    conv_peer = peer_stat(ad, peers, conversion_rate,
                          lambda p: entries_of(p)[0] >= config.V2_ENTRY_FLOOR, fallback=False)
    lpv_peer = peer_stat(ad, peers, lambda p: p.metrics.lpv_rate,
                         lambda p: p.destination == "landing_page" and p.metrics.clicks >= config.V2_CLICK_FLOOR)

    cpm_band = band(m.cpm, cpm_peer) if cost_ready else "unknown"
    # Link CTR: the click floor, or the Wilson exception - very low CTR must not hide
    # behind a low click count forever. Only a LOW finding can come from the exception.
    ctr_band = "unknown"
    ctr_wilson = False
    if cost_ready:
        if click_ready:
            ctr_band = band(m.ctr, ctr_peer)
        elif ctr_peer.usable:
            ub = wilson_upper(m.clicks, m.impressions)
            if ub is not None and ub < ctr_peer.median * (1 - config.MARGIN):
                ctr_band = "low"
                ctr_wilson = True
    ctr_all_band = band(m.ctr_all, ctr_all_peer) if (cost_ready and click_ready) else "unknown"
    conv_label = conversion_label(conv, conv_peer) if conversion_ready else "unknown"
    lpv = m.lpv_rate
    evidence.update({
        "cpm_band": cpm_band, "ctr_band": ctr_band, "ctr_all_band": ctr_all_band, "ctr_wilson": ctr_wilson,
        "conversion": conv, "conversion_label": conv_label, "entries": entries, "entry_basis": entry_basis,
        "lpv_rate": lpv, "exposure_ok": exposure_ok, "test_budget_exhausted": test_budget_exhausted,
        "cpm_peer": cpm_peer.to_dict(), "ctr_peer": ctr_peer.to_dict(), "ctr_all_peer": ctr_all_peer.to_dict(),
        "conv_peer": conv_peer.to_dict(), "lpv_peer": lpv_peer.to_dict(),
        "ready": {"cost": cost_ready, "click": click_ready, "conversion": conversion_ready,
                  "arrival": arrival_ready, "economics": economics_ready},
    })

    # ---- changes and cooldown --------------------------------------------------- #
    cooldown = False
    unverified_edit = False
    budget_increase_in_window = False
    budget_change_in_window = False
    for c in ctx.recent_changes or []:
        h = _hours_since(c.get("detected_at"), now)
        if h is None:
            continue
        kind = c.get("change_type")
        if kind in _COOLDOWN_CHANGES and h < config.V2_COOLDOWN_HOURS:
            cooldown = True
        if kind == "edited" and h < config.V2_COOLDOWN_HOURS:
            unverified_edit = True
        if kind == "budget_increased" and h <= ctx.window_days * 24:
            budget_increase_in_window = True
        if kind in ("budget_increased", "budget_decreased") and h <= ctx.window_days * 24:
            budget_change_in_window = True
    since_edit = ad.hours_since_edit(now)
    if (since_edit is not None and since_edit < config.V2_COOLDOWN_HOURS and ad.last_edited_at
            and ad.created_at and (ad.last_edited_at - ad.created_at) > timedelta(hours=1)):
        unverified_edit = True
    if unverified_edit:
        blockers.append("changed in the last 48h - change type unverified (updated_time only)")
        findings.append(Finding("change_unverified",
                                "Meta's last-edited time moved within 48h; without a change log the type is unknown, "
                                "so automatic cut and scale are blocked until it is resolved.",
                                None, "unknown", "medium", missing_fields=["change_log"]))
    evidence["changes"] = {"cooldown": cooldown, "unverified_edit": unverified_edit,
                           "budget_increase_in_window": budget_increase_in_window,
                           "budget_change_in_window": budget_change_in_window,
                           "hours_since_edit": None if since_edit is None else round(since_edit, 1)}
    testing, testing_detail = _testing_state(ctx, now)
    evidence["testing"] = testing
    evidence["testing_detail"] = testing_detail
    evidence["comments_status"] = ctx.comments_status

    # ---- persistence flags ------------------------------------------------------ #
    decline_now = False
    if economics_ready and cpl_state == "missed":
        if mm.leads > 0 and ad.prior is not None and ad.prior.cpl and mm.cpl is not None:
            decline_now = mm.cpl >= (1 + config.V2_DETERIORATION) * ad.prior.cpl
        elif mm.leads == 0 and exposure_ok:
            decline_now = True
    util, util_scope, util_note, util_estimated = utilization(ad, peers, ctx.window_days, clock,
                                                              budget_change_in_window)
    headroom_ok = bool(t.has_cpl and mm.cpl is not None and mm.cpl <= config.V2_SCALE_HEADROOM * t.target_cpl)
    owner = owner_economics(ad, peers)
    owner_headroom_ok = bool(t.has_cpl and owner["leads"] >= config.V2_LEAD_FLOOR and owner["cpl"] is not None
                             and owner["cpl"] <= config.V2_SCALE_HEADROOM * t.target_cpl)
    evidence["owner"] = {**owner, "headroom_ok": owner_headroom_ok}
    scale_ready_now = bool(util is not None and util >= config.V2_UTIL_HIGH and not util_estimated
                           and mm.leads >= config.V2_LEAD_FLOOR and headroom_ok and owner_headroom_ok)
    active_codes = {
        "cpl_missed": economics_ready and cpl_state == "missed",
        "declined": decline_now,
        "scale_ready": scale_ready_now,
    }
    flags_out: dict = {}
    persistent: dict = {}
    for code, active in active_codes.items():
        if not active:
            continue
        first = (ctx.flags or {}).get(code) or _iso(now)
        flags_out[code] = first
        h = _hours_since(first, now)
        persistent[code] = bool(h is not None and h >= config.V2_PERSIST_HOURS)
    evidence["utilization"] = util
    evidence["utilization_scope"] = util_scope
    evidence["utilization_note"] = util_note
    evidence["persistent"] = persistent
    evidence["scale_checks"] = [
        {"check": f"ad set spending {config.V2_UTIL_HIGH:.0%}+ of its budget",
         "ok": bool(util is not None and util >= config.V2_UTIL_HIGH), "detail": util_note},
        {"check": "an agreed cost-per-lead target, not the board's figure", "ok": bool(t.configured),
         "detail": t.describe()},
        {"check": f"{config.V2_LEAD_FLOOR}+ leads", "ok": mm.leads >= config.V2_LEAD_FLOOR, "detail": f"{mm.leads} leads"},
        {"check": f"CPL under {config.V2_SCALE_HEADROOM:.0%} of target", "ok": headroom_ok,
         "detail": (f"{_money(mm.cpl)} against {_money(config.V2_SCALE_HEADROOM * t.target_cpl)}"
                    if t.has_cpl and mm.cpl is not None else "no cost per lead to compare")},
        {"check": f"the {owner['scope']} that owns the budget under {config.V2_SCALE_HEADROOM:.0%} of target on "
                  f"{config.V2_LEAD_FLOOR}+ pooled leads", "ok": owner_headroom_ok,
         "detail": f"{owner['scope']}: {owner['leads']} leads at {_money(owner['cpl'])} across {owner['ads']} ad(s)"},
        {"check": f"a candidate across two evaluations {config.V2_PERSIST_HOURS:.0f}h apart",
         "ok": bool(persistent.get("scale_ready")),
         "detail": (f"first seen {flags_out['scale_ready'][:16]}" if "scale_ready" in flags_out else "not a candidate yet")},
        {"check": "no unverified change in 48h", "ok": not unverified_edit,
         "detail": "changed within 48h, type unknown" if unverified_edit else "none"},
        {"check": "no open item marked Testing", "ok": not testing, "detail": testing_detail},
        {"check": "utilisation measured, not estimated", "ok": not util_estimated,
         "detail": ("a budget change was recorded inside the window" if util_estimated
                    else "no budget change in the window")},
    ]

    # ---- funnel findings (two-pass: computed before the primary) ---------------- #
    _funnel_findings(ad, m, findings, conv, conv_label, conv_peer, conversion_ready, entries, entry_basis,
                     arrival_ready, lpv_peer, peers)
    findings.append(Finding("lead_quality", "Lead quality unknown: no CRM outcomes are connected, so qualified, "
                            "disqualified and unassessed leads cannot be told apart.",
                            None, "unknown", "unknown", missing_fields=["crm_outcomes"], suppressed_reason="unavailable"))
    if ctx.comments_status != "available":
        findings.append(Finding("comments", "Comments were not checked (the check is off); this is unavailable, "
                                "not a clean bill.", None, "unknown", "unknown",
                                missing_fields=["comments"], suppressed_reason="unavailable"))

    def result(action: Action, reason: str, code: str, conf: str, eligibility: str, route: str,
               secondary_ok: bool = True) -> Evaluation:
        ev = Evaluation(action=action, reason=reason, reason_code=code, confidence=conf,
                        eligibility=eligibility, route=route, cpl_state=cpl_state, volume_state=volume_state,
                        target_cpl=t.target_cpl, target_source=t.target_source, findings=findings,
                        gates_passed=passed, gates_failed=failed, blockers=blockers, flags=flags_out,
                        evidence=evidence)
        ev.secondary = _select_secondary(ev, secondary_ok)
        log.info("v2 ad=%s account=%s action=%s code=%s secondary=%s conf=%s eligibility=%s route=%s",
                 ad.id, ad.account.id, ev.action.value, ev.reason_code, ev.secondary_action, ev.confidence,
                 ev.eligibility, ev.route)
        return ev

    if m.spend > 0 and m.impressions <= 0:
        failed.append("tracking")
        return result(Action.CHECK_TRACKING,
                      f"Meta reports {_money(m.spend)} spent with no impressions in the window - the figures "
                      "contradict each other, so no performance conclusion is drawn.",
                      "contradictory_data", "high", "blocked", "unknown", secondary_ok=False)
    passed.append("tracking")
    ended_at = ad.schedule_end()
    if ended_at is not None and ended_at <= now:
        failed.append("ended")
        days_ago = (now - ended_at).total_seconds() / 86400.0
        spent = f" It spent {_money0(m.spend)} in the window before ending." if m.spend > 0 else ""
        return result(Action.ENDED,
                      f"The ad set's schedule ended on {ended_at.date().isoformat()} ({days_ago:.0f} days ago); "
                      f"Meta still lists the ad as active, but it cannot deliver.{spent} Nothing to judge; "
                      "archive it when tidying the account.",
                      "schedule_ended", "high", "blocked", "unknown", secondary_ok=False)
    passed.append("ended")

    # 2. nothing to judge against at all
    if not t.has_cpl and not t.has_volume:
        failed.append("targets")
        return result(Action.CONFIGURE_TARGETS,
                      "No cost-per-lead or lead-volume target is recorded for this client, and the board has no "
                      "7-day CPL to stand in. Enter the targets to unlock the business judgement; the cost, click "
                      "and funnel observations are kept as findings.",
                      "no_targets", "high", "partial", "unknown", secondary_ok=False)
    passed.append("targets")
    if not t.configured:
        findings.append(Finding("configure_targets",
                                "No agreed cost-per-lead target is configured; the board's 7-day CPL stands in as a "
                                "provisional reference, so cut and scale stay blocked."
                                if t.has_cpl else "No cost-per-lead target of any kind; cost per lead is not judged.",
                                Action.CONFIGURE_TARGETS.value, "observed", "high",
                                missing_fields=["target_cpl"], suppressed_reason="configuration"))
        blockers.append(_PROVISIONAL_BLOCKER if t.has_cpl else "no cost-per-lead target")
    if not t.has_volume:
        findings.append(Finding("configure_volume_target", "No lead-volume target is configured, so volume was not judged.",
                                Action.CONFIGURE_TARGETS.value, "observed", "high",
                                missing_fields=["lead_target"], suppressed_reason="configuration"))

    # 3. no impressions
    age_h = ad.age_hours(clock)
    if m.impressions <= 0:
        failed.append("delivery")
        if age_h < config.V2_MIN_AGE_HOURS:
            return result(Action.HOLD, f"No impressions yet and only {age_h:.0f}h old - delivery is not yet expected.",
                          "no_delivery_yet", "high", "eligible", "unknown", secondary_ok=False)
        return result(Action.CHECK_DELIVERY,
                      f"No impressions in the window although the ad has been active for {age_h / 24:.0f} days. "
                      "Check the ad's and ad set's status, schedule, budget and any delivery restriction; an ad is "
                      "not held forever on zero impressions.",
                      "no_impressions_active", "high", "eligible", "unknown", secondary_ok=False)
    passed.append("delivery")

    # 4. age
    if age_h < config.V2_MIN_AGE_HOURS:
        failed.append("age")
        return result(Action.HOLD, f"Under {config.V2_MIN_AGE_HOURS:.0f}h old - day-one figures are noise; "
                      "there is no early exception.", "too_young", "high", "eligible", "unknown", secondary_ok=False)
    passed.append("age")

    stopped = ctx.account_leads_stopped
    if stopped and m.spend > 0:
        failed.append("measurement")
        return result(Action.CHECK_TRACKING,
                      f"Across the account, leads went from {stopped.get('prior_leads', 0)} in the prior window "
                      f"to none in this one while {_money0(stopped.get('spend'))} was spent; this ad spent "
                      f"{_money0(m.spend)} for none. Either the measurement broke (pixel, form or event) or every "
                      "ad stopped converting at once, and the first is far more likely - check it before any "
                      "loss verdict, and mark this item done once checked.", "leads_stopped_account_wide",
                      "medium", "blocked", "unknown", secondary_ok=False)
    passed.append("measurement")

    # 5. verified material change
    if cooldown:
        failed.append("cooldown")
        return result(Action.HOLD, f"A budget, ad-set or relaunch change was recorded within the last "
                      f"{config.V2_COOLDOWN_HOURS:.0f}h - the ad is re-learning; performance is not judged on mixed data.",
                      "change_cooldown", "high", "eligible", "unknown", secondary_ok=False)
    passed.append("cooldown")

    # 6. mature data for at least one diagnostic
    if not any((cost_ready, click_ready, conversion_ready, arrival_ready, economics_ready)):
        failed.append("sample")
        need = [f"{m.impressions:,} of {config.V2_IMPRESSION_FLOOR:,} impressions"]
        if mm.leads > 0:
            need.append(f"{mm.leads} of {config.V2_LEAD_FLOOR} leads")
        elif t.has_cpl:
            need.append(f"{_money0(mm.spend)} of {_money0(config.V2_LOSS_EXPOSURE_X * t.target_cpl)} spend "
                        f"({config.V2_LOSS_EXPOSURE_X:.0f}x target) with no leads")
        return result(Action.HOLD, "Not enough mature data for any diagnostic yet: " + "; ".join(need) + ".",
                      "insufficient_sample", "high", "eligible", "unknown", secondary_ok=False)
    passed.append("sample")

    # 7. both targets met -> exempt, on a real sample
    if cpl_state == "met" and volume_state == "met":
        passed.append("targets_met")
        both = (f"Cost per lead {_money(mm.cpl)} on {mm.leads} leads is under {t.describe()}, and "
                f"{volume_text(t, ctx.window_days, scope_leads, exp_leads, volume_state, period)}.")
        if mm.leads >= config.V2_LEAD_FLOOR and t.configured:
            return result(Action.KEEP, both + " Both targets met; exempt from diagnosis.",
                          "targets_met", "high", "exempt", "exempt")
        if mm.leads >= config.V2_LEAD_FLOOR:
            return result(Action.KEEP, both + " Both are met against a provisional figure, not an agreed "
                          "target, so the ad is not counted exempt; enter the agreed target.",
                          "targets_met_provisional_target", "medium", "partial", "both_met_provisional")
        return result(Action.KEEP, both + f" Both targets met so far, on {mm.leads} of the {config.V2_LEAD_FLOOR} "
                      "leads it takes to count as exempt; provisional.",
                      "targets_met_provisional", "low", "eligible", "cpl_met")

    # ---- route -------------------------------------------------------------------- #
    if not t.has_cpl:
        if volume_state == "missed":
            route = "volume_only"
        elif volume_state in ("met", "not_due"):
            route = "volume_met_no_cpl"
        else:
            route = "unknown"
    elif cpl_state == "met" and volume_state == "missed":
        route = "volume_only"
    elif cpl_state == "missed" and volume_state == "missed":
        route = "both"
    elif cpl_state == "missed":
        route = "efficiency_only"
    elif cpl_state == "met":
        route = "cpl_met"
    else:
        route = "unknown"
    eligibility = "eligible" if (t.configured and t.has_volume) else "partial"
    evidence["route"] = route

    if route == "unknown":
        why = ("nothing has been spent" if m.spend <= 0
               else "the lead-volume target has no period, so neither target can be judged")
        return result(Action.HOLD, f"Nothing to judge yet: {_money(m.spend)} spent and {m.leads} leads against "
                      f"{t.describe()}; {why}.", "nothing_to_judge", "high", eligibility, route, secondary_ok=False)

    if route == "volume_met_no_cpl":
        vol = (volume_text(t, ctx.window_days, scope_leads, exp_leads, volume_state, period)
               if volume_state == "met" else "the volume target is not yet due")
        return result(Action.KEEP, f"No cost-per-lead target is configured, so cost per lead ({_money(mm.cpl)} on "
                      f"{mm.leads} leads) was not judged; {vol}.", "volume_met_no_cpl", "medium", eligibility, route)

    if route == "cpl_met":
        # CPL met, volume not judged. Not exempt - the volume side is unknown - but nothing
        # on the dimension we CAN assess is wrong. Never "Working" loosely: the sentence
        # says exactly what was and was not judged, and how many leads it rests on.
        conf = "high" if t.configured else "medium"
        vol = ("no lead-volume target is configured, so volume was not judged" if volume_state == "unknown"
               else "the volume target is not yet due")
        sample = ""
        if mm.leads < config.V2_LEAD_FLOOR:
            conf = "low"
            sample = f" On {mm.leads} leads this is provisional until {config.V2_LEAD_FLOOR}."
        return result(Action.KEEP, f"Cost per lead {_money(mm.cpl)} on {mm.leads} leads is under {t.describe()}; {vol}.{sample}",
                      "cpl_met_volume_unknown", conf, eligibility, route)

    # ---- Stage 2: overrides -------------------------------------------------------- #
    override = _overrides(ad, m, t, ctx, findings, cpl_state, economics_ready, decline_now, persistent,
                          unverified_edit, peers, mm)
    if override is not None:
        action, reason, code, conf = override
        ev = result(action, reason, code, conf, eligibility, route)
        return _economic_safeguards(ev, ad, mm, t, ctx, economics_ready, exposure_ok, persistent, unverified_edit,
                                    testing, testing_detail, test_budget_exhausted)

    # ---- Stage 3A: volume route ---------------------------------------------------- #
    if route == "volume_only":
        action, reason, code, conf = _volume_route(ad, m, t, ctx, util, util_scope, util_note, exp_leads,
                                                   scope_leads, persistent, unverified_edit, blockers,
                                                   scale_ready_now, testing, testing_detail, util_estimated,
                                                   mm, owner, owner_headroom_ok, period)
        return result(action, reason, code, conf, eligibility, route)

    # ---- Stage 3B: efficiency route (CPL missed) ------------------------------------ #
    if route == "both":
        # The volume side is kept as a finding when there is something to DO about it
        # (under-spending, unmeasurable pacing) so it can ride as the secondary.
        v_action, v_reason, _c, v_conf = _volume_route(ad, m, t, ctx, util, util_scope, util_note, exp_leads,
                                                       scope_leads, persistent, unverified_edit, [], scale_ready_now,
                                                       testing, testing_detail, util_estimated, mm, owner,
                                                       owner_headroom_ok, period)
        if v_action in (Action.UNDER_DELIVERY, Action.CHECK_PACING):
            findings.append(Finding("volume_shortfall", v_reason, v_action.value, "observed", v_conf, scope="budget"))
    action, reason, code, conf = _efficiency_route(
        ad, m, t, ctx, peers, findings, cpm_band, ctr_band, ctr_all_band, conv_label, conv, conv_peer,
        cpm_peer, ctr_peer, ctr_all_peer, conversion_ready, entries, entry_basis, economics_ready,
        budget_increase_in_window, arrival_ready, mm)
    ev = result(action, reason, code, conf, eligibility, route)
    return _economic_safeguards(ev, ad, mm, t, ctx, economics_ready, exposure_ok, persistent, unverified_edit,
                                    testing, testing_detail, test_budget_exhausted)


# --------------------------------------------------------------------------- #
# stage 2
# --------------------------------------------------------------------------- #

def _overrides(ad, m, t, ctx, findings, cpl_state, economics_ready, decline_now, persistent, unverified_edit,
               peers, mm=None) -> Optional[tuple]:
    mm = mm or m                     # the mature view for the economics; `m` for the click figures
    prior = ad.prior
    was_performing = bool(prior is not None and prior.spend > 0 and prior.leads >= config.V2_LEAD_FLOOR
                          and t.has_cpl and prior.cpl is not None and prior.cpl <= t.target_cpl)
    has_declined = bool(decline_now and persistent.get("declined"))
    if was_performing:
        findings.append(Finding("was_performing",
                                f"In the prior {ctx.window_days}-day window this ad made {prior.leads} leads at "
                                f"{_money(prior.cpl)}, at or under {t.describe()}.",
                                None, "observed", "high" if t.configured else "medium",
                                metrics={"prior_leads": prior.leads, "prior_cpl": prior.cpl}))
    if was_performing and decline_now and not has_declined:
        findings.append(Finding("decline_provisional",
                                "Cost per lead has risen at least a quarter against the prior window; a second "
                                "evaluation with new data is needed before the decline counts.",
                                None, "observed", "medium"))
    elif (was_performing and cpl_state == "missed" and 0 < mm.leads < config.V2_LEAD_FLOOR
          and mm.cpl is not None and prior.cpl and mm.cpl >= (1 + config.V2_DETERIORATION) * prior.cpl):
        # 1-9 leads: the trend is worth recording, and it supports no override (draft, Stage 2).
        findings.append(Finding("decline_trend_provisional",
                                f"Cost per lead {_money(mm.cpl)} is at least a quarter above the prior window's "
                                f"{_money(prior.cpl)}, but on {mm.leads} leads the trend is provisional and supports "
                                "no fatigue override.", None, "observed", "low"))
    if not (was_performing and has_declined):
        return None

    freq_up = (ad.prior_frequency is not None and ad.frequency is not None
               and ad.frequency >= (1 + config.V2_DETERIORATION) * ad.prior_frequency)
    ctr_down = (prior.ctr is not None and m.ctr is not None and m.ctr <= (1 - config.V2_DETERIORATION) * prior.ctr)
    decline_txt = (f"CPL {_money(mm.cpl)} against {_money(prior.cpl)} before" if mm.cpl is not None
                   else f"no leads on {_money0(mm.spend)} after {prior.leads} leads before")

    # Siblings: if the whole ad set is sliding, the creative is not the story.
    sibs = [p for p in peers if p.id != ad.id and p.adset_id and p.adset_id == ad.adset_id and p.prior is not None
            and p.prior.ctr and p.metrics.ctr is not None]
    sib_down = [p for p in sibs if p.metrics.ctr <= (1 - config.V2_DETERIORATION) * p.prior.ctr]
    shared = len(sibs) >= 2 and len(sib_down) * 2 >= len(sibs)

    if freq_up and ctr_down and not unverified_edit and not shared:
        reason = (f"Was performing ({prior.leads} leads at {_money(prior.cpl)}), has declined ({decline_txt}), "
                  f"and the pattern fits fatigue: frequency {ad.prior_frequency:.1f} -> {ad.frequency:.1f} while "
                  f"link CTR fell {_pct(prior.ctr)} -> {_pct(m.ctr)}. Test a fresh asset in the same concept "
                  "family; fatigue is the hypothesis, not a proven cause.")
        findings.append(Finding("fatigue", reason, Action.NEW_CREATIVE.value, "hypothesis", "medium",
                                metrics={"frequency": ad.frequency, "prior_frequency": ad.prior_frequency,
                                         "ctr": m.ctr, "prior_ctr": prior.ctr}))
        return Action.NEW_CREATIVE, reason, "fatigue_pattern", "medium"
    if shared:
        findings.append(Finding("shared_decline",
                                f"{len(sib_down)} of {len(sibs)} sibling ads in the same ad set also lost at least a "
                                "quarter of their click-through; the decline is shared, so audience constraints are "
                                "the stronger hypothesis. New-reach data is unavailable, so this stays provisional.",
                                Action.INVESTIGATE_AUDIENCE.value, "hypothesis", "low",
                                missing_fields=["deduplicated_new_reach"], scope="ad_set"))
    else:
        missing = []
        if ad.prior_frequency is None or ad.frequency is None:
            missing.append("frequency_trend")
        if prior.ctr is None or m.ctr is None:
            missing.append("ctr_trend")
        findings.append(Finding("decline_without_fatigue",
                                f"Was performing and has declined ({decline_txt}), but "
                                + ("the fatigue signals are incomplete" if missing else
                                   "frequency and click-through do not show the fatigue pattern")
                                + "; a creative test is a medium-to-low confidence option, not a proven cause.",
                                Action.TEST_CREATIVE.value, "hypothesis", "low", missing_fields=missing))
    return None


# --------------------------------------------------------------------------- #
# stage 3A
# --------------------------------------------------------------------------- #

def _volume_route(ad, m, t, ctx, util, util_scope, util_note, exp_leads, scope_leads, persistent,
                  unverified_edit, blockers: list, scale_ready_now: bool, testing: bool = False,
                  testing_detail: str = "none", util_estimated: bool = False, mm=None, owner=None,
                  owner_headroom_ok: bool = True, period: Optional[dict] = None) -> tuple:
    mm = mm or m
    owner = owner or owner_economics(ad, ctx.peers or [ad])
    short = volume_text(t, ctx.window_days, scope_leads, exp_leads, "missed", period, form="sentence")
    if t.has_cpl:
        short += f"; this ad's cost per lead {_money(mm.cpl)} on {mm.leads} leads is under {t.describe()}."
    else:
        short += (f"; this ad's cost per lead is {_money(mm.cpl)} on {mm.leads} leads, with no cost-per-lead "
                  "target to judge it against.")
    not_this_ad = ("The lead shortfall is the client's, to solve with more or other ads; nothing to change on "
                   "this one.")
    if util is None:
        return (Action.CHECK_PACING,
                f"{short} Budget utilisation could not be measured ({util_note}); check pacing by hand in Ads "
                "Manager before deciding anything about budget.", "pacing_unmeasured", "low")
    util_txt = f"The {util_scope} is spending {util:.0%} of its available budget ({util_note})."
    if util < config.V2_UTIL_LOW:
        return (Action.UNDER_DELIVERY,
                f"{short} {util_txt} Under {config.V2_UTIL_LOW:.0%}: the money is allocated and not going out - "
                "check schedule, bids, audience size and any delivery restriction before adding budget.",
                "under_delivery", "high")
    if util < config.V2_UTIL_HIGH:
        return (Action.KEEP,
                f"{short} {util_txt} Between {config.V2_UTIL_LOW:.0%} and {config.V2_UTIL_HIGH:.0%}: neither "
                f"under-delivering nor budget-bound. {not_this_ad}", "volume_short_not_budget_bound", "medium")
    # budget-bound: is a budget step warranted?
    if not t.has_cpl:
        return (Action.CONFIGURE_TARGETS,
                f"{short} {util_txt} Budget-bound. Whether a budget step is warranted depends on cost per lead "
                "against an agreed target, and none is configured - enter one.", "budget_bound_no_cpl", "medium")
    headroom_ok = mm.cpl is not None and mm.cpl <= config.V2_SCALE_HEADROOM * t.target_cpl
    if not headroom_ok:
        return (Action.KEEP,
                f"{short} {util_txt} Budget-bound and on target, but without the "
                f"{1 - config.V2_SCALE_HEADROOM:.0%} headroom a budget step needs (CPL {_money(mm.cpl)} against "
                f"{_money(config.V2_SCALE_HEADROOM * t.target_cpl)}). {not_this_ad}",
                "budget_bound_no_headroom", "high" if t.configured else "medium")
    if not t.configured:
        return (Action.CONFIGURE_TARGETS,
                f"{short} {util_txt} CPL sits under {config.V2_SCALE_HEADROOM:.0%} of the board's 7-day figure on "
                f"{mm.leads} leads, so this ad would be a scale candidate - but that figure is provisional, not an "
                "agreed target. Enter the agreed target to unlock a budget step.", "scale_needs_target", "medium")
    label = owner["scope"]
    if (owner["ads"] > 1 and mm.leads >= config.V2_LEAD_FLOOR and owner["leads"] >= config.V2_LEAD_FLOOR
            and not owner_headroom_ok):
        return (Action.REVIEW_ALLOCATION,
                f"{short} {util_txt} This ad earns leads at {_money(mm.cpl)}, under {config.V2_SCALE_HEADROOM:.0%} "
                f"of the target, but the {label} that owns the budget earns them at {_money(owner['cpl'])} across "
                f"its {owner['ads']} ads; a budget step would buy mostly {_money0(owner['cpl'])} leads. Move budget "
                f"to this ad - isolate it in its own {label}, or pause the weaker ads sharing the budget - rather "
                f"than raising the {label}'s budget.", "allocation", "high" if t.configured else "medium")
    why_not = []
    if mm.leads < config.V2_LEAD_FLOOR:
        why_not.append(f"only {mm.leads} of {config.V2_LEAD_FLOOR} mature leads")
    if scale_ready_now and not persistent.get("scale_ready"):
        why_not.append("not yet persistent across two evaluations")
    if unverified_edit:
        why_not.append("an unverified change within 48h")
    if testing:
        why_not.append(testing_detail)
    if util_estimated:
        why_not.append("utilisation is an estimate (a budget change was recorded inside the window)")
    if not why_not:
        pooled = (f" The {label} as a whole earns leads at {_money(owner['cpl'])} across {owner['ads']} ads, so a "
                  f"step buys more of the same." if owner["ads"] > 1 else "")
        return (Action.SCALE,
                f"{short} {util_txt} CPL sits under {config.V2_SCALE_HEADROOM:.0%} of the target on "
                f"{mm.leads} leads across two evaluations - a candidate for a +10% step on the {label}'s budget "
                f"(one step per {label}, whichever of its ads carries this verdict) within approved limits, then "
                f"re-evaluate after the cooldown.{pooled}", "scale_candidate", "high")
    blockers.extend(why_not)
    return (Action.SCALE_PENDING,
            f"{short} {util_txt} A scale candidate once confirmed: {'; '.join(why_not)}. No change today; "
            "re-check at the next evaluation.", "scale_pending", "medium")


# --------------------------------------------------------------------------- #
# stage 3B / 3C / 3D
# --------------------------------------------------------------------------- #

def _click_split(m, miss, facts, cpm_band, ctr_all_band, conf_cost, ctr_all_peer) -> tuple:
    costly = " Impressions are also costly - recorded as a separate finding." if cpm_band == "high" else ""
    if ctr_all_band == "low":
        return (Action.IMPROVE_IMAGE_HEADLINE,
                f"{miss} {facts} Low interaction and link-click rates: nobody stops scrolling. Test visual, hook "
                f"and headline.{costly}", "low_interaction", _min_conf(conf_cost, ctr_all_peer.confidence))
    if ctr_all_band in ("neutral", "high"):
        return (Action.IMPROVE_COPY_OFFER,
                f"{miss} {facts} Other interactions are stronger than link clicking: people stop, read and do not "
                f"click. Test offer clarity and the call to action.{costly}",
                "weak_link_click", _min_conf(conf_cost, ctr_all_peer.confidence))
    return (Action.TEST_CREATIVE,
            f"{miss} {facts} Link CTR is low and the all-click comparison is unavailable, so whether people stop or "
            f"merely do not click cannot be told apart; test a creative variation.{costly}",
            "low_ctr_no_allclick", "low")


def _efficiency_route(ad, m, t, ctx, peers, findings, cpm_band, ctr_band, ctr_all_band, conv_label, conv,
                      conv_peer, cpm_peer, ctr_peer, ctr_all_peer, conversion_ready, entries, entry_basis,
                      economics_ready, budget_increase_in_window, arrival_ready, mm=None) -> tuple:
    mm = mm or m                     # the mature view for the economics; `m` for cost and click figures
    miss = (f"Cost per lead {_money(mm.cpl)} on {mm.leads} leads exceeds {t.describe()}." if mm.leads > 0
            else f"No leads on {_money0(mm.spend)} against {t.describe()}.")
    cpm_txt = (f"CPM {_money(m.cpm)} is {_ratio_text(m.cpm, cpm_peer.median)} {cpm_peer.describe()}"
               if cpm_band != "unknown" else f"CPM {_money(m.cpm)} has no usable comparison")
    ctr_txt = (f"link CTR {_pct(m.ctr)} is {_ratio_text(m.ctr, ctr_peer.median)} {ctr_peer.describe()}"
               if ctr_band != "unknown" and ctr_peer.usable else f"link CTR {_pct(m.ctr)} has no usable comparison")
    basis = entry_basis.replace("_", " ")
    if conv_label == "unknown":
        conv_txt = (f"conversion is unmeasured ({entries} of {config.V2_ENTRY_FLOOR} {basis})"
                    if not conversion_ready else "conversion has no comparable baseline")
    else:
        conv_txt = (f"conversion {_pct(conv, 1)} of {basis} is "
                    f"{conv_label.replace('_', ' ')} against {conv_peer.describe()} (median {_pct(conv_peer.median, 1)})")
    facts = f"{cpm_txt}; {ctr_txt}; {conv_txt}."
    not_poor = conv_label in ("in_band", "strong")
    poor = conv_label in ("poor", "severely_poor")
    conf_cost = _min_conf(cpm_peer.confidence, ctr_peer.confidence)

    # cost finding, always retained when CPM is high
    if cpm_band == "high":
        findings.append(Finding("expensive_impressions", cpm_txt + ".", Action.EXPENSIVE_IMPRESSIONS.value, "observed",
                                cpm_peer.confidence, metrics={"cpm": m.cpm}, baseline=cpm_peer.to_dict()))

    def pending(code: str) -> tuple:
        return (Action.WATCH, f"{miss} {facts} The conversion sample is still building ({entries} of "
                f"{config.V2_ENTRY_FLOOR} {basis}), so the cause cannot be separated yet.", f"{code}_pending", "low")

    def arrival_first() -> Optional[tuple]:
        gap = next((f for f in findings if f.rule_id == "arrival_gap" and f.proposed_action), None)
        if gap is None:
            return None
        return (Action.CHECK_ARRIVAL,
                f"{miss} {facts} {gap.observation} Conversion is measured on the visits that arrived, so the "
                "loss before the page is what the figures above cannot see; explain the click-to-visit gap "
                "before judging the offer or the target.", "arrival_loss", gap.confidence)

    if cpm_band == "high" and ctr_band == "high":
        if poor:
            return _conversion_refinement(ad, m, findings, miss, facts, arrival_ready,
                                          _min_conf(conf_cost, conv_peer.confidence), conv_label)
        if conv_label == "unknown" and not conversion_ready:
            return pending("expensive_clicked")
        return _cost_refinement(ad, m, peers, findings, miss, facts, conf_cost, budget_increase_in_window)
    if cpm_band == "high" and ctr_band == "low":
        return _click_split(m, miss, facts, cpm_band, ctr_all_band, conf_cost, ctr_all_peer)
    if cpm_band == "low" and ctr_band == "high":
        if poor:
            return _conversion_refinement(ad, m, findings, miss, facts, arrival_ready,
                                          _min_conf(conf_cost, conv_peer.confidence), conv_label)
        if arrival_first() is not None:
            return arrival_first()
        if not_poor:
            return (Action.INVESTIGATE_ECONOMICS,
                    f"{miss} {facts} Cheap to show, well clicked and converting at peer level, yet the target is "
                    "missed: the economics do not close at this offer or target. Calculate the affordable click "
                    "cost from the click-to-lead rate and review the offer and the target; never relax the target "
                    "automatically.", "economics", _min_conf(conf_cost, conv_peer.confidence))
        if not conversion_ready:
            return pending("cheap_clicked")
        return (Action.WATCH,
                f"{miss} {facts} Cheap to show and well clicked, but conversion has no comparable baseline "
                f"(fewer than {config.V2_PEER_MIN} ads with the same objective and destination across "
                f"{config.V2_PEER_ADSETS} ad sets have {config.V2_ENTRY_FLOOR} entries; conversion is never "
                "compared across destinations), so the destination cannot be judged against anything - "
                "compare the rate by hand before pointing at the page.",
                "cheap_clicked_no_baseline", "low")
    if cpm_band == "low" and ctr_band == "low":
        return _click_split(m, miss, facts, cpm_band, ctr_all_band, conf_cost, ctr_all_peer)
    if poor and (cpm_band == "neutral" or ctr_band == "neutral"):
        return _conversion_refinement(ad, m, findings, miss, facts, arrival_ready, conv_peer.confidence, conv_label)
    # neutral / unknown combinations
    if cpm_band == "high":
        return _cost_refinement(ad, m, peers, findings, miss, facts, conf_cost, budget_increase_in_window)
    if ctr_band == "low":
        return _click_split(m, miss, facts, cpm_band, ctr_all_band, conf_cost, ctr_all_peer)
    if arrival_first() is not None:
        return arrival_first()
    if economics_ready:
        if cpm_band == "unknown" and ctr_band == "unknown":
            return (Action.WATCH,
                    f"{miss} {facts} No usable peer comparison for CPM or CTR (fewer than 3 account ads with "
                    f"{config.V2_IMPRESSION_FLOOR:,} impressions), so the shortfall cannot be placed anywhere yet.",
                    "no_peer_comparison", "low")
        return (Action.INVESTIGATE_ECONOMICS,
                f"{miss} {facts} Nothing in the impression or click figures stands out against the account: this "
                "ad performs like its peers and still misses the target, so the shortfall is in the economics - "
                "the target or the offer. Compute the affordable click cost from the click-to-lead rate and review "
                "both.", "economics_neutral", "medium")
    return (Action.WATCH, f"{miss} {facts} Not enough separated evidence yet to name a cause.", "watch_neutral", "low")


def _cost_refinement(ad, m, peers, findings, miss, facts, conf, budget_increase_in_window) -> tuple:
    prior = ad.prior
    own_up = bool(prior is not None and prior.cpm and m.cpm is not None
                  and m.cpm >= (1 + config.V2_DETERIORATION) * prior.cpm)
    ctr_held = bool(prior is not None and prior.ctr and m.ctr is not None
                    and m.ctr >= (1 - config.MARGIN) * prior.ctr)
    if budget_increase_in_window and own_up and ctr_held:
        findings.append(Finding("budget_then_cost", "CPM rose at least a quarter after a recorded budget increase "
                                "while click-through held; correlation, not proof.", Action.BUDGET_RAISED_COST.value,
                                "hypothesis", "medium", scope="budget"))
        return (Action.BUDGET_RAISED_COST,
                f"{miss} {facts} CPM rose from {_money(prior.cpm)} to {_money(m.cpm)} after a recorded budget "
                "increase in this window, with click-through holding - the increase is the likely cause "
                "(correlation, not proof). Step the budget back or hold it, then re-evaluate after the cooldown.",
                "budget_then_cost", conf)
    with_prior = [p for p in peers if p.id != ad.id and p.prior is not None and p.prior.cpm and p.metrics.cpm is not None]
    inflated = [p for p in with_prior if p.metrics.cpm >= (1 + config.V2_DETERIORATION) * p.prior.cpm]
    inflated_adsets = {p.adset_id or p.id for p in inflated}
    if len(inflated) >= 3 and len(inflated_adsets) >= 2:
        findings.append(Finding("shared_cost_rise", f"{len(inflated)} other ads across {len(inflated_adsets)} ad sets "
                                "also saw CPM rise at least a quarter against the prior window: a shared auction or "
                                "delivery-mix pattern.", Action.COST_RISE_SHARED.value, "hypothesis", "medium",
                                scope="account"))
        return (Action.COST_RISE_SHARED,
                f"{miss} {facts} The cost rise is shared: {len(inflated)} other ads across {len(inflated_adsets)} ad "
                "sets also saw CPM rise at least a quarter against the prior window. An account-level auction or "
                "delivery-mix pattern, not this ad's doing; the audience cause is not established.",
                "shared_cost", conf)
    # saturation stays provisional without deduplicated new reach
    sibs = [p for p in peers if p.id != ad.id and p.adset_id and p.adset_id == ad.adset_id
            and p.prior_frequency and p.frequency and p.prior is not None and p.prior.cpm and p.metrics.cpm]
    sat = [p for p in sibs if p.frequency >= (1 + config.V2_DETERIORATION) * p.prior_frequency
           and p.metrics.cpm >= (1 + config.V2_DETERIORATION) * p.prior.cpm]
    if ad.prior_frequency and ad.frequency and ad.frequency >= (1 + config.V2_DETERIORATION) * ad.prior_frequency and sat:
        findings.append(Finding("saturation_provisional",
                                f"Frequency rose {ad.prior_frequency:.1f} -> {ad.frequency:.1f} with CPM rising here "
                                f"and on {len(sat)} sibling ad(s); a saturation hypothesis, provisional because "
                                "deduplicated new reach is unavailable.", Action.INVESTIGATE_AUDIENCE.value,
                                "hypothesis", "low", missing_fields=["deduplicated_new_reach"], scope="ad_set"))
    if own_up and len(with_prior) >= 3 and len(inflated) < 2:
        return (Action.EXPENSIVE_IMPRESSIONS,
                f"{miss} {facts} Only this ad's CPM rose against the prior window ({_money(prior.cpm)} -> "
                f"{_money(m.cpm)}) while comparable ads held. It is clicked and converting, so this is a delivery "
                "matter for its ad set - frequency, placements, audience overlap - not the creative.",
                "own_cost_rise", conf)
    return (Action.EXPENSIVE_IMPRESSIONS,
            f"{miss} {facts} Costly impressions with clicking and conversion holding: check this ad set's "
            "placements, frequency and audience overlap - the audience cause is not established. Missing: "
            "placement breakdown, new-reach trend.",
            "expensive_impressions", conf)


def _conversion_refinement(ad, m, findings, miss, facts, arrival_ready, conf, conv_label) -> tuple:
    arrival = next((f for f in findings if f.rule_id == "arrival_gap" and f.proposed_action), None)
    if arrival is not None:
        return (Action.CHECK_ARRIVAL,
                f"{miss} {facts} {arrival.observation} The measured arrival loss outranks the conversion "
                "reading; explain the click-to-visit gap first.", "arrival_loss", arrival.confidence)
    severe = " severely" if conv_label == "severely_poor" else ""
    return (Action.INVESTIGATE_CONVERSION,
            f"{miss} {facts} The destination converts{severe} poorly for this traffic: check the promise against "
            "the page or form, the offer, and mobile usability. Cause not established.",
            "poor_conversion", conf)


# --------------------------------------------------------------------------- #
# stage 4
# --------------------------------------------------------------------------- #

_NEVER_CUT = {Action.HOLD, Action.NOT_EVALUATED, Action.KEEP, Action.CHECK_TRACKING, Action.CONFIGURE_TARGETS,
              Action.CHECK_DELIVERY, Action.ENDED, Action.UNDER_DELIVERY, Action.CHECK_PACING, Action.SCALE,
              Action.SCALE_PENDING, Action.BUDGET_RAISED_COST,
              Action.REVIEW_BUDGET, Action.INVESTIGATE_VOLUME, Action.REVIEW_ALLOCATION}

_COOLDOWN_CHANGES = ("budget_increased", "budget_decreased", "moved", "relaunched",
                     "creative_changed", "destination_changed")


def _economic_safeguards(ev: Evaluation, ad, m, t, ctx, economics_ready, exposure_ok, persistent,
                         unverified_edit, testing: bool = False, testing_detail: str = "none",
                         test_budget_exhausted: bool = False) -> Evaluation:
    need = config.V2_LOSS_EXPOSURE_X * (t.target_cpl or 0)
    test_budget = config.V2_TEST_BUDGET_X * (t.target_cpl or 0)
    if m.leads == 0:
        lead_ok, lead_detail = True, "no leads"
    elif m.leads < config.V2_LEAD_FLOOR:
        lead_ok = bool(test_budget_exhausted)
        lead_detail = (f"{m.leads} leads on {_money0(m.spend)}: the test budget of {_money0(test_budget)} "
                       f"({config.V2_TEST_BUDGET_X:.0f}x target) is spent at {_money(m.cpl)} a lead, over "
                       f"{config.V2_CUT_CPL_X:.1f}x target" if lead_ok else
                       f"{m.leads} leads on {_money0(m.spend)}: 1-{config.V2_LEAD_FLOOR - 1} leads stays "
                       f"non-destructive until the test budget of {_money0(test_budget)} "
                       f"({config.V2_TEST_BUDGET_X:.0f}x target) is spent at over {config.V2_CUT_CPL_X:.1f}x target")
    else:
        lead_ok = bool(m.cpl is not None and t.has_cpl and m.cpl >= config.V2_CUT_CPL_X * t.target_cpl)
        lead_detail = (f"{m.leads} leads at {_money(m.cpl)} against {_money(config.V2_CUT_CPL_X * t.target_cpl)}"
                       if t.has_cpl else f"{m.leads} leads, no target")
    ev.evidence["cut_checks"] = [
        {"check": "an agreed target, not the board's figure", "ok": bool(t.configured), "detail": t.describe()},
        {"check": "no unverified change in 48h", "ok": not unverified_edit,
         "detail": "changed within 48h, type unknown" if unverified_edit else "none"},
        {"check": f"spend of {config.V2_LOSS_EXPOSURE_X:.0f}x the target CPL", "ok": bool(exposure_ok),
         "detail": f"{_money0(m.spend)} of {_money0(need)}"},
        {"check": f"missed across two evaluations {config.V2_PERSIST_HOURS:.0f}h apart",
         "ok": bool(persistent.get("cpl_missed")),
         "detail": "persistent" if persistent.get("cpl_missed") else "seen once"},
        {"check": (f"zero leads, or {config.V2_LEAD_FLOOR}+ leads at {config.V2_CUT_CPL_X:.1f}x target or worse, "
                   f"or 1-{config.V2_LEAD_FLOOR - 1} leads with the test budget ({config.V2_TEST_BUDGET_X:.0f}x "
                   "target) spent at over that multiple"),
         "ok": lead_ok, "detail": lead_detail},
        {"check": "no open item marked Testing", "ok": not testing, "detail": testing_detail},
    ]
    if ev.action in _NEVER_CUT or ev.cpl_state != "missed":
        return ev
    gaps: list[str] = []
    if not t.configured:
        gaps.append(_PROVISIONAL_BLOCKER)
    if m.leads == 0:
        pass
    elif m.leads < config.V2_LEAD_FLOOR and not test_budget_exhausted:
        gaps.append(f"{m.leads} leads: 1-{config.V2_LEAD_FLOOR - 1} leads stays non-destructive until the test "
                    f"budget of {_money0(test_budget)} is spent at over {config.V2_CUT_CPL_X:.1f}x target")
    elif m.leads >= config.V2_LEAD_FLOOR and m.cpl is not None and t.has_cpl \
            and m.cpl < config.V2_CUT_CPL_X * t.target_cpl:
        gaps.append(f"CPL is under {config.V2_CUT_CPL_X:.1f}x target")
    if not exposure_ok:
        gaps.append(f"exposure {_money0(m.spend)} of {_money0(need)} ({config.V2_LOSS_EXPOSURE_X:.0f}x target)")
    if not persistent.get("cpl_missed"):
        gaps.append("not yet persistent across two evaluations at least 24h apart")
    if unverified_edit:
        gaps.append("an unverified change within 48h")
    if testing:
        gaps.append(testing_detail)
    if gaps:
        for g in gaps:
            if g not in ev.blockers:
                ev.blockers.append(g)
        ev.reason = stored_reason(ev.reason.rstrip() + f" Cut not eligible: {gaps[0]}.")
        return ev
    ev.findings.append(Finding("diagnosis_before_cut", ev.reason, ev.action.value, "hypothesis", ev.confidence,
                               suppressed_reason="superseded by loss policy"))
    if m.leads == 0:
        code = "zero_leads_after_loss_exposure"
    elif m.leads < config.V2_LEAD_FLOOR:
        code = "test_budget_exhausted"
    else:
        code = "persistent_unacceptable_cpl"
    ev.action = Action.CUT
    ev.reason_code = code
    ev.confidence = "high"
    if code == "test_budget_exhausted":
        ev.reason = (f"{_money0(m.spend)} spent ({m.spend / t.target_cpl:.0f}x the {_money0(t.target_cpl)} target) for "
                     f"{m.leads} leads at {_money(m.cpl)}, over {config.V2_CUT_CPL_X:.1f}x target, persisting across two "
                     f"evaluations. Test budget exhausted ({config.V2_TEST_BUDGET_X:.0f}x the target): stop the spend. "
                     "A loss-control limit, not a proof that the ad could never work; the diagnosis is kept as a finding.")
    else:
        ev.reason = (f"{_money0(m.spend)} spent ({config.V2_LOSS_EXPOSURE_X:.0f}x the {_money0(t.target_cpl)} target) for "
                     + (f"no leads" if m.leads == 0 else f"{m.leads} leads at {_money(m.cpl)}, over {config.V2_CUT_CPL_X:.1f}x target")
                     + ", persisting across two evaluations. Loss-control policy: stop the spend. The diagnosis is kept "
                     "as a finding; this is not a statement that the ad could never work.")
    ev.secondary = _select_secondary(ev, True)
    return ev


# --------------------------------------------------------------------------- #
# stage 5
# --------------------------------------------------------------------------- #

def _funnel_findings(ad, m, findings, conv, conv_label, conv_peer, conversion_ready, entries, entry_basis,
                     arrival_ready, lpv_peer, peers) -> None:
    if arrival_ready:
        lpv = m.lpv_rate
        if lpv is not None and lpv_peer.usable:
            if lpv <= (1 - config.MARGIN) * lpv_peer.median:
                findings.append(Finding("arrival_gap",
                                        f"Only {_pct(lpv, 0)} of link clicks became a recorded landing-page view, against "
                                        f"{_pct(lpv_peer.median, 0)} across {lpv_peer.describe()}: a click-to-visit loss that "
                                        "needs explaining (loading, redirects, measurement or abandonment).",
                                        Action.CHECK_ARRIVAL.value, "observed", lpv_peer.confidence,
                                        metrics={"lpv_rate": lpv, "clicks": m.clicks, "landing_page_views": m.landing_page_views},
                                        baseline=lpv_peer.to_dict()))
        elif lpv is not None:
            findings.append(Finding("arrival_gap_raw",
                                    f"{_pct(lpv, 0)} of link clicks became a recorded landing-page view; no comparable "
                                    "baseline, so this is a raw figure - verify the page before calling it slow.",
                                    None, "observed", "unknown", missing_fields=["arrival_baseline"]))
    if conversion_ready and conv is not None:
        if conv_label in ("poor", "severely_poor"):
            same_dest = [p for p in peers if p.id != ad.id and ((ad.link_url and p.link_url == ad.link_url)
                                                                 or (ad.lead_gen_form_id and p.lead_gen_form_id == ad.lead_gen_form_id))]
            shared = [p for p in same_dest if entries_of(p)[0] >= config.V2_ENTRY_FLOOR
                      and conversion_label(conversion_rate(p), conv_peer) in ("poor", "severely_poor")]
            tail = (f" {len(shared)} other ad(s) on the same destination convert poorly too - check the shared page, "
                    "offer or measurement." if len(shared) >= 2 else "")
            findings.append(Finding("poor_conversion",
                                    f"Conversion {_pct(conv, 1)} of {entry_basis.replace('_', ' ')} is "
                                    f"{conv_label.replace('_', ' ')} against {conv_peer.describe()} "
                                    f"(median {_pct(conv_peer.median, 1)}).{tail}",
                                    Action.INVESTIGATE_CONVERSION.value, "observed", conv_peer.confidence,
                                    metrics={"conversion": conv, "entries": entries, "basis": entry_basis},
                                    baseline=conv_peer.to_dict(), scope="destination" if len(shared) >= 2 else "ad"))
        elif conv_label == "unknown":
            findings.append(Finding("conversion_unbaselined",
                                    f"Conversion {_pct(conv, 1)} of {entry_basis.replace('_', ' ')} has no comparable "
                                    "baseline in this account.", None, "observed", "unknown",
                                    missing_fields=["conversion_baseline"]))


#: The order a secondary is chosen in, after the primary is known.
_SECONDARY_PRIORITY = [Action.CHECK_TRACKING.value, Action.CHECK_ARRIVAL.value, Action.INVESTIGATE_CONVERSION.value,
                       Action.COST_RISE_SHARED.value, Action.EXPENSIVE_IMPRESSIONS.value, Action.TEST_CREATIVE.value,
                       Action.BUDGET_RAISED_COST.value, Action.CHECK_DELIVERY.value, Action.UNDER_DELIVERY.value,
                       Action.CHECK_PACING.value, Action.INVESTIGATE_AUDIENCE.value, Action.NEW_CREATIVE.value]
_SHARED_DESTINATION = {Action.CHECK_ARRIVAL.value, Action.INVESTIGATE_CONVERSION.value}
#: Nothing was judged, so nothing can be secondary to it.
_NO_SECONDARY = {Action.HOLD, Action.NOT_EVALUATED, Action.CONFIGURE_TARGETS, Action.CHECK_TRACKING,
                 Action.CHECK_DELIVERY, Action.ENDED}
#: Cost per lead is met (or the ad is being stopped): only a destination note that other
#: ads on the same page still need rides along - never a work item on a working ad.
_DESTINATION_ONLY = {Action.CUT, Action.KEEP, Action.SCALE, Action.SCALE_PENDING, Action.UNDER_DELIVERY,
                     Action.CHECK_PACING, Action.REVIEW_ALLOCATION}
_SAME_FACT = {Action.COST_RISE_SHARED: {Action.EXPENSIVE_IMPRESSIONS.value},
              Action.BUDGET_RAISED_COST: {Action.EXPENSIVE_IMPRESSIONS.value}}


def _select_secondary(ev: Evaluation, allowed: bool) -> Optional[Finding]:
    """At most one secondary, with its own evidence and confidence. Every other
    candidate stays in findings, marked not selected."""
    primary = ev.action

    def rank(f: Finding) -> int:
        try:
            return _SECONDARY_PRIORITY.index(f.proposed_action)
        except ValueError:
            return len(_SECONDARY_PRIORITY)

    candidates: list[Finding] = []
    for f in ev.findings:
        if not f.proposed_action or f.proposed_action == primary.value:
            continue
        if f.suppressed_reason in ("unavailable", "configuration", "superseded by loss policy"):
            continue
        if f.proposed_action in _SAME_FACT.get(primary, ()):
            f.suppressed_reason = "same fact as the primary"
            continue
        ok = allowed
        if primary in _NO_SECONDARY:
            ok = False
        elif primary in _DESTINATION_ONLY:
            ok = ok and f.proposed_action in _SHARED_DESTINATION
        if not ok:
            if f.suppressed_reason is None:
                f.suppressed_reason = f"suppressed under {primary.value}"
            continue
        candidates.append(f)
    if not candidates:
        return None
    candidates.sort(key=rank)
    chosen = candidates[0]
    for f in candidates[1:]:
        if f.suppressed_reason is None:
            f.suppressed_reason = "not selected"
    return chosen


# --------------------------------------------------------------------------- #
# a whole client
# --------------------------------------------------------------------------- #

def evaluate_client(ads: list, targets: Targets, window_days: int, *, flags_by_ad: Optional[dict] = None,
                    changes_by_ad: Optional[dict] = None, testing_ids: Optional[set] = None,
                    now: Optional[datetime] = None, verified_tracking: Optional[set] = None,
                    period: Optional[dict] = None) -> dict:
    now = now or utcnow()
    out: dict = {}
    marks = testing_ids or {}
    live_ads = [a for a in ads if a.schedule_end() is None or a.schedule_end() > now]
    prior_leads = sum((a.prior.leads or 0) for a in live_ads if a.prior is not None)
    leads_now = sum((a.metrics.leads or 0) for a in live_ads)
    spend_now = sum((a.metrics.spend or 0.0) for a in live_ads)
    verified = bool(verified_tracking) and any(str(a.id) in verified_tracking for a in ads)
    stopped = None
    if prior_leads >= config.V2_LEAD_FLOOR and leads_now == 0 and spend_now > 0:
        if verified:
            log.info("v2: account %s - leads went from %d to 0 while $%.0f was spent, but the measurement was "
                     "marked checked; the ordinary gates apply", getattr(ads[0].account, "id", "?"),
                     prior_leads, spend_now)
        else:
            stopped = {"prior_leads": int(prior_leads), "spend": spend_now}
            log.warning("v2: account %s - leads went from %d to 0 while $%.0f was spent; measurement suspect",
                        getattr(ads[0].account, "id", "?"), prior_leads, spend_now)
    for ad in ads:
        aid = str(ad.id)
        ctx = Context(peers=ads, targets=targets, window_days=window_days,
                      flags=(flags_by_ad or {}).get(aid) or {},
                      recent_changes=(changes_by_ad or {}).get(aid) or [],
                      testing=aid in marks,
                      testing_since=marks.get(aid) if isinstance(marks, dict) else None,
                      account_leads_stopped=stopped, period=period)
        try:
            out[str(ad.id)] = evaluate(ad, ctx, now)
        except Exception:
            log.exception("v2: evaluation failed for ad %s", ad.id)
            out[str(ad.id)] = Evaluation(action=Action.NOT_EVALUATED,
                                         reason=f"Phase 2 evaluation failed for ad {ad.id} - see the sweep log for "
                                                "the failure. No verdict was formed.",
                                         reason_code="engine_error", confidence="unknown", eligibility="blocked",
                                         route="unknown", cpl_state="unknown", volume_state="unknown",
                                         target_cpl=targets.target_cpl, target_source=targets.target_source)
    return out
