"""The adapter is exercised against canned Google responses, never the network; the rest
pins what the second platform changes in the store, the sweep, the live view and the
rail. Every assertion is an outcome a person would see, not that a function ran.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import snapshots
from app.engine.models import Account, Action, Verdict
from app.platforms import google_ads as G
from app.platforms.base import window_bounds

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
ACCOUNT = Account(id="1000000011", client_name="Crestview - MAIN", platform="google_ads")
SINCE, UNTIL, PSINCE, PUNTIL, WINDOW_END = window_bounds(ACCOUNT, 7, NOW)


def _r(**kw):
    """A Google row: the nested camelCase shape googleAds:search returns."""
    return kw


class _Resp:
    def __init__(self, payload, status=200):
        self._p, self.status_code = payload, status
        self.text = str(payload)

    def json(self):
        return self._p


class FakeGoogle:
    """Answers each GAQL query by what it is FROM and which dates it names."""

    def __init__(self, fail=()):
        self.calls: list[str] = []
        self.fail = set(fail)

    def post(self, url, headers=None, json=None, data=None, timeout=None):
        if url == G.TOKEN_URL:
            return _Resp({"access_token": "tok", "expires_in": 3600})
        q = (json or {}).get("query", "")
        self.calls.append(q)
        for frag in self.fail:
            if frag in q:
                return _Resp({"error": {"message": "boom", "details": [{"errors": [{"message": f"{frag} failed"}]}]}}, 400)
        return _Resp({"results": self._rows(q)})

    def _rows(self, q: str) -> list:
        cur = f"'{SINCE}' AND '{UNTIL}'" in q
        prev = f"'{PSINCE}' AND '{PUNTIL}'" in q
        if "FROM customer_client" in q:
            return [_r(customerClient={"id": 111, "descriptiveName": "Crestview - MAIN", "status": "ENABLED",
                                       "manager": False, "currencyCode": "USD", "timeZone": "America/New_York"}),
                    _r(customerClient={"id": 222, "descriptiveName": "Old", "status": "CANCELED", "manager": False}),
                    _r(customerClient={"id": 333, "descriptiveName": "Sub manager", "status": "ENABLED", "manager": True})]
        if "FROM change_status" in q:
            return [_r(changeStatus={"adGroupAd": "customers/1/adGroupAds/11~A", "resourceStatus": "ADDED",
                                     "lastChangeDateTime": (NOW - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")}),
                    _r(changeStatus={"adGroupAd": "customers/1/adGroupAds/11~A", "resourceStatus": "CHANGED",
                                     "lastChangeDateTime": (NOW - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")})]
        if "FROM asset" in q:
            return [_r(asset={"resourceName": "customers/1/assets/900", "youtubeVideoAsset": {"youtubeVideoId": "H3pjaYwhgDA"}})]
        if "demand_gen_video_responsive_ad.videos" in q:
            return [_r(adGroupAd={"ad": {"id": "A", "demandGenVideoResponsiveAd": {
                        "videos": [{"asset": "customers/1/assets/900"}],
                        "headlines": [{"text": "New AC for $83/mo"}], "descriptions": [{"text": "Zero down."}],
                        "callToActions": [{"text": "Learn more"}]}}}),
                    _r(adGroupAd={"ad": {"id": "B", "responsiveSearchAd": {
                        "headlines": [{"text": "HVAC Repair"}], "descriptions": [{"text": "Same day."}]}}})]
        if "FROM campaign" in q and "campaign_budget.amount_micros" in q:
            return [_r(campaign={"id": "C1"}, campaignBudget={"amountMicros": "400000000", "period": "DAILY", "explicitlyShared": False},
                       metrics={"averageImpressionFrequencyPerUser": 1.35}),
                    _r(campaign={"id": "C2"}, campaignBudget={"amountMicros": "800000000", "period": "DAILY", "explicitlyShared": True},
                       metrics={"averageImpressionFrequencyPerUser": 2.1})]
        if "FROM customer WHERE" in q:
            if "conversion_action_category" in q:
                return [_r(customer={"id": 111}, segments={"conversionActionCategory": "SUBMIT_LEAD_FORM"}, metrics={"conversions": 41.6})]
            return [_r(customer={"id": 111}, metrics={"costMicros": "9000000000"})]
        if "FROM ad_group_ad" in q and "segments.conversion_action_category" in q:
            if cur:
                return [_r(adGroupAd={"ad": {"id": "A"}}, segments={"conversionActionCategory": "SUBMIT_LEAD_FORM"}, metrics={"conversions": 3.4}),
                        _r(adGroupAd={"ad": {"id": "A"}}, segments={"conversionActionCategory": "PHONE_CALL_LEAD"}, metrics={"conversions": 1.0}),
                        _r(adGroupAd={"ad": {"id": "B"}}, segments={"conversionActionCategory": "SUBMIT_LEAD_FORM"}, metrics={"conversions": 2.0})]
            if prev:
                return [_r(adGroupAd={"ad": {"id": "A"}}, segments={"conversionActionCategory": "SUBMIT_LEAD_FORM"}, metrics={"conversions": 10.0})]
            return []
        if "FROM ad_group_ad" in q and "segments.date, metrics.impressions" in q:
            return [_r(adGroupAd={"ad": {"id": "A"}}, segments={"date": UNTIL.isoformat()},
                       metrics={"impressions": "1000", "clicks": "20", "costMicros": "50000000", "conversions": 0.0})]
        if "FROM ad_group_ad" in q and "metrics.interactions" in q:
            if cur:
                return [_r(adGroupAd={"ad": {"id": "A"}}, metrics={"impressions": "10000", "clicks": "150", "costMicros": "400000000", "interactions": "2000"}),
                        _r(adGroupAd={"ad": {"id": "B"}}, metrics={"impressions": "1000", "clicks": "120", "costMicros": "300000000", "interactions": "120"}),
                        _r(adGroupAd={"ad": {"id": "PAUSED"}}, metrics={"impressions": "500", "clicks": "5", "costMicros": "10000000", "interactions": "5"})]
            if prev:
                return [_r(adGroupAd={"ad": {"id": "A"}}, metrics={"impressions": "9000", "clicks": "140", "costMicros": "380000000", "interactions": "1800"})]
            return []
        if "FROM ad_group_ad" in q and "ad_group_ad.policy_summary.approval_status" in q and "WHERE ad_group_ad.status = 'ENABLED'" in q:
            return [_r(adGroupAd={"ad": {"id": "A", "name": "AC $83", "type": "DEMAND_GEN_VIDEO_RESPONSIVE_AD",
                                         "finalUrls": ["https://example.com/page"]},
                                  "status": "ENABLED", "policySummary": {"approvalStatus": "APPROVED"}},
                       adGroup={"id": "G1", "name": "PM Audience"},
                       campaign={"id": "C1", "name": "Eastern - OH", "advertisingChannelType": "DEMAND_GEN",
                                 "biddingStrategyType": "MAXIMIZE_CONVERSIONS"}),
                    _r(adGroupAd={"ad": {"id": "B", "type": "RESPONSIVE_SEARCH_AD", "finalUrls": ["https://example.com/"]},
                                  "status": "ENABLED", "policySummary": {"approvalStatus": "APPROVED"}},
                       adGroup={"id": "G2", "name": "Generic"},
                       campaign={"id": "C2", "name": "PA HVAC - Generic Search", "advertisingChannelType": "SEARCH",
                                 "biddingStrategyType": "MAXIMIZE_CONVERSIONS"}),
                    _r(adGroupAd={"ad": {"id": "Z", "name": "Quiet", "type": "DEMAND_GEN_VIDEO_RESPONSIVE_AD", "finalUrls": []},
                                  "status": "ENABLED", "policySummary": {"approvalStatus": "DISAPPROVED"}},
                       adGroup={"id": "G1", "name": "PM Audience"},
                       campaign={"id": "C1", "name": "Eastern - OH", "advertisingChannelType": "DEMAND_GEN"})]
        if "FROM ad_group_ad" in q and "ad_group_ad.status, ad_group_ad.policy_summary.approval_status" in q:
            return [_r(adGroupAd={"status": "PAUSED", "policySummary": {"approvalStatus": "APPROVED"}}),
                    _r(adGroupAd={"status": "ENABLED", "policySummary": {"approvalStatus": "DISAPPROVED"}})]
        return []


def _platform(fail=()):
    s = FakeGoogle(fail)
    return G.GoogleAdsPlatform("cid", "secret", "refresh", "100-000-0010", version="v25", session=s), s


# --------------------------------------------------------------------------- #
# the adapter
# --------------------------------------------------------------------------- #

class TestAdapter:
    def test_accounts_are_the_enabled_non_manager_clients(self):
        p, _ = _platform()
        accts = p.list_accounts()
        assert [a.id for a in accts] == ["111"] and accts[0].timezone_name == "America/New_York"
        assert accts[0].platform == "google_ads" and p.login_customer_id == "1000000010"

    def test_ads_carry_the_engines_shapes(self):
        p, s = _platform()
        ads = {a.id: a for a in p.list_ads(ACCOUNT, days=7, now=NOW)}
        assert set(ads) == {"A", "B", "Z"}, "every enabled ad, the quiet one included; the paused one not"
        a = ads["A"]
        assert a.metrics.spend == 400.0 and a.metrics.impressions == 10000 and a.metrics.clicks == 150
        assert a.metrics.leads == 4, "3.4 + 1.0 lead-category conversions, rounded"
        assert a.metrics.clicks_all == 2000, "interactions: a view or a click"
        assert a.metrics.landing_page_views is None and a.metrics.reach is None
        assert a.frequency == 1.35, "the campaign's frequency"
        assert a.adset_id == "G1" and a.adset_budget == 400.0 and a.adset_budget_kind == "campaign daily"
        assert a.campaign_id == "C1" and a.objective_family == "demand_gen" and a.destination == "landing_page"
        assert a.video_id == "H3pjaYwhgDA" and a.thumbnail_url.endswith("/H3pjaYwhgDA/hqdefault.jpg")
        assert a.title == "New AC for $83/mo" and a.body == "Zero down." and a.cta_type == "Learn more"
        assert a.created_at_known and abs((NOW - a.created_at).days - 10) <= 1
        assert a.last_edited_at is not None and abs((NOW - a.last_edited_at).days - 2) <= 1
        assert a.window_end == WINDOW_END and a.approval_status == "APPROVED"
        assert a.prior is not None and a.prior.leads == 10 and a.prior.spend == 380.0
        assert a.was_performing, "prior $38 a lead against the account's own prior median"
        assert a.metrics.recent_days and a.metrics.recent_days[0].spend == 50.0

    def test_an_ad_google_never_logged_adding_reads_as_old_and_says_so(self):
        p, _ = _platform()
        b = {a.id: a for a in p.list_ads(ACCOUNT, days=7, now=NOW)}["B"]
        assert not b.created_at_known and (NOW - b.created_at).days == G.UNKNOWN_AGE_DAYS
        assert b.adset_budget_kind == "campaign daily shared" and b.objective_family == "search"
        assert b.frequency is None, "search impressions per person are not fatigue"
        assert b.is_dynamic and b.name == "HVAC Repair", "a search ad has no name; its first headline stands in"

    def test_a_quiet_disapproved_ad_is_returned_with_zero_metrics(self):
        p, _ = _platform()
        z = {a.id: a for a in p.list_ads(ACCOUNT, days=7, now=NOW)}["Z"]
        assert z.metrics.spend == 0.0 and z.metrics.impressions == 0 and z.approval_status == "DISAPPROVED"
        assert z.destination is None and z.frequency == 1.35

    def test_the_pull_costs_a_known_number_of_operations(self):
        p, s = _platform()
        p.list_ads(ACCOUNT, days=7, now=NOW)
        first = p.operations
        p.list_ads(ACCOUNT, days=30, now=NOW)
        # 7 per window; the creatives, assets and change log are kept for the hour
        assert first == 10 and p.operations == 17

    def test_a_failed_attribute_pull_is_said_not_fatal(self):
        p, _ = _platform(fail=("FROM change_status",))
        ads = {a.id: a for a in p.list_ads(ACCOUNT, days=7, now=NOW)}
        assert ads["A"].created_at_known is False, "no change log: ages unknown, the pull still lands"

    def test_a_failed_metrics_pull_raises_rather_than_reading_as_a_quiet_account(self):
        p, _ = _platform(fail=("metrics.interactions",))
        with pytest.raises(G.GoogleAdsError):
            p.list_ads(ACCOUNT, days=7, now=NOW)

    def test_period_to_date_and_status_breakdown(self):
        p, _ = _platform()
        period = p.account_period(ACCOUNT, 30, NOW)
        assert period["leads"] == 42 and period["spend"] == 9000.0 and period["kind"] == "calendar_month"
        assert p.status_breakdown("111") == {"PAUSED": 1, "DISAPPROVED": 1}

    def test_the_link_lands_on_the_ad_group(self):
        assert G.ads_url("111", "C1", "G1") == "https://ads.google.com/aw/ads?__c=111&campaignId=C1&adGroupId=G1"
        assert G.ads_url(None, "C1", "G1") is None


# --------------------------------------------------------------------------- #
# the platform key, the store and the sweep
# --------------------------------------------------------------------------- #

class TestPlatformKey:
    def test_board_labels_resolve_to_platform_keys(self):
        assert snapshots.platform_key("Facebook") == "meta" and snapshots.platform_key("YouTube") == "google_ads"
        assert snapshots.platform_key("google_ads") == "google_ads" and snapshots.platform_key("TikTok") == "tiktok"
        assert snapshots.platform_key("Snapchat") is None and snapshots.platform_key(None) is None

    def test_rows_are_grouped_by_platform_one_per_client(self):
        from app import refresh

        class Row:
            def __init__(self, client, platform, account_id=None):
                self.client, self.platform, self.account_id, self.is_active = client, platform, account_id, True

        rows = [Row("Acme", "Facebook"), Row("Acme", "YouTube"), Row("Acme", "YouTube", "1"), Row("Beta", "TikTok")]
        grouped = refresh.rows_by_platform(rows)
        assert [r.client for r in grouped["meta"]] == ["Acme"]
        assert [(r.client, r.account_id) for r in grouped["google_ads"]] == [("Acme", "1")], "the row with the id wins"
        assert [r.client for r in grouped["tiktok"]] == ["Beta"]

    def test_a_skipped_platforms_ads_are_not_stopped_by_the_other_platforms_pass(self):
        from app import refresh
        prior = {"g1": {"ad_id": "g1", "active": True, "client_key": "acme", "platform": "google_ads", "ad_name": "G",
                        "action": "keep", "reason": "x", "confidence": "high"},
                 "m1": {"ad_id": "m1", "active": True, "client_key": "acme", "platform": "meta", "ad_name": "M",
                        "action": "keep", "reason": "x", "confidence": "high"}}
        changes, state = refresh.detect_changes([], prior, {"meta:acme"}, "r2")
        assert [(c["ad_id"], c["change_type"], c["platform"]) for c in changes] == [("m1", "stopped", "meta")]
        assert {s["ad_id"]: s["active"] for s in state} == {"m1": False}
        changes, _ = refresh.detect_changes([], prior, {"meta:acme", "google_ads:acme"}, "r2")
        assert sorted(c["ad_id"] for c in changes) == ["g1", "m1"]

    def test_the_store_reads_are_filtered_by_platform(self, monkeypatch):
        seen = []

        def fake_get_all(path, params, cap=20_000):
            seen.append((path, dict(params)))
            return [], True

        monkeypatch.setattr(snapshots, "_get_all", fake_get_all)
        monkeypatch.setattr(snapshots, "_base", lambda: ("u", "k"))
        monkeypatch.setattr(snapshots, "last_finished_run", lambda w: {"run_id": "r1"})
        snapshots.current_ads(7, platform="google_ads")
        snapshots.latest_by_client(7, platform="google_ads")
        snapshots.ads_for_client("Acme", 7, "google_ads")
        assert all(p.get("platform") == "eq.google_ads" for _path, p in seen) and len(seen) == 3
        snapshots.latest_by_client(7, platform=None)
        assert "platform" not in seen[-1][1]

    def test_a_paced_platforms_book_is_its_last_pull(self, monkeypatch):
        calls = []

        class _R:
            def __init__(self, payload):
                self._p = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._p

        def fake_get(url, headers=None, params=None, timeout=None):
            calls.append(dict(params or {}))
            if params.get("run_id") == "eq.r9":
                return _R([])                                   # the finished run has no Google rows
            return _R([{"run_id": "r3", "captured_at": "2026-10-01T18:32:13+00:00"}])

        monkeypatch.setattr(snapshots, "_base", lambda: ("u", "k"))
        monkeypatch.setattr(snapshots, "last_finished_run", lambda w: {"run_id": "r9", "finished_at": "2026-10-01T20:00:00+00:00"})
        monkeypatch.setattr(snapshots.requests, "get", fake_get)
        assert snapshots.book_run(7, "meta")["run_id"] == "r9", "Meta reads the finished run, as before"
        google = snapshots.book_run(7, "google_ads")
        assert google["run_id"] == "r3" and google["carried"] and google["finished_at"].startswith("2026-10-01T18:32")
        assert all(p.get("platform") == "eq.google_ads" for p in calls) and len(calls) == 2

        seen = []
        monkeypatch.setattr(snapshots, "_get_all", lambda path, params, cap=20_000: seen.append(dict(params)) or ([], True))
        snapshots.current_ads(7, platform="google_ads")
        snapshots.ads_for_client("Crestview PA", 7, "google_ads")
        assert [p["run_id"] for p in seen] == ["eq.r3", "eq.r3"], "both reads use Google's own run"

    def test_the_finished_run_stands_when_it_holds_the_platforms_rows(self, monkeypatch):
        class _R:
            def raise_for_status(self):
                return None

            def json(self):
                return [{"ad_id": "1"}]

        monkeypatch.setattr(snapshots, "_base", lambda: ("u", "k"))
        monkeypatch.setattr(snapshots, "last_finished_run", lambda w: {"run_id": "r9"})
        monkeypatch.setattr(snapshots.requests, "get", lambda url, headers=None, params=None, timeout=None: _R())
        assert snapshots.book_run(7, "tiktok") == {"run_id": "r9"}, "TikTok is in every run"

    def test_targets_are_saved_per_platform(self, monkeypatch):
        from app import targets
        sent = {}

        class _Ok:
            def raise_for_status(self):
                pass

        monkeypatch.setattr(targets, "_base", lambda: ("u", "k"))
        monkeypatch.setattr(targets.requests, "post", lambda url, headers=None, json=None, timeout=None: sent.update(row=json[0]) or _Ok())
        assert targets.save("acme", "Acme", "40", "100", "30", "", "sam", platform="google_ads")
        assert sent["row"]["platform"] == "google_ads" and sent["row"]["target_cpl"] == 40.0


# --------------------------------------------------------------------------- #
# the live view and the rail
# --------------------------------------------------------------------------- #

class TestLiveView:
    def test_each_channel_is_judged_against_its_own_medians(self):
        from app import meta_live
        from tests.test_diagnose_v2 import ad
        video = [ad(f"v{i}", imp=30_000, clicks=450, spend=300.0, leads=6, family="demand_gen") for i in range(4)]
        search = [ad(f"s{i}", imp=1_000, clicks=120, spend=300.0, leads=6, family="search") for i in range(3)]
        bases = meta_live._channel_baselines("google_ads", "111", video + search, 7)
        assert set(bases) == {"demand_gen", "search"}
        assert bases["search"].ctr_median > 5 * bases["demand_gen"].ctr_median
        assert meta_live._channel_baselines("meta", "111", video + search, 7) == {}
        lone = ad("x", family="performance_max")
        account_base = object()
        assert meta_live._baseline_for(lone, account_base, bases) is account_base, "too few in its channel: the account's bar"

    def test_fetch_runs_the_google_adapter_and_tags_the_result(self, monkeypatch):
        from dataclasses import replace
        from app import meta_live
        from tests.test_meta_live import StubPlatform, make_ad

        class _Tagging(StubPlatform):
            # like the real adapters: every ad carries the account it was listed for
            def list_ads(self, account, days=7, now=None):
                return [replace(a, account=account) for a in super().list_ads(account, days, now)]

        stub = _Tagging([make_ad("1", 300.0, 30_000, 600, 12)])
        asked = {}
        monkeypatch.setattr(meta_live, "_platform", lambda platform="meta": asked.setdefault("platform", platform) and stub or stub)
        monkeypatch.setattr(meta_live.meta_match, "overrides_for", lambda platform: {})
        accounts = [{"id": "111", "account_id": "111", "name": "Summit Services AC - SM"}]
        live = meta_live.fetch("Summit", "111", accounts, days=7, platform="google_ads")
        assert live.ok and live.platform == "google_ads" and asked["platform"] == "google_ads"
        assert live.ads and live.ads[0].ad.account.platform == "google_ads"

    def test_the_rail_shows_google_only_when_its_credential_is_there(self, monkeypatch):
        from app import config
        from app.web import nav
        monkeypatch.setattr(config, "is_configured", lambda g: g == "google_ads")
        assert nav.visible_platforms() == ("Facebook", "YouTube")
        groups = [label for label, _k, _items in nav.sections()[0][1]]
        assert groups == ["Meta", "Google"]
        google_items = [i[1] for i in nav.sections()[0][1][1][2]]
        assert "LLM Usage" not in google_items and "Email Updates" not in google_items and "Ads" in google_items
        monkeypatch.setattr(config, "is_configured", lambda g: False)
        assert nav.visible_platforms() == ("Facebook",) and [l for l, _k, _i in nav.sections()[0][1]] == ["Meta"]

    def test_ended_quiet_and_other_models_unaffected(self):
        """Google rows carry no Phase 2 columns, so the seam reads the Current verdict."""
        from app import verdict_engine as ve
        row = {"action": "keep", "reason": "r", "confidence": "high", "platform": "google_ads", "v2_action": None}
        out = ve.resolve_rows([row], "v2")[0]
        assert out["action"] == "keep" and out["engine"] == "v1-fallback"
