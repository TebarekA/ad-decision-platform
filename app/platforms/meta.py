"""Meta / Facebook adapter.

Turns the Graph API into the engine's vocabulary. The engine never sees a Meta field
name; everything a platform knows that the engine does not is resolved here.

4. FREQUENCY IS A REAL FIELD. Do not derive it from impressions/reach - Meta's own
   figure is deduplicated across placements and ours would not be.
"""
from __future__ import annotations

import calendar
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

import requests

from app import config
from app.engine import classify
from app.engine.models import Account, Ad, DayMetrics, Metrics
from app.platforms.base import account_zone, period_bounds, window_bounds

log = logging.getLogger("platform.meta")

GRAPH = "https://graph.facebook.com/v21.0"
TIMEOUT = 90
PAGE = 500

#: Graph errors that mean "try again", not "this will never work".
#:   1 API Unknown, 2 API Service - Meta's own docs say to wait and retry.
#: Rate-limit codes (4, 17, 341, 613) are deliberately ABSENT: retrying a throttle
#: is how one slow account earns an account-wide block. Those surface as an error
#: and the sweep stores them visibly instead.
TRANSIENT_CODES = frozenset({1, 2})
RETRIES = 2
RETRY_BACKOFF = (2.0, 6.0)

#: Action types that all mean "a lead". Meta emits several for one conversion, so these
#: are reduced with max(), never sum(). Order is irrelevant; the maximum wins.
LEAD_ACTIONS = frozenset({
    "lead",
    "leadgen_grouped",
    "leadgen.other",
    "onsite_conversion.lead_grouped",
    "offsite_conversion.fb_pixel_lead",
    "offsite_complete_registration_add_meta_leads",
    "offsite_search_add_meta_leads",
    "offsite_submit_application_add_meta_leads",
    "onsite_web_lead",
})

#: Messaging conversions count as leads for click-to-message campaigns, but they are a
#: DIFFERENT funnel from form fills and must not be maxed against them - an account can
#: genuinely have both. Summed with the form-fill max.
MESSAGING_ACTIONS = frozenset({
    "onsite_conversion.messaging_conversation_started_7d",
})

_CREATIVE_FIELDS = ("id,object_type,video_id,image_hash,thumbnail_url,"
                    "object_story_id,effective_object_story_id,"
                    "effective_instagram_media_id,body,title,call_to_action_type,"
                    "link_url,object_story_spec,asset_feed_spec")
def budget_of(adset: dict, campaign: dict) -> tuple:
    """The budget that governs this ad, in dollars, and where it lives."""
    def pick(obj, prefix):
        for field, kind in (("daily_budget", "daily"), ("lifetime_budget", "lifetime")):
            v = (obj or {}).get(field)
            if v not in (None, "", "0", 0):
                minor = _f(v, default=None)
                if minor is not None and minor > 0:
                    return minor / 100.0, (prefix + kind).strip()
        return None, None
    dollars, kind = pick(adset, "")
    if dollars is None:
        dollars, kind = pick(campaign, "campaign ")
    return dollars, kind


_ADSET_FIELDS = ("id,name,optimization_goal,daily_budget,lifetime_budget,budget_remaining,"
                 "start_time,end_time,adset_schedule,effective_status")
_CAMPAIGN_FIELDS = "id,name,objective,daily_budget,lifetime_budget,stop_time,effective_status"
_AD_FIELDS = ("id,name,created_time,updated_time,effective_status,"
              f"campaign{{{_CAMPAIGN_FIELDS}}},"
              f"adset{{{_ADSET_FIELDS}}},"
              f"creative{{{_CREATIVE_FIELDS}}}")
#: What the sweep falls back to when even that is too heavy for an account. The
#: engine's original field set plus the objective - every verdict still works,
#: only the creative enrichment is lost, and the account logs that it was.
_AD_FIELDS_LEAN = ("id,name,created_time,updated_time,effective_status,"
                   f"campaign{{{_CAMPAIGN_FIELDS}}},adset{{{_ADSET_FIELDS}}}")
_AD_PAGE = 100
_INSIGHT_FIELDS = (
    "ad_id,ad_name,spend,impressions,reach,clicks,inline_link_clicks,"
    "outbound_clicks,unique_clicks,frequency,actions,objective"
)


def _f(v, default=0.0) -> float:
    """Coerce a Graph value to float."""
    if v is None or v == "":
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        log.warning("meta: unparseable numeric value %r - treating as %s", v, default)
        return default


def _dt(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        try:
            return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
        except ValueError:
            log.warning("meta: unparseable timestamp %r", s)
            return None


def action_count(actions, *types: str) -> Optional[int]:
    """Sum of named action types, or None when none of them are present."""
    if not actions:
        return None
    wanted = set(types)
    found = [a for a in actions if (a.get("action_type") or "") in wanted]
    if not found:
        return None
    return int(sum(_f(a.get("value")) for a in found))


def parse_creative(creative: Optional[Mapping]) -> dict:
    """Flatten Meta's several creative shapes into one set of fields.

    Everything here reads from `object_story_spec` fetched WHOLE - see _CREATIVE_FIELDS.
    """
    c = creative or {}
    oss = c.get("object_story_spec") or {}
    afs = c.get("asset_feed_spec") or {}
    ld = oss.get("link_data") or {}
    vd = oss.get("video_data") or {}

    def _cta(block):
        return (block.get("call_to_action") or {}).get("value") or {}

    form_id = _cta(ld).get("lead_gen_form_id") or _cta(vd).get("lead_gen_form_id")

    link = (ld.get("link")
            or _cta(vd).get("link")
            or _cta(ld).get("link")
            or ((afs.get("link_urls") or [{}])[0] or {}).get("website_url")
            or c.get("link_url"))
    body = (c.get("body") or ld.get("message") or vd.get("message")
            or ((afs.get("bodies") or [{}])[0] or {}).get("text"))
    title = (c.get("title") or ld.get("name") or vd.get("title")
             or ((afs.get("titles") or [{}])[0] or {}).get("text"))

    is_dynamic = bool(afs.get("bodies") and len(afs["bodies"]) > 1) or bool(
        afs.get("asset_customization_rules"))
    # The button is one value even on most Advantage+ creative; only when the feed lists
    # several button types is it rotating, and only then is it left out of a comparison.
    cta_types = [t for t in (afs.get("call_to_action_types") or []) if t]
    cta_dynamic = len(set(cta_types)) > 1

    # Every copy variant joined, for classification. `body` stays the first variant for
    # display, but season and offer must be read across all of them - on Advantage+
    # creative the first of seven bodies is not "the copy".
    all_text = " ".join(
        t for t in [body, title,
                    *[(b or {}).get("text") for b in (afs.get("bodies") or [])],
                    *[(t or {}).get("text") for t in (afs.get("titles") or [])]]
        if t)

    return {
        "copy_text": all_text or None,
        "creative_id": c.get("id"),
        "video_id": c.get("video_id"),
        "image_hash": c.get("image_hash"),
        "instagram_media_id": c.get("effective_instagram_media_id"),
        "thumbnail_url": c.get("thumbnail_url"),
        "object_type": c.get("object_type"),
        "body": body,
        "title": title,
        "cta_type": (c.get("call_to_action_type")
                     or (ld.get("call_to_action") or {}).get("type")
                     or (vd.get("call_to_action") or {}).get("type")
                     or (cta_types[0] if len(set(cta_types)) == 1 else None)),
        "cta_dynamic": cta_dynamic,
        "link_url": link,
        "lead_gen_form_id": form_id,
        "page_id": oss.get("page_id"),
        "is_dynamic": is_dynamic,
    }


def leads_from_actions(actions: Optional[Sequence[Mapping]]) -> int:
    """Lead count for one ad. See trap 1 - max over form-fill types, plus messaging."""
    if not actions:
        return 0
    form = 0.0
    msg = 0.0
    for a in actions:
        t, v = a.get("action_type", ""), _f(a.get("value"))
        if t in LEAD_ACTIONS:
            form = max(form, v)
        elif t in MESSAGING_ACTIONS:
            msg += v
    return int(form + msg)


#: Deep link into Meta Ads Manager, filtered to one ad. `act` scopes the workspace
#: and `selected_ad_ids` pre-selects the row, so the ad opens ready to edit rather
#: than dropping someone into an account with several thousand ads to scroll.
ADS_MANAGER = "https://adsmanager.facebook.com/adsmanager/manage/ads"


def ads_manager_url(account_id: Optional[str], ad_id: Optional[str]) -> Optional[str]:
    """The Ads Manager URL for one ad, or None when we cannot build a real one.

    Returns None rather than a partial link on purpose: a link that opens the wrong
    account, or an account with nothing selected, is worse than no link - it looks
    like it worked. Both ids are numeric at Meta, so anything else is a sign the
    stored row is wrong and should not become a URL.

    `selected_ad_ids` SELECTS a row; it does not FILTER the table to it. When the row
    is not in the current view the selection is invisible and the viewer scrolls. Three
    things hide it, and Ads Manager remembers all three between sessions:

      * the date preset - an ad with no delivery in that window is not in the table;
      * the status filter - a PAUSED ad is hidden by default, which is exactly the ad
        someone opens after acting on a CUT;
      * a saved filter left over from the viewer's last session.
    """
    acct = str(account_id or "").strip().replace("act_", "")
    ad = str(ad_id or "").strip()
    if not acct.isdigit() or not ad.isdigit():
        return None
    return f"{ADS_MANAGER}?act={acct}&selected_ad_ids={ad}"


class MetaAPIError(RuntimeError):
    """The Graph API refused a call.

    Callers that can carry on without the data catch this. Nothing converts it into
    a number.
    """


class MetaPlatform:
    """Read-only Meta adapter. Phase 1 never writes."""

    name = "meta"

    def __init__(self, access_token: str, business_id: Optional[str] = None,
                 session: Optional[requests.Session] = None) -> None:
        if not access_token:
            raise ValueError("MetaPlatform requires an access token")
        self._token = access_token
        self._business_id = business_id
        self._s = session or requests.Session()

    # ---- plumbing --------------------------------------------------------- #

    def _get(self, path: str, **params) -> tuple[list, str]:
        """Every page of an edge. Returns (rows, error). Never raises into diagnosis."""
        out: list = []
        url = f"{GRAPH}/{path}"
        params = {"access_token": self._token, "limit": PAGE, **params}
        while url:
            r, err = self._request(url, params)
            if err:
                return out, err
            out += r.get("data", [])
            url = r.get("paging", {}).get("next")
            params = None
        return out, ""

    def _get_object(self, object_id: str, **params) -> tuple[dict, str]:
        """A SINGLE object, not an edge. Returns (row, error)."""
        params = {"access_token": self._token, **params}
        row, err = self._request(f"{GRAPH}/{object_id}", params)
        return (row or {}), err

    def _request(self, url: str, params: Optional[dict]) -> tuple[dict, str]:
        """One page, retried when the failure is one that fixes itself.

        Rate-limit codes are deliberately NOT retried: hammering a throttle is how
        one slow account becomes an account-wide block. Those surface as an error,
        which the sweep now stores visibly.
        """
        last = ""
        for attempt in range(RETRIES + 1):
            try:
                resp = self._s.get(url, params=params, timeout=TIMEOUT)
                if resp.status_code >= 500:
                    last = f"HTTP {resp.status_code}"
                    if attempt < RETRIES:
                        self._sleep(RETRY_BACKOFF[attempt])
                        continue
                    return {}, last
                r = resp.json()
            except requests.RequestException as e:
                last = f"request failed: {e}"[:150]
                if attempt < RETRIES:
                    self._sleep(RETRY_BACKOFF[attempt])
                    continue
                return {}, last
            if "error" in r:
                err = r["error"]
                code = err.get("code")
                last = f"#{code} {err.get('message', '')}"[:150]
                if code in TRANSIENT_CODES and attempt < RETRIES:
                    log.info("meta: %s - retrying in %gs (attempt %d of %d)",
                             last, RETRY_BACKOFF[attempt], attempt + 2, RETRIES + 1)
                    self._sleep(RETRY_BACKOFF[attempt])
                    continue
                return {}, last
            if attempt:
                log.info("meta: recovered after %d retr%s",
                         attempt, "y" if attempt == 1 else "ies")
            return r, ""
        return {}, last

    @staticmethod
    def _sleep(seconds: float) -> None:
        """Wrapped so tests can make retries instant."""
        time.sleep(seconds)

    # ---- accounts --------------------------------------------------------- #

    def list_accounts(self, targets: Optional[Mapping[str, float]] = None,
                      managers: Optional[Mapping[str, str]] = None,
                      regions: Optional[Mapping[str, str]] = None) -> list[Account]:
        """Every ad account the token can see."""
        rows, err = self._get("me/adaccounts",
                              fields="id,account_id,name,account_status,currency,timezone_name")
        if err:
            # Returning [] here was the worst instance of the pattern: meta_live
            # caches the portfolio for thirty minutes, so one failed listing marked
            # every client "not in the portfolio we can see" for half an hour.
            log.error("meta: cannot list accounts: %s", err)
            raise MetaAPIError(f"listing ad accounts failed: {err}")
        targets = targets or {}
        out = []
        for a in rows:
            aid = str(a.get("account_id") or a.get("id", "")).replace("act_", "")
            if a.get("currency") and a["currency"] != "USD":
                # Not fatal, but every downstream figure is in this currency and the
                # engine has no FX. Say so rather than silently mixing units.
                log.warning("meta: account %s (%s) reports in %s, not USD",
                            aid, a.get("name"), a["currency"])
            out.append(Account(
                id=aid,
                client_name=a.get("name") or aid,
                platform=self.name,
                target_cpl=targets.get(aid),
                ads_manager=(managers or {}).get(aid),
                region=(regions or {}).get(aid),
                timezone_name=a.get("timezone_name") or None,
            ))
        log.info("meta: %d ad accounts visible", len(out))
        return out

    # ---- ads -------------------------------------------------------------- #

    def _insights(self, account_id: str, since: str, until: str, **extra) -> dict[str, dict]:
        """Ad-level insights for one account, keyed by ad id. One call, not one per ad."""
        rows, err = self._get(
            f"act_{account_id}/insights", level="ad", fields=_INSIGHT_FIELDS,
            time_range=f'{{"since":"{since}","until":"{until}"}}', **extra)
        if err:
            log.error("meta: insights failed for account %s (%s to %s): %s",
                      account_id, since, until, err)
            raise MetaAPIError(f"insights failed for account {account_id}: {err}")
        return {r["ad_id"]: r for r in rows if r.get("ad_id")}

    window_bounds = staticmethod(window_bounds)
    period_bounds = staticmethod(period_bounds)
    _zone = staticmethod(account_zone)

    def account_period(self, account: Account, period_days: int,
                       now: Optional[datetime] = None) -> Optional[dict]:
        now = now or datetime.now(timezone.utc)
        bounds = self.period_bounds(account, period_days, now)
        rows, err = self._get(f"act_{account.id}/insights", level="account", fields="spend,actions",
                              time_range=f'{{"since":"{bounds["since"]}","until":"{bounds["until"]}"}}')
        if err:
            log.warning("meta: period-to-date insights failed for account %s (%s to %s): %s - the window's "
                        "rate stands in", account.id, bounds["since"], bounds["until"], err)
            return None
        return {**bounds, "leads": int(sum(leads_from_actions(r.get("actions")) for r in rows)),
                "spend": float(sum(_f(r.get("spend")) for r in rows))}

    def list_ads(self, account: Account, days: int = 7,
                 now: Optional[datetime] = None) -> list[Ad]:
        """Live ads for one account with `days` of trailing metrics."""
        now = now or datetime.now(timezone.utc)
        since, until, prev_since, prev_until, window_end = self.window_bounds(account, days, now)

        meta_rows, err = self._get(f"act_{account.id}/ads", fields=_AD_FIELDS,
                                   effective_status='["ACTIVE"]', limit=_AD_PAGE)
        if err:
            # Degrade before failing. A client that swept for weeks must not turn
            # into an error row because we asked for more than Meta will serve -
            # retry with the lean field set, keep every verdict, and SAY the
            # enrichment was skipped so its absence is a counted fact, not a mystery.
            log.warning("meta: enriched ad listing failed for account %s (%s) - "
                        "retrying with lean fields; creative enrichment skipped",
                        account.id, err)
            meta_rows, err = self._get(f"act_{account.id}/ads", fields=_AD_FIELDS_LEAN,
                                       effective_status='["ACTIVE"]')
        if err:
            log.error("meta: cannot list ads for account %s: %s", account.id, err)
            raise MetaAPIError(f"listing ads for account {account.id} failed: {err}")
        if not meta_rows:
            # Genuinely nothing ACTIVE. That is a real state, and distinct from the
            # error above - the caller stores it as "paused", not as a failure.
            log.info("meta: account %s has no active ads", account.id)
            return []

        cur = self._insights(account.id, since.isoformat(), until.isoformat())
        prev = self._insights(account.id, prev_since.isoformat(), prev_until.isoformat())
        tail = self._recent_days(account.id, until)
        # Account-relative benchmark, used only when the client has no agreed target.
        benchmark = self._prior_median_cpl(prev)
        if benchmark and not account.target_cpl:
            log.info("meta: account %s has no target CPL - using its own prior-window "
                     "median $%.0f as the was-performing benchmark", account.id, benchmark)

        ads: list[Ad] = []
        for row in meta_rows:
            ad_id = row["id"]
            i = cur.get(ad_id, {})
            actions = i.get("actions")
            metrics = Metrics(
                spend=_f(i.get("spend")),
                impressions=int(_f(i.get("impressions"))),
                # trap 2: link clicks, not all clicks
                clicks=int(_f(i.get("inline_link_clicks"))),
                leads=leads_from_actions(actions),
                clicks_all=int(_f(i["clicks"])) if i.get("clicks") is not None else None,
                reach=int(_f(i["reach"])) if i.get("reach") is not None else None,
                # None, not 0, on ads with no landing page. See action_count.
                landing_page_views=action_count(actions, "landing_page_view"),
                recent_days=tail.get(ad_id, ()),
            )
            created = _dt(row.get("created_time"))
            created_known = created is not None
            if created is None:
                created = _dt((row.get("adset") or {}).get("start_time")) or now
            # The prior window's totals for the SAME ad, from the second insights call
            # already made above. v1 reads only the boolean was_performing; the Phase 2
            # engine states the decline in numbers. None when the ad had no row there.
            pr = prev.get(ad_id)
            prior_metrics = None
            prior_frequency = None
            if pr:
                pacts = pr.get("actions")
                prior_metrics = Metrics(
                    spend=_f(pr.get("spend")),
                    impressions=int(_f(pr.get("impressions"))),
                    clicks=int(_f(pr.get("inline_link_clicks"))),
                    leads=leads_from_actions(pacts),
                    clicks_all=int(_f(pr["clicks"])) if pr.get("clicks") is not None else None,
                    reach=int(_f(pr["reach"])) if pr.get("reach") is not None else None,
                    landing_page_views=action_count(pacts, "landing_page_view"),
                )
                prior_frequency = _f(pr.get("frequency"), default=None) if pr.get("frequency") else None
            camp = row.get("campaign") or {}
            adset = row.get("adset") or {}
            cre = parse_creative(row.get("creative"))
            objective = camp.get("objective") or i.get("objective")
            goal = adset.get("optimization_goal")
            budget_dollars, budget_kind = budget_of(adset, camp)
            action_types = [a.get("action_type") for a in (actions or [])]
            spend_value = _f(i.get("spend"))
            ads.append(Ad(
                id=ad_id,
                name=row.get("name") or ad_id,
                campaign_id=camp.get("id"),
                campaign_name=camp.get("name"),
                adset_id=adset.get("id"),
                adset_name=adset.get("name"),
                adset_budget=budget_dollars,
                adset_budget_kind=budget_kind,
                adset_start_at=_dt(adset.get("start_time")),
                adset_end_at=_dt(adset.get("end_time")),
                campaign_stop_at=_dt(camp.get("stop_time")),
                adset_scheduled=bool(adset.get("adset_schedule")),
                adset_status=adset.get("effective_status"),
                adset_budget_remaining=(_f(adset.get("budget_remaining")) / 100.0
                                        if adset.get("budget_remaining") not in (None, "") else None),
                created_at_known=created_known,
                window_end=window_end,
                account=account,
                metrics=metrics,
                created_at=created,
                last_edited_at=_dt(row.get("updated_time")),
                # trap 4: Meta's own field
                frequency=_f(i.get("frequency"), default=None) if i.get("frequency") else None,
                negative_comments=0,          # filled on demand - see negative_comment_count
                was_performing=self._was_performing(prev.get(ad_id), account, benchmark),
                prior=prior_metrics,
                prior_frequency=prior_frequency,
                # --- creative identity ---
                creative_id=cre["creative_id"],
                video_id=cre["video_id"],
                image_hash=cre["image_hash"],
                thumbnail_url=cre.get("thumbnail_url"),
                instagram_media_id=cre["instagram_media_id"],
                body=cre["body"],
                title=cre["title"],
                cta_type=cre["cta_type"],
                link_url=cre["link_url"],
                lead_gen_form_id=cre["lead_gen_form_id"],
                is_dynamic=cre["is_dynamic"],
                cta_dynamic=bool(cre.get("cta_dynamic")),
                # --- bucket dimensions, all derived, none guessed ---
                objective=objective,
                objective_family=classify.objective_family(objective, goal),
                optimization_goal=goal,
                destination=classify.destination_type(
                    lead_gen_form_id=cre["lead_gen_form_id"],
                    action_types=action_types,
                    optimization_goal=goal,
                    link_url=cre["link_url"],
                ),
                season=classify.season_from_text(cre["copy_text"], row.get("name")),
                offer=classify.offer_from_text(cre["copy_text"], row.get("name")),
                spend_band=classify.spend_band(spend_value),
                audience_type=classify.audience_type(adset.get("targeting"),
                                                     adset.get("name")),
            ))
        judged = sum(1 for a in ads if a.metrics.impressions > 0)
        dynamic = sum(1 for a in ads if a.is_dynamic)
        no_copy = sum(1 for a in ads if not a.body)
        log.info("meta: account %s -> %d active ads (%d with delivery in %dd, "
                 "%d dynamic creative, %d with no readable copy)",
                 account.id, len(ads), judged, days, dynamic, no_copy)
        return ads

    def status_breakdown(self, account_id: str) -> dict[str, int]:
        """Ads per effective_status, for an account with nothing ACTIVE.

        Called only when the ACTIVE query came back empty, so it costs nothing on
        the healthy path. Returns {} rather than raising: this is explanatory detail
        and must not turn a working sweep into a failed one.
        """
        rows, err = self._get(f"act_{account_id}/ads", fields="id,effective_status")
        if err:
            log.warning("meta: status breakdown failed for account %s: %s", account_id, err)
            return {}
        out: dict[str, int] = {}
        for r in rows:
            k = r.get("effective_status") or "UNKNOWN"
            out[k] = out.get(k, 0) + 1
        return out

    @staticmethod
    def _row_cpl(row: Optional[Mapping]) -> Optional[float]:
        if not row:
            return None
        spend, leads = _f(row.get("spend")), leads_from_actions(row.get("actions"))
        if leads <= 0 or spend <= 0:
            return None
        return spend / leads

    def _recent_days(self, account_id: str, until) -> dict[str, tuple]:
        days = max(1, math.ceil(max(config.V2_LAG_HOURS_LEAD_FORM, config.V2_LAG_HOURS_LANDING_PAGE,
                                    config.V2_LAG_HOURS_MESSAGE) / 24.0))
        since = until - timedelta(days=days - 1)
        try:
            rows, err = self._get(f"act_{account_id}/insights", level="ad",
                                  fields="ad_id,spend,impressions,inline_link_clicks,actions",
                                  time_range=f'{{"since":"{since.isoformat()}","until":"{until.isoformat()}"}}',
                                  time_increment=1)
        except Exception as exc:
            log.warning("meta: daily tail failed for account %s: %s", account_id, exc)
            return {}
        if err:
            log.warning("meta: daily tail failed for account %s: %s - the whole window reads as mature",
                        account_id, err)
            return {}
        out: dict[str, list] = {}
        for r in rows:
            ad_id, day = r.get("ad_id"), r.get("date_start")
            if not ad_id or not day:
                continue
            acts = r.get("actions")
            out.setdefault(ad_id, []).append(DayMetrics(
                date=str(day)[:10], spend=_f(r.get("spend")), impressions=int(_f(r.get("impressions"))),
                clicks=int(_f(r.get("inline_link_clicks"))), leads=leads_from_actions(acts),
                landing_page_views=action_count(acts, "landing_page_view")))
        return {k: tuple(sorted(v, key=lambda d: d.date)) for k, v in out.items()}

    @classmethod
    def _prior_median_cpl(cls, prev: Mapping[str, Mapping]) -> Optional[float]:
        """Median CPL across the account's own ads in the previous window."""
        cpls = [c for c in (cls._row_cpl(r) for r in prev.values()) if c is not None]
        return median(cpls) if cpls else None

    @classmethod
    def _was_performing(cls, prev_row: Optional[Mapping], account: Account,
                        account_benchmark: Optional[float] = None) -> bool:
        """Was this ad doing well in the PREVIOUS window?

        Distinguishes 'went bad' (fatigue or comments - fixable, do not cut) from
        'never worked' (a bad ad), which is the gate on BOTH protective overrides.
        """
        cpl = cls._row_cpl(prev_row)
        if cpl is None:
            return False
        benchmark = account.target_cpl or account_benchmark
        if not benchmark:
            return False
        return cpl <= benchmark

    # ---- comments --------------------------------------------------------- #

    def negative_comment_count(self, ad: Ad, days: int = 7) -> int:
        """Negative comments on the ad's underlying post.

        Two hops: the ad's creative names a post, and comments live on the post, not
        on the ad. Returns 0 when unreachable - decision-engine 4a only ever uses this
        to SUPPRESS a cut, so a zero is the conservative direction.
        """
        rows, err = self._get(f"{ad.id}/adcreatives",
                              fields="effective_object_story_id,object_story_id")
        if err or not rows:
            log.info("meta: no creative for ad %s (%s)", ad.id, err or "empty")
            return 0
        post = rows[0].get("effective_object_story_id") or rows[0].get("object_story_id")
        if not post:
            log.info("meta: ad %s creative has no post id (likely a dynamic ad)", ad.id)
            return 0
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        comments, err = self._get(f"{post}/comments",
                                  fields="message,created_time", since=since,
                                  filter="stream", order="reverse_chronological")
        if err:
            log.info("meta: comments unreachable for post %s: %s", post, err)
            return 0
        return sum(1 for c in comments if _is_negative(c.get("message")))


#: Deliberately crude and deliberately NOT an LLM call. This runs across thousands of
#: comments and only ever SUPPRESSES a cut, so a false positive costs one held ad and a
#: false negative costs nothing the metrics would not already catch. A model here would
#: add cost, latency and a hallucination surface for no decision-changing benefit.
_NEGATIVE = (
    "scam", "scammer", "fraud", "rip off", "ripoff", "ripped me off", "steer clear",
    "avoid", "terrible", "horrible", "awful", "worst", "never again", "waste of money",
    "do not use", "don't use", "dont use", "overcharged", "over charged", "liar",
    "lied", "lawsuit", "sue them", "garbage", "trash", "unprofessional", "no show",
    "noshow", "didn't show", "didnt show", "refund",
)


def _is_negative(message: Optional[str]) -> bool:
    if not message:
        return False
    m = message.lower()
    return any(p in m for p in _NEGATIVE)
