"""TikTok - the Lead Generation book - as the engine's shapes.

What is and is not here, and why:

Every call is a read. A failed metrics pull raises, never returns an empty account: an
empty list reads as "the client paused everything" and would file an outage as a quiet
day. The cover lookups and the daily tail fail soft and say so.
"""
from __future__ import annotations

import json
import logging
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Iterable, Optional

import requests

from app import config
from app.engine.models import Account, Ad, DayMetrics, Metrics
from app.platforms.base import period_bounds, window_bounds

log = logging.getLogger("platform.tiktok")

API = "https://business-api.tiktok.com/open_api/v1.3"
TIMEOUT = 60
RETRIES = 3
#: The most the object listings return per page, and the most a report returns.
PAGE = 100
REPORT_PAGE = 1000
#: TikTok's "too many requests" code; retried with a pause like a 429.
RATE_LIMITED = 40100
#: Cover images are the same for both windows of a sweep, so they are kept for an hour
#: per account.
ATTR_TTL_SECONDS = 3600
#: An ad with no creation time (never seen, kept for safety).
UNKNOWN_AGE_DAYS = 31
#: A schedule end this far out is TikTok's way of saying "no end".
NO_END_YEARS = 5
#: Per-ad report metrics. `onsite_form` is the instant-form submission; `conversion`
#: is the ad group's optimisation event, whatever it is.
METRICS = ("spend", "impressions", "clicks", "reach", "frequency", "conversion", "onsite_form")
AD_FIELDS = ("ad_id", "ad_name", "adgroup_id", "campaign_id", "operation_status", "secondary_status",
             "create_time", "modify_time", "video_id", "image_ids", "ad_text", "call_to_action",
             "landing_page_url", "ad_format")
ADGROUP_FIELDS = ("adgroup_id", "adgroup_name", "campaign_id", "budget", "budget_mode", "operation_status",
                  "secondary_status", "optimization_goal", "promotion_type", "schedule_type",
                  "schedule_start_time", "schedule_end_time")
CAMPAIGN_FIELDS = ("campaign_id", "campaign_name", "objective_type", "operation_status", "budget", "budget_mode")
#: TikTok's objectives in the engine's family vocabulary (app/engine/classify.py). An
#: objective not named here gets no family rather than a guessed one.
FAMILY = {"LEAD_GENERATION": "lead", "WEB_CONVERSIONS": "conversion", "CONVERSIONS": "conversion",
          "PRODUCT_SALES": "conversion", "TRAFFIC": "traffic", "REACH": "awareness",
          "VIDEO_VIEWS": "engagement", "ENGAGEMENT": "engagement"}
#: Ad groups whose results are instant-form submissions.
FORM_PROMOTION = "LEAD_GENERATION"
UNDER_REVIEW = frozenset({"AD_STATUS_AUDIT", "AD_STATUS_REAUDIT", "AD_STATUS_PARTIAL_AUDIT"})


class TikTokError(RuntimeError):
    """A TikTok call that failed in a way the caller must know about."""


def _f(v, default: float = 0.0) -> float:
    if v is None or v == "":
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        log.warning("tiktok: unparseable numeric value %r - treating as %s", v, default)
        return default


def _utc(s: Optional[str]) -> Optional[datetime]:
    """TikTok's 'YYYY-MM-DD HH:MM:SS' timestamps are UTC."""
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _leads(m: dict, form_group: bool) -> int:
    return int(round(_f(m.get("onsite_form") if form_group else m.get("conversion"))))


def _enabled(ad: dict, groups: dict, campaigns: dict) -> bool:
    """ENABLE at every level. A paused campaign or group leaves its ads 'ENABLE' with a
    secondary status that says otherwise; the parents are the truth."""
    if (ad.get("operation_status") or "") != "ENABLE":
        return False
    g = groups.get(str(ad.get("adgroup_id") or ""), {})
    c = campaigns.get(str(ad.get("campaign_id") or ""), {})
    return (g.get("operation_status") or "") == "ENABLE" and (c.get("operation_status") or "") == "ENABLE"


def _approval(secondary_status: Optional[str]) -> Optional[str]:
    if not secondary_status:
        return None
    if secondary_status == "AD_STATUS_REJECT":
        return "DISAPPROVED"
    if secondary_status in UNDER_REVIEW:
        return "UNDER_REVIEW"
    return "APPROVED"


def _budget_of(group: dict, camp: dict) -> tuple[Optional[float], Optional[str]]:
    """The ad group's budget in dollars and its kind, else the campaign's, in the
    engine's vocabulary. A dynamic daily budget is a daily budget TikTok may flex within
    the week - it still paces a day."""
    mode = group.get("budget_mode") or ""
    budget = _f(group.get("budget"))
    if mode in ("BUDGET_MODE_DAY", "BUDGET_MODE_DYNAMIC_DAILY_BUDGET") and budget > 0:
        return budget, "daily"
    if mode == "BUDGET_MODE_TOTAL" and budget > 0:
        return budget, "lifetime"
    cmode = camp.get("budget_mode") or ""
    cbudget = _f(camp.get("budget"))
    if cmode == "BUDGET_MODE_DAY" and cbudget > 0:
        return cbudget, "campaign daily"
    if cmode == "BUDGET_MODE_TOTAL" and cbudget > 0:
        return cbudget, "campaign lifetime"
    return None, None


def _schedule_end(s: Optional[str], now: datetime) -> Optional[datetime]:
    dt = _utc(s)
    if dt is None or dt > now + timedelta(days=365 * NO_END_YEARS):
        return None
    return dt


def ads_url(advertiser_id: Optional[str]) -> Optional[str]:
    """A link into TikTok Ads Manager at the advertiser's ad list. TikTok's UI has no
    stable per-ad URL, so this lands at the account; `aadvid` opens the right one."""
    if not advertiser_id or not str(advertiser_id).isdigit():
        return None
    return f"https://ads.tiktok.com/i18n/perf/creative?aadvid={advertiser_id}"


class TikTokPlatform:
    """Read-only TikTok Marketing API client for the authorised advertiser accounts."""

    name = "tiktok"

    def __init__(self, app_id: str, app_secret: str, access_token: str,
                 advertiser_ids: Optional[Iterable[str] | str] = None, session=None):
        self._app_id = app_id
        self._secret = app_secret
        self._token = access_token
        if isinstance(advertiser_ids, str):
            advertiser_ids = [x.strip() for x in advertiser_ids.split(",") if x.strip()]
        self._only = frozenset(str(x) for x in (advertiser_ids or ()))
        self._s = session or requests.Session()
        self._covers_cache: dict[str, tuple[float, dict]] = {}
        #: API calls made by this instance, so the sweep can report them.
        self.operations = 0

    # ---- transport ---------------------------------------------------------- #

    def _get(self, path: str, **params) -> dict:
        """The `data` of one call. List parameters go JSON-encoded, as TikTok wants. A
        dropped connection, a 5xx or the rate-limit code is retried; any other non-zero
        code raises with TikTok's own message."""
        for k, v in list(params.items()):
            if isinstance(v, (list, tuple, dict)):
                params[k] = json.dumps(list(v) if isinstance(v, tuple) else v)
        last = ""
        for attempt in range(RETRIES):
            try:
                r = self._s.get(f"{API}/{path}/", headers={"Access-Token": self._token}, params=params,
                                timeout=TIMEOUT)
            except requests.RequestException as exc:
                last = f"{type(exc).__name__}: {exc}"
                time.sleep(1.5 * (attempt + 1))
                continue
            self.operations += 1
            if r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                time.sleep(2.0 * (attempt + 1))
                continue
            try:
                body = r.json()
            except ValueError:
                raise TikTokError(f"{path}: HTTP {r.status_code}, not JSON: {r.text[:120]}")
            code = body.get("code")
            if code == 0:
                return body.get("data") or {}
            if code == RATE_LIMITED:
                last = f"code {code}: {body.get('message')}"
                time.sleep(2.0 * (attempt + 1))
                continue
            raise TikTokError(f"{path}: code {code}: {body.get('message')}")
        raise TikTokError(f"{path} failed after {RETRIES} attempts ({last})")

    def _pages(self, path: str, advertiser_id: str, fields: Iterable[str], **extra) -> list[dict]:
        """Every row of one listing, all pages."""
        out: list[dict] = []
        page = 1
        while True:
            data = self._get(path, advertiser_id=advertiser_id, fields=list(fields), page=page, page_size=PAGE, **extra)
            rows = data.get("list") or []
            out += rows
            total = int((data.get("page_info") or {}).get("total_page") or 1)
            if page >= total or not rows:
                return out
            page += 1

    def _report(self, advertiser_id: str, since, until, dimensions: Iterable[str],
                data_level: str = "AUCTION_AD", metrics: Iterable[str] = METRICS) -> list[dict]:
        """Every row of one report, all pages. Dates are inclusive, in the advertiser's
        timezone - the same calendar the window is cut on."""
        out: list[dict] = []
        page = 1
        while True:
            data = self._get("report/integrated/get", advertiser_id=advertiser_id, report_type="BASIC",
                             data_level=data_level, dimensions=list(dimensions), metrics=list(metrics),
                             start_date=str(since), end_date=str(until), page=page, page_size=REPORT_PAGE)
            rows = data.get("list") or []
            out += rows
            total = int((data.get("page_info") or {}).get("total_page") or 1)
            if page >= total or not rows:
                return out
            page += 1

    # ---- accounts ------------------------------------------------------------- #

    def list_accounts(self) -> list[Account]:
        """Every enabled advertiser the token is authorised for (optionally only the
        ids in TIKTOK_ADVERTISER_IDS), with its name and timezone."""
        data = self._get("oauth2/advertiser/get", app_id=self._app_id, secret=self._secret)
        ids = [str(a.get("advertiser_id")) for a in (data.get("list") or []) if a.get("advertiser_id")]
        if self._only:
            ids = [i for i in ids if i in self._only]
        if not ids:
            log.warning("tiktok: the token is authorised for no advertiser accounts")
            return []
        info: dict[str, dict] = {}
        for start in range(0, len(ids), 100):
            d = self._get("advertiser/info", advertiser_ids=ids[start:start + 100],
                          fields=["advertiser_id", "name", "timezone", "currency", "status"])
            for a in d.get("list") or []:
                info[str(a.get("advertiser_id"))] = a
        out = []
        for aid in ids:
            a = info.get(aid, {})
            status = a.get("status")
            if status and status != "STATUS_ENABLE":
                log.info("tiktok: advertiser %s (%s) is %s - not listed", aid, a.get("name"), status)
                continue
            if a.get("currency") and a["currency"] != "USD":
                log.warning("tiktok: advertiser %s (%s) reports in %s, not USD", aid, a.get("name"), a["currency"])
            out.append(Account(id=aid, client_name=a.get("name") or aid, platform=self.name,
                               timezone_name=a.get("timezone") or None))
        log.info("tiktok: %d advertiser accounts authorised and enabled", len(out))
        return out

    def status_breakdown(self, account_id: str) -> dict[str, int]:
        """Ads per secondary status, for an account with nothing enabled. A rejected ad
        counts under DISAPPROVED so the quiet-account sentence can say it needs a look."""
        try:
            ads = self._pages("ad/get", account_id, ("ad_id", "secondary_status"))
        except TikTokError as exc:
            log.warning("tiktok: status breakdown failed for %s: %s", account_id, exc)
            return {}
        out: Counter = Counter()
        for a in ads:
            st = a.get("secondary_status") or "UNKNOWN"
            out["DISAPPROVED" if st == "AD_STATUS_REJECT" else st] += 1
        return dict(out)

    # ---- ads ------------------------------------------------------------------- #

    def list_ads(self, account: Account, days: int = 7, now: Optional[datetime] = None) -> list[Ad]:
        now = now or datetime.now(timezone.utc)
        since, until, prev_since, prev_until, window_end = window_bounds(account, days, now)
        aid = account.id

        campaigns = {str(c.get("campaign_id")): c for c in self._pages("campaign/get", aid, CAMPAIGN_FIELDS)}
        groups = {str(g.get("adgroup_id")): g for g in self._pages("adgroup/get", aid, ADGROUP_FIELDS)}
        listed = [a for a in self._pages("ad/get", aid, AD_FIELDS) if _enabled(a, groups, campaigns)]
        if not listed:
            log.info("tiktok: advertiser %s has no enabled ads", aid)
            return []
        cur = self._metrics(aid, since, until)
        prev = self._metrics(aid, prev_since, prev_until)
        tail = self._recent_days(aid, until)
        covers = self._covers(aid, listed)

        # Account-relative benchmark for was_performing, as the other adapters do: the
        # median prior-window cost per lead across the account's ads.
        prior_cpls = []
        for a in listed:
            pm = prev.get(str(a.get("ad_id")))
            if not pm:
                continue
            g = groups.get(str(a.get("adgroup_id") or ""), {})
            leads = _leads(pm, (g.get("promotion_type") or "") == FORM_PROMOTION)
            if leads > 0 and pm.get("spend", 0) > 0:
                prior_cpls.append(pm["spend"] / leads)
        benchmark = median(prior_cpls) if prior_cpls else None

        ads: list[Ad] = []
        for a in listed:
            ad_id = str(a.get("ad_id") or "")
            if not ad_id:
                continue
            g = groups.get(str(a.get("adgroup_id") or ""), {})
            c = campaigns.get(str(a.get("campaign_id") or ""), {})
            form = (g.get("promotion_type") or "") == FORM_PROMOTION
            m = cur.get(ad_id, {})
            reach = int(m["reach"]) if m.get("reach") is not None else None
            metrics = Metrics(spend=m.get("spend", 0.0), impressions=int(m.get("impressions", 0)),
                              clicks=int(m.get("clicks", 0)), leads=_leads(m, form),
                              clicks_all=None, reach=reach, landing_page_views=None,
                              recent_days=tail.get(ad_id, ()))
            pm = prev.get(ad_id)
            prior = None
            prior_frequency = None
            if pm:
                prior = Metrics(spend=pm.get("spend", 0.0), impressions=int(pm.get("impressions", 0)),
                                clicks=int(pm.get("clicks", 0)), leads=_leads(pm, form), clicks_all=None,
                                reach=int(pm["reach"]) if pm.get("reach") is not None else None)
                prior_frequency = pm.get("frequency") or None
            prior_cpl = (prior.spend / prior.leads) if (prior and prior.leads > 0 and prior.spend > 0) else None
            bench = account.target_cpl or benchmark
            was_performing = bool(prior_cpl is not None and bench and prior_cpl <= bench)

            created = _utc(a.get("create_time"))
            created_known = created is not None
            if created is None:
                created = now - timedelta(days=UNKNOWN_AGE_DAYS)
            budget, kind = _budget_of(g, c)
            url = a.get("landing_page_url") or None
            video_id = a.get("video_id") or None
            images = [str(i) for i in (a.get("image_ids") or []) if i]
            objective = c.get("objective_type")
            ads.append(Ad(
                id=ad_id, name=a.get("ad_name") or ad_id, account=account, metrics=metrics,
                created_at=created, last_edited_at=_utc(a.get("modify_time")),
                frequency=(m.get("frequency") or None) if reach else None,
                negative_comments=0,
                was_performing=was_performing,
                campaign_id=str(c.get("campaign_id")) if c.get("campaign_id") else None,
                campaign_name=c.get("campaign_name"),
                adset_id=str(g.get("adgroup_id")) if g.get("adgroup_id") else None,
                adset_name=g.get("adgroup_name"),
                adset_budget=budget, adset_budget_kind=kind,
                adset_start_at=_utc(g.get("schedule_start_time")),
                adset_end_at=_schedule_end(g.get("schedule_end_time"), now),
                adset_status=g.get("secondary_status"),
                approval_status=_approval(a.get("secondary_status")),
                created_at_known=created_known, window_end=window_end,
                creative_id=video_id or (images[0] if images else ad_id),
                video_id=video_id, image_hash=images[0] if (images and not video_id) else None,
                thumbnail_url=covers.get(ad_id),
                body=a.get("ad_text") or None, title=None, cta_type=a.get("call_to_action") or None,
                link_url=url, is_dynamic=False,
                objective=objective, objective_family=FAMILY.get(objective or ""),
                optimization_goal=g.get("optimization_goal"),
                destination="lead_form" if form else ("landing_page" if url else None),
                prior=prior, prior_frequency=prior_frequency,
            ))
        judged = sum(1 for a in ads if a.metrics.impressions > 0)
        log.info("tiktok: advertiser %s -> %d enabled ads (%d with delivery in %dd), %d calls so far",
                 aid, len(ads), judged, days, self.operations)
        return ads

    def _metrics(self, aid: str, since, until) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for r in self._report(aid, since, until, ["ad_id"]):
            ad_id = str((r.get("dimensions") or {}).get("ad_id") or "")
            if ad_id:
                out[ad_id] = {k: _f(v) for k, v in (r.get("metrics") or {}).items()}
        return out

    def _recent_days(self, aid: str, until) -> dict[str, tuple]:
        """The window's last days, one DayMetrics per ad per day, for the mature-data
        rule. Leads here are the optimisation event (`conversion`) - the tail is an
        estimate of what is still arriving."""
        days = max(1, int(-(-max(config.V2_LAG_HOURS_LEAD_FORM, config.V2_LAG_HOURS_LANDING_PAGE,
                                 config.V2_LAG_HOURS_MESSAGE) // 24)))
        since = until - timedelta(days=days - 1)
        try:
            rows = self._report(aid, since, until, ["ad_id", "stat_time_day"],
                                metrics=("spend", "impressions", "clicks", "conversion"))
        except TikTokError as exc:
            log.warning("tiktok: daily tail failed for %s: %s - the whole window reads as mature", aid, exc)
            return {}
        out: dict[str, list] = defaultdict(list)
        for r in rows:
            d = r.get("dimensions") or {}
            m = r.get("metrics") or {}
            ad_id, day = str(d.get("ad_id") or ""), str(d.get("stat_time_day") or "")[:10]
            if ad_id and day:
                out[ad_id].append(DayMetrics(date=day, spend=_f(m.get("spend")), impressions=int(_f(m.get("impressions"))),
                                             clicks=int(_f(m.get("clicks"))), leads=int(round(_f(m.get("conversion")))),
                                             landing_page_views=None))
        return {k: tuple(sorted(v, key=lambda x: x.date)) for k, v in out.items()}

    def _covers(self, aid: str, ads: list[dict]) -> dict[str, Optional[str]]:
        """Thumbnail per ad: the video's cover image, else the first image. Kept for
        ATTR_TTL_SECONDS per account; each lookup fails soft and says so."""
        hit = self._covers_cache.get(aid)
        if hit and time.time() - hit[0] < ATTR_TTL_SECONDS:
            return hit[1]
        video_ids = sorted({str(a["video_id"]) for a in ads if a.get("video_id")})
        image_ids = sorted({str(a["image_ids"][0]) for a in ads if not a.get("video_id") and a.get("image_ids")})
        covers: dict[str, str] = {}
        for start in range(0, len(video_ids), 20):
            try:
                d = self._get("file/video/ad/info", advertiser_id=aid, video_ids=video_ids[start:start + 20])
            except TikTokError as exc:
                log.warning("tiktok: video cover lookup failed for %s: %s - ads carry no thumbnail", aid, exc)
                break
            for v in d.get("list") or []:
                if v.get("video_id") and v.get("video_cover_url"):
                    covers[str(v["video_id"])] = v["video_cover_url"]
        for start in range(0, len(image_ids), 20):
            try:
                d = self._get("file/image/ad/info", advertiser_id=aid, image_ids=image_ids[start:start + 20])
            except TikTokError as exc:
                log.warning("tiktok: image lookup failed for %s: %s", aid, exc)
                break
            for i in d.get("list") or []:
                if i.get("image_id") and i.get("image_url"):
                    covers[str(i["image_id"])] = i["image_url"]
        out: dict[str, Optional[str]] = {}
        for a in ads:
            key = str(a.get("video_id") or ((a.get("image_ids") or [None])[0]) or "")
            out[str(a.get("ad_id"))] = covers.get(key)
        self._covers_cache[aid] = (time.time(), out)
        return out

    # ---- the client's volume, period to date ------------------------------------ #

    def account_period(self, account: Account, period_days: int, now: Optional[datetime] = None) -> Optional[dict]:
        now = now or datetime.now(timezone.utc)
        b = period_bounds(account, period_days, now)
        try:
            rows = self._report(account.id, b["since"], b["until"], ["advertiser_id"], data_level="AUCTION_ADVERTISER",
                                metrics=("spend", "conversion", "onsite_form"))
        except TikTokError as exc:
            log.warning("tiktok: period-to-date failed for %s: %s - the window's rate stands in", account.id, exc)
            return None
        leads = int(round(sum(_f((r.get("metrics") or {}).get("conversion")) for r in rows)))
        return {**b, "leads": leads, "spend": sum(_f((r.get("metrics") or {}).get("spend")) for r in rows)}

    def negative_comment_count(self, ad: Ad, days: int = 7) -> int:
        """Comments are not read in Phase 1; zero only ever suppresses a cut."""
        return 0
