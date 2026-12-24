"""Every sentence said "Meta" until Google and TikTok joined: "Meta CPL" over a Google
client's cost per lead, "Live from Meta" over TikTok rows, a verdict telling a TikTok
ads manager that "Meta shows it cheaply". Pinned here per surface.
"""
from __future__ import annotations

import re
from datetime import timedelta

import pytest

from app.engine import diagnose
from app.engine.models import Account, Action
from app.web import ads_view
from tests.conftest import NOW, make_ad


@pytest.fixture
def client_app():
    from app.web.app import app
    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture
def tiktok_connected(monkeypatch):
    from app import config
    real = config.is_configured
    monkeypatch.setattr(config, "is_configured", lambda g: True if g == "tiktok" else real(g))


class TestTheEngineNamesThePlatform:
    def test_who(self):
        for platform, name in (("meta", "Meta"), ("google_ads", "Google"), ("tiktok", "TikTok")):
            ad = make_ad(Account(id="1", client_name="A", platform=platform))
            assert diagnose._who(ad) == name

    def test_an_old_enabled_ad_with_no_impressions_is_said_to_be_unserved(self, baseline):
        tiktok = Account(id="1", client_name="A", platform="tiktok")
        old = make_ad(tiktok, impressions=0, clicks=0, leads=0, spend=0.0, age_hours=24 * 12)
        v = diagnose._signal_gate(old, baseline, NOW)
        assert v.action == Action.HOLD and v.reason.startswith("Enabled but not serving")
        assert "12 days old" in v.reason and "TikTok is not showing it" in v.reason
        young = make_ad(tiktok, impressions=0, clicks=0, leads=0, spend=0.0, age_hours=10)
        assert diagnose._signal_gate(young, baseline, NOW).reason == "No impressions yet."

    def test_an_ad_of_unknown_age_gets_no_age_in_the_sentence(self, baseline):
        google = Account(id="1", client_name="A", platform="google_ads")
        from dataclasses import replace
        ad = replace(make_ad(google, impressions=0, clicks=0, leads=0, spend=0.0, age_hours=24 * 31),
                     created_at_known=False)
        v = diagnose._signal_gate(ad, baseline, NOW)
        assert v.reason.startswith("Enabled but not serving: no impressions in the window. Google")

    def test_the_saturation_reason_names_the_platform(self, baseline):
        from app import config
        google = Account(id="1", client_name="A", platform="google_ads")
        ad = make_ad(google, spend=600.0, impressions=60_000, clicks=600, leads=2, age_hours=240,
                     frequency=config.SATURATION_FREQUENCY + 0.5, reach=10_000)
        v = diagnose.diagnose(ad, baseline, now=NOW)
        assert "Meta" not in v.reason, v.reason
        if v.action == Action.BROADEN_AUDIENCE:
            assert "Google is re-showing" in v.reason


class TestTheBoardAndTheTabs:
    def test_the_tiktok_board_never_says_meta(self, client_app, tiktok_connected):
        h = client_app.get("/?platform=TikTok&window=30").data.decode("utf-8")
        body = re.sub(r"<!--.*?-->|/\*.*?\*/", "", h, flags=re.S)
        for phrase in ("Meta CPL", "Live from Meta", "live from Meta", "no Meta account", "whether Meta confirms",
                       "live Meta data", "are not Meta"):
            assert phrase not in body, phrase

    def test_the_meta_board_still_says_meta(self, client_app, sample_sweep):
        h = client_app.get("/?platform=Facebook&view=clients&window=30").data.decode("utf-8")
        assert "Meta CPL" in h or "No live platform data" in h

    def test_the_creative_and_llm_columns_stay_on_the_meta_tab(self, client_app, sample_sweep, tiktok_connected):
        # the ads table, the client grid and the campaign grid on the TikTok tab; the two
        # grids narrow by the track they no longer show
        for q, grid in (("/?platform=TikTok&window=7", False), ("/?platform=TikTok&view=queue&window=7", True),
                        ("/?platform=TikTok&window=7&view=campaigns", True)):
            h = client_app.get(q).data.decode("utf-8")
            assert 'title="Creative description"' not in h and "Latest LLM analysis" not in h, q
            assert ('frz nocr"' in h) == grid, q
        meta = client_app.get("/?platform=Facebook&window=7").data.decode("utf-8")
        assert 'title="Creative description"' in meta and "Latest LLM analysis" in meta
        assert 'frz nocr"' not in meta

    def test_the_csv_carries_the_tabs_platform(self):
        head = ads_view.clients_csv([], True, platform_name="TikTok").splitlines()[0]
        assert "TikTok spend" in head and "TikTok CPL" in head and "TikTok status" in head
        assert ads_view.clients_csv([], True).splitlines()[0].count("Meta") == 3

    def test_the_creative_note_says_why_on_another_platform(self):
        assert ads_view.creative_note_fallback({"platform": "google_ads"}).startswith("Creative descriptions are written for Meta")
        assert "Meta exposes" in ads_view.creative_note_fallback({"platform": "meta", "spend": 500})

    def test_column_help_serves_every_platforms_live_cpl(self):
        assert ads_view.colhelp("Google CPL", "blended") == ads_view.colhelp("Meta CPL", "blended") != ""
        assert "Meta" not in ads_view.colhelp("CPM")
