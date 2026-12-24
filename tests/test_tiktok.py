"""The adapter is exercised against canned TikTok responses, never the network; the rest
pins what a third platform changes in the sweep, the live view and the rail. Every
assertion is an outcome a person would see, not that a function ran.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.engine.models import Account
from app.platforms import tiktok as T
from app.platforms.base import window_bounds

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
# Etc/GMT+8 is TikTok's spelling of Pacific time (POSIX sign): yesterday there is Sep 30.
ACCOUNT = Account(id="7661044430794817537", client_name="Sample Roofing of OH", platform="tiktok",
                  timezone_name="Etc/GMT+8")
SINCE, UNTIL, PSINCE, PUNTIL, WINDOW_END = window_bounds(ACCOUNT, 7, NOW)


def _ts(days_ago: int) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


class _Resp:
    def __init__(self, payload, status=200):
        self._p, self.status_code = payload, status
        self.text = str(payload)

    def json(self):
        return self._p


class FakeTikTok:
    """Answers each GET by its path, its page and the dates it names."""

    def __init__(self, fail=()):
        self.calls: list[tuple[str, dict]] = []
        self.fail = set(fail)

    def get(self, url, headers=None, params=None, timeout=None):
        path = url.split("/v1.3/")[1].strip("/")
        p = dict(params or {})
        for k in ("fields", "dimensions", "metrics", "advertiser_ids", "video_ids", "image_ids"):
            if k in p:
                p[k] = json.loads(p[k])
        self.calls.append((path, p))
        for frag in self.fail:
            if frag in path:
                return _Resp({"code": 40001, "message": f"{frag} failed", "data": {}})
        return _Resp({"code": 0, "message": "OK", "data": self._data(path, p)})

    def _data(self, path: str, p: dict) -> dict:
        page = int(p.get("page", 1))
        if path == "oauth2/advertiser/get":
            return {"list": [{"advertiser_id": "7661044430794817537", "advertiser_name": "Sample Roofing of OH"},
                             {"advertiser_id": "7651681869964066832", "advertiser_name": "Sample Heating and Cooling Inc"}]}
        if path == "advertiser/info":
            return {"list": [{"advertiser_id": "7661044430794817537", "name": "Sample Roofing of OH",
                              "timezone": "Etc/GMT+8", "currency": "USD", "status": "STATUS_ENABLE"},
                             {"advertiser_id": "7651681869964066832", "name": "Sample Heating and Cooling Inc",
                              "timezone": "Etc/GMT+8", "currency": "USD", "status": "STATUS_DISABLE"}]}
        if path == "campaign/get":
            return {"page_info": {"page": 1, "total_page": 1}, "list": [
                {"campaign_id": "C1", "campaign_name": "Sample Roofing_LG", "objective_type": "LEAD_GENERATION",
                 "operation_status": "ENABLE", "budget": "120.0", "budget_mode": "BUDGET_MODE_DAY"},
                {"campaign_id": "C2", "campaign_name": "Old", "objective_type": "LEAD_GENERATION",
                 "operation_status": "DISABLE", "budget": "0.0", "budget_mode": "BUDGET_MODE_INFINITE"}]}
        if path == "adgroup/get":
            return {"page_info": {"page": 1, "total_page": 1}, "list": [
                {"adgroup_id": "G1", "adgroup_name": "County + City", "campaign_id": "C1", "budget": "50.0",
                 "budget_mode": "BUDGET_MODE_DYNAMIC_DAILY_BUDGET", "operation_status": "ENABLE",
                 "secondary_status": "ADGROUP_STATUS_DELIVERY_OK", "optimization_goal": "LEADS",
                 "promotion_type": "LEAD_GENERATION", "schedule_type": "SCHEDULE_FROM_NOW",
                 "schedule_start_time": _ts(40), "schedule_end_time": "2036-08-02 19:37:58"},
                {"adgroup_id": "G2", "adgroup_name": "Calls", "campaign_id": "C1", "budget": "0.0",
                 "budget_mode": "BUDGET_MODE_INFINITE", "operation_status": "ENABLE",
                 "secondary_status": "ADGROUP_STATUS_DELIVERY_OK", "optimization_goal": "CLICK",
                 "promotion_type": "LEAD_GEN_CLICK_TO_CALL", "schedule_start_time": _ts(20)},
                {"adgroup_id": "G3", "adgroup_name": "Gone", "campaign_id": "C2", "budget": "30.0",
                 "budget_mode": "BUDGET_MODE_DAY", "operation_status": "ENABLE", "promotion_type": "LEAD_GENERATION"}]}
        if path == "ad/get":
            if "secondary_status" in p.get("fields", []) and "ad_name" not in p.get("fields", []):
                return {"page_info": {"page": 1, "total_page": 1}, "list": [
                    {"ad_id": "x", "secondary_status": "AD_STATUS_CAMPAIGN_DISABLE"},
                    {"ad_id": "y", "secondary_status": "AD_STATUS_CAMPAIGN_DISABLE"},
                    {"ad_id": "z", "secondary_status": "AD_STATUS_REJECT"}]}
            pages = {1: [
                {"ad_id": "A", "ad_name": "0% or $99/mo A", "adgroup_id": "G1", "campaign_id": "C1",
                 "operation_status": "ENABLE", "secondary_status": "AD_STATUS_DELIVERY_OK",
                 "create_time": _ts(10), "modify_time": _ts(2), "video_id": "V1", "image_ids": ["cover1"],
                 "ad_text": "Roof financing from $99 a month", "call_to_action": "LEARN_MORE"},
                {"ad_id": "B", "ad_name": "Call now", "adgroup_id": "G2", "campaign_id": "C1",
                 "operation_status": "ENABLE", "secondary_status": "AD_STATUS_DELIVERY_OK",
                 "create_time": _ts(20), "modify_time": _ts(20), "image_ids": ["I1"],
                 "landing_page_url": "https://sampleroofing.example/la", "ad_text": "Call us"}],
                2: [
                {"ad_id": "Z", "ad_name": "Rejected", "adgroup_id": "G1", "campaign_id": "C1",
                 "operation_status": "ENABLE", "secondary_status": "AD_STATUS_REJECT", "create_time": _ts(3),
                 "modify_time": _ts(3), "video_id": "V9"},
                {"ad_id": "P", "ad_name": "Paused", "adgroup_id": "G1", "campaign_id": "C1",
                 "operation_status": "DISABLE", "secondary_status": "AD_STATUS_DISABLE", "create_time": _ts(30)},
                {"ad_id": "D", "ad_name": "In a paused campaign", "adgroup_id": "G3", "campaign_id": "C2",
                 "operation_status": "ENABLE", "secondary_status": "AD_STATUS_CAMPAIGN_DISABLE", "create_time": _ts(30)}]}
            return {"page_info": {"page": page, "total_page": 2}, "list": pages.get(page, [])}
        if path == "report/integrated/get":
            cur = p["start_date"] == SINCE.isoformat() and p["end_date"] == UNTIL.isoformat()
            prev = p["start_date"] == PSINCE.isoformat() and p["end_date"] == PUNTIL.isoformat()
            if p.get("data_level") == "AUCTION_ADVERTISER":
                return {"page_info": {"page": 1, "total_page": 1}, "list": [
                    {"dimensions": {"advertiser_id": ACCOUNT.id},
                     "metrics": {"spend": "1512.07", "conversion": "14", "onsite_form": "14"}}]}
            if "stat_time_day" in p["dimensions"]:
                return {"page_info": {"page": 1, "total_page": 1}, "list": [
                    {"dimensions": {"ad_id": "A", "stat_time_day": f"{UNTIL.isoformat()} 00:00:00"},
                     "metrics": {"spend": "32.99", "impressions": "983", "clicks": "10", "conversion": "0"}}]}
            if cur:
                return {"page_info": {"page": 1, "total_page": 1}, "list": [
                    {"dimensions": {"ad_id": "A"}, "metrics": {"spend": "300.00", "impressions": "10000", "clicks": "60",
                                                               "reach": "8000", "frequency": "1.25", "conversion": "5", "onsite_form": "5"}},
                    {"dimensions": {"ad_id": "B"}, "metrics": {"spend": "100.00", "impressions": "2000", "clicks": "30",
                                                               "reach": "1500", "frequency": "1.33", "conversion": "3", "onsite_form": "0"}},
                    {"dimensions": {"ad_id": "P"}, "metrics": {"spend": "10.00", "impressions": "500", "clicks": "5",
                                                               "reach": "400", "frequency": "1.2", "conversion": "0", "onsite_form": "0"}}]}
            if prev:
                return {"page_info": {"page": 1, "total_page": 1}, "list": [
                    {"dimensions": {"ad_id": "A"}, "metrics": {"spend": "280.00", "impressions": "9000", "clicks": "55",
                                                               "reach": "7000", "frequency": "1.29", "conversion": "7", "onsite_form": "7"}}]}
            return {"page_info": {"page": 1, "total_page": 1}, "list": []}
        if path == "file/video/ad/info":
            return {"list": [{"video_id": "V1", "video_cover_url": "http://p16.tiktokcdn.com/cover-v1.jpeg"}]}
        if path == "file/image/ad/info":
            return {"list": [{"image_id": "I1", "image_url": "http://p16.tiktokcdn.com/i1.jpeg"}]}
        return {}


def _platform(fail=(), only=None):
    s = FakeTikTok(fail)
    return T.TikTokPlatform("app", "secret", "token", advertiser_ids=only, session=s), s


# --------------------------------------------------------------------------- #
# the adapter
# --------------------------------------------------------------------------- #

class TestAdapter:
    def test_accounts_are_the_enabled_authorised_advertisers(self):
        p, _ = _platform()
        accts = p.list_accounts()
        assert [a.id for a in accts] == ["7661044430794817537"], "the disabled advertiser is left out"
        assert accts[0].platform == "tiktok" and accts[0].timezone_name == "Etc/GMT+8"
        assert accts[0].client_name == "Sample Roofing of OH"

    def test_the_id_list_in_the_env_narrows_the_portfolio(self):
        p, _ = _platform(only="7651681869964066832, 999")
        assert p.list_accounts() == [], "only the named ids, and that one is disabled"

    def test_the_window_is_cut_on_the_advertisers_calendar(self):
        assert UNTIL.isoformat() == "2026-09-30" and SINCE.isoformat() == "2026-09-24"
        assert PUNTIL.isoformat() == "2026-09-23"

    def test_ads_carry_the_engines_shapes(self):
        p, s = _platform()
        ads = {a.id: a for a in p.list_ads(ACCOUNT, days=7, now=NOW)}
        assert set(ads) == {"A", "B", "Z"}, "every enabled ad across both pages; not the paused one, not the paused campaign's"
        a = ads["A"]
        assert a.metrics.spend == 300.0 and a.metrics.impressions == 10000 and a.metrics.clicks == 60
        assert a.metrics.leads == 5, "instant-form submissions on a lead-form ad group"
        assert a.metrics.reach == 8000 and a.frequency == 1.25, "TikTok reports both per ad"
        assert a.metrics.clicks_all is None and a.metrics.landing_page_views is None
        assert a.adset_id == "G1" and a.adset_budget == 50.0 and a.adset_budget_kind == "daily", "a dynamic daily budget paces a day"
        assert a.adset_end_at is None, "2036 is TikTok for 'no end'"
        assert a.adset_start_at is not None and a.adset_status == "ADGROUP_STATUS_DELIVERY_OK"
        assert a.campaign_id == "C1" and a.objective_family == "lead" and a.destination == "lead_form"
        assert a.video_id == "V1" and a.thumbnail_url == "http://p16.tiktokcdn.com/cover-v1.jpeg"
        assert a.body == "Roof financing from $99 a month" and a.cta_type == "LEARN_MORE" and a.title is None
        assert a.created_at_known and abs((NOW - a.created_at).days - 10) <= 1
        assert a.last_edited_at is not None and abs((NOW - a.last_edited_at).days - 2) <= 1
        assert a.window_end == WINDOW_END and a.approval_status == "APPROVED"
        assert a.prior is not None and a.prior.leads == 7 and a.prior.spend == 280.0 and a.prior_frequency == 1.29
        assert a.was_performing, "prior $40 a lead against the account's own prior median"
        assert a.metrics.recent_days and a.metrics.recent_days[0].spend == 32.99

    def test_a_click_to_call_group_counts_its_own_results_and_spends_the_campaigns_budget(self):
        p, _ = _platform()
        b = {a.id: a for a in p.list_ads(ACCOUNT, days=7, now=NOW)}["B"]
        assert b.metrics.leads == 3, "conversion, not onsite_form, off a lead-form group"
        assert b.adset_budget == 120.0 and b.adset_budget_kind == "campaign daily"
        assert b.destination == "landing_page" and b.link_url == "https://sampleroofing.example/la"
        assert b.thumbnail_url == "http://p16.tiktokcdn.com/i1.jpeg" and b.image_hash == "I1" and b.video_id is None
        assert b.prior is None and not b.was_performing

    def test_a_quiet_rejected_ad_is_returned_with_zero_metrics(self):
        p, _ = _platform()
        z = {a.id: a for a in p.list_ads(ACCOUNT, days=7, now=NOW)}["Z"]
        assert z.metrics.spend == 0.0 and z.metrics.impressions == 0 and z.approval_status == "DISAPPROVED"
        assert z.frequency is None and z.thumbnail_url is None

    def test_the_pull_costs_a_known_number_of_calls(self):
        p, _ = _platform()
        p.list_ads(ACCOUNT, days=7, now=NOW)
        first = p.operations
        p.list_ads(ACCOUNT, days=30, now=NOW)
        # campaigns, ad groups, two pages of ads, two windows of metrics, the daily tail,
        # the video covers and the images: 9; the covers are kept for the hour
        assert first == 9 and p.operations == 16

    def test_a_failed_cover_lookup_is_said_not_fatal(self):
        p, _ = _platform(fail=("file/video/ad/info",))
        ads = {a.id: a for a in p.list_ads(ACCOUNT, days=7, now=NOW)}
        assert ads["A"].thumbnail_url is None and ads["B"].thumbnail_url is not None

    def test_a_failed_metrics_pull_raises_rather_than_reading_as_a_quiet_account(self):
        p, _ = _platform(fail=("report/integrated/get",))
        with pytest.raises(T.TikTokError):
            p.list_ads(ACCOUNT, days=7, now=NOW)

    def test_period_to_date_and_status_breakdown(self):
        p, _ = _platform()
        period = p.account_period(ACCOUNT, 30, NOW)
        assert period["leads"] == 14 and period["spend"] == 1512.07 and period["kind"] == "calendar_month"
        assert p.status_breakdown(ACCOUNT.id) == {"AD_STATUS_CAMPAIGN_DISABLE": 2, "DISAPPROVED": 1}

    def test_the_link_lands_on_the_advertiser(self):
        assert T.ads_url("7661044430794817537") == "https://ads.tiktok.com/i18n/perf/creative?aadvid=7661044430794817537"
        assert T.ads_url(None) is None and T.ads_url("act_1") is None

    def test_rate_limits_are_retried_and_other_codes_raise(self, monkeypatch):
        monkeypatch.setattr(T.time, "sleep", lambda s: None)

        class Flaky:
            def __init__(self):
                self.n = 0

            def get(self, url, headers=None, params=None, timeout=None):
                self.n += 1
                if self.n == 1:
                    return _Resp({"code": T.RATE_LIMITED, "message": "Too many requests"})
                return _Resp({"code": 0, "data": {"list": []}})

        p = T.TikTokPlatform("a", "s", "t", session=Flaky())
        assert p._get("campaign/get", advertiser_id="1") == {"list": []} and p.operations == 2

        class Bad:
            def get(self, url, headers=None, params=None, timeout=None):
                return _Resp({"code": 40105, "message": "Access token is invalid"})

        with pytest.raises(T.TikTokError, match="40105"):
            T.TikTokPlatform("a", "s", "t", session=Bad())._get("ad/get", advertiser_id="1")


# --------------------------------------------------------------------------- #
# the sweep, the live view and the rail
# --------------------------------------------------------------------------- #

class TestWiring:
    def test_tiktok_is_pulled_every_pass_and_google_is_paced(self, monkeypatch):
        from app import config, refresh, snapshots
        monkeypatch.setattr(config, "GOOGLE_ADS_PULL_INTERVAL_HOURS", 12.0)
        monkeypatch.setattr(snapshots, "last_platform_capture", lambda pkey, w: NOW - timedelta(hours=3))
        assert refresh.platform_due("tiktok", 7, now=NOW)
        assert not refresh.platform_due("google_ads", 7, now=NOW)
        assert refresh.platform_due("google_ads", 7, now=NOW + timedelta(hours=10))
        monkeypatch.setattr(snapshots, "last_platform_capture", lambda pkey, w: None)
        assert refresh.platform_due("google_ads", 7, now=NOW), "never pulled is due"
        assert refresh.SECONDARY_PLATFORMS == ("google_ads", "tiktok")

    def test_fetch_runs_the_tiktok_adapter_and_tags_the_result(self, monkeypatch):
        from dataclasses import replace
        from app import meta_live
        from tests.test_meta_live import StubPlatform, make_ad

        class _Tagging(StubPlatform):
            def list_ads(self, account, days=7, now=None):
                return [replace(a, account=account) for a in super().list_ads(account, days, now)]

        stub = _Tagging([make_ad("1", 300.0, 30_000, 600, 12)])
        asked = {}
        monkeypatch.setattr(meta_live, "_platform", lambda platform="meta": asked.setdefault("platform", platform) and stub or stub)
        monkeypatch.setattr(meta_live.meta_match, "overrides_for", lambda platform: {})
        accounts = [{"id": "7661044430794817537", "account_id": "7661044430794817537", "name": "Sample Roofing of OH"}]
        live = meta_live.fetch("Sample Roofing", "7661044430794817537", accounts, days=7, platform="tiktok")
        assert live.ok and live.platform == "tiktok" and asked["platform"] == "tiktok"
        assert live.ads and live.ads[0].ad.account.platform == "tiktok"
        assert live.confidence == "board_id", "the TikTok board carries the advertiser id"

    def test_the_rail_shows_tiktok_only_when_its_credential_is_there(self, monkeypatch):
        from app import config
        from app.web import nav
        monkeypatch.setattr(config, "is_configured", lambda g: g in ("google_ads", "tiktok"))
        assert nav.visible_platforms() == ("Facebook", "YouTube", "TikTok")
        groups = [label for label, _k, _items in nav.sections()[0][1]]
        assert groups == ["Meta", "Google", "TikTok"]
        tiktok_items = [i[1] for i in nav.sections()[0][1][2][2]]
        assert "LLM Usage" not in tiktok_items and "Analytics" not in tiktok_items and "Ads" in tiktok_items
        monkeypatch.setattr(config, "is_configured", lambda g: False)
        assert nav.visible_platforms() == ("Facebook",)

    def test_the_web_app_knows_the_platform(self, monkeypatch):
        from app import config
        from app.web import app as webapp
        monkeypatch.setattr(config, "is_configured", lambda g: g == "tiktok")
        assert "tiktok" in webapp._connected_platforms()
        assert webapp._platform_display("tiktok") == "TikTok Ads Manager"
        assert webapp._ad_url("7661044430794817537", "A", "tiktok") == "https://ads.tiktok.com/i18n/perf/creative?aadvid=7661044430794817537"
        from app.web import ads_view
        assert ads_view.platform_link({"platform": "tiktok", "account_id": "7661044430794817537"}).endswith("aadvid=7661044430794817537")

    def test_the_credential_group_needs_the_app_pair_and_the_token(self):
        from app import config
        assert config.REQUIRED_CREDENTIALS["tiktok"] == ("TIKTOK_APP_ID", "TIKTOK_APP_SECRET", "TIKTOK_ACCESS_TOKEN")
