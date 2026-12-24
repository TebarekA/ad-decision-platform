"""Google Ads - the YouTube / Demand Gen book - as the engine's shapes.

What is and is not here, and why:

Every call is a read. A failed pull raises, never returns an empty account: an empty
list reads as "the client paused everything" and would file an outage as a quiet day.
"""
from __future__ import annotations

import logging
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Iterable, Optional

import requests

from app import config
from app.engine.models import Account, Ad, DayMetrics, Metrics
from app.platforms.base import account_zone, period_bounds, window_bounds

log = logging.getLogger("platform.google_ads")

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://googleads.googleapis.com"
TIMEOUT = 90
RETRIES = 3
#: Conversion-action categories that mean "a lead" (Google's ConversionActionCategory).
#: Purchases, page views, engagement and YouTube follow-on views are not leads.
LEAD_CATEGORIES = ("SUBMIT_LEAD_FORM", "PHONE_CALL_LEAD", "CONVERTED_LEAD", "QUALIFIED_LEAD",
                   "IMPORTED_LEAD", "BOOK_APPOINTMENT", "REQUEST_QUOTE", "CONTACT")
#: An ad that change_status does not know was added more than 30 days ago.
UNKNOWN_AGE_DAYS = 31
#: Attribute pulls (creatives, assets, change log) are the same for both windows of a
#: sweep, so they are kept for an hour per account - three operations saved per window.
ATTR_TTL_SECONDS = 3600
#: The ad types whose assets rotate: no single headline or body to diff.
ROTATING_AD_TYPES = frozenset({"DEMAND_GEN_MULTI_ASSET_AD", "RESPONSIVE_SEARCH_AD", "RESPONSIVE_DISPLAY_AD"})
FREQUENCY_CHANNELS = frozenset({"DEMAND_GEN", "VIDEO", "DISPLAY"})


class GoogleAdsError(RuntimeError):
    """A Google Ads call that failed in a way the caller must know about."""


def _f(v, default: float = 0.0) -> float:
    if v is None or v == "":
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        log.warning("google_ads: unparseable numeric value %r - treating as %s", v, default)
        return default


def _micros(v) -> float:
    return _f(v) / 1e6


def _leads(conversions: float) -> int:
    """Google counts fractional conversions (data-driven attribution); a lead is whole."""
    return int(round(conversions))


def _ad_id_of(resource: Optional[str]) -> Optional[str]:
    """'customers/1/adGroupAds/22~333' -> '333'; 'customers/1/ads/333' -> '333'."""
    if not resource:
        return None
    tail = resource.rsplit("/", 1)[-1]
    return tail.split("~")[-1] if tail else None


def _change_time(s: Optional[str], zone) -> Optional[datetime]:
    """change_status times are 'YYYY-MM-DD HH:MM:SS' in the account's timezone."""
    if not s:
        return None
    try:
        return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=zone).astimezone(timezone.utc)
    except ValueError:
        return None


def ads_url(customer_id: Optional[str], campaign_id: Optional[str], ad_group_id: Optional[str]) -> Optional[str]:
    """A link into the Google Ads UI, at the ad group the ad sits in. Google's UI has no
    stable per-ad URL without its own obfuscated ids, so this lands one level up; the
    customer id in `__c` opens the right account from the manager login."""
    if not customer_id:
        return None
    q = f"__c={customer_id}"
    if campaign_id:
        q += f"&campaignId={campaign_id}"
    if ad_group_id:
        q += f"&adGroupId={ad_group_id}"
    return f"https://ads.google.com/aw/ads?{q}"


class GoogleAdsPlatform:
    """Read-only Google Ads client for the manager account's client accounts."""

    name = "google_ads"

    def __init__(self, client_id: str, client_secret: str, refresh_token: str, login_customer_id: str,
                 version: Optional[str] = None, session=None):
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh = refresh_token
        self.login_customer_id = (login_customer_id or "").replace("-", "")
        self.version = version or config.GOOGLE_ADS_API_VERSION
        self._s = session or requests.Session()
        self._access: str = ""
        self._access_until: float = 0.0
        self._attrs: dict[str, tuple[float, dict]] = {}
        #: Operations made by this instance, so the sweep can report the day's budget.
        self.operations = 0

    # ---- transport ---------------------------------------------------------- #

    def _token(self) -> str:
        if self._access and time.time() < self._access_until:
            return self._access
        r = self._s.post(TOKEN_URL, timeout=30, data={
            "client_id": self._client_id, "client_secret": self._client_secret,
            "refresh_token": self._refresh, "grant_type": "refresh_token"})
        if r.status_code != 200:
            raise GoogleAdsError(f"OAuth refresh refused: HTTP {r.status_code} {r.text[:200]}")
        body = r.json()
        self._access = body["access_token"]
        self._access_until = time.time() + float(body.get("expires_in", 3600)) - 60
        return self._access

    def _search(self, customer_id: str, query: str) -> list[dict]:
        """Every row of one GAQL query, all pages. A dropped connection or a 5xx is
        retried; a 4xx raises with Google's own message, which names the field."""
        headers = {"Authorization": f"Bearer {self._token()}", "login-customer-id": self.login_customer_id}
        out: list[dict] = []
        token = None
        while True:
            body: dict = {"query": query}
            if token:
                body["pageToken"] = token
            last = ""
            for attempt in range(RETRIES):
                try:
                    r = self._s.post(f"{API}/{self.version}/customers/{customer_id}/googleAds:search",
                                     headers=headers, json=body, timeout=TIMEOUT)
                except requests.RequestException as exc:
                    last = f"{type(exc).__name__}: {exc}"
                    time.sleep(1.5 * (attempt + 1))
                    continue
                self.operations += 1
                if r.status_code == 200:
                    break
                if r.status_code >= 500 or r.status_code == 429:
                    last = f"HTTP {r.status_code}"
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise GoogleAdsError(f"HTTP {r.status_code}: {_error_text(r)}")
            else:
                raise GoogleAdsError(f"googleAds:search failed after {RETRIES} attempts ({last})")
            data = r.json()
            out += data.get("results", [])
            token = data.get("nextPageToken")
            if not token:
                return out

    # ---- accounts ------------------------------------------------------------- #

    def list_accounts(self) -> list[Account]:
        """Every enabled client account one level under the manager account."""
        rows = self._search(self.login_customer_id, (
            "SELECT customer_client.id, customer_client.descriptive_name, customer_client.currency_code, "
            "customer_client.time_zone, customer_client.status, customer_client.manager "
            "FROM customer_client WHERE customer_client.level = 1"))
        out = []
        for r in rows:
            c = r.get("customerClient") or {}
            if c.get("manager") or c.get("status") != "ENABLED":
                continue
            cid = str(c.get("id") or "")
            if not cid:
                continue
            if c.get("currencyCode") and c["currencyCode"] != "USD":
                log.warning("google_ads: account %s (%s) reports in %s, not USD", cid, c.get("descriptiveName"),
                            c["currencyCode"])
            out.append(Account(id=cid, client_name=c.get("descriptiveName") or cid, platform=self.name,
                               timezone_name=c.get("timeZone") or None))
        log.info("google_ads: %d client accounts visible under manager %s", len(out), self.login_customer_id)
        return out

    def status_breakdown(self, account_id: str) -> dict[str, int]:
        """Ads per status, for an account with nothing ENABLED. A disapproved ad counts
        under DISAPPROVED so the quiet-account sentence can say it needs a look."""
        try:
            rows = self._search(account_id, "SELECT ad_group_ad.status, ad_group_ad.policy_summary.approval_status "
                                            "FROM ad_group_ad")
        except GoogleAdsError as exc:
            log.warning("google_ads: status breakdown failed for %s: %s", account_id, exc)
            return {}
        out: Counter = Counter()
        for r in rows:
            a = r.get("adGroupAd") or {}
            approval = (a.get("policySummary") or {}).get("approvalStatus")
            out["DISAPPROVED" if approval == "DISAPPROVED" else (a.get("status") or "UNKNOWN")] += 1
        return dict(out)

    # ---- ads ------------------------------------------------------------------- #

    def list_ads(self, account: Account, days: int = 7, now: Optional[datetime] = None) -> list[Ad]:
        now = now or datetime.now(timezone.utc)
        zone = account_zone(account)
        since, until, prev_since, prev_until, window_end = window_bounds(account, days, now)
        cid = account.id

        listed = self._search(cid, (
            "SELECT ad_group_ad.ad.id, ad_group_ad.ad.name, ad_group_ad.ad.type, ad_group_ad.status, "
            "ad_group_ad.policy_summary.approval_status, ad_group_ad.ad.final_urls, "
            "ad_group.id, ad_group.name, campaign.id, campaign.name, campaign.advertising_channel_type, "
            "campaign.bidding_strategy_type FROM ad_group_ad "
            "WHERE ad_group_ad.status = 'ENABLED' AND ad_group.status = 'ENABLED' AND campaign.status = 'ENABLED'"))
        if not listed:
            log.info("google_ads: account %s has no enabled ads", cid)
            return []
        cur = self._metrics(cid, since, until)
        prev = self._metrics(cid, prev_since, prev_until)
        leads_now = self._lead_counts(cid, since, until)
        leads_prev = self._lead_counts(cid, prev_since, prev_until)
        campaigns = self._campaigns(cid, since, until)
        tail = self._recent_days(cid, until, zone)
        attrs = self._attributes(cid, zone, now)

        # Account-relative benchmark for was_performing, as the Meta adapter does: the
        # median prior-window cost per lead across the account's ads.
        prior_cpls = []
        for aid, m in prev.items():
            l = leads_prev.get(aid, 0)
            if l > 0 and m["spend"] > 0:
                prior_cpls.append(m["spend"] / l)
        benchmark = median(prior_cpls) if prior_cpls else None

        ads: list[Ad] = []
        for r in listed:
            a = r.get("adGroupAd") or {}
            ad = a.get("ad") or {}
            aid = str(ad.get("id") or "")
            if not aid:
                continue
            g, c = r.get("adGroup") or {}, r.get("campaign") or {}
            camp_id = str(c.get("id") or "") or None
            camp = campaigns.get(camp_id or "", {})
            m = cur.get(aid, {})
            leads = leads_now.get(aid, 0)
            metrics = Metrics(spend=m.get("spend", 0.0), impressions=int(m.get("impressions", 0)),
                              clicks=int(m.get("clicks", 0)), leads=leads,
                              # interactions: a video view or a click - the scroll-stop rung
                              clicks_all=int(m["interactions"]) if "interactions" in m else None,
                              reach=None, landing_page_views=None, recent_days=tail.get(aid, ()))
            pm = prev.get(aid)
            prior = None
            if pm:
                prior = Metrics(spend=pm.get("spend", 0.0), impressions=int(pm.get("impressions", 0)),
                                clicks=int(pm.get("clicks", 0)), leads=leads_prev.get(aid, 0),
                                clicks_all=int(pm["interactions"]) if "interactions" in pm else None)
            prior_cpl = (prior.spend / prior.leads) if (prior and prior.leads > 0 and prior.spend > 0) else None
            bench = account.target_cpl or benchmark
            was_performing = bool(prior_cpl is not None and bench and prior_cpl <= bench)

            change = attrs["changes"].get(aid, {})
            created = change.get("added")
            created_known = created is not None
            if created is None:
                created = now - timedelta(days=UNKNOWN_AGE_DAYS)
            creative = attrs["creatives"].get(aid, {})
            video_id = creative.get("video_id")
            channel = c.get("advertisingChannelType") or "UNKNOWN"
            urls = ad.get("finalUrls") or []
            headline = creative.get("title")
            ad_type = ad.get("type") or ""
            name = ad.get("name") or headline or f"{ad_type.replace('_', ' ').title()} {aid}"
            budget, kind = _budget_of(camp)
            ads.append(Ad(
                id=aid, name=name, account=account, metrics=metrics, created_at=created,
                last_edited_at=change.get("changed"),
                frequency=camp.get("frequency") if channel in FREQUENCY_CHANNELS else None,
                negative_comments=0,
                was_performing=was_performing,
                campaign_id=camp_id, campaign_name=c.get("name"),
                adset_id=str(g.get("id") or "") or None, adset_name=g.get("name"),
                adset_budget=budget, adset_budget_kind=kind,
                approval_status=(a.get("policySummary") or {}).get("approvalStatus"),
                created_at_known=created_known, window_end=window_end,
                creative_id=aid, video_id=video_id,
                thumbnail_url=f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg" if video_id else None,
                body=creative.get("body"), title=headline, cta_type=creative.get("cta"),
                link_url=urls[0] if urls else None,
                is_dynamic=ad_type in ROTATING_AD_TYPES,
                objective=channel, objective_family=channel.lower(),
                optimization_goal=c.get("biddingStrategyType"),
                destination="landing_page" if urls else None,
                prior=prior, prior_frequency=None,
            ))
        judged = sum(1 for a in ads if a.metrics.impressions > 0)
        log.info("google_ads: account %s -> %d enabled ads (%d with delivery in %dd), %d operations so far",
                 cid, len(ads), judged, days, self.operations)
        return ads

    def _metrics(self, cid: str, since, until) -> dict[str, dict]:
        rows = self._search(cid, (
            "SELECT ad_group_ad.ad.id, metrics.impressions, metrics.clicks, metrics.cost_micros, "
            "metrics.interactions FROM ad_group_ad "
            f"WHERE segments.date BETWEEN '{since}' AND '{until}'"))
        out: dict[str, dict] = {}
        for r in rows:
            aid = str(((r.get("adGroupAd") or {}).get("ad") or {}).get("id") or "")
            m = r.get("metrics") or {}
            if aid:
                out[aid] = {"spend": _micros(m.get("costMicros")), "impressions": _f(m.get("impressions")),
                            "clicks": _f(m.get("clicks")), "interactions": _f(m.get("interactions"))}
        return out

    def _lead_counts(self, cid: str, since, until) -> dict[str, int]:
        """Leads per ad: the lead-category conversion actions the account counts."""
        cats = ", ".join(f"'{c}'" for c in LEAD_CATEGORIES)
        rows = self._search(cid, (
            "SELECT ad_group_ad.ad.id, segments.conversion_action_category, metrics.conversions FROM ad_group_ad "
            f"WHERE segments.date BETWEEN '{since}' AND '{until}' AND segments.conversion_action_category IN ({cats})"))
        total: dict[str, float] = defaultdict(float)
        for r in rows:
            aid = str(((r.get("adGroupAd") or {}).get("ad") or {}).get("id") or "")
            if aid:
                total[aid] += _f((r.get("metrics") or {}).get("conversions"))
        return {aid: _leads(v) for aid, v in total.items()}

    def _campaigns(self, cid: str, since, until) -> dict[str, dict]:
        """Budget and window frequency per campaign."""
        rows = self._search(cid, (
            "SELECT campaign.id, campaign_budget.amount_micros, campaign_budget.period, "
            "campaign_budget.explicitly_shared, metrics.average_impression_frequency_per_user FROM campaign "
            f"WHERE segments.date BETWEEN '{since}' AND '{until}'"))
        out: dict[str, dict] = {}
        for r in rows:
            c, b, m = r.get("campaign") or {}, r.get("campaignBudget") or {}, r.get("metrics") or {}
            cid_ = str(c.get("id") or "")
            if not cid_:
                continue
            freq = m.get("averageImpressionFrequencyPerUser")
            out[cid_] = {"budget": _micros(b.get("amountMicros")) if b.get("amountMicros") else None,
                         "period": b.get("period"), "shared": bool(b.get("explicitlyShared")),
                         "frequency": _f(freq) if freq is not None else None}
        return out

    def _recent_days(self, cid: str, until, zone) -> dict[str, tuple]:
        """The window's last days, one DayMetrics per ad per day, for the mature-data
        rule. Leads here are Google's Conversions column, not the lead categories -
        the tail is an estimate of what is still arriving, and one operation."""
        days = max(1, int(-(-max(config.V2_LAG_HOURS_LEAD_FORM, config.V2_LAG_HOURS_LANDING_PAGE,
                                 config.V2_LAG_HOURS_MESSAGE) // 24)))
        since = until - timedelta(days=days - 1)
        try:
            rows = self._search(cid, (
                "SELECT ad_group_ad.ad.id, segments.date, metrics.impressions, metrics.clicks, metrics.cost_micros, "
                f"metrics.conversions FROM ad_group_ad WHERE segments.date BETWEEN '{since}' AND '{until}'"))
        except GoogleAdsError as exc:
            log.warning("google_ads: daily tail failed for %s: %s - the whole window reads as mature", cid, exc)
            return {}
        out: dict[str, list] = defaultdict(list)
        for r in rows:
            aid = str(((r.get("adGroupAd") or {}).get("ad") or {}).get("id") or "")
            day = (r.get("segments") or {}).get("date")
            m = r.get("metrics") or {}
            if aid and day:
                out[aid].append(DayMetrics(date=str(day)[:10], spend=_micros(m.get("costMicros")),
                                           impressions=int(_f(m.get("impressions"))), clicks=int(_f(m.get("clicks"))),
                                           leads=_leads(_f(m.get("conversions"))), landing_page_views=None))
        return {k: tuple(sorted(v, key=lambda d: d.date)) for k, v in out.items()}

    def _attributes(self, cid: str, zone, now: datetime) -> dict:
        """Creatives, YouTube assets and the change log for one account - the same for
        both windows, so kept for ATTR_TTL_SECONDS. Each part fails soft and says so."""
        hit = self._attrs.get(cid)
        if hit and time.time() - hit[0] < ATTR_TTL_SECONDS:
            return hit[1]
        out = {"creatives": self._creatives(cid), "changes": self._change_log(cid, zone, now)}
        self._attrs[cid] = (time.time(), out)
        return out

    def _creatives(self, cid: str) -> dict[str, dict]:
        """title / body / cta / video_id per ad, from whichever ad type carries them."""
        videos: dict[str, str] = {}
        try:
            for r in self._search(cid, "SELECT asset.resource_name, asset.youtube_video_asset.youtube_video_id "
                                       "FROM asset WHERE asset.type = 'YOUTUBE_VIDEO'"):
                a = r.get("asset") or {}
                yt = (a.get("youtubeVideoAsset") or {}).get("youtubeVideoId")
                if a.get("resourceName") and yt:
                    videos[a["resourceName"]] = yt
        except GoogleAdsError as exc:
            log.warning("google_ads: YouTube asset lookup failed for %s: %s", cid, exc)
        out: dict[str, dict] = {}
        try:
            rows = self._search(cid, (
                "SELECT ad_group_ad.ad.id, "
                "ad_group_ad.ad.demand_gen_video_responsive_ad.videos, "
                "ad_group_ad.ad.demand_gen_video_responsive_ad.headlines, "
                "ad_group_ad.ad.demand_gen_video_responsive_ad.descriptions, "
                "ad_group_ad.ad.demand_gen_video_responsive_ad.call_to_actions, "
                "ad_group_ad.ad.demand_gen_multi_asset_ad.headlines, "
                "ad_group_ad.ad.demand_gen_multi_asset_ad.descriptions, "
                "ad_group_ad.ad.demand_gen_multi_asset_ad.call_to_action_text, "
                "ad_group_ad.ad.responsive_search_ad.headlines, "
                "ad_group_ad.ad.responsive_search_ad.descriptions "
                "FROM ad_group_ad WHERE ad_group_ad.status = 'ENABLED'"))
        except GoogleAdsError as exc:
            log.warning("google_ads: creative lookup failed for %s: %s - ads carry no copy", cid, exc)
            return out
        for r in rows:
            ad = (r.get("adGroupAd") or {}).get("ad") or {}
            aid = str(ad.get("id") or "")
            if not aid:
                continue
            info = (ad.get("demandGenVideoResponsiveAd") or ad.get("demandGenMultiAssetAd")
                    or ad.get("responsiveSearchAd") or {})
            heads = [h.get("text") for h in (info.get("headlines") or []) if h.get("text")]
            descs = [d.get("text") for d in (info.get("descriptions") or []) if d.get("text")]
            ctas = [x.get("text") for x in (info.get("callToActions") or []) if x.get("text")]
            cta = ctas[0] if ctas else info.get("callToActionText")
            vids = [v.get("asset") for v in (info.get("videos") or []) if v.get("asset")]
            yt = next((videos[v] for v in vids if v in videos), None)
            out[aid] = {"title": heads[0] if heads else None, "body": descs[0] if descs else None,
                        "cta": cta, "video_id": yt}
        return out

    def _change_log(self, cid: str, zone, now: datetime) -> dict[str, dict]:
        """When each ad was added and last changed, from change_status (30 days back,
        the most Google keeps). {ad_id: {"added": dt | None, "changed": dt | None}}."""
        # Google insists on a closed range: both bounds, inside the last 30 days.
        since = (now - timedelta(days=29)).astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")
        upto = (now + timedelta(hours=1)).astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")
        try:
            rows = self._search(cid, (
                "SELECT change_status.ad_group_ad, change_status.resource_status, change_status.last_change_date_time "
                "FROM change_status WHERE change_status.resource_type = 'AD_GROUP_AD' "
                f"AND change_status.last_change_date_time >= '{since}' "
                f"AND change_status.last_change_date_time <= '{upto}' "
                "ORDER BY change_status.last_change_date_time LIMIT 10000"))
        except GoogleAdsError as exc:
            log.warning("google_ads: change log failed for %s: %s - ad ages unknown", cid, exc)
            return {}
        out: dict[str, dict] = {}
        for r in rows:
            cs = r.get("changeStatus") or {}
            aid = _ad_id_of(cs.get("adGroupAd"))
            at = _change_time(cs.get("lastChangeDateTime"), zone)
            if not aid or at is None:
                continue
            entry = out.setdefault(aid, {"added": None, "changed": None})
            if cs.get("resourceStatus") == "ADDED":
                entry["added"] = at
            if entry["changed"] is None or at > entry["changed"]:
                entry["changed"] = at
        return out

    # ---- the client's volume, period to date ------------------------------------ #

    def account_period(self, account: Account, period_days: int, now: Optional[datetime] = None) -> Optional[dict]:
        now = now or datetime.now(timezone.utc)
        b = period_bounds(account, period_days, now)
        cats = ", ".join(f"'{c}'" for c in LEAD_CATEGORIES)
        try:
            conv = self._search(account.id, (
                "SELECT customer.id, segments.conversion_action_category, metrics.conversions FROM customer "
                f"WHERE segments.date BETWEEN '{b['since']}' AND '{b['until']}' "
                f"AND segments.conversion_action_category IN ({cats})"))
            spend = self._search(account.id, (
                f"SELECT customer.id, metrics.cost_micros FROM customer WHERE segments.date BETWEEN '{b['since']}' AND '{b['until']}'"))
        except GoogleAdsError as exc:
            log.warning("google_ads: period-to-date failed for %s: %s - the window's rate stands in", account.id, exc)
            return None
        leads = _leads(sum(_f((r.get("metrics") or {}).get("conversions")) for r in conv))
        return {**b, "leads": leads, "spend": sum(_micros((r.get("metrics") or {}).get("costMicros")) for r in spend)}

    def negative_comment_count(self, ad: Ad, days: int = 7) -> int:
        """Google Ads has no comment surface the API exposes; zero only ever suppresses a cut."""
        return 0


def _budget_of(camp: dict) -> tuple[Optional[float], Optional[str]]:
    """The campaign's budget in dollars and its kind, in the engine's vocabulary: a daily
    campaign budget paces like Meta's CBO; a total budget (CUSTOM_PERIOD) has no daily
    pace, like a lifetime budget."""
    budget = camp.get("budget")
    if budget is None:
        return None, None
    kind = "campaign daily" if (camp.get("period") or "DAILY") == "DAILY" else "campaign lifetime"
    if camp.get("shared"):
        kind += " shared"
    return budget, kind


def _error_text(r) -> str:
    try:
        d = r.json().get("error", {})
        errs = [e.get("message") for det in d.get("details", []) for e in det.get("errors", []) if e.get("message")]
        return "; ".join(errs) if errs else (d.get("message") or r.text[:200])
    except Exception:
        return r.text[:200]
