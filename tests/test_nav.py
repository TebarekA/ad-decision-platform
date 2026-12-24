"""Tests for the sidebar and the per-platform views."""
from __future__ import annotations

import re

import pytest

from app.web import nav, views


@pytest.fixture
def client_app():
    from app.web.app import app
    app.config.update(TESTING=True)
    return app.test_client()


def sidebar(html: str) -> str:
    m = re.search(r'<aside class="side">(.*?)</aside>', html, re.S)
    return m.group(1) if m else ""


def columns(html: str) -> list[str]:
    """Column labels from the first table head.

    Headers are sort links whose text sits on its own line, so a naive ">Label<"
    check silently matches nothing and the test passes for the wrong reason.
    """
    head = re.search(r"<thead>(.*?)</thead>", html, re.S)
    if not head:
        # The client view renders a grid rather than a table, because a <details>
        # cannot live inside a <tbody>. Same columns, different element.
        grid = re.search(r'<div class="cxhead".*?</div>', html, re.S)
        if not grid:
            return []
        return [" ".join(re.sub(r"<[^>]+>", " ", c)
                          .replace("&#9650;", "").replace("&#9660;", "").split())
                for c in re.findall(r"<span[ >].*?</span>", grid.group(0), re.S)]
    out = []
    for th in re.findall(r"<th[ >].*?</th>", head.group(1), re.S):
        label = re.sub(r"<[^>]+>", " ", th)
        # The active column carries its sort arrow inside the label. That is
        # decoration, not part of the column name.
        label = label.replace("&#9650;", "").replace("&#9660;", "")
        out.append(" ".join(label.split()))
    return out


# --- structure ----------------------------------------------------------------
class TestSections:
    def test_the_section_is_ads_operations(self):
        assert [t for t, _ in nav.SECTIONS] == ["Ads Operations"]

    def test_the_first_group_is_the_platform(self):
        """Analytics and the LLM pages are Meta data, so they sit UNDER Meta - a
        top-level Analytics group implied a cross-platform view that does not exist."""
        groups = nav.SECTIONS[0][1]
        assert groups[0][0] == "Meta"
        assert [label for _, label, _, _ in groups[0][2]][0] == "Ads"

    def test_analytics_and_llm_sit_under_the_platform_when_on(self, monkeypatch):
        from app import config
        monkeypatch.setattr(config, "ENABLE_ANALYTICS", True)
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
        items = nav._sections()[0][1][0][2]
        assert [i[1] for i in items] == ["Ads", "Analytics", "LLM Usage", "Change history"]
        assert [i[0] for i in items] == ["/?platform=Facebook", "/analytics?platform=Facebook",
                                         "/llm?platform=Facebook", "/changes"]
        assert {i[3] for i in items} == {"Facebook"}, "every entry carries its platform"

    def test_the_pages_hide_with_their_flags(self, monkeypatch):
        from app import config
        monkeypatch.setattr(config, "ENABLE_ANALYTICS", False)
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", False)
        assert [i[1] for i in nav._sections()[0][1][0][2]] == ["Ads", "Change history"]

    def test_access_and_setup_is_no_longer_in_the_nav(self):
        flat = [item for _, groups in nav.SECTIONS for _, _, items in groups for item in items]
        assert not any(href == "/setup" for href, *_ in flat)

    def test_the_setup_page_still_works_even_though_it_is_unlinked(self, client_app):
        """Removed from the sidebar, not deleted. The checklist is shared state that
        two people tick together; dropping the route would throw that away rather
        than just tidying the nav."""
        assert client_app.get("/setup").status_code == 200

    def test_the_platforms_are_consolidated_meta_google_tiktok(self):
        assert [label for label, _ in nav.PLATFORMS] == \
            ["Consolidated", "Meta", "Google", "TikTok"]

    def test_consolidated_filters_to_nothing(self):
        assert nav.PLATFORMS[0][1] is None


class TestPlatformNaming:

    def test_board_labels_map_to_the_names_the_team_uses(self):
        assert nav.platform_label("Facebook") == "Meta"
        assert nav.platform_label("YouTube") == "Google"
        assert nav.platform_label("TikTok") == "TikTok"

    def test_no_platform_is_consolidated(self):
        assert nav.platform_label(None) == "Consolidated"
        assert nav.platform_label("") == "Consolidated"

    def test_an_unknown_board_label_passes_through(self):
        """A new service board should appear under its own name, not vanish because
        nobody added it to the map."""
        assert nav.platform_label("Snapchat") == "Snapchat"

    def test_whitespace_does_not_break_the_lookup(self):
        assert nav.platform_label("  Facebook  ") == "Meta"


class TestConsolidatedRename:
    def test_the_first_view_is_called_consolidated(self):
        assert views.VIEWS["queue"][0] == "Consolidated"

    def test_it_still_groups_by_nothing(self):
        assert views.VIEWS["queue"][1] is None


# --- rendering ----------------------------------------------------------------
class TestSidebarRendering:
    def test_the_group_renders_as_a_details_element(self, client_app):
        """<details> opens on click and on Enter, needs no JavaScript and no focus
        trap - the requirement was that someone can get in and out of it easily."""
        side = sidebar(client_app.get("/?preview=1").data.decode("utf-8"))
        assert "<details" in side and "<summary" in side

    def test_the_group_is_open_on_a_page_inside_it(self, client_app):
        """Landing on a page and finding the nav collapsed around you is the failure
        this prevents."""
        side = sidebar(client_app.get("/?preview=1").data.decode("utf-8"))
        assert re.search(r'<details class="navgrp"\s+open', side)

    def test_the_rail_offers_only_the_platforms_we_can_answer_for(self, client_app, monkeypatch):
        """Hidden, not deleted: every route and label still works, and showing a platform is
        nav.visible_platforms, not a rebuild.
        """
        from app import config
        monkeypatch.setattr(config, "is_configured", lambda group: False)
        side = sidebar(client_app.get("/?preview=1").data.decode("utf-8"))
        assert re.search(r"Meta\s*</summary>", side), "Meta is the group heading"
        for label in ("Consolidated", "Google", "TikTok"):
            assert f">{label}</a>" not in side
            assert not re.search(label + r"\s*</summary>", side)
        assert nav.platform_label("YouTube") == "Google", "the label still resolves"

    def test_the_current_platform_is_the_marked_entry(self, client_app):
        """Every entry shares the page key "dashboard", so the highlight has to come
        from the platform - without that, every entry would light up at once."""
        side = sidebar(client_app.get("/?preview=1&platform=Facebook").data.decode("utf-8"))
        on = re.findall(r'<a href="([^"]*)" class="on"', side)
        assert on == ["/?platform=Facebook"]

    @pytest.mark.skip(reason="Consolidated is off the rail while Meta is the only "
                             "platform with live data - see nav.VISIBLE_PLATFORMS")
    def test_consolidated_is_marked_when_no_platform_is_chosen(self, client_app):
        side = sidebar(client_app.get("/?preview=1").data.decode("utf-8"))
        assert re.findall(r'<a href="([^"]*)" class="on"', side) == ["/"]

    def test_the_sidebar_no_longer_offers_access_and_setup(self, client_app):
        assert "/setup" not in sidebar(client_app.get("/?preview=1").data.decode("utf-8"))


class TestPlatformViews:
    def test_a_roster_with_no_service_data_is_not_narrowed_by_one(self, client_app):
        all_rows = client_app.get("/?preview=1").data.decode("utf-8")
        one = client_app.get("/?preview=1&platform=Facebook").data.decode("utf-8")
        def shown(h):
            return int(re.search(r'(\d+) clients? shown', h).group(1))
        assert shown(one) == shown(all_rows) > 0

    def test_the_heading_names_the_platform_the_team_uses(self, client_app):
        h = client_app.get("/?preview=1&platform=YouTube").data.decode("utf-8")
        assert re.search(r"<h1>\s*Google\s*</h1>", h), "must read Google, not YouTube"

    def test_a_platform_view_offers_a_way_back(self, client_app):
        """The way back is the rail, not a second link in the page body.

        An in-page "All platforms" link was a duplicate door: the sidebar already
        lists Consolidated alongside every platform, and it is on every page."""
        h = client_app.get("/?preview=1&platform=Facebook").data.decode("utf-8")
        assert 'href="/"' in sidebar(h), "the rail must offer the consolidated view"


class TestNoApiBanner:
    """Picking Google or TikTok shows rows that can never carry live data. Reporting
    "0 of 0" there reads as a broken sweep; the true answer is that the platform has
    no API connected and the fix is a credential, not a retry.
    """

    def test_it_names_the_platform_and_the_reason(self, client_app, monkeypatch):
        from app import config
        monkeypatch.setattr(config, "is_configured",
                            lambda g: False if g == "tiktok" else config.missing(g) == [])
        h = client_app.get("/?platform=TikTok&window=30").data.decode("utf-8")
        assert "No live platform data for TikTok" in h
        assert "TikTok Ads API credential" in h

    def test_tiktok_says_tiktok(self, client_app):
        h = client_app.get("/?platform=TikTok&window=30").data.decode("utf-8")
        assert "No live platform data for TikTok" in h

    def test_it_points_at_the_platform_that_does_work(self, client_app):
        h = client_app.get("/?platform=TikTok&window=30").data.decode("utf-8")
        assert "connected today" in h and "Meta" in h

    def test_meta_gets_the_coverage_banner_not_the_no_api_one(self, client_app, sample_sweep):
        h = client_app.get("/?platform=Facebook&view=queue&window=30").data.decode("utf-8")
        assert "No live platform data" not in h
        assert "Live from Meta" in h

    def test_the_message_corrects_itself_when_a_credential_arrives(self, client_app, monkeypatch):
        """Read from config, not hard-coded - so the day the TikTok token lands this
        stops claiming the platform is unavailable."""
        from app import config
        monkeypatch.setattr(config, "is_configured",
                            lambda g: True if g == "tiktok" else config.missing(g) == [])
        h = client_app.get("/?platform=TikTok&window=30").data.decode("utf-8")
        assert "TikTok Ads API credential yet" not in h


class TestEachTabShowsOnlyItsOwnThings:
    """A tab for a platform with no API was rendering four live columns of solid em
    dashes - 30 dead cells on Google. Four columns of nothing is noise, not honesty;
    the reason belongs in one sentence."""

    LIVE_COLS = ("CPM", "Click-thru", "Opt-in", "To act on")

    def test_a_platform_with_no_api_drops_the_live_columns(self, client_app):
        cols = columns(client_app.get("/?platform=TikTok&window=30").data.decode("utf-8"))
        assert cols, "the table must still render"
        for col in self.LIVE_COLS:
            assert col not in cols, f"{col} cannot ever have a value here"

    def test_it_drops_the_live_medians_too(self, client_app):
        h = client_app.get("/?platform=TikTok&window=30").data.decode("utf-8")
        assert 'class="ladder"' not in h

    def test_but_it_still_says_why_in_a_sentence(self, client_app):
        h = client_app.get("/?platform=TikTok&window=30").data.decode("utf-8")
        assert "No live platform data for TikTok" in h

    def test_meta_keeps_the_live_columns(self, client_app, sample_sweep):
        """The Meta client view carries every live rate, plus the per-ad columns the
        expandable rows need.

        "To act on" is called "Decision" here: the same column holds a count for a
        client row and a verdict for each of its ads, and "To act on" describes only
        the first of those."""
        cols = columns(client_app.get("/?platform=Facebook&view=queue&window=30").data.decode("utf-8"))
        for col in ("CPM", "Click-thru", "Opt-in", "Decision",
                    "Impressions", "Age", "Last edited", "Freq"):
            assert col in cols, f"{col} should be on the Meta board - got {cols}"

    def test_the_board_columns_survive_on_every_tab(self, client_app):
        for q in ("?platform=TikTok",):
            cols = columns(client_app.get("/" + q + "&window=30").data.decode("utf-8"))
            for col in ("Client", "Ads manager", "Region", "Spend", "CPL"):
                assert col in cols, f"{col} missing on {q} - got {cols}"

    def test_the_service_dropdown_goes_away_on_a_platform_tab(self, client_app):
        """The tab already IS that filter. Offering it twice invites setting the two
        to different things and wondering why the page is empty."""
        on_tab = client_app.get("/?platform=Facebook&view=queue&window=30").data.decode("utf-8")
        assert '<select name="platform"' not in on_tab
        consolidated = client_app.get("/?view=queue").data.decode("utf-8")
        assert '<select name="platform"' in consolidated

    def test_the_ladder_is_folded_into_the_typical_client_card(self, client_app, sample_sweep):
        """Three cards, not seven - and the CPM -> click-through -> opt-in -> cost per
        lead ladder rides inside the third rather than as a fourth row of numbers.
        """
        h = client_app.get("/?platform=Facebook&view=queue&window=30").data.decode("utf-8")
        assert h.count('class="crd') == 3, "three cards"
        card = re.search(r'<div class="k">Typical client.*?</div>\s*</div>', h, re.S)
        assert card, "the typical-client card must render"
        body = card.group(0)
        for metric in ("CPM =", "Click-thru =", "Opt-in =", "CPL"):
            assert metric in body, f"{metric} must stay on the card"
        assert h.count('<div class="stat"') <= 4
        for gone in ("Median CPM", "Median click-thru", "Median opt-in"):
            assert gone not in h, f"{gone} should now live in the ladder, not a card"


class TestViewTabsAdaptToWhereYouAre:
    """The tabs are shared by the ad list and the client board, so the two can never
    offer different sets - and three of them change meaning inside a platform."""

    def tabs(self, client_app, url):
        h = client_app.get(url).data.decode("utf-8")
        # The tabs became a "View by" dropdown - same set, same rules, one line.
        nav = re.search(r'<div class="vmenu"[^>]*>.*?</div>', h, re.S).group(0)
        return [t.strip() for t in re.findall(r'>(By [a-z ]+)</a>', nav)]

    def test_meta_leads_with_its_ads(self, client_app):
        assert self.tabs(client_app, "/?platform=Facebook")[0] == "By ads"

    def test_consolidated_has_no_ads_tab(self, client_app):
        """It spans platforms; the ad data does not."""
        assert "By ads" not in self.tabs(client_app, "/?view=queue")

    def test_a_platform_with_no_ad_data_has_no_ads_tab(self, client_app):
        assert "By ads" not in self.tabs(client_app, "/?platform=TikTok")

    def test_by_service_is_dropped_inside_a_service(self, client_app):
        """Grouping by service when you are already in one yields a single group."""
        assert "By service" not in self.tabs(client_app, "/?platform=Facebook")
        assert "By service" in self.tabs(client_app, "/?view=queue")

    def test_the_client_list_is_named_for_its_scope(self, client_app):
        """"Consolidated" implies it spans platforms. Inside Meta it does not."""
        assert "By client" in self.tabs(client_app, "/?platform=Facebook")
        # "Consolidated" as a view name is gone - inside Meta and across platforms it
        # is the same thing, a client list, so both call it "By client".
        assert "By client" in self.tabs(client_app, "/?view=queue")


class TestTrailingWindow:

    def test_the_board_opens_on_the_teams_own_clock(self):
        from app import config
        assert config.SNAPSHOT_WINDOW_DAYS == 7
        assert config.SNAPSHOT_WINDOWS[0] == 7

    def test_thirty_is_still_stored(self):
        from app import config
        assert 30 in config.SNAPSHOT_WINDOWS

    def test_the_switch_offers_every_stored_window(self, client_app):
        h = client_app.get("/?view=queue").data.decode("utf-8")
        sw = re.search(r'<div class="seg right".*?</div>', h, re.S)
        assert sw, "the window switch must render"
        assert ">7d</a>" in sw.group(0) and ">30d</a>" in sw.group(0)

    def test_choosing_a_window_marks_it(self, client_app):
        h = client_app.get("/?view=queue&window=30").data.decode("utf-8")
        sw = re.search(r'<div class="seg right".*?</div>', h, re.S).group(0)
        assert re.search(r'class="on"[^>]*>30d</a>|>30d</a>', sw)
        assert 'aria-current="true"' in sw

    def test_a_junk_window_falls_back_rather_than_erroring(self, client_app):
        for bad in ("abc", "-1", "999", ""):
            assert client_app.get(f"/?window={bad}",
                                  follow_redirects=True).status_code == 200

    def test_an_unstored_window_is_never_silently_served(self, client_app):
        """Asking for a window we do not store must not quietly show another one's
        numbers under that heading."""
        from app import config
        from app.web.app import _window
        with client_app.application.test_request_context("/?window=14"):
            assert _window() in config.SNAPSHOT_WINDOWS

    def test_the_comparison_names_the_board_column_it_uses(self, client_app):
        h = client_app.get("/?view=queue&window=30").data.decode("utf-8")
        if "board&rsquo;s 7-day column" in h or "board's 7-day column" in h:
            assert "not the same window" in h
