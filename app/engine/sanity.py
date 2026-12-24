from __future__ import annotations

from typing import Optional

from app import config
from app.engine.models import Ad

def _money(v: float) -> str:
    return f"${v:,.2f}"


def _pct(v: float) -> str:
    return f"{v * 100:.2f}%"


def annotate(ad: Ad) -> list[dict]:
    """How this ad sits against the client's own written thresholds.

    Returns a list of {metric, state, value, threshold, note}. `state` is one of
    "good", "watch", "bad" - never an action, never a verdict.
    """
    if not config.ENABLE_SANITY_BANDS:
        return []

    m = ad.metrics
    out: list[dict] = []

    cpm = m.cpm
    if cpm is not None:
        if cpm > config.SANITY_CPM_HIGH:
            out.append({"metric": "CPM", "state": "bad", "value": _money(cpm),
                        "threshold": _money(config.SANITY_CPM_HIGH),
                        "note": "above the band Morgan called really high"})
        elif cpm < config.SANITY_CPM_LOW:
            out.append({"metric": "CPM", "state": "good", "value": _money(cpm),
                        "threshold": _money(config.SANITY_CPM_LOW),
                        "note": "below the band - cheap to show"})
        else:
            out.append({"metric": "CPM", "state": "watch", "value": _money(cpm),
                        "threshold": f"{_money(config.SANITY_CPM_LOW)}"
                                     f"-{_money(config.SANITY_CPM_HIGH)}",
                        "note": "inside the normal band"})

    # Landing page views only mean something on an ad that has a landing page. A
    # lead-form ad can record a stray view; judging it on that is a finding about a
    # page that does not exist.
    lpv = m.lpv_rate if ad.destination == "landing_page" else None
    for label, reader, floor in (
        ("CTR (all)", m.ctr_all, config.SANITY_CTR_ALL_MIN),
        ("CTR (link)", m.ctr, config.SANITY_CTR_LINK_MIN),
        ("Landing page views", lpv, config.SANITY_LPV_MIN),
    ):
        if reader is None:
            continue
        out.append({
            "metric": label,
            "state": "good" if reader >= floor else "bad",
            "value": _pct(reader),
            "threshold": _pct(floor),
            "note": "meets the written target" if reader >= floor
                    else "under the written target",
        })
    return out


def summary_line(ad: Ad) -> Optional[str]:
    """One line for a row that has no space for a table."""
    marks = annotate(ad)
    if not marks:
        return None
    bad = [m["metric"] for m in marks if m["state"] == "bad"]
    if not bad:
        return "meets every written threshold"
    return "under the written target: " + ", ".join(bad)


def annotate_row(row: dict) -> list[dict]:
    """The same bands, from a STORED board row rather than an Ad."""
    if not config.ENABLE_SANITY_BANDS:
        return []

    def _f(k):
        v = row.get(k)
        try:
            return None if v is None or v == "" else float(v)
        except (TypeError, ValueError):
            return None

    out: list[dict] = []
    cpm = _f("cpm")
    if cpm is not None:
        if cpm > config.SANITY_CPM_HIGH:
            out.append({"metric": "CPM", "state": "bad", "value": _money(cpm),
                        "threshold": _money(config.SANITY_CPM_HIGH),
                        "note": "above the band Morgan called really high"})
        elif cpm < config.SANITY_CPM_LOW:
            out.append({"metric": "CPM", "state": "good", "value": _money(cpm),
                        "threshold": _money(config.SANITY_CPM_LOW),
                        "note": "below the band - cheap to show"})
        else:
            out.append({"metric": "CPM", "state": "watch", "value": _money(cpm),
                        "threshold": f"{_money(config.SANITY_CPM_LOW)}-{_money(config.SANITY_CPM_HIGH)}",
                        "note": "inside the normal band"})

    impr, clicks_all, clicks, lpv = _f("impressions"), _f("clicks_all"), _f("clicks"), _f("landing_page_views")
    ctr_all = (clicks_all / impr) if (impr and clicks_all is not None) else None
    ctr = _f("ctr")
    lpv_rate = ((lpv / clicks) if (clicks and lpv is not None) else None)         if row.get("destination") == "landing_page" else None
    for label, reader, floor in (
        ("CTR (all)", ctr_all, config.SANITY_CTR_ALL_MIN),
        ("CTR (link)", ctr, config.SANITY_CTR_LINK_MIN),
        ("Landing page views", lpv_rate, config.SANITY_LPV_MIN),
    ):
        if reader is None:
            continue
        out.append({"metric": label, "state": "good" if reader >= floor else "bad",
                    "value": _pct(reader), "threshold": _pct(floor),
                    "note": "meets the written target" if reader >= floor
                            else "under the written target"})
    return out
