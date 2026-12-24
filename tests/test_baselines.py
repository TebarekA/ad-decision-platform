from __future__ import annotations

from app.engine.baselines import build_baseline, build_vertical_baseline, spread
from tests.conftest import make_ad


def test_baseline_uses_the_accounts_own_history(account):
    ads = [
        make_ad(account, impressions=100_000, clicks=4_000, spend=1_000.0, leads=40, ad_id="a"),
        make_ad(account, impressions=50_000, clicks=1_500, spend=600.0, leads=15, ad_id="b"),
        make_ad(account, impressions=80_000, clicks=3_200, spend=800.0, leads=32, ad_id="c"),
    ]
    b = build_baseline("act_1", ads, days_history=30)
    assert b.cpm_median == 10.0
    assert b.ctr_median == 0.04
    assert not b.is_fallback


def test_thin_history_falls_back_to_the_vertical_and_is_marked(account):
    vertical = build_vertical_baseline(
        "hvac",
        [make_ad(account, impressions=100_000, clicks=4_000, spend=1_000.0, leads=40)],
    )
    ads = [make_ad(account, impressions=1_000, clicks=10, spend=50.0, leads=0)]
    b = build_baseline("act_new", ads, days_history=3, vertical_fallback=vertical)
    assert b.is_fallback
    assert b.cpm_median == vertical.cpm_median


def test_thin_history_without_a_fallback_still_returns_something_usable(account):
    ads = [make_ad(account, impressions=1_000, clicks=40, spend=10.0, leads=1)]
    b = build_baseline("act_new", ads, days_history=2)
    assert b.days_history == 2
    assert b.cpm_median is not None


def test_ads_with_no_clicks_still_inform_the_cpm_median(account):
    """Excluded from the CTR-derived medians only, never from all of them."""
    ads = [
        make_ad(account, impressions=100_000, clicks=4_000, spend=1_000.0, leads=40, ad_id="a"),
        make_ad(account, impressions=100_000, clicks=0, spend=1_000.0, leads=0, ad_id="b"),
    ]
    b = build_baseline("act_1", ads, days_history=30)
    assert b.cpm_median == 10.0
    # The zero-click ad has a real CTR of 0.0 and belongs in that median...
    assert b.ctr_median == 0.02
    # ...but has no opt-in rate at all, so it is excluded from that one only.
    assert b.opt_in_median == 0.01


def test_spread_exposes_waste_hidden_inside_an_acceptable_average(account):
    ads = [
        make_ad(account, spend=100.0, leads=5, ad_id="cheap"),
        make_ad(account, spend=100.0, leads=2, ad_id="mid"),
        make_ad(account, spend=100.0, leads=1, ad_id="pricey"),
    ]
    s = spread(ads)
    assert s["n"] == 3
    assert s["median"] == 50.0
    assert s["p10"] == 20.0
    assert s["p90"] == 100.0


def test_spread_is_empty_when_nothing_has_leads(account):
    s = spread([make_ad(account, leads=0, ad_id="x")])
    assert s == {"p10": None, "median": None, "p90": None, "n": 0}
