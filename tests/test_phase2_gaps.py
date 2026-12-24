from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app import config
from app.engine import diagnose_v2 as v2
from app.engine.models import Action, Metrics
from app.targets import Targets
from tests.test_diagnose_v2 import BOARD, CONFIGURED, NOW, _short, ad, peers, persistent, run

#: The board's figure with a lead-volume target beside it: both targets, neither agreed.
BOARD_FULL = Targets(target_cpl=30.0, target_source="board", lead_target=40, lead_period_days=30)


# --------------------------------------------------------------------------- #
# item 1: the windows
# --------------------------------------------------------------------------- #

class TestWindows:
    def test_seven_complete_days_ending_yesterday_and_an_adjacent_prior_window(self):
        """Meta's time_range is inclusive: `until - 7` gave eight days ending on today's
        partial day, and the prior window shared its last day with the current one."""
        from tests.test_meta_platform import ACCOUNT, _platform
        p, _ = _platform()
        p.list_ads(ACCOUNT, days=7, now=datetime(2026, 9, 25, 15, 0, tzinfo=timezone.utc))
        ranges = [c[1].get("time_range") for c in p._s.calls if "/insights" in c[0]]
        assert ranges[0] == '{"since":"2026-09-18","until":"2026-09-24"}'
        assert ranges[1] == '{"since":"2026-09-11","until":"2026-09-17"}'


# --------------------------------------------------------------------------- #
# item 2: the ad set's schedule and state
# --------------------------------------------------------------------------- #

class TestEndedAdSets:
    def test_an_ad_set_past_its_end_date_is_ended_not_not_delivering(self):
        subject = replace(ad(spend=0.0, imp=0, clicks=0, leads=0), adset_end_at=NOW - timedelta(days=400))
        ev = run(subject)
        assert ev.action is Action.ENDED and ev.reason_code == "schedule_ended"
        assert ev.owner is None and ev.secondary is None
        assert "2025-08-14" in ev.reason and "400 days ago" in ev.reason

    def test_the_campaigns_stop_time_counts_too_and_the_spend_is_said(self):
        subject = replace(ad(spend=40.0, imp=900, clicks=10, leads=0), campaign_stop_at=NOW - timedelta(days=2))
        ev = run(subject)
        assert ev.action is Action.ENDED and "$40" in ev.reason

    def test_a_future_end_date_changes_nothing(self):
        subject = replace(ad(spend=0.0, imp=0, clicks=0, leads=0), adset_end_at=NOW + timedelta(days=5))
        assert run(subject).action is Action.CHECK_DELIVERY

    def test_ended_is_quiet_everywhere(self):
        from app import status
        from app import verdict_engine as ve
        from app.web import ads_view
        assert "ended" in ads_view.QUIET and "ended" not in ads_view.ACTIONABLE
        assert "ended" not in status.ACTIONABLE
        gone = replace(ad(spend=0.0, imp=0, clicks=0, leads=0), adset_end_at=NOW - timedelta(days=3))
        evals = v2.evaluate_client([gone], CONFIGURED, 7, now=NOW)
        assert ve.account_fields(evals)["v2_needs_action"] == 0

    def test_the_adapter_reads_the_ad_sets_schedule_and_state(self):
        from tests.test_meta_platform import ACCOUNT, ADS_PAYLOAD, _platform
        base = ADS_PAYLOAD["data"][0]
        payload = {"data": [{**base,
                             "adset": {"id": "s1", "name": "AS1", "daily_budget": "5000", "budget_remaining": "1250",
                                       "start_time": "2026-09-01T00:00:00-0700",
                                       "end_time": "2026-09-20T23:59:59-0700",
                                       "adset_schedule": [{"start_minute": 540, "end_minute": 1080, "days": [1, 2, 3]}],
                                       "effective_status": "ACTIVE"},
                             "campaign": {"id": "c1", "name": "C", "stop_time": "2026-09-30T00:00:00-0700"}}]}
        p, _ = _platform({"/ads": payload})
        a = p.list_ads(ACCOUNT, days=7)[0]
        assert a.adset_start_at.month == 9 and a.adset_end_at.day in (20, 21)
        assert a.schedule_end() == a.adset_end_at            # the earlier of the two ends
        assert a.adset_scheduled is True and a.adset_status == "ACTIVE"
        assert a.adset_budget_remaining == 12.5 and a.created_at_known is True

    def test_a_missing_created_time_is_said_not_read_as_now(self):
        from tests.test_meta_platform import ACCOUNT, ADS_PAYLOAD, _platform
        base = {k: v for k, v in ADS_PAYLOAD["data"][0].items() if k != "created_time"}
        payload = {"data": [{**base, "adset": {"id": "s1", "name": "AS1", "daily_budget": "5000",
                                               "start_time": "2026-09-01T00:00:00-0700"}}]}
        p, _ = _platform({"/ads": payload})
        a = p.list_ads(ACCOUNT, days=7)[0]
        assert a.created_at_known is False and a.created_at == a.adset_start_at


# --------------------------------------------------------------------------- #
# item 3: utilisation
# --------------------------------------------------------------------------- #

class TestUtilisation:
    def test_days_available_start_at_the_later_of_ad_set_start_and_oldest_ad(self):
        # created ten days ago, in an ad set scheduled to start two days ago: two days of budget
        subject = replace(ad(leads=12, spend=300.0, budget=100.0, kind="daily", adset="s9"),
                          adset_start_at=NOW - timedelta(days=2))
        util, _scope, note, estimated = v2.utilization(subject, [subject], 30, NOW)
        assert util == pytest.approx(300 / 200) and "scheduled start" in note and estimated is False

    def test_an_unknown_creation_time_is_unmeasurable_not_one_day(self):
        subject = replace(ad(leads=12, spend=300.0, budget=100.0, kind="daily", adset="s9"), created_at_known=False)
        util, _scope, note, _e = v2.utilization(subject, [subject], 30, NOW)
        assert util is None and "cannot be counted" in note

    def test_dayparting_cannot_be_paced(self):
        subject = replace(ad(leads=12, spend=300.0, budget=100.0, kind="daily", adset="s9"), adset_scheduled=True)
        util, _scope, note, _e = v2.utilization(subject, [subject], 30, NOW)
        assert util is None and "daypart" in note
        assert run(subject, others=_short()).action is Action.CHECK_PACING

    def test_a_budget_change_inside_the_window_makes_a_scale_candidate_wait(self):
        subject = ad(leads=15, spend=300.0, budget=30.0, kind="daily", adset="s9")
        clean = run(subject, others=_short(), flags=persistent("scale_ready"))
        assert clean.action is Action.SCALE
        changed = run(subject, others=_short(), flags=persistent("scale_ready"),
                      changes=[{"change_type": "budget_decreased",
                                "detected_at": (NOW - timedelta(days=5)).isoformat()}])
        assert changed.action is Action.SCALE_PENDING and "estimate" in changed.reason
        assert not next(c for c in changed.evidence["scale_checks"] if "estimated" in c["check"])["ok"]

    def test_a_budget_decrease_is_detected_and_cools_the_ad_down(self):
        subject = ad(leads=15, spend=300.0, budget=30.0, kind="daily", adset="s9")
        ev = run(subject, others=_short(), changes=[{"change_type": "budget_decreased",
                                                     "detected_at": (NOW - timedelta(hours=10)).isoformat()}])
        assert ev.action is Action.HOLD and ev.reason_code == "change_cooldown"


# --------------------------------------------------------------------------- #
# item 4: peer pools and the provisional exemption
# --------------------------------------------------------------------------- #

class TestConversionBaseline:
    def test_conversion_is_never_compared_across_destinations(self):
        """A website ad's rate is leads over landing-page views; a form ad's is leads over
        clicks. The wider-account fallback pooled the two into one median."""
        page = ad(spend=600, imp=20_000, clicks=600, leads=3, dest="landing_page", lpv=540)
        ev = run(page, others=peers())                     # every peer is a lead form
        assert ev.action is not Action.INVESTIGATE_CONVERSION
        assert ev.evidence["conversion_label"] == "unknown" and ev.evidence["conv_peer"]["n"] == 0
        assert ev.evidence["cpm_peer"]["tier"] == 3        # cost metrics still use the wider account
        row = next(r for r in ev.explanation["measurements"] if r["label"] == "Conversion")
        assert "never pooled across destinations" in row["result"]


class TestProvisionalExemption:
    def test_both_met_on_the_boards_figure_is_working_but_not_exempt(self):
        ev = run(ad(leads=15), BOARD_FULL, others=peers(leads=12))
        assert ev.action is Action.KEEP and ev.reason_code == "targets_met_provisional_target"
        assert ev.eligibility == "partial" and "provisional" in ev.reason
        agreed = run(ad(leads=15), others=peers(leads=12))
        assert agreed.reason_code == "targets_met" and agreed.eligibility == "exempt"

    def test_the_run_summary_does_not_count_it_as_exempt(self):
        from app import verdict_engine as ve
        provisional = v2.evaluate_client(peers(leads=12) + [ad(leads=15)], BOARD_FULL, 30, now=NOW)
        assert ve.summary([provisional])["exempt"] == 0


# --------------------------------------------------------------------------- #
# item 5: the Testing expiry
# --------------------------------------------------------------------------- #

class TestTestingExpiry:
    def _ctx(self, subject, since_days):
        since = None if since_days is None else (NOW - timedelta(days=since_days)).isoformat()
        return v2.Context(peers=peers() + [subject], targets=CONFIGURED, window_days=30,
                          flags=persistent("cpl_missed"), testing=True, testing_since=since)

    def test_a_fresh_mark_blocks_the_cut_and_says_since_when(self):
        subject = ad(spend=300, imp=30_000, clicks=600, leads=0)
        ev = v2.evaluate(subject, self._ctx(subject, 3), NOW)
        assert ev.action is not Action.CUT and any("Testing since 2026-09-15" in b for b in ev.blockers)

    def test_a_mark_older_than_the_limit_has_lapsed(self):
        subject = ad(spend=300, imp=30_000, clicks=600, leads=0)
        ev = v2.evaluate(subject, self._ctx(subject, config.V2_TESTING_MAX_DAYS + 6), NOW)
        assert ev.action is Action.CUT
        row = next(c for c in ev.evidence["cut_checks"] if "Testing" in c["check"])
        assert row["ok"] and "lapsed" in row["detail"]
        assert any(r["label"] == "Testing mark" and "lapsed" in r["result"] for r in ev.explanation["measurements"])

    def test_a_mark_with_no_date_still_blocks(self):
        subject = ad(spend=300, imp=30_000, clicks=600, leads=0)
        ev = v2.evaluate(subject, self._ctx(subject, None), NOW)
        assert ev.action is not Action.CUT and any("date not recorded" in b for b in ev.blockers)

    def test_the_sweep_reads_the_earliest_mark_across_roles(self):
        from app import refresh
        items = {"1": {"ad_id": "1", "reject_reason": "testing", "status_at": "2026-09-10T10:00:00+00:00"},
                 "1#v2_primary": {"ad_id": "1", "reject_reason": "testing", "status_at": "2026-09-05T10:00:00+00:00"},
                 "2": {"ad_id": "2", "reject_reason": "disagree", "status_at": "2026-09-05T10:00:00+00:00"},
                 "3": {"ad_id": "3", "reject_reason": "testing", "status_at": None}}
        assert refresh.testing_marks(items) == {"1": "2026-09-05T10:00:00+00:00", "3": None}

    def test_a_plain_set_of_ids_still_works(self):
        subject = ad(spend=300, imp=30_000, clicks=600, leads=0)
        evals = v2.evaluate_client(peers() + [subject], CONFIGURED, 30, flags_by_ad={"1": persistent("cpl_missed")},
                                   testing_ids={"1"}, now=NOW)
        assert evals["1"].action is not Action.CUT


# --------------------------------------------------------------------------- #
# item 6: the account-wide measurement guard
# --------------------------------------------------------------------------- #

class TestAccountMeasurementGuard:
    def test_leads_that_stopped_account_wide_hold_every_spending_ad(self):
        prior = Metrics(spend=300.0, impressions=30_000, clicks=600, leads=6)
        ads = [ad(f"a{i}", leads=0, prior=prior) for i in range(3)]
        ads.append(ad("quiet", spend=0.0, imp=0, clicks=0, leads=0, prior=prior))
        evals = v2.evaluate_client(ads, CONFIGURED, 7, now=NOW)
        for i in range(3):
            ev = evals[f"a{i}"]
            assert ev.action is Action.CHECK_TRACKING and ev.reason_code == "leads_stopped_account_wide"
            assert "24 in the prior window" in ev.reason and ev.secondary is None
        assert evals["quiet"].action is Action.CHECK_DELIVERY

    def test_an_account_that_never_had_leads_takes_the_ordinary_gates(self):
        evals = v2.evaluate_client([ad(f"a{i}", leads=0) for i in range(3)], CONFIGURED, 7, now=NOW)
        assert all(ev.reason_code != "leads_stopped_account_wide" for ev in evals.values())

    def test_the_label_now_names_tracking_not_impressions(self):
        from app import meta_live
        from app.web import ads_view
        assert v2.LABEL[Action.CHECK_TRACKING] == "Check tracking"
        assert meta_live.ACTION_LABEL[Action.CHECK_TRACKING] == ads_view.ACTIONS["check_tracking"][0] == "Check tracking"


# --------------------------------------------------------------------------- #
# item 7: the words
# --------------------------------------------------------------------------- #

class TestBlockerWording:
    def test_the_provisional_target_is_named_once(self):
        ev = run(ad(spend=300, imp=30_000, clicks=600, leads=0), BOARD, flags=persistent("cpl_missed"))
        assert sum(1 for b in ev.blockers if "provisional" in b) == 1

    def test_the_structural_blocker_is_the_headline_not_persistence(self):
        ev = run(ad(spend=250, imp=25_000, clicks=500, leads=1))
        assert "Cut not eligible: 1 leads" in ev.reason

    def test_a_volume_only_client_is_not_told_its_cost_per_lead_is_met(self):
        volume_only = Targets(lead_target=40, lead_period_days=30)
        ev = run(ad(leads=12, spend=300.0, budget=100.0, kind="daily", adset="s9"), volume_only, others=_short())
        assert ev.route == "volume_only"
        assert "cost per lead was not judged" in ev.explanation["analysis"][0].lower()
        assert "Cost per lead is met" not in ev.explanation["analysis"][0]


# =========================================================================== #
# Phase 2: loss policy and scale economics
# =========================================================================== #

# --------------------------------------------------------------------------- #
# item 8: the test budget
# --------------------------------------------------------------------------- #

class TestTestBudget:

    def test_one_lead_past_the_test_budget_is_cut_once_persistent(self):
        subject = ad(spend=900, imp=90_000, clicks=1_800, leads=1)
        first = run(subject)
        assert first.action is not Action.CUT and "not yet persistent" in first.reason
        second = run(subject, flags=persistent("cpl_missed"))
        assert second.action is Action.CUT and second.reason_code == "test_budget_exhausted"
        assert "Test budget exhausted" in second.reason and "not a proof" in second.reason
        assert any(f.rule_id == "diagnosis_before_cut" for f in second.findings)

    def test_the_persistence_flag_arms_for_one_to_nine_leads(self):
        ev = run(ad(spend=900, imp=90_000, clicks=1_800, leads=1))
        assert "cpl_missed" in ev.flags

    def test_under_the_test_budget_stays_non_destructive_and_says_the_limit(self):
        ev = run(ad(spend=250, imp=25_000, clicks=500, leads=1), flags=persistent("cpl_missed"))
        assert ev.action is not Action.CUT
        assert any("test budget of $300" in b for b in ev.blockers)

    def test_nine_leads_under_the_cut_multiple_are_not_cut_even_past_the_budget(self):
        ev = run(ad(spend=300, imp=30_000, clicks=600, leads=9), flags=persistent("cpl_missed"))
        assert ev.action is not Action.CUT and not ev.evidence["test_budget_exhausted"]

    def test_the_loss_policy_never_runs_on_a_provisional_target(self):
        ev = run(ad(spend=900, imp=90_000, clicks=1_800, leads=1), BOARD, flags=persistent("cpl_missed"))
        assert ev.action is not Action.CUT and any("provisional" in b for b in ev.blockers)


# --------------------------------------------------------------------------- #
# item 9: the budget owner's economics
# --------------------------------------------------------------------------- #

class TestOwnerEconomics:
    """A budget step is on the ad set or campaign and buys THAT scope's leads."""

    def _subject(self):
        return ad(leads=15, spend=300.0, budget=30.0, kind="daily", adset="s9")

    def test_a_strong_ad_in_a_weak_ad_set_is_a_reallocation_not_a_scale(self):
        weak = [ad(f"w{i}", adset="s9", spend=300.0, leads=3) for i in range(2)]
        ev = run(self._subject(), others=_short() + weak, flags=persistent("scale_ready"))
        assert ev.action is Action.REVIEW_ALLOCATION and ev.reason_code == "allocation"
        assert "$42.86" in ev.reason and "isolate it in its own ad set" in ev.reason
        assert ev.evidence["owner"]["ads"] == 3 and not ev.evidence["owner"]["headroom_ok"]
        assert any("that owns the budget" in r["label"] for r in ev.explanation["measurements"])

    def test_a_strong_ad_set_scales_and_names_the_owner(self):
        strong = [ad(f"s{i}", adset="s9", spend=60.0, leads=5) for i in range(2)]
        ev = run(self._subject(), others=_short() + strong, flags=persistent("scale_ready"))
        assert ev.action is Action.SCALE and "one step per ad set" in ev.reason
        assert "as a whole earns leads at $16.80" in ev.reason

    def test_a_single_ad_owner_is_judged_as_before(self):
        ev = run(self._subject(), others=_short(), flags=persistent("scale_ready"))
        assert ev.action is Action.SCALE and ev.evidence["owner"]["ads"] == 1

    def test_review_allocation_is_a_live_verdict_again(self):
        from app.engine.models import RETIRED_V2
        from app import status
        assert Action.REVIEW_ALLOCATION not in RETIRED_V2 and "review_allocation" in status.ACTIONABLE


# --------------------------------------------------------------------------- #
# item 10: mature data
# --------------------------------------------------------------------------- #

def _day(days_ago: int, spend: float, leads: int, imp=5_000, clicks=100, lpv=90):
    from app.engine.models import DayMetrics
    return DayMetrics(date=(NOW - timedelta(days=days_ago)).date().isoformat(), spend=spend, impressions=imp,
                      clicks=clicks, leads=leads, landing_page_views=lpv)


class TestMatureData:

    def _page_ad(self, **kw):
        return replace(ad(spend=400.0, imp=20_000, clicks=600, leads=10, dest="landing_page", lpv=540),
                       metrics=replace(ad().metrics, spend=400.0, impressions=20_000, clicks=600, leads=10,
                                       landing_page_views=540, **kw))

    def test_the_immature_tail_is_left_out_of_the_economics(self):
        subject = self._page_ad(recent_days=(_day(2, 100.0, 0), _day(1, 100.0, 0)))
        ev = run(subject, others=peers(dest="landing_page", lpv=540))
        mat = ev.evidence["mature"]
        assert mat["excluded_days"] == 2 and mat["spend"] == 200.0 and mat["leads"] == 10
        assert mat["through"] == (NOW - timedelta(days=3)).date().isoformat()
        assert ev.cpl_state == "met" and ev.action is Action.KEEP
        assert "mature data through" in ev.reason and "48h conversion lag" in ev.reason
        assert any(r["label"] == "Mature data" and "left out" in r["result"] for r in ev.explanation["measurements"])

    def test_a_lead_form_has_no_lag_and_every_day_counts(self):
        subject = replace(ad(), metrics=replace(ad().metrics, recent_days=(_day(2, 100.0, 0), _day(1, 100.0, 0))))
        ev = run(subject)
        assert ev.evidence["mature"]["excluded_days"] == 0 and "mature data" not in ev.reason

    def test_without_daily_rows_the_whole_window_is_mature_and_says_so(self):
        ev = run(self._page_ad(), others=peers(dest="landing_page", lpv=540))
        assert ev.evidence["mature"]["available"] is False and ev.cpl_state == "missed"
        assert any(r["label"] == "Mature data" and "no daily rows" in r["result"] for r in ev.explanation["measurements"])

    def test_exposure_for_the_loss_policy_is_mature_spend(self):
        subject = replace(ad(spend=95.0, imp=9_500, clicks=190, leads=0, dest="landing_page", lpv=170),
                          metrics=replace(ad().metrics, spend=95.0, impressions=9_500, clicks=190, leads=0,
                                          landing_page_views=170, recent_days=(_day(1, 90.0, 0),)))
        ev = run(subject, others=peers(dest="landing_page", lpv=540), flags=persistent("cpl_missed"))
        assert ev.action is not Action.CUT and not ev.evidence["exposure_ok"]

    def test_the_adapter_reads_the_tail_and_a_failed_tail_is_no_rows(self, monkeypatch):
        import app.platforms.meta as M
        from tests.test_meta_platform import ACCOUNT, _platform, INSIGHTS_PAYLOAD, SAMPLE_ACTIONS
        monkeypatch.setattr(M.time, "sleep", lambda s: None)          # the retry backoff, not waited for
        daily = {"data": [{"ad_id": "ad_1", "date_start": "2026-09-23", "date_stop": "2026-09-23", "spend": "10",
                           "impressions": "100", "inline_link_clicks": "5", "actions": SAMPLE_ACTIONS},
                          {"ad_id": "ad_1", "date_start": "2026-09-24", "date_stop": "2026-09-24", "spend": "20",
                           "impressions": "200", "inline_link_clicks": "6", "actions": []}]}
        p, _ = _platform({"/insights": [INSIGHTS_PAYLOAD, INSIGHTS_PAYLOAD, daily]})
        a = p.list_ads(ACCOUNT, days=7, now=datetime(2026, 9, 25, 15, 0, tzinfo=timezone.utc))[0]
        assert [d.date for d in a.metrics.recent_days] == ["2026-09-23", "2026-09-24"]
        assert a.metrics.recent_days[1].spend == 20.0 and a.metrics.recent_days[1].leads == 0
        broken, _ = _platform({"/insights": [INSIGHTS_PAYLOAD, INSIGHTS_PAYLOAD, ({"error": {"message": "x"}}, 500)]})
        assert broken.list_ads(ACCOUNT, days=7)[0].metrics.recent_days == ()


# --------------------------------------------------------------------------- #
# item 11: creative and destination changes
# --------------------------------------------------------------------------- #

class TestCreativeAndDestinationChanges:
    def test_a_new_creative_and_a_new_destination_are_their_own_change_types(self):
        from app import refresh
        from tests.test_change_detection import _row
        prior = {"1": {**_row("1"), "active": True, "creative_id": "c1", "link_url": "https://a.example/x"},
                 "2": {**_row("2"), "active": True, "creative_id": "c2", "link_url": "https://a.example/y"},
                 "3": {**_row("3"), "active": True}}
        changes, state = refresh.detect_changes(
            [_row("1", creative_id="c9", link_url="https://a.example/x"),
             _row("2", creative_id="c2", link_url="https://b.example/z"),
             _row("3", creative_id="c3", link_url="https://a.example/w")], prior, {"clienta"}, "r2")
        kinds = sorted((c["ad_id"], c["change_type"]) for c in changes)
        assert kinds == [("1", "creative_changed"), ("2", "destination_changed")]
        assert changes[0]["detail"] == "creative_id: c1 -> c9"
        assert state[0]["creative_id"] == "c9" and state[1]["link_url"] == "https://b.example/z"
        labels = dict(refresh.CHANGE_TYPES)
        assert labels["creative_changed"] == "Creative changed" and labels["destination_changed"] == "Destination changed"

    def test_either_change_cools_the_ad_down(self):
        for kind in ("creative_changed", "destination_changed"):
            ev = run(ad(), changes=[{"change_type": kind, "detected_at": (NOW - timedelta(hours=10)).isoformat()}])
            assert ev.action is Action.HOLD and ev.reason_code == "change_cooldown", kind

    def test_the_changes_confirm_the_verdicts_that_asked_for_them(self):
        from app.web.analytics_view import acts_on
        assert acts_on("creative_changed", "new_creative") and acts_on("destination_changed", "check_arrival")
        assert not acts_on("creative_changed", "cut")



class TestTheWindowsClock:

    def test_days_available_are_measured_to_the_windows_end_not_the_fetch_time(self):
        window_end = NOW.replace(hour=0, minute=0)                        # yesterday complete
        subject = replace(ad(leads=12, spend=150.0, budget=100.0, kind="daily", adset="s9"),
                          adset_start_at=window_end - timedelta(hours=36), window_end=window_end)
        ev = run(subject, others=_short())
        assert ev.evidence["utilization"] == pytest.approx(1.0)

    def test_an_ad_created_after_the_window_closed_is_too_young_not_not_delivering(self):
        window_end = NOW.replace(hour=0, minute=0)
        subject = replace(ad(spend=0.0, imp=0, clicks=0, leads=0, age_h=25.0), window_end=window_end)
        ev = run(subject)
        assert ev.action is Action.HOLD and ev.reason_code == "no_delivery_yet"

    def test_a_scope_that_starts_after_the_window_closed_has_nothing_to_pace(self):
        window_end = NOW.replace(hour=0, minute=0)
        subject = replace(ad(leads=12, spend=0.0, budget=100.0, kind="daily", adset="s9"),
                          adset_start_at=NOW - timedelta(hours=2), window_end=window_end)
        util, _scope, note, _e = v2.utilization(subject, [subject], 30, window_end)
        assert util is None and "after the window closed" in note

    def test_yesterday_is_decided_in_the_accounts_timezone(self):
        from app.engine.models import Account
        from tests.test_meta_platform import _platform
        ny = Account(id="123", client_name="Harbor Air", platform="meta", timezone_name="America/New_York")
        p, _ = _platform()
        # 03:00 UTC on the 25th is 23:00 on the 24th in New York: the 24th is still in progress there
        ads = p.list_ads(ny, days=7, now=datetime(2026, 9, 25, 3, 0, tzinfo=timezone.utc))
        ranges = [c[1].get("time_range") for c in p._s.calls if "/insights" in c[0]]
        assert ranges[0] == '{"since":"2026-09-17","until":"2026-09-23"}'
        assert ads[0].window_end == datetime(2026, 9, 24, 4, 0, tzinfo=timezone.utc)

    def test_an_unknown_timezone_falls_back_to_utc(self):
        from app.engine.models import Account
        from tests.test_meta_platform import _platform
        odd = Account(id="123", client_name="x", platform="meta", timezone_name="Mars/Olympus")
        p, _ = _platform()
        ads = p.list_ads(odd, days=7, now=datetime(2026, 9, 25, 3, 0, tzinfo=timezone.utc))
        assert ads[0].window_end == datetime(2026, 9, 25, 0, 0, tzinfo=timezone.utc)


class TestTheGuardsRelease:
    def test_an_ended_ad_sets_leads_do_not_arm_the_guard_and_a_young_ad_is_too_young(self):
        prior = Metrics(spend=300.0, impressions=30_000, clicks=600, leads=20)
        ended = replace(ad("old", spend=0.0, imp=0, clicks=0, leads=0, prior=prior),
                        adset_end_at=NOW - timedelta(hours=1))
        young = ad("new", spend=30.0, imp=1_500, clicks=20, leads=0, age_h=6.0)
        evals = v2.evaluate_client([ended, young], CONFIGURED, 7, now=NOW)
        assert evals["old"].action is Action.ENDED
        assert evals["new"].action is Action.HOLD and evals["new"].reason_code == "too_young"

    def test_a_live_accounts_stopped_leads_hold_old_spenders_but_not_young_ones(self):
        prior = Metrics(spend=300.0, impressions=30_000, clicks=600, leads=6)
        old = [ad(f"a{i}", leads=0, prior=prior) for i in range(3)]
        young = ad("new", spend=30.0, imp=1_500, clicks=20, leads=0, age_h=6.0)
        evals = v2.evaluate_client(old + [young], CONFIGURED, 7, now=NOW)
        assert all(evals[f"a{i}"].reason_code == "leads_stopped_account_wide" for i in range(3))
        assert evals["new"].reason_code == "too_young"

    def test_marking_the_item_done_stands_the_guard_down(self):
        prior = Metrics(spend=300.0, impressions=30_000, clicks=600, leads=6)
        old = [ad(f"a{i}", leads=0, prior=prior) for i in range(3)]
        evals = v2.evaluate_client(old, CONFIGURED, 7, now=NOW, verified_tracking={"a1"})
        assert all(ev.reason_code != "leads_stopped_account_wide" for ev in evals.values())

    def test_the_sweep_reads_the_checked_items(self):
        from app import refresh
        items = {"1#v2_primary": {"ad_id": "1", "action": "check_tracking", "status": "done"},
                 "2#v2_primary": {"ad_id": "2", "action": "check_tracking", "status": "pending"},
                 "3": {"ad_id": "3", "action": "cut", "status": "done"}}
        assert refresh.verified_tracking(items) == {"1"}


class TestSmallerReviewFindings:
    def test_a_scale_candidate_does_not_arm_on_estimated_utilisation(self):
        subject = ad(leads=15, spend=300.0, budget=30.0, kind="daily", adset="s9")
        ev = run(subject, others=_short(), changes=[{"change_type": "budget_decreased",
                                                     "detected_at": (NOW - timedelta(days=5)).isoformat()}])
        assert ev.action is Action.SCALE_PENDING and "scale_ready" not in ev.flags

    def test_both_met_on_a_provisional_target_has_its_own_route_and_narrative(self):
        ev = run(ad(leads=15), BOARD_FULL, others=peers(leads=12))
        assert ev.route == "both_met_provisional"
        first = ev.explanation["analysis"][0]
        assert "provisional" in first and "volume was not judged" not in first

    def test_ended_is_quiet_on_the_live_page_too(self):
        from app import meta_live
        from app.engine.models import QUIET, Verdict
        from app.web import ads_view
        gone = meta_live.AdVerdict(ad("g"), Verdict(action=Action.ENDED, reason="ended", confidence="high"))
        live = meta_live.ClientLive(client="Acme", account_id="1", account_name=None, confidence="exact",
                                    match_reason="", ads=[gone])
        assert live.needs_action == []
        assert set(ads_view.QUIET) == {a.value for a in QUIET}

    def test_every_change_type_has_a_chip_style_and_a_phrase(self):
        import pathlib
        from app import refresh
        from app.web import trends_view
        for tpl in ("ad.html", "changes.html"):
            src = pathlib.Path("app/web/templates", tpl).read_text(encoding="utf-8")
            for kind, _label in refresh.CHANGE_TYPES:
                assert f".c-{kind}" in src, (tpl, kind)
        assert trends_view.phrase("budget_decreased", "Budget decreased", 2) == "2 budgets decreased"

    def test_the_upsert_learns_every_missing_column_in_one_chunk(self, monkeypatch):
        import requests
        from app import snapshots
        sent: list[set] = []

        class _Resp:
            def __init__(self, text):
                self.text = text

        class _Ok:
            def raise_for_status(self):
                pass

        def post(url, headers=None, params=None, json=None, timeout=None):
            keys = set(json[0].keys())
            sent.append(keys)
            for col in ("a_col", "b_col", "c_col"):
                if col in keys:
                    exc = requests.HTTPError(f"missing {col}")
                    exc.response = _Resp(f"Could not find the '{col}' column of 'ad_current' in the schema cache")
                    raise exc
            return _Ok()

        monkeypatch.setattr(snapshots.requests, "post", post)
        dropped: set = set()
        ok, _err = snapshots._post_tolerant("http://x", "k", "ad_current",
                                            [{"ad_id": "1", "a_col": 1, "b_col": 2, "c_col": 3}], "p", dropped)
        assert ok and dropped == {"a_col", "b_col", "c_col"} and len(sent) == 4


# =========================================================================== #
# Phase 3: the client's volume, period to date
# =========================================================================== #

def _month(leads: int, elapsed: int = 12, days_in: int = 30) -> dict:
    return {"kind": "calendar_month", "since": "2026-09-01", "until": f"2026-09-{elapsed:02d}",
            "days_elapsed": elapsed, "days_in_period": days_in, "leads": leads, "spend": 900.0}


class TestPeriodToDate:
    def test_the_period_is_the_calendar_month_in_the_accounts_timezone(self):
        from app.engine.models import Account
        from app.platforms.meta import MetaPlatform
        ny = Account(id="1", client_name="x", platform="meta", timezone_name="America/New_York")
        p = MetaPlatform.period_bounds(ny, 30, datetime(2026, 9, 25, 3, 0, tzinfo=timezone.utc))
        assert p == {"kind": "calendar_month", "since": "2026-09-01", "until": "2026-09-23",
                     "days_elapsed": 23, "days_in_period": 30}
        first = MetaPlatform.period_bounds(ny, 30, datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc))
        assert first["since"] == "2026-09-01" and first["days_elapsed"] == 30       # last month, whole
        rolling = MetaPlatform.period_bounds(ny, 14, datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc))
        assert rolling == {"kind": "rolling", "since": "2026-09-11", "until": "2026-09-24",
                           "days_elapsed": 14, "days_in_period": 14}

    def test_the_adapter_pulls_one_account_level_call_and_a_failure_is_none(self):
        from tests.test_meta_platform import ACCOUNT, INSIGHTS_PAYLOAD, SAMPLE_ACTIONS, _platform
        from app.platforms.meta import leads_from_actions
        p, _ = _platform()
        out = p.account_period(ACCOUNT, 30, datetime(2026, 9, 25, 12, 0, tzinfo=timezone.utc))
        assert out["leads"] == leads_from_actions(SAMPLE_ACTIONS) and out["kind"] == "calendar_month"
        call = next(c for c in p._s.calls if "/insights" in c[0])
        assert call[1]["level"] == "account" and call[1]["time_range"] == '{"since":"2026-09-01","until":"2026-09-24"}'
        broken, _ = _platform({"/insights": ({"error": {"message": "x", "code": 190}}, 400)})
        assert broken.account_period(ACCOUNT, 30) is None

    def test_the_engine_judges_volume_on_the_period_when_it_has_one(self):
        # the window's active ads are short (7 x 1 lead + 12), but the month to date is not
        subject = ad(leads=12, spend=300.0, budget=100.0, kind="daily", adset="s9")
        ctx = v2.Context(peers=_short() + [subject], targets=CONFIGURED, window_days=30, period=_month(leads=20))
        ev = v2.evaluate(subject, ctx, NOW)
        assert ev.volume_state == "met" and ev.evidence["volume_basis"] == "period"
        assert ev.evidence["client_leads"] == 20 and ev.evidence["window_client_leads"] == 19
        assert "20 leads so far this month meet the 16.0 expected by the 12th (target 40 per month)" in ev.reason
        short = v2.evaluate(subject, replace(ctx, period=_month(leads=9)), NOW)
        assert short.volume_state == "missed" and "9 leads so far this month against 16.0 expected" in short.reason
        row = next(r for r in short.explanation["measurements"] if r["label"] == "Client leads")
        assert "every ad incl. paused" in row["value"] and "by day 12 of 30" in row["compare"]

    def test_without_a_period_the_windows_rate_stands_in_and_says_so(self):
        ev = run(ad(leads=12, spend=300.0, budget=100.0, kind="daily", adset="s9"), others=_short())
        assert ev.evidence["volume_basis"] == "rate" and "(rate of 40/30d)" in ev.reason
        row = next(r for r in ev.explanation["measurements"] if r["label"] == "Client leads")
        assert "the window's rate stands in" in row["compare"]

    def test_a_period_without_a_lead_target_is_ignored(self):
        from tests.test_diagnose_v2 import CPL_ONLY
        subject = ad(leads=12)
        ev = v2.evaluate(subject, v2.Context(peers=peers() + [subject], targets=CPL_ONLY, window_days=30,
                                             period=_month(leads=50)), NOW)
        assert ev.volume_state == "unknown" and ev.evidence["volume_basis"] == "rate"

    def test_the_live_view_pulls_it_only_for_a_client_with_a_lead_target(self, monkeypatch):
        from app import meta_live
        from tests.test_meta_live import ACCOUNTS, StubPlatform, make_ad

        class WithPeriod(StubPlatform):
            def __init__(self, ads):
                super().__init__(ads)
                self.periods = []

            def account_period(self, account, period_days, now=None):
                self.periods.append((account.id, period_days))
                return _month(leads=33)

        plain = StubPlatform([make_ad("1", 100.0, 5000, 100, 3)])
        monkeypatch.setattr(meta_live, "_platform", lambda: plain)
        assert meta_live.fetch("Summit", "111", ACCOUNTS, days=7, lead_period_days=30).period is None
        meta_live.clear_cache()
        rich = WithPeriod([make_ad("1", 100.0, 5000, 100, 3)])
        monkeypatch.setattr(meta_live, "_platform", lambda: rich)
        assert meta_live.fetch("Summit", "111", ACCOUNTS, days=7).period is None and rich.periods == []
        meta_live.clear_cache()
        live = meta_live.fetch("Summit", "111", ACCOUNTS, days=7, lead_period_days=30)
        assert live.period["leads"] == 33 and rich.periods == [("111", 30)]

    def test_the_account_row_and_the_board_carry_the_period(self):
        from app import verdict_engine as ve
        from app.web import views
        subject = ad(leads=12, spend=300.0, budget=100.0, kind="daily", adset="s9")
        evals = v2.evaluate_client(_short() + [subject], CONFIGURED, 30, now=NOW, period=_month(leads=20))
        f = ve.account_fields(evals)
        assert f["v2_volume_basis"] == "period" and f["v2_period_since"] == "2026-09-01"
        assert f["v2_client_leads"] == 20 and f["v2_expected_leads"] == 16.0
        snap = {"client_key": "acme", "status": "ok", **f}
        on = views.live_fields(ve.resolve_snaps({"acme": snap}, "v2")["acme"])
        assert on["live_volume_basis"] == "period" and on["live_period_until"] == "2026-09-12"
