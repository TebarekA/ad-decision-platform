"""Two distinct objects, and conflating them is the main design risk:

The account median (engine/baselines.py) is untouched by all of this and remains the
authority for CUT. This is a second tier beside it, never a replacement.
"""
from __future__ import annotations

import logging
from datetime import datetime
from statistics import median
from typing import Callable, Iterable, Optional, Sequence

from app import config
from app.engine.models import Action, Ad, Exemplar, NorthStar, utcnow

log = logging.getLogger("engine.northstar")


# --------------------------------------------------------------------------- #
# Bucket dimensions
# --------------------------------------------------------------------------- #
#: Hard filters, most load-bearing first. An ad enters another ad's bucket only if ALL
#: surviving dimensions match.
HARD_DIMENSIONS: tuple[str, ...] = (
    "objective_family",   # an engagement CPM is not a lead-form CPM
    "destination",        # a form is one tap; a page is a load plus a form
    "platform",           # Meta / Google / TikTok CPMs are not comparable
    "vertical",           # a roofing ad cannot run for a heating company
    "season",             # AC in Florida in winter predicts nothing for PA in winter
    "climate",            # the right abstraction for the Florida-vs-PA case
    "window",             # a 7-day CPM against a 30-day CPM is not a comparison
)

#: Soft factors. They narrow a bucket that is already big enough and are dropped first.
SOFT_DIMENSIONS: tuple[str, ...] = ("spend_band", "audience_type", "market_size")

#: Order in which dimensions are surrendered when a bucket is too thin.
#: Least load-bearing first. `objective_family`, `destination`, `platform` and `window`
#: are NEVER dropped - pooling those produces a number that is a weighted average of two
#: different products, which is worse than having no number at all.
RELAXATION_ORDER: tuple[str, ...] = (
    "spend_band",
    "audience_type",
    "market_size",
    "climate",
    "vertical",
    "season",
)

NEVER_DROP: frozenset = frozenset({"objective_family", "destination", "platform", "window"})

#: Which way is better. CPM and CPL are costs - lower wins. The rest are rates.
LOWER_IS_BETTER: frozenset = frozenset({"cpm", "cpl"})

METRIC_READERS: dict[str, Callable[[Ad], Optional[float]]] = {
    "cpm": lambda a: a.metrics.cpm,
    "ctr": lambda a: a.metrics.ctr,
    "ctr_all": lambda a: a.metrics.ctr_all,
    "opt_in": lambda a: a.metrics.opt_in_rate,
    "cpl": lambda a: a.metrics.cpl,
}


def dimensions_of(ad: Ad, window_days: int) -> dict[str, Optional[str]]:
    """Every bucket dimension for one ad, as plain strings.

    Reads from the Ad and its Account rather than recomputing, so the values shown on
    the board and the values used for bucketing can never diverge.
    """
    return {
        "objective_family": ad.objective_family,
        "destination": ad.destination,
        "platform": ad.account.platform,
        "vertical": ad.account.vertical,
        "season": ad.season,
        "climate": ad.account.climate,
        "window": str(window_days),
        "spend_band": ad.spend_band,
        "audience_type": ad.audience_type,
        "market_size": ad.account.market_size,
    }


def _active_dimensions(relaxation: int) -> tuple[str, ...]:
    """Which dimensions still apply after `relaxation` steps of widening."""
    dropped = set(RELAXATION_ORDER[:relaxation])
    keep = [d for d in HARD_DIMENSIONS + SOFT_DIMENSIONS if d not in dropped]
    return tuple(keep)


def matches(subject_dims: dict, candidate_dims: dict, active: Sequence[str]) -> bool:
    """Does the candidate belong in the subject's bucket at this relaxation level?

    A dimension the SUBJECT does not know about is not enforced - an ad with no vertical
    is not thereby restricted to other ads with no vertical, which would build a bucket
    out of our own ignorance. But a dimension the subject DOES know, the candidate must
    match, and a candidate missing that value is excluded.
    """
    for dim in active:
        want = subject_dims.get(dim)
        if want is None:
            continue
        if candidate_dims.get(dim) != want:
            return False
    return True


# --------------------------------------------------------------------------- #
# The metric tier
# --------------------------------------------------------------------------- #
def _median_or_none(values: Sequence[float]) -> Optional[float]:
    return median(values) if values else None


def top_quarter(values: Sequence[float], metric: str) -> Optional[float]:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    share = min(max(float(config.NS_TOP_SHARE), 0.0), 1.0)
    q = share if metric in LOWER_IS_BETTER else 1.0 - share
    pos = q * (len(vals) - 1)
    lo, hi = int(pos), min(int(pos) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def build_north_star(subject: Ad, population: Sequence[Ad],
                     window_days: int,
                     min_bucket: Optional[int] = None,
                     max_relaxation: Optional[int] = None) -> NorthStar:
    min_bucket = config.NS_MIN_BUCKET if min_bucket is None else min_bucket
    max_relax = config.NS_MAX_RELAXATION if max_relaxation is None else max_relaxation
    subject_dims = dimensions_of(subject, window_days)

    if subject_dims.get("objective_family") is None and subject_dims.get("destination") is None:
        log.info("northstar ad=%s has neither objective family nor destination - "
                 "refusing to bucket rather than compare it to the whole book",
                 subject.id)
        return NorthStar()

    # Pre-compute once. On a 1,100-ad book this is the difference between one pass and
    # 1,100 passes over the population.
    pool = [(a, dimensions_of(a, window_days)) for a in population if a.id != subject.id]

    for relaxation in range(0, min(max_relax, len(RELAXATION_ORDER)) + 1):
        active = _active_dimensions(relaxation)
        members = [a for a, dims in pool if matches(subject_dims, dims, active)]
        if len(members) < min_bucket:
            continue

        cpms = [m.metrics.cpm for m in members if m.metrics.cpm is not None]
        ctrs = [m.metrics.ctr for m in members if m.metrics.ctr is not None]
        ctr_alls = [m.metrics.ctr_all for m in members if m.metrics.ctr_all is not None]
        opts = [m.metrics.opt_in_rate for m in members if m.metrics.opt_in_rate is not None]
        cpls = [m.metrics.cpl for m in members if m.metrics.cpl is not None]

        # A bucket whose members carry no CPM is not a bucket. Keep widening rather
        # than returning a NorthStar whose headline number is None.
        if not cpms:
            continue

        applied = tuple(d for d in active if subject_dims.get(d) is not None)
        ns = NorthStar(
            cpm=top_quarter(cpms, "cpm"),
            ctr=top_quarter(ctrs, "ctr"),
            ctr_all=top_quarter(ctr_alls, "ctr_all"),
            opt_in=top_quarter(opts, "opt_in"),
            cpl=top_quarter(cpls, "cpl"),
            n=len(members),
            relaxation=relaxation,
            filters=tuple(f"{d}={subject_dims[d]}" for d in applied),
        )
        log.debug("northstar ad=%s n=%d relax=%d filters=%s",
                  subject.id, ns.n, relaxation, ns.filters)
        return ns

    log.info("northstar ad=%s has NO comparable group even at relaxation %d "
             "(dims=%s) - reporting none rather than a global median",
             subject.id, max_relax,
             {k: v for k, v in subject_dims.items() if v is not None})
    return NorthStar()


# --------------------------------------------------------------------------- #
# Exemplars
# --------------------------------------------------------------------------- #
def _account_medians(population: Iterable[Ad], metric: str) -> dict[str, float]:
    """Median of `metric` per account, for the stands-in-its-own-account gate."""
    read = METRIC_READERS[metric]
    by_acct: dict[str, list[float]] = {}
    for a in population:
        v = read(a)
        if v is not None:
            by_acct.setdefault(a.account.id, []).append(v)
    return {k: median(v) for k, v in by_acct.items() if v}


def _beats(candidate: float, subject: float, metric: str) -> bool:
    return candidate < subject if metric in LOWER_IS_BETTER else candidate > subject


def _gap(candidate: float, subject: float, metric: str) -> float:
    """Relative margin over the subject, always positive for a genuine beat.

    The rank key. Ranking by raw value would put a 1.1% CTR above a 4% one whenever the
    subject happened to be weak, and the ten selected would be the ten that sort first
    rather than the ten with the most to teach.
    """
    if subject == 0:
        return float("inf")
    if metric in LOWER_IS_BETTER:
        return (subject - candidate) / abs(subject)
    return (candidate - subject) / abs(subject)


def find_exemplars(subject: Ad, population: Sequence[Ad], metric: str,
                   window_days: int,
                   verdicts: Optional[dict[str, Action]] = None,
                   now: Optional[datetime] = None,
                   top_n: Optional[int] = None,
                   min_required: Optional[int] = None) -> list[Exemplar]:
    """The ads inside the subject's own bucket that beat it by the widest margin.

    Four gates, all of which must pass:

      1. **Eligible** - in the subject's bucket at the same relaxation level. An ad
         outside the bucket is not a better ad, it is a different situation.
      2. **Beats the subject** on this metric.
      3. **Stands in its own account** - at or above its own account's median on the
         same metric. Without this a mediocre ad in a cheap market outranks a good ad in
         an expensive one, and we recommend copying an ad that is not actually good.
      4. **Is real** - past the decide gate and the age gate, and not itself sitting on
         a HOLD or WATCH. We do not hold up an unjudged ad as an example.
    """
    now = now or utcnow()
    top_n = config.NS_TOP_N if top_n is None else top_n
    min_required = config.NS_MIN_EXEMPLARS if min_required is None else min_required
    verdicts = verdicts or {}

    read = METRIC_READERS[metric]
    subject_value = read(subject)
    if subject_value is None:
        return []

    subject_dims = dimensions_of(subject, window_days)
    # Exemplars come from the SAME bucket the metric came from, so relevance is decided
    # once. Reuse the level the metric settled on rather than re-deriving it.
    ns = build_north_star(subject, population, window_days)
    active = _active_dimensions(ns.relaxation)
    acct_medians = _account_medians(population, metric)

    rejected = {"bucket": 0, "no_beat": 0, "weak_at_home": 0, "not_real": 0}
    out: list[Exemplar] = []
    for cand in population:
        if cand.id == subject.id or cand.account.id == subject.account.id:
            continue
        value = read(cand)
        if value is None:
            continue
        if not matches(subject_dims, dimensions_of(cand, window_days), active):
            rejected["bucket"] += 1
            continue
        if not _beats(value, subject_value, metric):
            rejected["no_beat"] += 1
            continue
        own = acct_medians.get(cand.account.id)
        if own is not None and not _beats(value, own, metric) and value != own:
            rejected["weak_at_home"] += 1
            continue
        if cand.metrics.spend < config.SPEND_DECIDE_USD:
            rejected["not_real"] += 1
            continue
        if cand.age_hours(now) < config.MIN_AGE_HOURS:
            rejected["not_real"] += 1
            continue
        if verdicts.get(cand.id) in (Action.HOLD, Action.WATCH):
            rejected["not_real"] += 1
            continue

        out.append(Exemplar(
            ad_id=cand.id, ad_name=cand.name,
            account_id=cand.account.id, client_name=cand.account.client_name,
            metric=metric, value=value, subject_value=subject_value,
            gap=_gap(value, subject_value, metric),
            creative_id=cand.creative_id, phash=cand.phash,
            body=cand.body, title=cand.title, cta_type=cand.cta_type,
            offer=cand.offer, vertical=cand.account.vertical,
            phash2=cand.phash2, screen_offer=cand.screen_offer,
            concept=cand.creative_concept, hook=cand.creative_hook, format=cand.creative_format,
            main_content=cand.creative_main, transcript=cand.transcript, cta_dynamic=cand.cta_dynamic,
            offer_text=cand.creative_offer_text,
            destination=cand.destination, lead_gen_form_id=cand.lead_gen_form_id,
            objective=cand.objective, audience_type=cand.audience_type,
            adset_name=cand.adset_name, campaign_name=cand.campaign_name,
            spend_band=cand.spend_band, is_dynamic=cand.is_dynamic,
        ))

    out.sort(key=lambda e: -e.gap)
    kept = out[:top_n]

    # Every rejection reason is counted and logged. A bare `continue` in a loop this
    # size is a silent-loss generator, and this is exactly where one would hide.
    log.debug("exemplars ad=%s metric=%s kept=%d of %d eligible (rejected: %s)",
              subject.id, metric, len(kept), len(out), rejected)
    if len(out) < min_required:
        log.info("exemplars ad=%s metric=%s: only %d qualify, under the %d floor - "
                 "no cross-account recommendation", subject.id, metric, len(out),
                 min_required)
    return kept


def is_same_creative(a: Ad, b) -> bool:
    """Same Meta creative id (account-scoped, so only ever within one account) or a
    perceptual fingerprint within the match distance on either frame. Code, no model."""
    from app.creative import same_asset
    return bool((a.creative_id and getattr(b, "creative_id", None) == a.creative_id)
                or same_asset(a.phash, getattr(b, "phash", None))
                or same_asset(a.phash2, getattr(b, "phash2", None)))


def find_twins(subject: Ad, population: Sequence[Ad], window_days: int,
               verdicts: Optional[dict[str, Action]] = None,
               now: Optional[datetime] = None, top_n: Optional[int] = None) -> list[Exemplar]:
    """Every ad running the SAME creative as the subject - in this account or any other -
    that beats it by a material margin on some metric and is real.
    """
    now = now or utcnow()
    top_n = config.NS_TOP_N if top_n is None else top_n
    verdicts = verdicts or {}
    medians = {m: _account_medians(population, m) for m in ("opt_in", "ctr", "cpm")}
    out: list[Exemplar] = []
    for cand in population:
        if cand.id == subject.id or not is_same_creative(subject, cand):
            continue
        if cand.metrics.spend < config.SPEND_DECIDE_USD or cand.age_hours(now) < config.MIN_AGE_HOURS:
            continue
        if verdicts.get(cand.id) in (Action.HOLD, Action.WATCH):
            continue
        best = None
        for metric in ("opt_in", "ctr", "cpm"):
            read = METRIC_READERS[metric]
            v, sv = read(cand), read(subject)
            if v is None or sv is None or not _beats(v, sv, metric):
                continue
            if cand.account.id != subject.account.id:
                own = medians[metric].get(cand.account.id)
                if own is not None and not _beats(v, own, metric) and v != own:
                    continue
            g = _gap(v, sv, metric)
            if best is None or g > best[0]:
                best = (g, metric, v, sv)
        if best is None:
            continue
        g, metric, v, sv = best
        out.append(Exemplar(
            ad_id=cand.id, ad_name=cand.name,
            account_id=cand.account.id, client_name=cand.account.client_name,
            metric=metric, value=v, subject_value=sv, gap=g,
            creative_id=cand.creative_id, phash=cand.phash,
            body=cand.body, title=cand.title, cta_type=cand.cta_type,
            offer=cand.offer, vertical=cand.account.vertical,
            phash2=cand.phash2, screen_offer=cand.screen_offer, concept=cand.creative_concept,
            hook=cand.creative_hook, format=cand.creative_format,
            main_content=cand.creative_main, transcript=cand.transcript, cta_dynamic=cand.cta_dynamic,
            offer_text=cand.creative_offer_text,
            destination=cand.destination, lead_gen_form_id=cand.lead_gen_form_id,
            objective=cand.objective, audience_type=cand.audience_type,
            adset_name=cand.adset_name, campaign_name=cand.campaign_name,
            spend_band=cand.spend_band, is_dynamic=cand.is_dynamic,
            same_account=cand.account.id == subject.account.id,
        ))
    out.sort(key=lambda e: -e.gap)
    return out[:top_n]


def exemplars_by_metric(subject: Ad, population: Sequence[Ad], window_days: int,
                        metrics: Sequence[str] = ("cpm", "ctr", "opt_in"),
                        **kw) -> dict[str, list[Exemplar]]:
    """One exemplar set per metric.

    Collapsing them into a single list would attach a CPM winner's copy to a conversion
    problem - the ads that beat you on cost to show are usually not the ads that beat
    you on turning clicks into leads.
    """
    return {m: find_exemplars(subject, population, m, window_days, **kw)
            for m in metrics}
