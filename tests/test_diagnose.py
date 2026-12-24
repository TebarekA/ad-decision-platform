"""Tests for the decision engine."""
from __future__ import annotations

from dataclasses import replace

from app import config
from app.engine.diagnose import diagnose
from app.engine.models import Action, Baseline
from tests.conftest import make_ad


# --------------------------------------------------------------------------- #
# signal gates
# --------------------------------------------------------------------------- #

def test_no_impressions_holds(account, baseline, now):
    ad = make_ad(account, impressions=0, clicks=0, leads=0, spend=0)
    assert diagnose(ad, baseline, now).action is Action.HOLD


def test_under_spend_gate_holds_even_when_metrics_look_terrible(account, baseline, now):
    ad = make_ad(account, spend=96.0, impressions=5_000, clicks=100, leads=0)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.HOLD
    assert "gate" in v.reason.lower()


def test_day_one_ad_holds_despite_bad_cpl(account, baseline, now):
    """Day-one CPL is noise - 'the next day it might be really, really good.'"""
    ad = make_ad(account, age_hours=6, spend=300.0, impressions=30_000, clicks=1_300, leads=1)
    assert diagnose(ad, baseline, now).action is Action.HOLD


def test_day_one_ad_is_still_judged_when_catastrophic(account, baseline, now):
    ad = make_ad(account, age_hours=6, spend=600.0, impressions=20_000, clicks=200, leads=1)
    assert diagnose(ad, baseline, now).action is not Action.HOLD


# --------------------------------------------------------------------------- #
# the quadrant
# --------------------------------------------------------------------------- #

def test_low_cpm_high_ctr_without_a_target_is_kept(account, baseline, now):
    """Cheap to serve and people click. With no CPL target loaded, the verdict is
    KEEP - the engine has nothing to judge "good enough to scale" against."""
    untargeted = replace(account, target_cpl=None)
    ad = make_ad(untargeted, spend=500.0, impressions=62_500, clicks=3_125, leads=62)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.KEEP


def test_strong_performer_under_target_is_a_scale_candidate(account, baseline, now):
    ad = make_ad(account, spend=500.0, impressions=62_500, clicks=3_125, leads=62)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.SCALE
    assert v.evidence["target_cpl"] == 60.0


def test_high_cpm_low_ctr_is_cut(account, baseline, now):
    ad = make_ad(account, spend=824.0, impressions=44_000, clicks=1_276, leads=6)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.CUT
    assert v.is_destructive


def test_high_cpm_high_ctr_is_never_a_cut(account, baseline, now):
    """Expensive to show but people click. Whatever the diagnosis, it is not a cut.

    Which of the three this resolves to depends on frequency and opt-in - see the
    class below. What must hold for all of them is that a working creative on an
    expensive audience never gets killed.
    """
    ad = make_ad(account, spend=500.0, impressions=25_000, clicks=1_500, leads=30)
    v = diagnose(ad, baseline, now)
    assert v.action in (Action.FIX_TARGETING, Action.BROADEN_AUDIENCE)
    assert not v.is_destructive


class TestExpensiveButWorking:
    """The CPM-high / CTR-high cell used to give one answer to three questions."""

    def _ad(self, account, *, freq, leads):
        return make_ad(account, spend=1_200.0, impressions=25_000, clicks=1_500,
                       leads=leads, frequency=freq)

    def test_exhausted_audience_says_broaden(self, account, baseline, now):
        v = diagnose(self._ad(account, freq=3.4, leads=120), baseline, now)
        assert v.action is Action.BROADEN_AUDIENCE
        assert "3.4 times" in v.reason
        assert "too small for the budget" in v.reason

    def test_expensive_audience_says_fix_targeting(self, account, baseline, now):
        v = diagnose(self._ad(account, freq=1.2, leads=120), baseline, now)
        assert v.action is Action.FIX_TARGETING
        assert "not a creative problem" in v.reason
        assert "price of this audience" in v.reason

    def test_saturation_never_fires_without_a_frequency(self, account, baseline, now):
        """A missing frequency must not be read as a low one, nor as a high one."""
        ad = make_ad(account, spend=1_200.0, impressions=25_000, clicks=1_500,
                     leads=120, frequency=None)
        v = diagnose(ad, baseline, now)
        assert v.action is not Action.BROADEN_AUDIENCE

    def test_none_of_these_are_destructive(self, account, baseline, now):
        for freq, leads in ((3.4, 120), (1.2, 120), (1.2, 5)):
            v = diagnose(self._ad(account, freq=freq, leads=leads), baseline, now)
            assert not v.is_destructive


def test_low_cpm_low_ctr_is_a_content_verdict(account, baseline, now):
    """'Facebook thought people liked the ad, but they're not taking any action.'
    With no all-clicks median on the fixture baseline, the first thing to change is
    what stops the scroll."""
    ad = make_ad(account, spend=500.0, impressions=71_000, clicks=1_400, leads=3)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.IMPROVE_IMAGE_HEADLINE
    assert v.secondary is None, "a content verdict failed the click rung; no funnel verdict rides on it"


class TestTheTwoClickRungs:

    def _base(self, ctr_all_median):
        return Baseline(account_id="act_1", cpm_median=10.0, ctr_median=0.04,
                        opt_in_median=0.02, days_history=30, ctr_all_median=ctr_all_median)

    def test_nobody_stopped_scrolling_is_image_and_headline(self, account, now):
        ad = make_ad(account, spend=500.0, impressions=71_000, clicks=1_400, clicks_all=2_130, leads=3)
        v = diagnose(ad, self._base(0.06), now)
        assert v.action is Action.IMPROVE_IMAGE_HEADLINE
        assert "CTR (all) is 3.00% against this account's median 6.00%" in v.reason
        assert "image or the headline" in v.reason

    def test_they_stopped_and_read_it_is_copy_and_offer(self, account, now):
        # same ad, all-clicks 6.5% against a 6% median (inside the band): they stopped
        ad = make_ad(account, spend=500.0, impressions=71_000, clicks=1_400, clicks_all=4_615, leads=3)
        v = diagnose(ad, self._base(0.06), now)
        assert v.action is Action.IMPROVE_COPY_OFFER
        assert "copy or the offer" in v.reason
        assert v.evidence["ctr_all_ratio"] == 1.08

    def test_a_high_all_clicks_rate_is_copy_and_offer_too(self, account, now):
        ad = make_ad(account, spend=500.0, impressions=71_000, clicks=1_400, clicks_all=6_000, leads=3)
        assert diagnose(ad, self._base(0.06), now).action is Action.IMPROVE_COPY_OFFER

    def test_no_all_clicks_median_defaults_to_image_and_headline_and_says_so(self, account, now):
        ad = make_ad(account, spend=500.0, impressions=71_000, clicks=1_400, clicks_all=4_615, leads=3)
        v = diagnose(ad, self._base(None), now)
        assert v.action is Action.IMPROVE_IMAGE_HEADLINE
        assert "No all-clicks click-through to compare" in v.reason

    def test_a_cut_is_a_cut_whatever_the_all_clicks_rate(self, account, now):
        ad = make_ad(account, spend=824.0, impressions=50_000, clicks=570, clicks_all=4_000, leads=6)
        assert diagnose(ad, self._base(0.06), now).action is Action.CUT

    def test_rewrite_is_never_emitted(self, account, now):
        for ca in (None, 1_000, 4_615, 6_000):
            ad = make_ad(account, spend=500.0, impressions=71_000, clicks=1_400, clicks_all=ca, leads=3)
            assert diagnose(ad, self._base(0.06), now).action is not Action.REWRITE


def test_metrics_inside_the_margin_band_only_watch(account, baseline, now):
    """Real signal, not separated enough to act. Must never cut."""
    ad = make_ad(account, spend=500.0, impressions=50_000, clicks=2_000, leads=40)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.WATCH


def test_cheap_clicks_and_normal_opt_in_cannot_produce_a_bad_cpl(account, baseline, now):
    """Guards a property of the model, not a branch.

    Low CPM and high CTR together mean cheap clicks; at a normal opt-in rate that
    arithmetically means a low CPL. So an ad in the winner quadrant with a BAD cost
    per lead must have a broken opt-in rate - and that is a landing-page problem,
    never a reason to cut the ad. This is why target_cpl is the only thing separating
    KEEP from SCALE.
    """
    ad = make_ad(account, spend=500.0, impressions=62_500, clicks=3_125, leads=8)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.KEEP, "the ad is kept - the conversion problem rides beside it"
    assert v.secondary is not None and v.secondary.action is Action.IMPROVE_LANDING_PAGE
    assert not v.is_destructive


# --------------------------------------------------------------------------- #
# overrides
# --------------------------------------------------------------------------- #

def test_recently_edited_ad_holds(account, baseline, now):
    ad = make_ad(account, spend=824.0, impressions=44_000, clicks=1_276, leads=6,
                 edited_hours_ago=6)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.HOLD
    assert "re-learning" in v.reason


def test_fatigued_winner_asks_for_new_creative_not_a_cut(account, baseline, now):
    """Rising frequency on a previously-good ad is fatigue, not failure."""
    ad = make_ad(account, spend=1_980.0, impressions=44_000, clicks=1_276, leads=45,
                 frequency=3.6, was_performing=True)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.NEW_CREATIVE
    assert not v.is_destructive


def test_never_performing_ad_with_high_frequency_is_not_treated_as_fatigue(account, baseline, now):
    """Fatigue only applies to something that once worked. This one never did."""
    ad = make_ad(account, spend=824.0, impressions=44_000, clicks=1_276, leads=6,
                 frequency=3.6, was_performing=False)
    assert diagnose(ad, baseline, now).action is Action.CUT


def test_negative_comments_on_a_former_winner_block_the_cut(account, baseline, now):
    """'If an ad performing well gets bad comments, sometimes it will just stop.'"""
    assert 1.4 < config.FATIGUE_FREQUENCY, (
        "fixture frequency must stay under the fatigue gate for this test to mean "
        "anything - lower the fixture, do not delete the assertion")
    ad = make_ad(account, spend=1_140.0, impressions=44_000, clicks=1_276, leads=11,
                 frequency=1.4, negative_comments=4, was_performing=True)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.CHECK_COMMENTS
    assert v.evidence["negative_comments"] == 4


def test_good_ctr_with_poor_opt_in_keeps_the_ad_and_flags_the_destination(account, baseline, now):
    """The ad did its job; the page lost them. Not a content problem - and not a
    primary verdict either: the ad is kept and the destination is judged beside it."""
    ad = make_ad(account, spend=412.0, impressions=50_000, clicks=3_100, leads=3)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.KEEP
    assert v.secondary.action is Action.IMPROVE_LANDING_PAGE
    assert "the landing page or form is not" in v.secondary.reason
    assert not v.is_destructive


class TestTheFunnelStage:

    def test_a_cut_never_carries_a_funnel_verdict(self, account, baseline, now):
        # high CPM, low link CTR, slow landing page, poor opt-in: all of it, and it is a cut
        ad = make_ad(account, spend=824.0, impressions=44_000, clicks=1_276, leads=1,
                     landing_page_views=100, destination="landing_page")
        v = diagnose(ad, baseline, now)
        assert v.action is Action.CUT and v.secondary is None

    def test_an_in_band_click_never_carries_one(self, account, baseline, now):
        ad = make_ad(account, spend=500.0, impressions=50_000, clicks=2_100, leads=2)
        v = diagnose(ad, baseline, now)
        assert v.action is Action.WATCH and v.secondary is None

    def test_a_cheap_well_clicked_ad_with_a_slow_page_reads_working_plus_page_speed(self, account, baseline, now):
        untargeted = replace(account, target_cpl=None)
        ad = make_ad(untargeted, spend=500.0, impressions=62_500, clicks=3_125, leads=62,
                     landing_page_views=1_500, destination="landing_page")
        v = diagnose(ad, baseline, now)
        assert v.action is Action.KEEP
        assert v.secondary.action is Action.IMPROVE_PAGE_SPEED
        assert "1,500 of 3,125 link clicks became a landing page view (48%" in v.secondary.reason
        assert v.secondary.confidence == v.confidence

    def test_an_expensive_well_clicked_ad_is_kept_too_and_gets_the_same_check(self, account, baseline, now):
        ad = make_ad(account, spend=1_000.0, impressions=50_000, clicks=3_000, leads=20)
        v = diagnose(ad, baseline, now)
        assert v.action is Action.FIX_TARGETING, v.reason
        assert v.secondary.action is Action.IMPROVE_LANDING_PAGE
        assert "conversion is judged beside this verdict" in v.reason

    def test_a_watch_on_an_in_band_cpm_still_carries_the_destination(self, account, baseline, now):
        ad = make_ad(account, spend=500.0, impressions=50_000, clicks=3_000, leads=15)
        v = diagnose(ad, baseline, now)
        assert v.action is Action.WATCH
        assert v.secondary.action is Action.IMPROVE_LANDING_PAGE

    def test_page_speed_fires_first_and_alone(self, account, baseline, now):
        # slow page AND poor opt-in: one secondary, page speed
        ad = make_ad(account, spend=500.0, impressions=62_500, clicks=3_125, leads=8,
                     landing_page_views=1_500, destination="landing_page")
        v = diagnose(ad, baseline, now)
        assert v.secondary.action is Action.IMPROVE_PAGE_SPEED

    def test_a_healthy_funnel_carries_nothing(self, account, baseline, now):
        ad = make_ad(account, spend=500.0, impressions=62_500, clicks=3_125, leads=62,
                     landing_page_views=3_000, destination="landing_page")
        v = diagnose(ad, baseline, now)
        assert v.action is Action.SCALE and v.secondary is None

    def test_soften_is_never_emitted(self, account, baseline, now):
        for leads in (2, 5, 30, 120):
            ad = make_ad(account, spend=1_200.0, impressions=25_000, clicks=1_500, leads=leads, frequency=1.2)
            assert diagnose(ad, baseline, now).action is not Action.SOFTEN

    def test_the_legacy_names_are_never_emitted(self, account, baseline, now):
        legacy = {Action.SOFTEN, Action.REWRITE, Action.LANDING_PAGE, Action.FIX_PAGE_SPEED}
        for spend, clicks, leads, lpv, dest in ((500.0, 3_125, 8, 1_500, "landing_page"), (824.0, 1_276, 1, None, None),
                                                 (500.0, 1_400, 3, None, None), (1_000.0, 3_000, 30, None, "lead_form")):
            v = diagnose(make_ad(account, spend=spend, impressions=50_000, clicks=clicks, leads=leads,
                                 landing_page_views=lpv, destination=dest), baseline, now)
            assert v.action not in legacy
            assert v.secondary is None or v.secondary.action not in legacy


# --------------------------------------------------------------------------- #
# spend softening + the standing bias
# --------------------------------------------------------------------------- #

def test_cut_below_the_decide_gate_is_softened_to_watch(account, baseline, now):
    ad = make_ad(account, spend=164.0, impressions=9_000, clicks=60, leads=1)
    v = diagnose(ad, baseline, now)
    assert v.action is Action.WATCH
    assert v.evidence.get("softened_from") == Action.CUT.value


def test_same_ad_above_the_decide_gate_is_cut(account, baseline, now):
    ad = make_ad(account, spend=400.0, impressions=22_000, clicks=150, leads=2)
    assert diagnose(ad, baseline, now).action is Action.CUT


def test_a_missing_baseline_never_produces_a_cut(account, now):
    """Cold account with no comparison available must not kill anything."""
    empty = Baseline(account_id="act_1", cpm_median=None, ctr_median=None,
                     opt_in_median=None, days_history=0, is_fallback=False)
    ad = make_ad(account, spend=5_000.0, impressions=10_000, clicks=20, leads=0)
    v = diagnose(ad, empty, now)
    assert not v.is_destructive
    assert v.confidence == "low"


def test_fallback_baseline_marks_recommendations_low_confidence(account, now):
    fallback = Baseline(account_id="act_1", cpm_median=10.0, ctr_median=0.04,
                        opt_in_median=0.02, days_history=3, is_fallback=True)
    ad = make_ad(account, spend=824.0, impressions=44_000, clicks=1_276, leads=6)
    v = diagnose(ad, fallback, now)
    assert v.confidence == "low"


def test_every_verdict_carries_a_reason(account, baseline, now):
    """A recommendation an ads manager cannot audit is one they will not trust."""
    cases = [
        make_ad(account, impressions=0, clicks=0, leads=0, spend=0),
        make_ad(account, spend=96.0),
        make_ad(account, spend=824.0, impressions=44_000, clicks=1_276, leads=6),
        make_ad(account, spend=500.0, impressions=62_500, clicks=3_125, leads=20),
    ]
    for ad in cases:
        v = diagnose(ad, baseline, now)
        assert v.reason.strip()
        assert isinstance(v.evidence, dict)



def test_spend_gates_match_the_transcript():
    assert config.SPEND_HOLD_USD == 100.0
    assert config.SPEND_DECIDE_USD == 200.0


def test_fatigue_frequency_reflects_a_couple_times_not_three():
    """At 3.0 only 3.9% of 543 live ads could ever reach the fatigue branch, so a
    fatigued ad fell through to the quadrant and read as a bad ad - the wrong
    instruction to the content team, and a false cut.
    """
    assert config.FATIGUE_FREQUENCY <= 2.0, (
        "'a couple times' is 2, not 3 - see the provenance note in config.py")


# --------------------------------------------------------------------------- #
# the reason has to be readable by someone who did not write the engine
# --------------------------------------------------------------------------- #
class TestReasonsAreUnambiguous:

    def _diag(self, spend, impressions, clicks, leads=3):
        from datetime import datetime, timedelta, timezone
        from app.engine.diagnose import diagnose
        from app.engine.models import Account, Ad, Baseline, Metrics
        now = datetime.now(timezone.utc)
        ad = Ad(id="a", name="n",
                account=Account(id="1", client_name="c", platform="meta", target_cpl=60.0),
                metrics=Metrics(spend=spend, impressions=impressions,
                                clicks=clicks, leads=leads),
                created_at=now - timedelta(days=20), frequency=1.3)
        base = Baseline(account_id="1", cpm_median=38.0, ctr_median=0.0081,
                        opt_in_median=0.09, days_history=30)
        return diagnose(ad, base, now)

    def test_a_cut_states_the_actual_click_rate(self):
        v = self._diag(1200.0, 22_500, 137)
        assert v.action.value == "cut"
        assert "CTR is 0.61% against this account's median 0.81%" in v.reason

    def test_it_no_longer_claims_nobody_clicks(self):
        """137 people clicked. "Nobody" is not a defensible word for that, and an
        ads manager who spots one wrong claim stops trusting the rest."""
        v = self._diag(1200.0, 22_500, 137)
        assert "nobody" not in v.reason.lower()

    def test_the_difference_is_said_as_a_share_of_the_median(self):
        v = self._diag(1200.0, 22_500, 137)
        assert v.reason.startswith("CPM is $53.33 against this account's median $38.00 (higher by 40%), and "
                                   "CTR is 0.61% against this account's median 0.81% (lower by 25%). Costs more to show")
        assert "(140%)" not in v.reason and "(75%)" not in v.reason

    def test_the_comparison_helper_handles_the_edges(self):
        from app.engine.diagnose import _vs
        assert _vs("CPM", 41.67, 30.68, "money") == "CPM is $41.67 against this account's median $30.68 (higher by 36%)"
        assert _vs("CTR", 0.0047, 0.0072, "rate2") == "CTR is 0.47% against this account's median 0.72% (lower by 35%)"
        assert _vs("opt-in", 0.04, 0.027, "rate1") == "opt-in is 4.0% against this account's median 2.7% (higher by 48%)"
        assert _vs("CPM", 30.0, 30.0, "money").endswith("(level with it)")
        assert _vs("CPM", 30.001, 30.0, "money").endswith("$30.00 (level with it)"), "prints the same, is the same"
        assert _vs("CPM", 30.15, 30.0, "money").endswith("$30.00 (higher by under 1%)"), "prints apart, says so"
        assert _vs("CTR", 0.010049, 0.010051, "rate2") == "CTR is 1.00% against this account's median 1.01% (lower by under 1%)"
        assert _vs("CPM", 30.0, 0.0, "money") == "CPM is $30.00 with no account median to compare against"

    def test_a_rewrite_names_both_sides_in_real_units(self):
        v = self._diag(400.0, 20_000, 105)
        assert v.action.value == "improve_image_headline"
        assert "CPM is $20.00" in v.reason
        assert "CPM is $20.00 against this account's median $38.00 (lower by 47%), but CTR is" in v.reason

    def test_expensive_but_working_states_both_real_rates(self):
        """Whichever of the three fires, the reason quotes the ad's own numbers.

        "High CPM, high CTR" cannot be checked against the ad it describes.
        """
        v = self._diag(1400.0, 30_000, 380, leads=40)
        assert v.action.value in ("fix_targeting", "broaden_audience")
        assert "CTR is 1.27% against this account's median 0.81% (higher by 56%)" in v.reason
        assert "CPM is $46.67 against this account's median $38.00 (higher by 23%)" in v.reason

    def test_keep_and_scale_state_their_numbers_too(self):
        """"Low CPM, high CTR" cannot be checked against the ad it describes."""
        v = self._diag(900.0, 30_000, 380, leads=40)
        assert v.action.value in ("scale", "keep")
        assert "CPM is $30.00 against this account's median $38.00 (lower by 21%)" in v.reason
        assert "CTR is 1.27% against this account's median 0.81% (higher by 56%)" in v.reason
        assert "Low CPM, high CTR" not in v.reason

    def test_the_landing_page_reason_separates_clicking_from_converting(self):
        """Two different populations - viewers who click, and clickers who convert.
        Saying "opt-in 3.2%" without that leaves the reader guessing which."""
        v = self._diag(500.0, 15_000, 180, leads=2)
        assert v.action.value == "watch", "CPM $33 sits inside the band; the ad is kept"
        assert v.secondary.action.value == "improve_landing_page"
        assert "CTR is 1.20% against this account's median 0.81% (higher by 48%) - but opt-in is 1.1% against this account's median 9.0% (lower by 88%)" in v.secondary.reason

    def test_watch_names_the_metric_that_sits_inside_the_band(self):
        v = self._diag(1500.0, 30_000, 250, leads=20)
        assert v.action.value == "watch"
        assert v.reason == ("CPM is $50.00 against this account's median $38.00 (higher by 32%) and "
                            "CTR is 0.83% against this account's median 0.81% (higher by 3%) - CTR is inside the "
                            "15% band, so not separated enough to act on.")
        both = self._diag(1100.0, 30_000, 250, leads=20)   # cpm -4%, ctr +3%
        assert both.action.value == "watch" and "- both are inside the 15% band" in both.reason

    def test_fix_targeting_states_the_opt_in_comparison_either_way(self):
        poor = self._diag(1400.0, 30_000, 380, leads=2)     # high cpm, high ctr, 0.5% opt-in
        assert poor.action.value == "fix_targeting"
        assert ", and opt-in is 0.5% against this account's median 9.0% (lower by 94%). People click it, so the creative is not the problem" in poor.reason
        assert poor.secondary.action.value == "improve_landing_page"
        fix = self._diag(1400.0, 30_000, 380, leads=40)     # same ad, converting
        assert fix.action.value == "fix_targeting"
        assert ", and opt-in is 10.5% against this account's median 9.0% (higher by 17%). People click it and convert normally" in fix.reason
        assert fix.secondary is None

    def test_keep_and_scale_read_the_same_median_as_every_other_branch(self):
        from datetime import datetime, timedelta, timezone
        from app.engine.diagnose import diagnose
        from app.engine.models import Account, Ad, Baseline, Metrics
        now = datetime.now(timezone.utc)
        ad = Ad(id="a", name="n", account=Account(id="1", client_name="c", platform="meta", target_cpl=60.0),
                metrics=Metrics(spend=500.0, impressions=100_000, clicks=420, leads=20),
                created_at=now - timedelta(days=20), frequency=1.3)
        base = Baseline(account_id="1", cpm_median=38.0, ctr_median=0.00365, opt_in_median=0.09, days_history=30)
        v = diagnose(ad, base, now)
        assert v.action.value == "scale"
        assert "CTR is 0.42% against this account's median 0.36% (higher by 15%)" in v.reason
        assert "(higher by 14%)" not in v.reason and "0.37%" not in v.reason

    def test_every_quadrant_reason_carries_a_real_unit(self):
        """A reason made only of ratios cannot be checked against the ad."""
        for args in [(1200.0, 22_500, 137), (400.0, 20_000, 105),
                     (900.0, 30_000, 380), (600.0, 16_000, 130)]:
            r = self._diag(*args).reason
            assert ("CPM is $" in r) or ("CTR is " in r), r


class TestPageSpeedNeverFiresWithoutAPage:

    def _ad(self, account, destination):
        return make_ad(account, spend=600.0, impressions=40_000, clicks=2_500, leads=60,
                       landing_page_views=1, destination=destination)

    def _secondary(self, v):
        return v.secondary.action if v.secondary else None

    def test_a_lead_form_ad_with_a_stray_page_view_is_not_a_page_speed_problem(
            self, account, baseline, now):
        v = diagnose(self._ad(account, "lead_form"), baseline, now)
        assert self._secondary(v) is not Action.IMPROVE_PAGE_SPEED

    def test_a_real_landing_page_ad_with_the_same_numbers_is(self, account, baseline, now):
        v = diagnose(self._ad(account, "landing_page"), baseline, now)
        assert v.action is Action.FIX_TARGETING, "CPM $15 against $10 - kept, expensive"
        assert self._secondary(v) is Action.IMPROVE_PAGE_SPEED

    def test_an_ad_of_unknown_destination_is_given_the_benefit_of_the_doubt(
            self, account, baseline, now):
        v = diagnose(self._ad(account, None), baseline, now)
        assert self._secondary(v) is not Action.IMPROVE_PAGE_SPEED
