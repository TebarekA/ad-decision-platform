"""Live Meta metrics and per-ad verdicts for one client, cached."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Optional

from app import config
from app.engine.baselines import build_baseline, spread
from app.engine.diagnose import diagnose
from datetime import datetime, timezone

from app.engine import classify
from app.engine.models import QUIET, Account, Action, Ad, Metrics, Verdict
from app.snapshots import parse_ts
from app.platforms import meta_match
from app.platforms.meta import MetaPlatform

log = logging.getLogger("meta_live")

_TTL = 300.0
_cache: dict[str, tuple[float, "ClientLive"]] = {}
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()

#: Order the drill-down lists verdicts in: what needs a decision first, noise last.
ACTION_ORDER = [
    Action.CUT,
    Action.IMPROVE_LANDING_PAGE, Action.IMPROVE_PAGE_SPEED,
    Action.LANDING_PAGE, Action.FIX_PAGE_SPEED, Action.BROADEN_AUDIENCE,
    Action.FIX_TARGETING, Action.CHECK_COMMENTS, Action.NEW_CREATIVE,
    Action.IMPROVE_IMAGE_HEADLINE, Action.IMPROVE_COPY_OFFER,
    Action.REWRITE, Action.SOFTEN, Action.SCALE,
    # Cross-account suggestions sit below every primary verdict: they are a second line
    # of guidance on an ad that already has an answer, not a competing answer.
    Action.COPY_VARIANT, Action.TRY_CONCEPT, Action.CREATIVE_APPROACH, Action.TRANSFER_ELEMENT,
    Action.CHECK_TRACKING, Action.NOT_EVALUATED, Action.CONFIGURE_TARGETS, Action.CHECK_DELIVERY,
    Action.UNDER_DELIVERY, Action.CHECK_PACING,
    Action.CHECK_ARRIVAL, Action.INVESTIGATE_CONVERSION, Action.COST_RISE_SHARED, Action.EXPENSIVE_IMPRESSIONS,
    Action.BUDGET_RAISED_COST, Action.INVESTIGATE_AUDIENCE, Action.TEST_CREATIVE, Action.INVESTIGATE_ECONOMICS,
    Action.SCALE_PENDING,
    Action.INVESTIGATE_COST, Action.REVIEW_BUDGET, Action.REVIEW_ALLOCATION, Action.INVESTIGATE_VOLUME,
    Action.WATCH, Action.KEEP, Action.HOLD,
    Action.ENDED,
]
_RANK = {a: i for i, a in enumerate(ACTION_ORDER)}

#: Plain-English headline per action. The engine's `reason` carries the evidence;
#: this is the label an ads manager scans a list by.
ACTION_LABEL = {
    Action.CUT: "Cut",
    Action.SCALE: "Scale",
    Action.KEEP: "Working",
    # Legacy names read as their successors (models.RETIRED); Soften keeps its own
    # label until the next sweep rewrites the row.
    Action.SOFTEN: "Soften the creative",
    Action.REWRITE: "Improve image / headline",
    Action.NEW_CREATIVE: "Needs a fresh asset",
    Action.CHECK_COMMENTS: "Check comments",
    Action.LANDING_PAGE: "Improve landing page content",
    Action.FIX_PAGE_SPEED: "Improve page speed",
    Action.IMPROVE_IMAGE_HEADLINE: "Improve image / headline",
    Action.IMPROVE_COPY_OFFER: "Improve ad copy / offer",
    Action.IMPROVE_PAGE_SPEED: "Improve page speed",
    Action.IMPROVE_LANDING_PAGE: "Improve landing page content",
    Action.FIX_TARGETING: "Audience is expensive",
    Action.BROADEN_AUDIENCE: "Audience too small",
    Action.COPY_VARIANT: "Take ideas from same creative elsewhere",
    Action.TRY_CONCEPT: "Take winning offer from similar client",
    Action.CREATIVE_APPROACH: "Take winning creative approach",
    Action.TRANSFER_ELEMENT: "Take winning idea from different client",
    Action.WATCH: "Watch",
    Action.HOLD: "Too early to judge",
    Action.CONFIGURE_TARGETS: "Configure targets",
    Action.CHECK_TRACKING: "Check tracking",
    Action.CHECK_DELIVERY: "Not delivering",
    Action.ENDED: "Ended",
    Action.UNDER_DELIVERY: "Under-spending its budget",
    Action.CHECK_PACING: "Check budget pacing",
    Action.SCALE_PENDING: "Scale candidate - confirm",
    Action.TEST_CREATIVE: "Test creative",
    Action.EXPENSIVE_IMPRESSIONS: "Expensive impressions",
    Action.COST_RISE_SHARED: "Account-wide cost rise",
    Action.BUDGET_RAISED_COST: "Budget increase raised costs",
    Action.INVESTIGATE_AUDIENCE: "Investigate audience constraints",
    Action.INVESTIGATE_ECONOMICS: "Review target / offer",
    Action.CHECK_ARRIVAL: "Clicks not reaching the page",
    Action.INVESTIGATE_CONVERSION: "Destination converts poorly",
    Action.NOT_EVALUATED: "Not evaluated",
    Action.INVESTIGATE_VOLUME: "Investigate volume",
    Action.REVIEW_BUDGET: "Review budget",
    Action.REVIEW_ALLOCATION: "Review allocation",
    Action.INVESTIGATE_COST: "Investigate impression costs",
}

#: Which actions belong to whom. Routing is half the value - a landing-page problem
#: sent to the content team wastes two people's time (decision-engine 3, last row).
ACTION_OWNER = {
    Action.LANDING_PAGE: "Client success",
    Action.NEW_CREATIVE: "Content",
    Action.SOFTEN: "Content",
    Action.REWRITE: "Content",
    Action.CHECK_COMMENTS: "Ads manager",
    Action.CUT: "Ads manager",
    Action.SCALE: "Ads manager",
    # Targeting and audience size are set on the ad set, not the creative - these are
    # the ads manager's dials and routing them to Content wastes two people's time.
    Action.FIX_TARGETING: "Ads manager",
    Action.BROADEN_AUDIENCE: "Ads manager",
    Action.TRY_CONCEPT: "Ads manager",
    Action.FIX_PAGE_SPEED: "Client success",
    Action.IMPROVE_PAGE_SPEED: "Client success",
    Action.IMPROVE_LANDING_PAGE: "Client success",
    Action.IMPROVE_IMAGE_HEADLINE: "Content",
    Action.IMPROVE_COPY_OFFER: "Content",
    Action.COPY_VARIANT: "Content",
    Action.CREATIVE_APPROACH: "Content",
    Action.TRANSFER_ELEMENT: "Content",
    # Phase 2 owners, mirrored from app/engine/diagnose_v2.OWNER (a test keeps them equal).
    Action.CONFIGURE_TARGETS: "Account owner",
    Action.CHECK_TRACKING: "Ads manager",
    Action.CHECK_DELIVERY: "Ads manager",
    Action.UNDER_DELIVERY: "Ads manager",
    Action.CHECK_PACING: "Ads manager",
    Action.SCALE_PENDING: "Ads manager",
    Action.TEST_CREATIVE: "Content",
    Action.EXPENSIVE_IMPRESSIONS: "Ads manager",
    Action.COST_RISE_SHARED: "Ads manager",
    Action.BUDGET_RAISED_COST: "Ads manager",
    Action.INVESTIGATE_AUDIENCE: "Ads manager",
    Action.INVESTIGATE_ECONOMICS: "Ads manager",
    Action.CHECK_ARRIVAL: "Client success",
    Action.INVESTIGATE_CONVERSION: "Client success",
    Action.NOT_EVALUATED: "Ads manager",
    Action.INVESTIGATE_VOLUME: "Ads manager",
    Action.REVIEW_BUDGET: "Ads manager",
    Action.REVIEW_ALLOCATION: "Ads manager",
    Action.INVESTIGATE_COST: "Ads manager",
}


#: Meta statuses that mean "trying to run and failing" rather than "switched off".
#: These are the ones a human has to do something about today.
BROKEN_STATUSES = ("WITH_ISSUES", "DISAPPROVED", "PENDING_REVIEW",
                   "PENDING_BILLING_INFO")


def _quiet_reason(breakdown: dict) -> str:
    """Plain English for an account with nothing ACTIVE."""
    if not breakdown:
        return "No active ads in this account."
    total = sum(breakdown.values())
    broken = sum(n for k, n in breakdown.items() if k in BROKEN_STATUSES)
    if broken:
        return (f"No active ads - but {broken} of {total} have delivery issues "
                f"(rejected, in review or a billing problem). Needs a look.")
    return f"No active ads. {total} ads in the account, all paused."


@dataclass
class AdVerdict:
    ad: Ad
    verdict: Verdict

    @property
    def label(self) -> str:
        return ACTION_LABEL.get(self.verdict.action, self.verdict.action.value)

    @property
    def owner(self) -> Optional[str]:
        return ACTION_OWNER.get(self.verdict.action)

    @property
    def rank(self) -> int:
        return _RANK.get(self.verdict.action, 99)


@dataclass
class ClientLive:
    """Everything the drill-down needs for one client."""

    client: str
    account_id: Optional[str]
    account_name: Optional[str]
    confidence: str
    match_reason: str
    ads: list[AdVerdict] = field(default_factory=list)
    baseline: Optional[object] = None
    spread: dict = field(default_factory=dict)
    error: Optional[str] = None
    #: Why there is no data, as a stable token rather than prose. Callers branch on
    #: this; `error` is for humans and its wording is free to change. Without it a
    #: consumer has to string-match "No active ads in this account.", and an account
    #: that is simply paused gets filed as a failure.
    reason_code: Optional[str] = None
    #: effective_status -> count, filled only when an account has nothing ACTIVE.
    status_breakdown: dict = field(default_factory=dict)
    #: When the sweep that produced this data ran. None when computed live.
    captured_at: Optional[str] = None
    fetched_at: float = 0.0
    period: Optional[dict] = None
    platform: str = "meta"

    @property
    def ok(self) -> bool:
        return self.error is None and self.account_id is not None

    @property
    def totals(self) -> dict:
        spend = sum(a.ad.metrics.spend for a in self.ads)
        leads = sum(a.ad.metrics.leads for a in self.ads)
        impr = sum(a.ad.metrics.impressions for a in self.ads)
        clicks = sum(a.ad.metrics.clicks for a in self.ads)
        return {
            "spend": spend or None,
            "leads": leads or None,
            "cpl": (spend / leads) if leads else None,
            "cpm": (spend / impr * 1000) if impr else None,
            "ctr": (clicks / impr) if impr else None,
            "opt_in": (leads / clicks) if clicks else None,
            "ads": len(self.ads),
            "delivering": sum(1 for a in self.ads if a.ad.metrics.impressions > 0),
        }

    def counts(self) -> list[tuple[str, int, str]]:
        """(label, n, action) per verdict, in decision order, skipping empties.

        The ACTION travels with the label so a template can colour by it. Deriving a
        CSS class from the label's first word meant rewording "Working" or "Needs a
        fresh asset" silently orphaned its own colour - which is how most of the
        pills on this page ended up grey.
        """
        out = []
        for act in ACTION_ORDER:
            n = sum(1 for a in self.ads if a.verdict.action is act)
            if n:
                out.append((ACTION_LABEL[act], n, act.value))
        return out

    def campaigns(self) -> list[dict]:
        """Campaign roll-up, worst cost per lead first.

        Cost per lead pools spend and leads across the campaign rather than averaging
        its ads' CPLs, and a campaign with no leads sorts LAST - unknown is not the
        same as expensive.
        """
        groups: dict = {}
        for a in self.ads:
            key = a.ad.campaign_id or "__none__"
            g = groups.setdefault(key, {
                "id": a.ad.campaign_id,
                "name": a.ad.campaign_name or "No campaign recorded",
                "ads": 0, "spend": 0.0, "leads": 0, "needs_action": 0,
            })
            g["ads"] += 1
            g["spend"] += a.ad.metrics.spend or 0.0
            g["leads"] += a.ad.metrics.leads or 0
            if a.verdict.action not in QUIET or a.verdict.secondary:
                g["needs_action"] += 1
        out = []
        for g in groups.values():
            g["cpl"] = (g["spend"] / g["leads"]) if g["leads"] else None
            out.append(g)
        out.sort(key=lambda g: (g["cpl"] is None, -(g["cpl"] or 0)))
        return out

    @property
    def needs_action(self) -> list[AdVerdict]:
        return [a for a in self.ads
                if a.verdict.action not in QUIET
                or a.verdict.secondary is not None]


def _lock(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


#: The team's name for each platform key, for sentences ("Meta fetch failed").
PLATFORM_NAME = {"meta": "Meta", "google_ads": "Google Ads", "tiktok": "TikTok"}


def is_configured(platform: str = "meta") -> bool:
    if platform == "google_ads":
        return config.is_configured("google_ads")
    if platform == "tiktok":
        return config.is_configured("tiktok")
    return bool(config.credentials("meta").get("META_ACCESS_TOKEN"))


_google: Optional[object] = None
_tiktok: Optional[object] = None


def _platform(platform: str = "meta"):
    global _google, _tiktok
    if platform == "google_ads":
        if _google is None:
            from app.platforms.google_ads import GoogleAdsPlatform
            c = config.credentials("google_ads")
            _google = GoogleAdsPlatform(c["GOOGLE_ADS_CLIENT_ID"], c["GOOGLE_ADS_CLIENT_SECRET"],
                                        c["GOOGLE_ADS_REFRESH_TOKEN"], c["GOOGLE_ADS_LOGIN_CUSTOMER_ID"])
        return _google
    if platform == "tiktok":
        if _tiktok is None:
            from app.platforms.tiktok import TikTokPlatform
            c = config.credentials("tiktok")
            _tiktok = TikTokPlatform(c["TIKTOK_APP_ID"], c["TIKTOK_APP_SECRET"], c["TIKTOK_ACCESS_TOKEN"],
                                     advertiser_ids=c.get("TIKTOK_ADVERTISER_IDS") or None)
        return _tiktok
    if platform != "meta":
        raise ValueError(f"no adapter for platform {platform!r}")
    return MetaPlatform(config.credentials("meta")["META_ACCESS_TOKEN"])


def _adapter(platform: str = "meta"):
    """The adapter for a platform. Meta's is asked for with no argument, which is the
    call the tests stub with a zero-argument stand-in."""
    return _platform() if platform == "meta" else _platform(platform)


def _account_period(acct: Account, period_days: int, platform: str = "meta") -> Optional[dict]:
    """The period-to-date pull, which never breaks the page: a platform without the
    call (a stub, another adapter) or a failed call reads as "no period", and the
    engine falls back to the window's rate and says so."""
    fn = getattr(_adapter(platform), "account_period", None)
    if fn is None:
        return None
    try:
        return fn(acct, period_days)
    except Exception:
        log.warning("meta_live: period-to-date pull failed for account %s", acct.id, exc_info=True)
        return None


def fetch(client: str, board_account_id: Optional[str], accounts: list[dict],
          *, days: int = 30, target_cpl: Optional[float] = None,
          force: bool = False, region: Optional[str] = None,
          check_comments: bool = False, lead_period_days: Optional[int] = None,
          platform: str = "meta") -> ClientLive:
    """Live metrics and verdicts for one client on one platform. Never raises."""
    # Every input that changes the ANSWER belongs in the key. target_cpl feeds
    # was_performing, which gates the fatigue and comments overrides, so caching on
    # client+window alone would serve verdicts computed against a stale target - an
    # operator changing a target and seeing no change is exactly how a tool loses trust.
    # check_comments changes the VERDICTS, so it belongs in the key - a page load and
    # a sweep must not share a cached answer computed with the other's setting.
    key = (f"{platform}|{client}|{days}|{board_account_id or '-'}|"
           f"{target_cpl if target_cpl else '-'}|{region or '-'}|{int(check_comments)}|{lead_period_days or '-'}")
    pname = PLATFORM_NAME.get(platform, platform)
    now = time.time()
    hit = _cache.get(key)
    if hit and not force and now - hit[0] < _TTL:
        return hit[1]

    with _lock(key):
        hit = _cache.get(key)
        if hit and not force and time.time() - hit[0] < _TTL:
            return hit[1]

        try:
            m = meta_match.resolve(client, board_account_id, accounts,
                                   overrides=meta_match.overrides_for(platform))
        except Exception as exc:                      # a malformed portfolio must not 500
            live = ClientLive(client=client, account_id=None, account_name=None,
                              confidence=meta_match.UNMATCHED,
                              match_reason="resolver failed",
                              error=f"Could not resolve an ad account: {exc}"[:160],
                              reason_code="resolver_failed", fetched_at=time.time(), platform=platform)
            log.exception("meta_live: resolver raised for %s", client)
            _cache[key] = (time.time(), live)
            return live
        live = ClientLive(client=client, account_id=None, account_name=None,
                          confidence=m.confidence, match_reason=m.reason,
                          fetched_at=time.time(), platform=platform)
        if not m.matched:
            live.error = m.reason
            live.reason_code = "unmatched"
            log.info("meta_live: %s unmatched - %s", client, m.reason)
            _cache[key] = (time.time(), live)
            return live

        live.account_id = m.account_ids[0]
        live.account_name = m.account_names[0] if m.account_names else None

        acct = Account(id=live.account_id, client_name=client, platform=platform,
                       target_cpl=target_cpl, region=region,
                       vertical=classify.vertical_from_text(client, live.account_name),
                       vertical_source="keyword",
                       climate=classify.climate_zone(region),
                       market_size=classify.market_size(region),
                       timezone_name=next((a.get("timezone_name") for a in accounts
                                           if str(a.get("account_id") or "") == str(live.account_id)), None))
        adapter = _adapter(platform)
        try:
            ads = list(adapter.list_ads(acct, days=days))
        except Exception as exc:                      # never break the page
            live.error = f"{pname} fetch failed: {exc}"[:160]
            live.reason_code = "fetch_failed"
            log.exception("meta_live: %s fetch failed for %s", pname, client)
            _cache[key] = (time.time(), live)
            return live

        if not ads:
            try:
                breakdown = adapter.status_breakdown(live.account_id)
            except Exception:
                breakdown = {}
                log.warning("meta_live: status breakdown failed for %s", client)
            live.error = _quiet_reason(breakdown)
            live.reason_code = "no_ads"
            live.status_breakdown = breakdown
            _cache[key] = (time.time(), live)
            return live

        if check_comments and platform == "meta":
            ads = _add_comment_counts(ads, client)
        if lead_period_days:
            live.period = _account_period(acct, int(lead_period_days), platform)

        base = build_baseline(live.account_id, ads, days_history=days)
        by_channel = _channel_baselines(platform, live.account_id, ads, days)
        live.baseline = base
        live.spread = spread(ads)
        live.ads = sorted(
            (AdVerdict(ad, diagnose(ad, _baseline_for(ad, base, by_channel))) for ad in ads),
            key=lambda a: (a.rank, -(a.ad.metrics.spend or 0)),
        )
        live.fetched_at = time.time()
        _cache[key] = (time.time(), live)
        log.info("meta_live: %s/%s -> %d ads, %d need action (account %s)",
                 platform, client, len(live.ads), len(live.needs_action), live.account_id)
        return live


#: An account's ads need this many in a channel before the channel sets its own bar.
CHANNEL_BASELINE_MIN_ADS = 3


def _channel_baselines(platform: str, account_id: str, ads: list, days: int) -> dict:
    if platform != "google_ads":
        return {}
    groups: dict = {}
    for ad in ads:
        groups.setdefault(ad.objective_family or "unknown", []).append(ad)
    out = {}
    for channel, members in groups.items():
        if len(members) >= CHANNEL_BASELINE_MIN_ADS:
            out[channel] = build_baseline(f"{account_id}:{channel}", members, days_history=days)
    return out


def _baseline_for(ad, account_base, by_channel: dict):
    """The channel's baseline when the account has enough ads in it, else the account's."""
    return by_channel.get(ad.objective_family or "unknown", account_base)


def _wants_comment_check(ad: Ad) -> bool:
    """Would this ad's verdict actually depend on its comments?

    Only ads that WERE performing and are not fatigued reach that branch - a
    previously-good ad that went bad with no frequency explanation. Checking every ad
    would multiply the sweep's API cost for a rule that could not change their
    verdict anyway.
    """
    return bool(ad.was_performing) and (
        ad.frequency is None or ad.frequency < config.FATIGUE_FREQUENCY)


def _add_comment_counts(ads: list[Ad], client: str) -> list[Ad]:
    """Fill negative_comments on the ads whose verdict can turn on it.

    Fails soft in both directions. A comment lookup that errors returns 0, and 0 only
    ever SUPPRESSES a cut, so the conservative direction is preserved.
    """
    if not config.ENABLE_COMMENT_CHECK:
        return ads
    candidates = [a for a in ads if _wants_comment_check(a)]
    if not candidates:
        return ads
    capped = candidates[:config.COMMENT_CHECK_MAX]
    if len(candidates) > len(capped):
        # Never silently truncate. The ads dropped here keep negative_comments=0,
        # which biases toward CUT - so say how many were not looked at.
        log.warning("meta_live: %s has %d ads needing a comment check, checking the "
                    "first %d - the rest keep a zero count",
                    client, len(candidates), len(capped))
    platform = _platform()
    counts: dict[str, int] = {}
    for ad in capped:
        try:
            counts[ad.id] = platform.negative_comment_count(ad)
        except Exception:
            log.warning("meta_live: comment check failed for ad %s", ad.id)
            counts[ad.id] = 0
    found = sum(1 for n in counts.values() if n)
    log.info("meta_live: %s - checked comments on %d ads, %d had negative comments",
             client, len(capped), found)
    if not found:
        return ads
    return [replace(a, negative_comments=counts[a.id]) if counts.get(a.id) else a
            for a in ads]


def from_stored(client: str, rows: list[dict], window_days: int) -> ClientLive:
    """Rebuild a ClientLive from rows the sweep already stored.

    It also removes a way for the two pages to disagree: the ad list and the
    drill-down now read the same stored verdict rather than recomputing it.
    """
    live = ClientLive(client=client, account_id=None, account_name=None,
                      confidence="stored", match_reason="from the last sweep",
                      fetched_at=time.time())
    if not rows:
        live.error = "No stored ads for this client yet."
        live.reason_code = "no_ads"
        return live
    live.account_id = rows[0].get("account_id")
    live.platform = rows[0].get("platform") or "meta"
    acct = Account(id=live.account_id or "", client_name=client, platform=live.platform)
    out = []
    for r in rows:
        m = Metrics(spend=float(r.get("spend") or 0),
                    impressions=int(r.get("impressions") or 0),
                    clicks=int(r.get("clicks") or 0),
                    leads=int(r.get("leads") or 0))
        created = parse_ts(r.get("created_at")) or datetime.now(timezone.utc)
        ad = Ad(id=str(r.get("ad_id")), name=r.get("ad_name") or str(r.get("ad_id")),
                account=acct, metrics=m, created_at=created,
                frequency=(float(r["frequency"]) if r.get("frequency") is not None else None),
                campaign_id=r.get("campaign_id"), campaign_name=r.get("campaign_name"),
                adset_id=r.get("adset_id"), adset_name=r.get("adset_name"))
        try:
            action = Action(r.get("action") or "hold")
        except ValueError:
            # An action we do not recognise must not take the page down, and must not
            # quietly become something else either.
            log.warning("meta_live: unknown stored action %r on ad %s",
                        r.get("action"), r.get("ad_id"))
            action = Action.HOLD
        secondary = None
        if r.get("secondary_action"):
            try:
                secondary = Verdict(action=Action(r["secondary_action"]),
                                    reason=r.get("secondary_reason") or "",
                                    confidence=r.get("confidence") or "high")
            except ValueError:
                log.warning("meta_live: unknown stored secondary %r on ad %s",
                            r.get("secondary_action"), r.get("ad_id"))
        evidence = {"explanation": r["explanation"]} if isinstance(r.get("explanation"), dict) else {}
        out.append(AdVerdict(ad, Verdict(action=action,
                                         reason=r.get("reason") or "",
                                         confidence=r.get("confidence") or "high",
                                         evidence=evidence,
                                         secondary=secondary)))
    live.ads = sorted(out, key=lambda a: (a.rank, -(a.ad.metrics.spend or 0)))
    live.spread = spread([a.ad for a in out])
    caps = [r.get("captured_at") for r in rows if r.get("captured_at")]
    live.captured_at = max(caps) if caps else None
    return live


def portfolio(force: bool = False, platform: str = "meta") -> list[dict]:
    """One platform's ad-account listing, cached separately - it changes far more slowly."""
    key = f"__portfolio__{platform}"
    hit = _cache.get(key)
    if hit and not force and time.time() - hit[0] < _TTL * 6:
        return hit[1]
    with _lock(key):
        try:
            accts = _adapter(platform).list_accounts()
        except Exception:
            log.exception("meta_live: %s portfolio listing failed", platform)
            return hit[1] if hit else []
        rows = [{"id": f"act_{a.id}" if platform == "meta" else a.id, "account_id": a.id, "name": a.client_name,
                 "timezone_name": a.timezone_name}
                for a in accts]
        _cache[key] = (time.time(), rows)
        log.info("meta_live: %s portfolio cached - %d accounts", platform, len(rows))
        return rows


def clear_cache() -> None:
    _cache.clear()
