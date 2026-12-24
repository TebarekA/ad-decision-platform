"""Three things the tests did not catch and the live sweep did:

  * an "Analytics" group label rendered on the rail with nothing under it;
  * nine large accounts answered HTTP 500 to the enriched ad listing and became
    error rows, having swept cleanly the hour before;
  * every stored row carried vertical=None, so the tier could never separate an
    HVAC ad from a roofer's.
"""
from __future__ import annotations

import importlib

from app import config


class TestTheRailNeverShowsAnEmptyGroup:
    def test_no_group_with_no_items_when_analytics_is_off(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_ANALYTICS", False)
        from app.web import nav
        importlib.reload(nav)
        for _section, groups in nav.SECTIONS:
            for label, _key, items in groups:
                assert items, f"group {label!r} would render a label over nothing"
        items = [i[1] for _s, gs in nav.SECTIONS for g in gs for i in g[2]]
        assert "Analytics" not in items

    def test_analytics_appears_only_when_it_has_somewhere_to_go(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_ANALYTICS", True)
        from app.web import nav
        importlib.reload(nav)
        by_group = {g[0]: [i[1] for i in g[2]] for _s, gs in nav.SECTIONS for g in gs}
        assert "Analytics" in by_group["Meta"], "under Meta, beside its ads"
        assert all("Analytics" not in items for label, items in by_group.items() if label != "Meta")
        assert list(by_group)[0] == "Meta"
        monkeypatch.setattr(config, "ENABLE_ANALYTICS", False)
        importlib.reload(nav)          # leave the module as the rest of the suite expects


class TestALargeAccountDegradesInsteadOfFailing:
    def test_the_enriched_listing_falls_back_to_lean_fields(self):
        from tests.test_meta_platform import FakeSession, ADS_PAYLOAD, INSIGHTS_PAYLOAD
        import app.platforms.meta as M
        from app.engine.models import Account

        boom = ({"error": {"code": 1, "message": "An unknown error occurred"}}, 500)
        p = M.MetaPlatform("tok", session=FakeSession({
            "/ads": [boom, ADS_PAYLOAD],          # first call fails, retry succeeds
            "/insights": INSIGHTS_PAYLOAD,
        }))
        ads = list(p.list_ads(Account(id="1", client_name="Harbor Air", platform="meta")))
        assert ads, "the lean retry must still produce the account's ads"

    def test_targeting_is_not_in_the_enriched_field_set(self):
        """The largest blob on the ad object, and a soft bucket factor with a
        name-based fallback. It is what tipped nine accounts over."""
        import app.platforms.meta as M
        assert "targeting" not in M._AD_FIELDS
        assert "creative{" in M._AD_FIELDS, "enrichment itself stays"
        assert "creative{" not in M._AD_FIELDS_LEAN

    def test_the_enriched_call_uses_a_small_page(self):
        import app.platforms.meta as M
        assert M._AD_PAGE <= 100


class TestTheAccountCarriesItsBucketDimensions:
    def test_fetch_classifies_vertical_and_climate_onto_the_account(self):
        src = open("app/meta_live.py", encoding="utf-8").read()
        assert "vertical=classify.vertical_from_text(" in src
        assert "climate=classify.climate_zone(region)" in src
        assert "region: Optional[str] = None" in src, "fetch must accept the region"

    def test_region_reaches_fetch_from_both_callers(self):
        for path in ("app/refresh.py", "app/web/app.py"):
            src = open(path, encoding="utf-8").read()
            assert 'region=getattr(row, "region", None)' in src, path

    def test_region_is_part_of_the_fetch_cache_key(self):
        """A region change alters vertical and climate, so a cached ClientLive
        built without it must not be served for a call made with it."""
        src = open("app/meta_live.py", encoding="utf-8").read()
        assert "{region or '-'}" in src

    def test_the_classifier_gives_a_real_hvac_client_its_dimensions(self):
        from app.engine import classify
        assert classify.vertical_from_text("Northwest Expert Heating") == "hvac"
        assert classify.climate_zone("Bend, Oregon") == "cold"
        assert classify.market_size("Phoenix AZ") == "metro"


class TestVerticalStemsMatchHowHvacFirmsName_Themselves:

    def test_the_real_misses_now_classify(self):
        from app.engine import classify
        for name in ("Air Rescue Pros", "Willow Air", "5K Mechanical Technologies, Inc",
                     "Cherokee Air Duct Cleaning"):
            assert classify.vertical_from_text(name) == "hvac", name

    def test_a_leading_air_stem_is_word_bounded(self):
        from app.engine import classify
        assert classify.vertical_from_text("Airbnb Host Services") is None
        assert classify.vertical_from_text("Fairway Landscaping") == "landscaping"

    def test_a_generic_name_still_gets_no_vertical(self):
        from app.engine import classify
        assert classify.vertical_from_text("Acme Corp") is None


class TestNorthStarReachesEveryCopyOfAnAd:
    def test_two_rows_for_one_ad_both_carry_the_bucket(self, monkeypatch):
        from app import refresh
        from app.engine import northstar
        from app.engine.models import NorthStar
        monkeypatch.setattr(northstar, "build_north_star",
                            lambda ad, pop, w: NorthStar(cpm=10.0, ctr=0.01, n=40))
        base = {"ad_id": "1", "account_id": "acct", "spend": 300.0, "impressions": 10_000,
                "clicks": 100, "leads": 3, "objective_family": "lead", "destination": "lead_form"}
        a = {**base, "client": "ACME COATINGS", "client_key": "acme2"}
        b = {**base, "client": "Acme Coatings (Columbus, OH)", "client_key": "acmeoh"}
        stats = refresh.annotate_north_star([a, b], 7)
        assert stats["mirrored"] == 1
        assert a["ns_cpm"] == b["ns_cpm"] == 10.0 and a["ns_n"] == 40
