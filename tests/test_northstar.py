"""Tests for the cross-account tier.

Each asserts a property the design depends on, not that a function ran. Where a rule
came from a measurement on the live book, the test names the number.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app import config
from app.engine import classify, northstar
from app.engine.models import Account, Ad, Metrics
from tests.conftest import NOW


def mk(i, *, cpm_spend=500.0, impressions=100_000, clicks=1_500, leads=30,
       vertical="hvac", climate="cold", account=None, season="cooling",
       objective_family="lead", destination="lead_form", age_hours=240.0):
    acct = account or Account(id=f"acct{i}", client_name=f"Client {i}", platform="meta",
                              vertical=vertical, climate=climate, market_size="mid")
    return Ad(
        id=f"ad{i}", name=f"Ad {i}", account=acct,
        metrics=Metrics(spend=cpm_spend, impressions=impressions, clicks=clicks,
                        leads=leads, clicks_all=clicks * 2, reach=impressions // 2),
        created_at=NOW - timedelta(hours=age_hours),
        objective_family=objective_family, destination=destination, season=season,
        spend_band="mid", audience_type="open_demo",
    )


def population(n=40, **kw):
    return [mk(i, clicks=1_000 + i * 25, **kw) for i in range(n)]


class TestBuckets:
    def test_a_full_bucket_needs_no_widening(self):
        pop = population()
        ns = northstar.build_north_star(mk(99), pop, 7)
        assert ns.is_usable and ns.relaxation == 0
        assert ns.n >= config.NS_MIN_BUCKET

    def test_a_thin_book_gets_no_north_star_rather_than_a_global_median(self):
        """The whole baseline design exists to avoid a global constant.

        Falling back to a book-wide median under a different name would flag half the
        book on day one, which is the thing the account median was built to prevent.
        """
        ns = northstar.build_north_star(mk(99), population(5), 7)
        assert not ns.is_usable
        assert ns.n == 0
        assert "no comparable group" in ns.describe()

    def test_a_different_objective_never_enters_the_bucket(self):
        """An engagement CPM and a lead-form CPM are different products.

        Inside one account the per-account median absorbs the mix; a cross-account
        benchmark has nothing absorbing it, which is the entire reason objective is a
        hard filter.
        """
        subject = mk(99, objective_family="lead")
        others = population(40, objective_family="engagement")
        assert not northstar.build_north_star(subject, others, 7).is_usable

    def test_widening_drops_the_least_load_bearing_dimension_first(self):
        pop = population(40, climate="hot_dry")     # subject is cold, so level 0 is empty
        ns = northstar.build_north_star(mk(99, climate="cold"), pop, 7)
        assert ns.is_usable
        assert ns.relaxation > 0
        assert "climate" not in " ".join(ns.filters)

    def test_objective_and_destination_survive_every_widening(self):
        for relax in range(0, len(northstar.RELAXATION_ORDER) + 1):
            active = northstar._active_dimensions(relax)
            assert "objective_family" in active
            assert "destination" in active
            assert "platform" in active

    def test_provenance_is_carried_not_implied(self):
        """A bucket of 31 at level 4 and one of 400 at level 0 must not look alike."""
        ns = northstar.build_north_star(mk(99), population(), 7)
        assert ns.n > 0
        assert str(ns.n) in ns.describe()

    def test_a_dimension_the_subject_lacks_does_not_restrict_it(self):
        """An ad with no vertical must not be confined to other unclassified ads.

        That would build a bucket out of our own ignorance and then present its median
        as a fact about the market.
        """
        subject = mk(99)
        subject = Ad(**{**subject.__dict__,
                        "account": Account(id="x", client_name="X", platform="meta",
                                           vertical=None, climate="cold",
                                           market_size="mid")})
        ns = northstar.build_north_star(subject, population(), 7)
        assert ns.is_usable


class TestExemplars:
    def test_they_are_ranked_by_gap_not_by_raw_value(self):
        """The ten with the most to teach, not the ten that sort first."""
        pop = population()
        ex = northstar.find_exemplars(mk(99, clicks=400), pop, "ctr", 7)
        gaps = [e.gap for e in ex]
        assert gaps == sorted(gaps, reverse=True)
        assert len(ex) <= config.NS_TOP_N

    def test_an_ad_from_the_same_account_is_never_an_exemplar(self):
        shared = Account(id="same", client_name="Same", platform="meta",
                         vertical="hvac", climate="cold", market_size="mid")
        pop = [mk(i, account=shared, clicks=3_000) for i in range(40)]
        assert northstar.find_exemplars(mk(99, account=shared), pop, "ctr", 7) == []

    def test_a_weak_ad_in_a_cheap_market_is_rejected(self):
        """The load-bearing gate. Without it we recommend copying an ad that is not
        actually good - it merely sits in a cheaper auction than the subject."""
        strong = Account(id="strong", client_name="Strong", platform="meta",
                         vertical="hvac", climate="cold", market_size="mid")
        # Every ad in this account is far better than the one candidate we offer, so
        # the candidate is below its OWN median even though it beats the subject.
        pop = [mk(i, account=strong, clicks=5_000) for i in range(40)]
        weak = mk(500, account=strong, clicks=900)
        pop.append(weak)
        ex = northstar.find_exemplars(mk(99, clicks=800), pop, "ctr", 7)
        assert weak.id not in {e.ad_id for e in ex}

    def test_an_unjudged_ad_is_never_held_up_as_an_example(self):
        from app.engine.models import Action
        pop = population()
        held = {a.id: Action.HOLD for a in pop}
        assert northstar.find_exemplars(mk(99, clicks=400), pop, "ctr", 7,
                                        verdicts=held) == []

    def test_an_ad_under_the_decide_gate_is_not_real_enough(self):
        pop = population(40, cpm_spend=config.SPEND_DECIDE_USD - 1)
        assert northstar.find_exemplars(mk(99, clicks=400), pop, "ctr", 7) == []

    def test_cost_metrics_treat_lower_as_better(self):
        """CPM and CPL are costs: a SMALLER number beats a larger one.

        Spend stays above the decide gate on both sides - a cheap CPM is reached with
        more impressions, not less money, or gate 4 rejects the whole population and
        the test passes for the wrong reason.
        """
        cheap = population(40, cpm_spend=400.0, impressions=1_000_000)   # CPM ~0.40
        ex = northstar.find_exemplars(
            mk(99, cpm_spend=5_000.0, impressions=100_000), cheap, "cpm", 7)  # CPM 50
        assert ex, "a cheaper CPM must count as beating an expensive one"
        assert all(e.value < e.subject_value for e in ex)
        assert all(e.gap > 0 for e in ex), "the gap is positive for a genuine beat"

    def test_sets_are_per_metric_and_not_interchangeable(self):
        """The ads that beat you on CPM are usually not the ads that beat you on
        opt-in, and one list would attach a CPM winner's copy to a conversion
        problem."""
        pop = population()
        by = northstar.exemplars_by_metric(mk(99, clicks=400, leads=1), pop, 7)
        assert set(by) == {"cpm", "ctr", "opt_in"}


class TestClassifiers:
    def test_an_unknown_objective_gets_no_family_rather_than_a_guess(self):
        assert classify.objective_family("SOME_NEW_ODAX_NAME") is None

    def test_the_optimization_goal_wins_over_the_objective(self):
        assert classify.objective_family("MESSAGES", "LEAD_GENERATION") == "lead"

    def test_a_lead_form_is_detected_before_any_link(self):
        assert classify.destination_type(lead_gen_form_id="123",
                                         link_url="https://example.com") == "lead_form"

    def test_an_ambiguous_vertical_is_left_unclassified(self):
        assert classify.vertical_from_text("Generic Services LLC") is None

    def test_season_separates_no_copy_from_copy_that_names_no_season(self):
        assert classify.season_from_text(None) is None
        assert classify.season_from_text("we fix things") == "year_round"


class TestTheTierCannotBecomeAGlobalMedian:

    def test_a_subject_with_no_hard_dimensions_gets_no_bucket(self):
        bare = mk(99, objective_family=None, destination=None)
        ns = northstar.build_north_star(bare, population(60), 7)
        assert not ns.is_usable
        assert ns.n == 0

    def test_a_subject_with_only_a_destination_is_still_bucketed(self):
        """The guard is narrow: it fires only when BOTH are missing."""
        partial = mk(99, objective_family=None, destination="lead_form")
        assert northstar.build_north_star(partial, population(60), 7).is_usable

    def test_the_stored_row_carries_every_field_the_tier_reads(self):
        """If _current_ad_rows and annotate_north_star disagree on a key, the tier
        silently loses a dimension. This pins the contract between the two."""
        from types import SimpleNamespace
        from app import refresh
        from app.engine.models import Action, Verdict
        ad = mk(1, season="heating")
        ad = Ad(**{**ad.__dict__, "creative_id": "c1", "lead_gen_form_id": "f1",
                   "offer": "financing", "is_dynamic": True})
        av = SimpleNamespace(ad=ad, verdict=Verdict(Action.KEEP, "ok"), owner=None, rank=8)
        live = SimpleNamespace(ads=[av], account_id="acct1")
        row = SimpleNamespace(client="Client 1", ads_manager=None)
        out = refresh._current_ad_rows(row, live, 7, "run1")[0]
        for key in ("clicks_all", "reach", "landing_page_views", "objective_family",
                    "destination", "season", "offer", "spend_band", "audience_type",
                    "vertical", "region", "climate", "market_size",
                    "creative_id", "lead_gen_form_id", "is_dynamic"):
            assert key in out, f"stored row is missing {key}"
        assert out["objective_family"] == "lead"
        assert out["destination"] == "lead_form"
        assert out["season"] == "heating"
        assert out["vertical"] == "hvac"
        assert out["lead_gen_form_id"] == "f1"
        assert out["is_dynamic"] is True


class TestTheTopQuarter:

    def test_a_rate_takes_the_75th_percentile(self):
        from app.engine import northstar
        assert northstar.top_quarter([0.01, 0.02, 0.03, 0.04, 0.05], "ctr") == 0.04

    def test_a_cost_takes_the_25th_percentile_the_cheaper_quarter(self):
        from app.engine import northstar
        assert northstar.top_quarter([10.0, 20.0, 30.0, 40.0, 50.0], "cpm") == 20.0
        assert northstar.top_quarter([100.0, 40.0, 60.0, 80.0, 20.0], "cpl") == 40.0

    def test_between_ranks_it_interpolates_and_one_value_is_itself(self):
        from app.engine import northstar
        assert northstar.top_quarter([0.01, 0.02, 0.03, 0.04], "opt_in") == 0.0325
        assert northstar.top_quarter([7.0], "cpm") == 7.0 and northstar.top_quarter([], "cpm") is None

    def test_the_share_is_a_dial(self, monkeypatch):
        from app import config
        from app.engine import northstar
        monkeypatch.setattr(config, "NS_TOP_SHARE", 0.5)
        assert northstar.top_quarter([1.0, 2.0, 3.0], "ctr") == 2.0, "0.5 is the old median"

    def test_the_bucket_figures_are_top_quarters_and_the_note_says_so(self):
        from datetime import timedelta
        from app.engine import northstar
        from app.engine.models import Account, Ad, Metrics, utcnow
        now = utcnow()
        acct = Account(id="a", client_name="A", platform="meta", vertical="hvac")
        def ad(i, clicks, cpm_impr):
            return Ad(id=f"x{i}", name=f"x{i}", account=Account(id=f"acct{i}", client_name=f"C{i}", platform="meta", vertical="hvac"),
                      metrics=Metrics(spend=100.0, impressions=cpm_impr, clicks=clicks, leads=2),
                      created_at=now - timedelta(days=5), objective_family="lead", destination="lead_form")
        subject = ad(0, 10, 10_000)
        pop = [subject] + [ad(i, i * i, 1_000 * i) for i in range(1, 41)]   # cpm 100/i, ctr i/1000: both vary
        ns = northstar.build_north_star(subject, pop, 7)
        assert ns.is_usable and ns.n == 40
        cpms = sorted(a.metrics.cpm for a in pop[1:])
        ctrs = sorted(a.metrics.ctr for a in pop[1:])
        assert ns.cpm == northstar.top_quarter(cpms, "cpm") and ns.cpm < sorted(cpms)[len(cpms) // 2]
        assert ns.ctr == northstar.top_quarter(ctrs, "ctr") and ns.ctr > sorted(ctrs)[len(ctrs) // 2]
        assert ns.describe().startswith("top quarter of 40 comparable ads")
