"""Per-account rolling baselines."""
from __future__ import annotations

import logging
from statistics import median
from typing import Iterable, Optional, Sequence

from app import config
from app.engine.models import Ad, Baseline

log = logging.getLogger("engine.baselines")


def _median_or_none(values: Sequence[float]) -> Optional[float]:
    return median(values) if values else None


def build_baseline(
    account_id: str,
    ads: Iterable[Ad],
    days_history: int,
    vertical_fallback: Optional[Baseline] = None,
) -> Baseline:
    """Median CPM / CTR / opt-in across an account's ads.

    Ads contributing no signal to a given metric are excluded from *that* metric only -
    an ad with impressions but no clicks still informs the CPM median.
    """
    ads = list(ads)
    cpms = [a.metrics.cpm for a in ads if a.metrics.cpm is not None]
    ctrs = [a.metrics.ctr for a in ads if a.metrics.ctr is not None]
    opts = [a.metrics.opt_in_rate for a in ads if a.metrics.opt_in_rate is not None]
    ctr_alls = [a.metrics.ctr_all for a in ads if a.metrics.ctr_all is not None]

    thin = days_history < config.BASELINE_MIN_DAYS or not cpms or not ctrs

    if thin and vertical_fallback is not None:
        log.info(
            "baseline account=%s using vertical fallback (days=%d ads=%d cpm_pts=%d)",
            account_id, days_history, len(ads), len(cpms),
        )
        return Baseline(
            account_id=account_id,
            cpm_median=vertical_fallback.cpm_median,
            ctr_median=vertical_fallback.ctr_median,
            opt_in_median=vertical_fallback.opt_in_median,
            days_history=days_history,
            is_fallback=True,
            ctr_all_median=vertical_fallback.ctr_all_median,
        )

    if thin:
        # No own history and no fallback available. Say so loudly rather than
        # returning a confident-looking baseline built from two data points.
        log.warning(
            "baseline account=%s is THIN and has no vertical fallback "
            "(days=%d ads=%d) - recommendations will be low confidence",
            account_id, days_history, len(ads),
        )

    return Baseline(
        account_id=account_id,
        cpm_median=_median_or_none(cpms),
        ctr_median=_median_or_none(ctrs),
        opt_in_median=_median_or_none(opts),
        days_history=days_history,
        is_fallback=False,
        ctr_all_median=_median_or_none(ctr_alls),
    )


def build_vertical_baseline(vertical: str, ads: Iterable[Ad]) -> Baseline:
    """Book-wide medians for one vertical, used as cold-start fallback."""
    ads = list(ads)
    cpms = [a.metrics.cpm for a in ads if a.metrics.cpm is not None]
    ctrs = [a.metrics.ctr for a in ads if a.metrics.ctr is not None]
    opts = [a.metrics.opt_in_rate for a in ads if a.metrics.opt_in_rate is not None]
    log.info("vertical baseline %s built from %d ads", vertical, len(ads))
    return Baseline(
        account_id=f"vertical:{vertical}",
        cpm_median=_median_or_none(cpms),
        ctr_median=_median_or_none(ctrs),
        opt_in_median=_median_or_none(opts),
        days_history=0,
        is_fallback=True,
    )


def spread(ads: Iterable[Ad]) -> dict:
    """p10 / median / p90 of CPL across an account's live ads."""
    cpls = sorted(a.metrics.cpl for a in ads if a.metrics.cpl is not None)
    if not cpls:
        return {"p10": None, "median": None, "p90": None, "n": 0}

    def pct(p: float) -> float:
        if len(cpls) == 1:
            return cpls[0]
        idx = min(len(cpls) - 1, max(0, round(p * (len(cpls) - 1))))
        return cpls[idx]

    return {"p10": pct(0.10), "median": median(cpls), "p90": pct(0.90), "n": len(cpls)}
