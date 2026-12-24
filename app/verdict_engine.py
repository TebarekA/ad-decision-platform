"""The seam between the two verdict engines.

Both engines run on every sweep. v1 (app/engine/diagnose.py) writes `action`,
`reason`, `confidence`, `secondary_*`; Phase 2 (app/engine/diagnose_v2.py) writes the
`v2_*` columns beside them on the same rows. Nothing is overwritten. This module is
the one place that resolves a stored row into the shape every template already
renders, given the engine the VIEWER is on - their own choice, held in their session
(app/web/app.py::_engine) and defaulting to the current verdicts.

Why a column seam rather than a second table or a rule_version row tag: the pages,
the status loop, the analytics and the email all read `action` off one row. Renaming
at the read boundary means none of them learn a second vocabulary, the current
verdicts stay exactly where they were, and switching back is one click.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime
from typing import Iterable, Optional

from app import settings
from app.engine import diagnose_v2 as v2
from app.engine.models import QUIET, Action
from app.targets import Targets

log = logging.getLogger("verdict_engine")

#: Stored column -> the v2 column it is read from while the switch is on.
ROW_MAP = (("action", "v2_action"), ("reason", "v2_reason"), ("confidence", "v2_confidence"),
           ("owner", "v2_owner"), ("secondary_action", "v2_secondary_action"),
           ("secondary_reason", "v2_secondary_reason"),
           ("explanation", "v2_explanation"))
HISTORY_MAP = (("action", "v2_action"), ("reason", "v2_reason"), ("confidence", "v2_confidence"),
               ("secondary_action", "v2_secondary_action"), ("secondary_reason", "v2_secondary_reason"))
CHANGE_MAP = (("verdict_before", "v2_verdict_before"),
              ("verdict_before_reason", "v2_verdict_before_reason"))
SNAP_MAP = (("needs_action", "v2_needs_action"), ("verdicts", "v2_verdicts"),
            ("volume_state", "v2_volume_state"), ("client_leads", "v2_client_leads"),
            ("expected_leads", "v2_expected_leads"), ("lead_target", "v2_lead_target"),
            ("lead_period_days", "v2_lead_period_days"),
            ("volume_basis", "v2_volume_basis"), ("period_since", "v2_period_since"),
            ("period_until", "v2_period_until"))

#: Every verdict name, from either engine, that asks for work. Templates that used to
#: hard-code the v1 list read this instead.
ACTIONABLE_ALL: frozenset = frozenset(
    {"cut", "scale", "soften", "rewrite", "new_creative", "check_comments", "landing_page",
     "fix_page_speed", "fix_targeting", "broaden_audience", "improve_image_headline",
     "improve_copy_offer", "improve_page_speed", "improve_landing_page"} | set(v2.ACTIONABLE))


def engine() -> str:
    """The engine to read when a caller did not name one: this deployment's default,
    the current verdicts. A PAGE never lands here - it passes the viewer's own choice
    (app/web/app.py::_engine) into every resolve_* call below."""
    return settings.default_engine()


def role_prefix(eng: Optional[str] = None) -> str:
    """The status-item role prefix for an engine: "" for v1, "v2_" for Phase 2."""
    return "v2_" if (eng or engine()) == "v2" else ""


def label(eng: Optional[str] = None) -> str:
    return settings.ENGINE_LABEL.get(eng or engine(), "Current")


def _swap(row: dict, mapping) -> dict:
    """A copy of `row` reading the v2 columns, the v1 values kept under *_v1. Where the
    row has no v2 answer (written before Phase 2 shipped) the v1 value stays and
    `engine` says "v1-fallback" - never silently the wrong engine."""
    out = dict(row)
    has_v2 = any(row.get(v2c) not in (None, "") for _c, v2c in mapping[:1])
    out["engine"] = "v2" if has_v2 else "v1-fallback"
    for col, v2col in mapping:
        out[col + "_v1"] = row.get(col)
        if has_v2:
            out[col] = row.get(v2col)
    if has_v2 and "rank" in out:
        out["rank"] = None            # let the display recompute it for the v2 action
    return out


def resolve_rows(rows: Iterable[dict], eng: Optional[str] = None) -> list[dict]:
    """Stored ad rows (ad_current) as the active engine reads them."""
    rows = list(rows)
    if (eng or engine()) != "v2":
        return rows
    return [_swap(r, ROW_MAP) for r in rows]


def resolve_history(rows: Iterable[dict], eng: Optional[str] = None) -> list[dict]:
    """Shadow-history rows (ad_verdict) as the active engine reads them."""
    rows = list(rows)
    if (eng or engine()) != "v2":
        return rows
    return [_swap(r, HISTORY_MAP) for r in rows]


def resolve_changes(rows: Iterable[dict], eng: Optional[str] = None) -> list[dict]:
    """Change rows (ad_change): the verdict the ad carried before the change."""
    rows = list(rows)
    if (eng or engine()) != "v2":
        return rows
    return [_swap(r, CHANGE_MAP) for r in rows]


def resolve_snaps(snaps: dict, eng: Optional[str] = None) -> dict:
    """Account snapshots keyed by client: the to-act-on count and verdict tally."""
    if (eng or engine()) != "v2":
        return snaps
    out = {}
    for k, snap in snaps.items():
        out[k] = _swap(snap, SNAP_MAP) if snap else snap
    return out


# --------------------------------------------------------------------------- #
# the sweep side
# --------------------------------------------------------------------------- #

def evaluate_live(live, targets: Targets, window_days: int, *, flags_by_ad: Optional[dict] = None,
                  changes_by_ad: Optional[dict] = None, testing_ids: Optional[set] = None,
                  now: Optional[datetime] = None, verified_tracking: Optional[set] = None,
                  period: Optional[dict] = None) -> dict:
    try:
        ads = [a.ad for a in live.ads]
        return v2.evaluate_client(ads, targets, window_days, flags_by_ad=flags_by_ad,
                                  changes_by_ad=changes_by_ad, testing_ids=testing_ids, now=now,
                                  verified_tracking=verified_tracking,
                                  period=period if period is not None else getattr(live, "period", None))
    except Exception:
        log.exception("v2: account pass failed for %s - rows keep v1 only", getattr(live, "client", "?"))
        return {}


def substitute(live, evals: dict):
    """A copy of `live` whose verdicts are the Phase 2 ones, for the live (uncached)
    ad-review path. Ads with no evaluation keep their v1 verdict."""
    from app.meta_live import AdVerdict
    out = []
    for av in live.ads:
        ev = evals.get(str(av.ad.id))
        out.append(AdVerdict(av.ad, ev.to_verdict()) if ev is not None else av)
    out.sort(key=lambda a: (a.rank, -(a.ad.metrics.spend or 0)))
    return replace(live, ads=out)


def account_fields(evals: dict) -> dict:
    """The Phase 2 columns on the account row: how many ads ask for work, and the tally
    by label - the same two figures the v1 account row carries."""
    from app.meta_live import ACTION_LABEL
    quiet = QUIET
    tally: dict[str, int] = {}
    needs = 0
    volume: dict = {}
    for ev in evals.values():
        lbl = ACTION_LABEL.get(ev.action, ev.action.value)
        tally[lbl] = tally.get(lbl, 0) + 1
        if ev.action not in quiet or ev.secondary is not None:
            needs += 1
        if not volume and ev.evidence:
            e = ev.evidence
            p = e.get("volume_period") or {}
            volume = {"v2_volume_state": ev.volume_state, "v2_client_leads": e.get("client_leads"),
                      "v2_expected_leads": e.get("expected_leads"), "v2_lead_target": e.get("lead_target"),
                      "v2_lead_period_days": e.get("lead_period_days"),
                      "v2_volume_basis": e.get("volume_basis"),
                      "v2_period_since": p.get("since"), "v2_period_until": p.get("until")}
    return {"v2_needs_action": needs, "v2_verdicts": tally, **volume}


def summary(evals_by_client: Iterable[dict]) -> dict:
    tally: dict[str, int] = {}
    n = exempt = provisional = 0
    for evals in evals_by_client:
        for ev in evals.values():
            n += 1
            tally[ev.action.value] = tally.get(ev.action.value, 0) + 1
            if ev.eligibility == "exempt":
                exempt += 1
            if ev.target_source == "board":
                provisional += 1
    return {"evaluated": n, "by_action": tally, "exempt": exempt, "provisional_target": provisional,
            "rule_version": v2.RULE_VERSION}
