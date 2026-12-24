from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app import config
from app.engine import diagnose_v2 as v2
from app.engine.models import Account, Action, Ad, Metrics, Verdict
from app.targets import Targets

NOW = datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc)
ACCT = Account(id="act_1", client_name="Acme HVAC", platform="meta")

CONFIGURED = Targets(target_cpl=30.0, target_source="configured", lead_target=40, lead_period_days=30)
CPL_ONLY = Targets(target_cpl=30.0, target_source="configured")
BOARD = Targets(target_cpl=30.0, target_source="board")
NONE = Targets()


def ad(i="1", *, spend=300.0, imp=30_000, clicks=600, leads=12, age_h=240.0, adset="s1", campaign="c1",
       dest="lead_form", family="lead", prior=None, prior_freq=None, lpv=None, clicks_all=None, freq=1.3,
       budget=None, kind=None, edited_h=None, link=None, form_id=None) -> Ad:
    return Ad(id=str(i), name=f"ad {i}", account=ACCT,
              metrics=Metrics(spend=spend, impressions=imp, clicks=clicks, leads=leads, clicks_all=clicks_all,
                              landing_page_views=lpv),
              created_at=NOW - timedelta(hours=age_h),
              last_edited_at=None if edited_h is None else NOW - timedelta(hours=edited_h),
              frequency=freq, adset_id=adset, campaign_id=campaign, destination=dest, objective_family=family,
              prior=prior, prior_frequency=prior_freq, adset_budget=budget, adset_budget_kind=kind,
              link_url=link, lead_gen_form_id=form_id)


def peers(n=7, **kw):
    return [ad(f"p{i}", adset=f"s{i % 3}", **kw) for i in range(n)]


def run(subject: Ad, targets=CONFIGURED, *, others=None, flags=None, changes=None, testing=False, window=30):
    ctx = v2.Context(peers=(others if others is not None else peers()) + [subject], targets=targets,
                     window_days=window, flags=flags or {}, recent_changes=changes or [], testing=testing)
    return v2.evaluate(subject, ctx, NOW)


def persistent(*codes):
    """Flags that say each code was first seen well over 24h ago."""
    return {c: (NOW - timedelta(hours=30)).isoformat() for c in codes}


# --------------------------------------------------------------------------- #
# gap 1 + 3: leads decide; "Working" is never said about an ad missing a target
# --------------------------------------------------------------------------- #

class TestBusinessGate:
    def test_both_targets_met_is_exempt_even_with_ugly_impression_figures(self):
        # peers make 12 leads each -> client total well over the 40/30d rate
        subject = ad(spend=300, imp=5_000, clicks=40, leads=15)
        ev = run(subject)
        assert ev.action is Action.KEEP and ev.eligibility == "exempt" and ev.reason_code == "targets_met"
        assert "Both targets met" in ev.reason

    def test_cpl_met_with_no_volume_target_keeps_but_is_partial_and_says_so(self):
        ev = run(ad(leads=15), CPL_ONLY)
        assert ev.action is Action.KEEP and ev.eligibility == "partial" and ev.reason_code == "cpl_met_volume_unknown"
        assert "volume was not judged" in ev.reason
        assert any(f.rule_id == "configure_volume_target" for f in ev.findings)

    def test_cheap_impressions_and_many_clicks_with_no_leads_is_never_working(self):
        """The current engine calls this Working. Sufficient visits, zero leads -> conversion."""
        subject = ad(spend=300, imp=60_000, clicks=1_800, leads=0)
        ev = run(subject)
        assert ev.action is Action.INVESTIGATE_CONVERSION
        assert ev.reason_code == "poor_conversion" and "No leads on $300" in ev.reason

    def test_no_target_of_any_kind_asks_for_configuration_and_keeps_the_findings(self):
        ev = run(ad(spend=600, imp=20_000, clicks=150, leads=5), NONE)
        assert ev.action is Action.CONFIGURE_TARGETS and ev.secondary is None
        assert ev.findings, "observations are kept even when no business judgement is possible"

    def test_expensive_and_unclicked_is_a_creative_test_not_a_cut(self):
        """Costly AND ignored. With no all-click figure the split cannot run, so it is a
        plain creative test; the cost is recorded as its own finding either way."""
        ev = run(ad(spend=600, imp=20_000, clicks=150, leads=5))
        assert ev.action is Action.TEST_CREATIVE and ev.reason_code == "low_ctr_no_allclick"
        assert any(f.rule_id == "expensive_impressions" for f in ev.findings), "the cost is recorded too"
        assert "Impressions are also costly" in ev.reason


# --------------------------------------------------------------------------- #
# gap 4: expensive but clicked splits on conversion evidence
# --------------------------------------------------------------------------- #

class TestExpensiveButClicked:
    def test_good_conversion_investigates_cost_and_keeps_the_cost_finding(self):
        subject = ad(spend=600, imp=20_000, clicks=600, leads=12)
        ev = run(subject)
        assert ev.action is Action.EXPENSIVE_IMPRESSIONS and ev.reason_code == "expensive_impressions"
        assert "audience cause is not established" in ev.reason
        assert any(f.rule_id == "expensive_impressions" for f in ev.findings)

    def test_poor_conversion_investigates_the_destination_with_the_cost_retained(self):
        subject = ad(spend=600, imp=20_000, clicks=600, leads=3)      # 0.5% opt-in vs 2%
        ev = run(subject)
        assert ev.action is Action.INVESTIGATE_CONVERSION
        assert ev.secondary is not None and ev.secondary.proposed_action == "expensive_impressions"

    def test_unknown_conversion_with_a_pending_sample_is_a_watch(self):
        subject = ad(spend=60, imp=2_000, clicks=48, leads=1)
        ev = run(subject)
        assert ev.action is Action.WATCH and ev.reason_code.endswith("_pending")

    def test_strong_clicks_and_peer_conversion_but_target_missed_is_economics(self):
        subject = ad(spend=600, imp=120_000, clicks=3_600, leads=12)
        others = peers(clicks=600, leads=2)
        ev = run(subject, others=others)
        assert ev.action is Action.INVESTIGATE_ECONOMICS
        assert "never relax the target" in ev.reason


class TestLowLowSplit:
    def test_low_all_clicks_is_image_headline_and_in_band_all_clicks_is_copy_offer(self):
        others = peers(clicks_all=900)                                  # 3% all-click rate
        low = ad(spend=90, imp=30_000, clicks=300, leads=2, clicks_all=450)      # 1.5% all-clicks
        band = ad(spend=90, imp=30_000, clicks=300, leads=2, clicks_all=900)     # 3% all-clicks
        assert run(low, others=others).action is Action.IMPROVE_IMAGE_HEADLINE
        assert run(band, others=others).action is Action.IMPROVE_COPY_OFFER

    def test_missing_all_clicks_falls_to_a_plain_creative_test(self):
        ev = run(ad(spend=90, imp=30_000, clicks=300, leads=2, clicks_all=None))
        assert ev.action is Action.TEST_CREATIVE and ev.reason_code == "low_ctr_no_allclick"


# --------------------------------------------------------------------------- #
# gap 5: frequency alone never proves fatigue
# --------------------------------------------------------------------------- #

class TestFatigue:
    def test_was_performing_still_acceptable_with_frequency_2_5_is_not_a_fresh_asset(self):
        good_prior = Metrics(spend=300, impressions=30_000, clicks=600, leads=12)
        subject = ad(spend=300, imp=30_000, clicks=600, leads=15, freq=2.5, prior=good_prior, prior_freq=1.2)
        ev = run(subject)
        assert ev.action is not Action.NEW_CREATIVE and ev.action is Action.KEEP

    def test_a_decline_on_one_to_nine_leads_is_recorded_as_a_trend_and_overrides_nothing(self):
        prior = Metrics(spend=300, impressions=30_000, clicks=900, leads=12)
        subject = ad(spend=300, imp=30_000, clicks=450, leads=6, freq=2.0, prior=prior, prior_freq=1.4)
        ev = run(subject, flags=persistent("declined", "cpl_missed"))
        assert ev.action is not Action.NEW_CREATIVE
        assert any(f.rule_id == "decline_trend_provisional" for f in ev.findings)

    def test_decline_with_rising_frequency_and_falling_ctr_is_fatigue_once_persistent(self):
        prior = Metrics(spend=300, impressions=30_000, clicks=900, leads=12)
        subject = ad(spend=400, imp=30_000, clicks=450, leads=10, freq=2.0, prior=prior, prior_freq=1.4)
        first = run(subject)
        assert first.action is not Action.NEW_CREATIVE, "one sighting is not a decline"
        assert any(f.rule_id == "decline_provisional" for f in first.findings)
        second = run(subject, flags=persistent("declined", "cpl_missed"))
        assert second.action is Action.NEW_CREATIVE and second.reason_code == "fatigue_pattern"
        assert second.confidence == "medium", "fatigue is the hypothesis, not a proven cause"

    def test_decline_with_stable_ctr_is_not_fatigue(self):
        prior = Metrics(spend=300, impressions=30_000, clicks=600, leads=12)
        subject = ad(spend=400, imp=30_000, clicks=600, leads=10, freq=2.0, prior=prior, prior_freq=1.4)
        ev = run(subject, flags=persistent("declined", "cpl_missed"))
        assert ev.action is not Action.NEW_CREATIVE
        assert any(f.rule_id == "decline_without_fatigue" and f.proposed_action == "test_creative" for f in ev.findings)

    def test_a_shared_ad_set_decline_points_at_the_audience_not_the_creative(self):
        prior = Metrics(spend=300, impressions=30_000, clicks=900, leads=12)
        subject = ad(spend=400, imp=30_000, clicks=450, leads=10, freq=2.0, prior=prior, prior_freq=1.4, adset="s9")
        sibs = [ad(f"sib{i}", spend=400, imp=30_000, clicks=450, leads=10, adset="s9", prior=prior, prior_freq=1.4)
                for i in range(3)]
        ev = run(subject, others=peers() + sibs, flags=persistent("declined", "cpl_missed"))
        assert ev.action is not Action.NEW_CREATIVE
        shared = next(f for f in ev.findings if f.rule_id == "shared_decline")
        assert shared.proposed_action == "investigate_audience" and "deduplicated_new_reach" in shared.missing_fields


# --------------------------------------------------------------------------- #
# gap 2: a volume problem is not a cost problem
# --------------------------------------------------------------------------- #

class TestTheStoredSentence:

    def _long(self):
        return run(ad(leads=1, dest="website", lpv=400, clicks=600, spend=125_000.0, imp=300_000),
                   others=[ad(f"q{i}", adset=f"s{i}", dest="website", lpv=600) for i in range(4)])

    def test_the_row_carries_the_whole_sentence(self):
        ev = self._long()
        assert len(ev.reason) > 450, "this is the long shape the old cap cut"
        row = ev.row_fields()
        assert row["v2_reason"] == ev.reason
        assert row["v2_reason"].endswith("."), "a sentence, not a slice"

    def test_the_blocked_cut_keeps_its_blocker(self):
        """The clause the cap ate first is the one an ads manager needs most."""
        ev = self._long()
        assert "Cut not eligible:" in ev.reason and ev.reason.rstrip().endswith("apart.")
        assert ev.row_fields()["v2_reason"].endswith("apart.")

    def test_an_absurd_sentence_is_cut_at_a_word_and_says_so(self):
        from app.engine.models import REASON_MAX, stored_reason
        out = stored_reason("word " * (REASON_MAX // 2))
        assert len(out) <= REASON_MAX + 1 and out.endswith("…")
        assert not out.endswith("wor…"), "never mid-word"
        assert stored_reason(None) == "" and stored_reason("  short  ") == "short"


class TestVolumeRoute:
    def test_cpl_met_volume_missed_and_underspent_budget_is_check_delivery(self):
        others = [ad(f"p{i}", adset=f"s{i % 3}", leads=1) for i in range(7)]      # client short on leads
        subject = ad(spend=300, imp=30_000, clicks=600, leads=12, budget=100.0, kind="daily", adset="s9")
        ev = run(subject, others=others)
        assert ev.action is Action.UNDER_DELIVERY and ev.reason_code == "under_delivery" and ev.route == "volume_only"
        assert "not automatic" not in ev.reason and "check schedule" in ev.reason.lower()

    def test_budget_bound_with_headroom_and_persistence_is_a_scale_candidate(self):
        others = [ad(f"p{i}", adset=f"s{i % 3}", leads=1) for i in range(7)]
        subject = ad(spend=300, imp=30_000, clicks=600, leads=15, budget=30.0, kind="daily", adset="s9")
        first = run(subject, others=others)
        assert first.action is Action.SCALE_PENDING and first.reason_code == "scale_pending", "not persistent yet"
        assert any("persistent" in b for b in first.blockers)
        second = run(subject, others=others, flags=persistent("scale_ready"))
        assert second.action is Action.SCALE and second.reason_code == "scale_candidate"

    def test_a_provisional_target_never_scales(self):
        others = [ad(f"p{i}", adset=f"s{i % 3}", leads=1) for i in range(7)]
        subject = ad(spend=300, imp=30_000, clicks=600, leads=15, budget=30.0, kind="daily", adset="s9")
        board = Targets(target_cpl=30.0, target_source="board", lead_target=40, lead_period_days=30)
        ev = run(subject, board, others=others, flags=persistent("scale_ready"))
        assert ev.action is Action.CONFIGURE_TARGETS and ev.reason_code == "scale_needs_target"
        assert any("provisional" in b for b in ev.blockers)

    def test_high_cpm_low_ctr_with_acceptable_cpl_but_short_volume_takes_the_volume_route_never_a_cut(self):
        others = [ad(f"p{i}", adset=f"s{i % 3}", leads=1) for i in range(7)]
        subject = ad(spend=300, imp=5_000, clicks=40, leads=12, budget=100.0, kind="daily", adset="s9")
        ev = run(subject, others=others)
        assert ev.route == "volume_only" and ev.action is not Action.CUT


# --------------------------------------------------------------------------- #
# gap 10: spend gates relative to the target; the loss policy
# --------------------------------------------------------------------------- #

class TestEconomicSafeguards:
    def test_zero_leads_under_three_times_target_is_not_cut(self):
        subject = ad(spend=80, imp=8_000, clicks=160, leads=0)
        ev = run(subject, flags=persistent("cpl_missed"))
        assert ev.action is not Action.CUT

    def test_zero_leads_over_exposure_and_persistent_is_cut_under_a_configured_target(self):
        subject = ad(spend=300, imp=30_000, clicks=600, leads=0)
        first = run(subject)
        assert first.action is not Action.CUT and "Cut not eligible" in first.reason
        second = run(subject, flags=persistent("cpl_missed"))
        assert second.action is Action.CUT and second.reason_code == "zero_leads_after_loss_exposure"
        assert any(f.rule_id == "diagnosis_before_cut" for f in second.findings), "the diagnosis survives the cut"

    def test_one_lead_at_a_terrible_cpl_is_not_cut_inside_the_test_budget(self):
        subject = ad(spend=250, imp=25_000, clicks=500, leads=1)
        ev = run(subject, flags=persistent("cpl_missed"))
        assert ev.action is not Action.CUT and any("non-destructive" in b for b in ev.blockers)

    def test_a_provisional_target_never_cuts(self):
        subject = ad(spend=300, imp=30_000, clicks=600, leads=0)
        ev = run(subject, BOARD, flags=persistent("cpl_missed"))
        assert ev.action is not Action.CUT and any("provisional" in b for b in ev.blockers)

    def test_an_open_testing_item_blocks_the_cut(self):
        subject = ad(spend=300, imp=30_000, clicks=600, leads=0)
        ev = run(subject, flags=persistent("cpl_missed"), testing=True)
        assert ev.action is not Action.CUT and any("Testing" in b for b in ev.blockers)

    def test_ten_leads_at_one_and_a_half_times_target_persistent_is_cut(self):
        subject = ad(spend=600, imp=60_000, clicks=1_200, leads=12)
        ev = run(subject, flags=persistent("cpl_missed"))
        assert ev.action is Action.CUT and ev.reason_code == "persistent_unacceptable_cpl"


# --------------------------------------------------------------------------- #
# stage 1 gates
# --------------------------------------------------------------------------- #

class TestSignalGates:
    def test_no_impressions_young_holds_and_old_checks_delivery(self):
        assert run(ad(spend=0, imp=0, clicks=0, leads=0, age_h=6)).action is Action.HOLD
        ev = run(ad(spend=0, imp=0, clicks=0, leads=0, age_h=240))
        assert ev.action is Action.CHECK_DELIVERY and ev.reason_code == "no_impressions_active"

    def test_under_24h_holds_with_no_catastrophic_exception(self):
        ev = run(ad(spend=600, imp=20_000, clicks=100, leads=0, age_h=6))
        assert ev.action is Action.HOLD and "no early exception" in ev.reason

    def test_spend_with_no_impressions_is_a_tracking_question(self):
        ev = run(ad(spend=40, imp=0, clicks=0, leads=0))
        assert ev.action is Action.CHECK_TRACKING and ev.eligibility == "blocked"

    def test_a_recorded_budget_change_within_48h_holds(self):
        changes = [{"change_type": "budget_increased", "detected_at": (NOW - timedelta(hours=10)).isoformat()}]
        ev = run(ad(spend=300, imp=30_000, clicks=600, leads=0), changes=changes)
        assert ev.action is Action.HOLD and ev.reason_code == "change_cooldown"

    def test_an_updated_time_alone_does_not_hold_but_blocks_the_cut(self):
        subject = ad(spend=300, imp=30_000, clicks=600, leads=0, age_h=240, edited_h=10)
        ev = run(subject, flags=persistent("cpl_missed"))
        assert ev.action is not Action.HOLD and ev.action is not Action.CUT
        assert any("unverified" in b for b in ev.blockers)
        assert any(f.rule_id == "change_unverified" for f in ev.findings)

    def test_the_creation_stamp_is_not_an_edit(self):
        subject = ad(spend=300, imp=30_000, clicks=600, leads=0, age_h=30, edited_h=29.9)
        ev = run(subject)
        assert not any(f.rule_id == "change_unverified" for f in ev.findings)

    def test_too_little_data_for_any_diagnostic_holds_and_names_the_sample(self):
        ev = run(ad(spend=20, imp=500, clicks=5, leads=0))
        assert ev.action is Action.HOLD and ev.reason_code == "insufficient_sample"
        assert "impressions" in ev.reason and "spend" in ev.reason



class TestFunnel:
    def test_arrival_loss_is_a_finding_and_becomes_the_secondary(self):
        others = peers(dest="landing_page", lpv=540)
        subject = ad(spend=600, imp=20_000, clicks=600, leads=12, dest="landing_page", lpv=300)
        ev = run(subject, others=others)
        assert ev.action is Action.EXPENSIVE_IMPRESSIONS
        arrival = next(f for f in ev.findings if f.rule_id == "arrival_gap")
        assert arrival.proposed_action == "check_arrival" and arrival.cause_status == "observed"
        assert ev.secondary is arrival

    def test_a_measured_arrival_loss_outranks_review_target_offer(self):
        others = peers(dest="landing_page", imp=15_000, clicks=300, lpv=270, leads=6)
        subject = ad(spend=300, imp=60_000, clicks=1_800, leads=9, dest="landing_page", lpv=450)
        ev = run(subject, others=others)
        assert ev.action is Action.CHECK_ARRIVAL and ev.reason_code == "arrival_loss"
        assert ev.action is not Action.INVESTIGATE_ECONOMICS
        assert "before judging the offer or the target" in ev.reason

    def test_under_a_cost_verdict_the_arrival_loss_stays_a_second_line(self):
        others = peers(dest="landing_page", lpv=540)
        ev = run(ad(spend=600, imp=20_000, clicks=600, leads=12, dest="landing_page", lpv=300), others=others)
        assert ev.action is Action.EXPENSIVE_IMPRESSIONS and ev.secondary_action == "check_arrival", "two facts"

    def test_a_measured_arrival_loss_outranks_a_generic_conversion_reading(self):
        others = peers(dest="landing_page", lpv=540)
        subject = ad(spend=600, imp=20_000, clicks=600, leads=1, dest="landing_page", lpv=300)
        ev = run(subject, others=others)
        assert ev.action is Action.CHECK_ARRIVAL and ev.reason_code == "arrival_loss"

    def test_a_raw_arrival_gap_with_no_baseline_is_not_a_speed_diagnosis(self):
        subject = ad(spend=600, imp=20_000, clicks=600, leads=12, dest="landing_page", lpv=300)
        ev = run(subject, others=peers())                                # peers are lead-form ads
        raw = next(f for f in ev.findings if f.rule_id == "arrival_gap_raw")
        assert raw.proposed_action is None and "arrival_baseline" in raw.missing_fields
        assert ev.action is not Action.IMPROVE_PAGE_SPEED

    def test_average_ctr_with_many_visits_still_gets_a_conversion_finding(self):
        subject = ad(spend=300, imp=30_000, clicks=600, leads=1)
        ev = run(subject)
        assert any(f.rule_id == "poor_conversion" for f in ev.findings)
        assert ev.action is Action.INVESTIGATE_CONVERSION

    def test_lead_quality_and_comments_are_unavailable_not_zero(self):
        ev = run(ad())
        lq = next(f for f in ev.findings if f.rule_id == "lead_quality")
        cm = next(f for f in ev.findings if f.rule_id == "comments")
        assert lq.confidence == "unknown" and "crm_outcomes" in lq.missing_fields
        assert cm.suppressed_reason == "unavailable"


# --------------------------------------------------------------------------- #
# the output contract
# --------------------------------------------------------------------------- #

class TestContract:
    def test_identical_inputs_give_identical_output(self):
        a = run(ad(spend=600, imp=20_000, clicks=600, leads=3), flags=persistent("cpl_missed"))
        b = run(ad(spend=600, imp=20_000, clicks=600, leads=3), flags=persistent("cpl_missed"))
        assert a.row_fields() == b.row_fields()

    def test_persistence_flags_carry_their_first_sighting_and_drop_when_the_condition_clears(self):
        first_seen = (NOW - timedelta(hours=5)).isoformat()
        missed = run(ad(spend=300, imp=30_000, clicks=600, leads=0), flags={"cpl_missed": first_seen})
        assert missed.flags["cpl_missed"] == first_seen
        met = run(ad(leads=15), CPL_ONLY, flags={"cpl_missed": first_seen})
        assert "cpl_missed" not in met.flags

    def test_to_verdict_has_the_shape_every_page_renders(self):
        ev = run(ad(spend=600, imp=20_000, clicks=600, leads=3))
        v = ev.to_verdict()
        assert isinstance(v, Verdict) and v.action is ev.action and v.reason == ev.reason
        assert v.secondary is not None and isinstance(v.secondary.action, Action)

    def test_row_fields_carry_every_v2_column(self):
        rf = run(ad()).row_fields()
        for col in ("v2_action", "v2_reason", "v2_reason_code", "v2_confidence", "v2_owner", "v2_secondary_action",
                    "v2_secondary_reason", "v2_eligibility", "v2_route", "v2_cpl_state", "v2_volume_state",
                    "v2_target_cpl", "v2_target_source", "v2_findings", "v2_gates", "v2_execution", "v2_blockers",
                    "v2_flags", "v2_rule_version"):
            assert col in rf, col
        assert rf["v2_rule_version"] == config.V2_RULE_VERSION == "v2.2"
        assert len(rf["v2_reason"]) <= 4000, "stored whole; the cap is a guard, not a budget"

    def test_evaluate_client_never_raises_and_names_a_failure(self, monkeypatch):
        ads = peers(3)
        real = v2.evaluate

        def boom(a, ctx, now=None):
            if a.id == "p1":
                raise RuntimeError("boom")
            return real(a, ctx, now)
        monkeypatch.setattr(v2, "evaluate", boom)
        out = v2.evaluate_client(ads, CONFIGURED, 30, now=NOW)
        assert set(out) == {"p0", "p1", "p2"}
        assert out["p1"].action is Action.NOT_EVALUATED and out["p1"].reason_code == "engine_error"
        assert "p1" in out["p1"].reason, "the sentence names the ad"

    def test_every_phase2_action_has_an_owner_label_and_colour(self):
        """diagnose_v2.LABEL / OWNER are the one definition; app/meta_live.py and
        app/web/ads_view.py mirror them by hand, and this is what keeps them equal."""
        from app import meta_live
        from app.web import ads_view
        for a, label in v2.LABEL.items():
            assert a in meta_live.ACTION_ORDER, a
            assert meta_live.ACTION_LABEL[a] == label, a
            assert ads_view.ACTIONS[a.value][0] == label, a
            if a in v2.OWNER:
                assert ads_view.ACTIONS[a.value][1] == v2.OWNER[a], a
                assert meta_live.ACTION_OWNER.get(a) == v2.OWNER[a], a



VOLUME_ONLY = Targets(lead_target=40, lead_period_days=30)


def _short():
    """Seven peers with one lead each: the client is short of the 40/30d rate."""
    return [ad(f"p{i}", adset=f"s{i % 3}", leads=1) for i in range(7)]


class TestGateOrder:

    def test_one_lead_at_six_hours_is_too_early_not_working(self):
        ev = run(ad(leads=1, spend=20.0, imp=900, clicks=12, age_h=6.0), others=peers(leads=12))
        assert ev.action is Action.HOLD and ev.reason_code == "too_young" and ev.eligibility != "exempt"

    def test_the_cooldown_outranks_targets_met(self):
        ev = run(ad(leads=15), others=peers(leads=12),
                 changes=[{"change_type": "budget_increased", "detected_at": (NOW - timedelta(hours=5)).isoformat()}])
        assert ev.action is Action.HOLD and ev.reason_code == "change_cooldown"

    def test_exempt_needs_ten_leads_and_says_so_below_them(self):
        few = run(ad(leads=5, spend=100.0), others=peers(leads=12))
        assert few.action is Action.KEEP and few.reason_code == "targets_met_provisional"
        assert few.eligibility == "eligible" and few.confidence == "low" and "provisional" in few.reason
        enough = run(ad(leads=15), others=peers(leads=12))
        assert enough.eligibility == "exempt" and enough.reason_code == "targets_met"

    def test_cpl_met_on_few_leads_is_provisional_too(self):
        ev = run(ad(leads=4, spend=80.0), CPL_ONLY)
        assert ev.action is Action.KEEP and ev.confidence == "low" and "provisional until 10" in ev.reason


class TestVolumeOnlyClient:
    """Bug 3: a lead target with no cost-per-lead target used to make every ad 'Too early
    to judge - Nothing to judge' forever."""

    def test_short_and_underspending_is_under_delivery(self):
        ev = run(ad(leads=12, spend=300.0, budget=100.0, kind="daily", adset="s9"), VOLUME_ONLY, others=_short())
        assert ev.action is Action.UNDER_DELIVERY and ev.route == "volume_only"
        assert "no cost-per-lead target to judge it against" in ev.reason

    def test_volume_met_is_working_with_cpl_not_judged(self):
        ev = run(ad(leads=12, spend=300.0), VOLUME_ONLY, others=peers(leads=12))
        assert ev.action is Action.KEEP and ev.reason_code == "volume_met_no_cpl" and ev.eligibility == "partial"

    def test_budget_bound_without_a_cpl_target_asks_for_the_target(self):
        ev = run(ad(leads=12, spend=300.0, budget=30.0, kind="daily", adset="s9"), VOLUME_ONLY, others=_short())
        assert ev.action is Action.CONFIGURE_TARGETS and ev.reason_code == "budget_bound_no_cpl"


class TestVolumeRouteVerdicts:
    """Review budget and Investigate volume are gone: each condition names its own action."""

    def test_unmeasurable_pacing_is_check_pacing(self):
        ev = run(ad(leads=12, spend=300.0), others=_short())                      # no budget recorded
        assert ev.action is Action.CHECK_PACING and ev.reason_code == "pacing_unmeasured"
        lifetime = run(ad(leads=12, spend=300.0, budget=900.0, kind="lifetime", adset="s9"), others=_short())
        assert lifetime.action is Action.CHECK_PACING and "lifetime" in lifetime.reason

    def test_between_the_bands_is_working_and_the_shortfall_is_the_clients(self):
        ev = run(ad(leads=12, spend=300.0, budget=35.0, kind="daily", adset="s9"), others=_short())
        assert ev.action is Action.KEEP and ev.reason_code == "volume_short_not_budget_bound"
        assert "nothing to change on this one" in ev.reason

    def test_budget_bound_without_headroom_is_working(self):
        ev = run(ad(leads=11, spend=308.0, budget=30.8, kind="daily", adset="s9"), others=_short())
        assert ev.action is Action.KEEP and ev.reason_code == "budget_bound_no_headroom"
        assert ev.action is not Action.REVIEW_BUDGET

    def test_budget_bound_on_few_leads_is_a_pending_scale_candidate(self):
        ev = run(ad(leads=5, spend=100.0, budget=10.0, kind="daily", adset="s9"), others=_short())
        assert ev.action is Action.SCALE_PENDING and any("5 of 10" in b for b in ev.blockers)
        assert "No change today" in ev.reason

    def test_testing_blocks_scale_as_pending_not_review_budget(self):
        ev = run(ad(leads=15, spend=300.0, budget=30.0, kind="daily", adset="s9"), others=_short(),
                 flags=persistent("scale_ready"), testing=True)
        assert ev.action is Action.SCALE_PENDING and any("Testing" in b for b in ev.blockers)


class TestCostSplit:
    """Investigate impression costs was two scopes under one name."""

    def _others_with_prior(self, inflate: bool):
        prior = Metrics(spend=300.0, impressions=30_000, clicks=600, leads=12)
        out = []
        for i in range(7):
            imp = 20_000 if inflate else 30_000
            out.append(ad(f"p{i}", adset=f"s{i % 3}", imp=imp, prior=prior))
        return out

    def test_a_shared_rise_is_the_accounts_not_this_ads(self):
        subject = ad(spend=600, imp=20_000, clicks=600, leads=12, prior=Metrics(spend=300.0, impressions=30_000, clicks=600, leads=12))
        ev = run(subject, others=self._others_with_prior(inflate=True))
        assert ev.action is Action.COST_RISE_SHARED and ev.reason_code == "shared_cost"
        assert "not this ad's doing" in ev.reason
        assert ev.secondary_action != "expensive_impressions"
        cost = next(f for f in ev.findings if f.rule_id == "expensive_impressions")
        assert cost.suppressed_reason == "same fact as the primary"

    def test_only_this_ads_rise_is_a_delivery_matter_not_a_creative_test(self):
        subject = ad(spend=600, imp=20_000, clicks=800, leads=16, prior=Metrics(spend=300.0, impressions=60_000, clicks=1200, leads=24))
        ev = run(subject, others=self._others_with_prior(inflate=False))
        assert ev.action is Action.EXPENSIVE_IMPRESSIONS and ev.reason_code == "own_cost_rise"
        assert ev.action is not Action.TEST_CREATIVE and "not the creative" in ev.reason

    def test_budget_then_cost_has_its_own_name(self):
        subject = ad(spend=600, imp=20_000, clicks=800, leads=16, prior=Metrics(spend=300.0, impressions=60_000, clicks=1200, leads=24))
        ev = run(subject, others=self._others_with_prior(inflate=False),
                 changes=[{"change_type": "budget_increased", "detected_at": (NOW - timedelta(days=5)).isoformat()}])
        assert ev.action is Action.BUDGET_RAISED_COST and ev.reason_code == "budget_then_cost"
        assert ev.action is not Action.CUT, "a budget step-back is the remedy to try first"
        assert ev.secondary_action != "expensive_impressions", "the same high CPM, already explained"


class TestClickSplitEverywhere:
    def test_costly_and_unclicked_splits_on_all_clicks_like_the_cheap_case(self):
        others = peers(clicks_all=900)                                              # 3% all-click
        low = ad(spend=600, imp=20_000, clicks=150, leads=5, clicks_all=300)         # 1.5% all-click
        band = ad(spend=600, imp=20_000, clicks=150, leads=5, clicks_all=600)        # 3% all-click
        a, b = run(low, others=others), run(band, others=others)
        assert a.action is Action.IMPROVE_IMAGE_HEADLINE and b.action is Action.IMPROVE_COPY_OFFER
        for ev in (a, b):
            assert any(f.rule_id == "expensive_impressions" for f in ev.findings), "the cost is still recorded"
            assert "Impressions are also costly" in ev.reason


class TestNoBaseline:
    def test_cheap_clicked_and_unbenchmarked_is_a_watch_not_a_destination_guess(self):
        others = [ad(f"p{i}", adset=f"s{i % 3}", clicks=20) for i in range(7)]      # peers never reach 50 entries
        ev = run(ad(spend=300, imp=120_000, clicks=3_600, leads=3), others=others)
        assert ev.action is Action.WATCH and ev.reason_code == "cheap_clicked_no_baseline"

    def test_expensive_clicked_and_unbenchmarked_goes_to_the_measured_fact(self):
        others = [ad(f"p{i}", adset=f"s{i % 3}", clicks=20) for i in range(7)]
        ev = run(ad(spend=600, imp=20_000, clicks=600, leads=12), others=others)
        assert ev.action is Action.EXPENSIVE_IMPRESSIONS

    def test_no_peers_at_all_is_a_watch_not_economics(self):
        ev = run(ad(spend=600, imp=20_000, clicks=600, leads=12), others=[])
        assert ev.action is Action.WATCH and ev.reason_code == "no_peer_comparison"


class TestExplanation:
    def test_three_blocks_and_a_secondary_checklist(self):
        others = peers(dest="landing_page", lpv=540)
        ev = run(ad(spend=600, imp=20_000, clicks=600, leads=12, dest="landing_page", lpv=300), others=others)
        x = ev.explanation
        assert x and set(x) == {"actions", "measurements", "analysis", "secondary"}
        assert x["actions"] and all(isinstance(a, str) and a for a in x["actions"])
        assert "placement breakdown" in x["actions"][0]
        labels = [m["label"] for m in x["measurements"]]
        for want in ("Spend", "Impressions", "Link clicks", "Leads", "Cost per lead", "CPM", "Link CTR", "All-click CTR",
                     "Conversion", "Landing-page view rate", "Frequency", "Client leads", "Budget utilisation",
                     "Prior window", "Age", "Changes", "Cut requirements", "Scale requirements"):
            assert want in labels, want
        cpm = next(m for m in x["measurements"] if m["label"] == "CPM")
        assert cpm["value"] == "$30.00" and "comparable-peer median $10.00" in cpm["compare"] and cpm["band"] == "high"
        assert "200% above" in cpm["result"]
        assert len(x["analysis"]) >= 3 and x["analysis"][0].endswith(ev.reason)
        assert "Cut was considered and is not eligible" in x["analysis"][1]
        assert x["analysis"][-1].startswith("Not visible to the engine")
        assert x["secondary"]["action"] == "check_arrival" and x["secondary"]["actions"]
        assert ev.row_fields()["v2_explanation"] is x and ev.to_verdict().evidence["explanation"] is x

    def test_nothing_in_the_sentence_is_lost(self):
        ev = run(ad(spend=600, imp=20_000, clicks=600, leads=3))
        assert ev.reason in ev.explanation["analysis"][0]

    def test_measurements_say_why_a_figure_was_not_compared(self):
        ev = run(ad(spend=60, imp=2_000, clicks=48, leads=1))
        conv = next(m for m in ev.explanation["measurements"] if m["label"] == "Conversion")
        assert conv["result"].startswith("not compared: 48 of 50")


class TestOneVerdictPerAction:
    """Every reason code returns exactly one verdict, and none of the retired names is
    ever produced."""

    def _battery(self):
        prior = Metrics(spend=300.0, impressions=30_000, clicks=600, leads=12)
        lp = peers(dest="landing_page", lpv=540)
        return [
            run(ad(spend=600, imp=20_000, clicks=150, leads=5)),
            run(ad(spend=600, imp=20_000, clicks=600, leads=12)),
            run(ad(spend=600, imp=20_000, clicks=600, leads=3)),
            run(ad(spend=60, imp=2_000, clicks=48, leads=1)),
            run(ad(spend=600, imp=120_000, clicks=3_600, leads=12), others=peers(clicks=600, leads=2)),
            run(ad(spend=90, imp=30_000, clicks=300, leads=2, clicks_all=450), others=peers(clicks_all=900)),
            run(ad(spend=90, imp=30_000, clicks=300, leads=2, clicks_all=900), others=peers(clicks_all=900)),
            run(ad(spend=90, imp=30_000, clicks=300, leads=2, clicks_all=None)),
            run(ad(leads=12, spend=300.0, budget=100.0, kind="daily", adset="s9"), others=_short()),
            run(ad(leads=12, spend=300.0), others=_short()),
            run(ad(leads=12, spend=300.0, budget=35.0, kind="daily", adset="s9"), others=_short()),
            run(ad(leads=11, spend=308.0, budget=30.8, kind="daily", adset="s9"), others=_short()),
            run(ad(leads=5, spend=100.0, budget=10.0, kind="daily", adset="s9"), others=_short()),
            run(ad(leads=15, spend=300.0, budget=30.0, kind="daily", adset="s9"), others=_short(), flags=persistent("scale_ready")),
            run(ad(leads=15, spend=300.0, budget=30.0, kind="daily", adset="s9"), BOARD, others=_short()),
            run(ad(leads=15), others=peers(leads=12)),
            run(ad(leads=15), Targets(target_cpl=30.0, target_source="board", lead_target=40, lead_period_days=30),
                others=peers(leads=12)),
            run(replace(ad(spend=0.0, imp=0, clicks=0, leads=0), adset_end_at=NOW - timedelta(days=3))),
            run(ad(spend=900, imp=90_000, clicks=1_800, leads=1), flags=persistent("cpl_missed")),
            run(ad(leads=15, spend=300.0, budget=30.0, kind="daily", adset="s9"), others=_short()
                + [ad(f"w{i}", adset="s9", spend=300.0, leads=3) for i in range(2)], flags=persistent("scale_ready")),
            run(ad(leads=5, spend=100.0), others=peers(leads=12)),
            run(ad(leads=15), CPL_ONLY),
            run(ad(leads=12, spend=300.0), VOLUME_ONLY, others=peers(leads=12)),
            run(ad(spend=600, imp=20_000, clicks=600, leads=12, dest="landing_page", lpv=300), others=lp),
            run(ad(spend=600, imp=20_000, clicks=600, leads=1, dest="landing_page", lpv=300), others=lp),
            run(ad(spend=600, imp=20_000, clicks=600, leads=12, prior=prior),
                others=[ad(f"p{i}", adset=f"s{i % 3}", imp=20_000, prior=prior) for i in range(7)]),
            run(ad(spend=600, imp=20_000, clicks=600, leads=12), others=[]),
            run(ad(spend=300, imp=30_000, clicks=600, leads=0), flags=persistent("cpl_missed")),
            run(ad(spend=0.0, imp=0, clicks=0, leads=0, age_h=6.0)),
            run(ad(spend=0.0, imp=0, clicks=0, leads=0)),
            run(ad(age_h=6.0)),
            run(ad(spend=600, imp=20_000, clicks=150, leads=5), NONE),
            run(ad(spend=50.0, imp=0, clicks=0, leads=0)),
        ]

    def test_each_reason_code_returns_one_verdict(self):
        seen: dict = {}
        for ev in self._battery():
            seen.setdefault(ev.reason_code, set()).add(ev.action)
        many = {code: acts for code, acts in seen.items() if len(acts) > 1}
        assert not many, many
        assert len(seen) >= 20, sorted(seen)

    def test_retired_verdicts_are_never_produced(self):
        from app.engine.models import RETIRED_V2
        for ev in self._battery():
            assert ev.action not in RETIRED_V2, ev.reason_code
            if ev.secondary:
                assert Action(ev.secondary.proposed_action) not in RETIRED_V2
