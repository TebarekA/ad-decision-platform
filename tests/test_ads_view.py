"""Tests for the ad-level board.

The premise, in the client's words: *the job is to shut down the lower performing ads
and keep the higher performing ones* - not accounts. So this page is the work itself,
and the client board is a manager's triage tool. They read the same stored sweep.
"""
from __future__ import annotations

import io
import json
import os
import re

import pytest

from app.web import ads_view as av, nav


def ad(action="cut", spend=100.0, cpl=50.0, cpm=20.0, ctr=0.01, opt_in=0.1,
       client="Acme", manager="Casey", name="Ad One", leads=2, freq=1.2,
       campaign="Camp A", campaign_id="c1", **extra):
    row = {"ad_id": name, "action": action, "spend": spend, "cpl": cpl, "cpm": cpm,
           "ctr": ctr, "opt_in": opt_in, "client": client, "client_key": client.lower(),
           "ads_manager": manager, "ad_name": name, "leads": leads,
           "frequency": freq, "reason": "because", "owner": None, "rank": None,
           "campaign_id": campaign_id, "campaign_name": campaign}
    row.update(extra)          # any stored column the test needs, e.g. llm_latest
    return row


def page_body(html: str) -> str:
    """The page without its sidebar. The rail now offers an "Ads" entry under Meta, so
    an assertion about the in-page Ads tab has to look past the rail."""
    return re.sub(r'<aside class="side">.*?</aside>', "", html, flags=re.S)


class TestDecorate:
    def test_rates_are_scaled_once_for_display(self):
        r = av.decorate([ad(ctr=0.0089, opt_in=0.0617)])[0]
        assert r["ctr"] == pytest.approx(0.89)
        assert r["opt_in"] == pytest.approx(6.17)

    def test_a_missing_rate_stays_missing(self):
        r = av.decorate([ad(ctr=None, opt_in=None, cpl=None)])[0]
        assert r["ctr"] is None and r["opt_in"] is None and r["cpl"] is None

    def test_every_action_gets_a_human_label_and_a_rank(self):
        from app.engine.models import Action
        for a in Action:
            assert a.value in av.ACTIONS, f"{a.value} has no label on the ad board"

    def test_the_label_matches_the_engine(self):
        """Two label maps that drift apart would have the ad board and the
        drill-down calling the same verdict different things."""
        from app import meta_live
        for action, (label, owner, _rank) in av.ACTIONS.items():
            eng = next(a for a in meta_live.ACTION_LABEL if a.value == action)
            assert label == meta_live.ACTION_LABEL[eng], action
            assert owner == meta_live.ACTION_OWNER.get(eng), action

    def test_owner_falls_back_when_the_stored_row_has_none(self):
        assert av.decorate([ad(action="cut")])[0]["owner"] == "Ads manager"
        assert av.decorate([ad(action="rewrite")])[0]["owner"] == "Content"


class TestBuckets:
    def test_the_default_pile_is_what_needs_a_decision(self):
        rows = av.decorate([ad(action="cut"), ad(action="keep"), ad(action="hold"),
                            ad(action="scale")])
        out = av.apply_filters(rows, {})
        assert {r["action"] for r in out} == {"cut", "scale"}

    def test_leave_alone_is_the_complement(self):
        rows = av.decorate([ad(action="cut"), ad(action="keep"), ad(action="watch")])
        out = av.apply_filters(rows, {"bucket": "quiet"})
        assert {r["action"] for r in out} == {"keep", "watch"}

    def test_every_ad_means_every_ad(self):
        rows = av.decorate([ad(action=a) for a in av.ACTIONS])
        assert len(av.apply_filters(rows, {"bucket": "all"})) == len(av.ACTIONS)

    def test_an_unknown_bucket_falls_back_rather_than_erroring(self):
        rows = av.decorate([ad(action="cut")])
        assert len(av.apply_filters(rows, {"bucket": "nonsense"})) == 1

    def test_counts_carry_spend_not_just_a_tally(self):
        rows = av.decorate([ad(action="cut", spend=30000.0),
                            ad(action="cut", spend=10000.0),
                            ad(action="keep", spend=5.0)])
        cut = next(c for c in av.counts(rows) if c[0] == "cut")
        assert cut[2] == 2 and cut[3] == 40000.0

    def test_empty_buckets_are_not_offered(self):
        rows = av.decorate([ad(action="cut")])
        assert "scale" not in {c[0] for c in av.counts(rows)}


class TestFilters:
    def test_by_ads_manager(self):
        rows = av.decorate([ad(manager="Casey"), ad(manager="Alex")])
        out = av.apply_filters(rows, {"bucket": "all", "am": "casey"})
        assert len(out) == 1 and out[0]["ads_manager"] == "Casey"

    def test_by_whose_job_it_is(self):
        rows = av.decorate([ad(action="cut"), ad(action="rewrite")])
        out = av.apply_filters(rows, {"bucket": "all", "owner": "Content"})
        assert [r["action"] for r in out] == ["rewrite"]

    def test_search_matches_the_ad_name(self):
        rows = av.decorate([ad(name="Water Heater Promo", client="Acme"),
                            ad(name="Other", client="Zenith")])
        assert len(av.apply_filters(rows, {"bucket": "all", "q": "water"})) == 1
        # The box searches ad and campaign names only. A client's name is the picker
        # beside it, so one control does one job.
        assert len(av.apply_filters(rows, {"bucket": "all", "q": "zenith"})) == 0
        assert len(av.apply_filters(rows, {"bucket": "all", "client": "Zenith"})) == 1

    def test_minimum_spend_hides_the_trivial(self):
        rows = av.decorate([ad(spend=3.0), ad(spend=900.0)])
        out = av.apply_filters(rows, {"bucket": "all", "min_spend": "100"})
        assert [r["spend"] for r in out] == [900.0]

    def test_a_junk_spend_filter_is_ignored_not_fatal(self):
        rows = av.decorate([ad(spend=3.0)])
        assert len(av.apply_filters(rows, {"bucket": "all", "min_spend": "abc"})) == 1


class TestSorting:
    def test_default_is_urgency_then_biggest_spend(self):
        rows = av.decorate([ad(action="scale", spend=10.0, name="s"),
                            ad(action="cut", spend=50.0, name="c-small"),
                            ad(action="cut", spend=900.0, name="c-big")])
        out, key, _ = av.sort_rows(rows, None, None)
        assert key == "urgency"
        assert [r["ad_name"] for r in out] == ["s", "c-big", "c-small"]

    def test_rate_columns_open_worst_first(self):
        assert av.SORTS["ctr"][1] == "asc"
        assert av.SORTS["optin"][1] == "asc"
        assert av.SORTS["cpl"][1] == "desc"
        assert av.SORTS["spend"][1] == "desc"

    def test_ads_with_no_value_sort_last_in_both_directions(self):
        rows = av.decorate([ad(cpl=None, name="unknown"), ad(cpl=50.0, name="known")])
        for d in ("asc", "desc"):
            out, _, _ = av.sort_rows(list(rows), "cpl", d)
            assert out[0]["ad_name"] == "known", "unknown is not the cheapest"

    def test_every_sort_key_points_at_a_real_field(self):
        r = av.decorate([ad()])[0]
        for key, (field, _d) in av.SORTS.items():
            assert field in r, f"sort {key} points at {field}, which no row carries"


class TestTotals:
    def test_cost_per_lead_pools_spend_and_leads(self):
        rows = av.decorate([ad(spend=1000.0, leads=19), ad(spend=10.0, leads=2)])
        assert av.totals(rows)["cpl"] == pytest.approx(1010 / 21)

    def test_no_leads_is_unknown_not_zero(self):
        assert av.totals(av.decorate([ad(spend=100.0, leads=0)]))["cpl"] is None

    def test_it_counts_distinct_clients(self):
        rows = av.decorate([ad(client="Acme"), ad(client="acme"), ad(client="Zenith")])
        assert av.totals(rows)["clients"] == 2


# --- the page -----------------------------------------------------------------
@pytest.fixture
def client_app():
    from app.web.app import app
    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture
def stub_ads(monkeypatch):
    from app import snapshots
    def _install(rows):
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: rows)
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {
            "run_id": "r1", "finished_at": "2026-08-30T12:00:00+00:00"})
        # the status loop reads the open items once per request; none in these tests
        monkeypatch.setattr(snapshots, "open_verdict_status", lambda: ({}, True))
    return _install


class TestTheBookIsBuiltOncePerRun:

    @pytest.fixture
    def store(self, monkeypatch):
        from app import snapshots
        state = {"run": "r1", "rows": [ad(name="Once", action="cut")], "items": {},
                 "fetch": 0, "decorate": 0}
        real_decorate = av.decorate

        def fetch(*a, **k):
            state["fetch"] += 1
            return [dict(r) for r in state["rows"]]

        def decorate(rows):
            state["decorate"] += 1
            return real_decorate(rows)

        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "current_ads", fetch)
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {
            "run_id": state["run"], "finished_at": "2026-09-14T11:00:00+00:00"})
        monkeypatch.setattr(snapshots, "open_verdict_status", lambda: (state["items"], True))
        monkeypatch.setattr(av, "decorate", decorate)
        return state

    def test_two_visits_on_one_run_fetch_and_decorate_once(self, client_app, store):
        for _ in range(2):
            h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
            assert ">Once<" in h
        assert (store["fetch"], store["decorate"]) == (1, 1)

    def test_the_ads_and_campaign_views_share_one_book(self, client_app, store):
        client_app.get("/?platform=Facebook&bucket=all")
        client_app.get("/?platform=Facebook&view=campaign&bucket=all")
        assert store["fetch"] == 1

    def test_each_window_has_its_own_book(self, client_app, store):
        client_app.get("/?platform=Facebook&bucket=all&window=7")
        client_app.get("/?platform=Facebook&bucket=all&window=30")
        assert store["fetch"] == 2

    def test_a_new_run_replaces_the_book_at_once(self, client_app, store):
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        assert ">Once<" in h
        store["run"], store["rows"] = "r2", [ad(name="Again", action="cut")]
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        assert ">Again<" in h and ">Once<" not in h
        assert store["fetch"] == 2

    def test_no_finished_run_means_no_book_and_no_fetch(self, client_app, store, monkeypatch):
        from app import snapshots
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: None)
        client_app.get("/?platform=Facebook&bucket=all")
        assert store["fetch"] == 0

    def test_a_status_set_between_sweeps_shows_on_the_next_visit(self, client_app, store):
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        assert 'class="stf st-pending"' in h and "st-done" not in h
        store["items"] = {"Once": {"ad_id": "Once", "action": "cut", "status": "done"}}
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        assert 'class="stf st-done"' in h and ">Unconfirmed<" in h
        assert store["fetch"] == 1

    def test_a_request_never_writes_on_the_shared_book(self, client_app, store):
        """attach_status and the account medians write per-request fields; they must
        land on the request's copies, never on the rows every other request reads."""
        from app.web import app as web_app
        client_app.get("/?platform=Facebook&bucket=all")
        cached = web_app._per_run_cache[("book", 7)][1]
        assert cached and all("status_key" not in r and "acct_cpm" not in r for r in cached)


class TestThePage:
    def test_it_renders_one_row_per_ad_not_per_client(self, client_app, stub_ads):
        stub_ads([ad(name="A", client="Acme"), ad(name="B", client="Acme"),
                  ad(name="C", client="Acme")])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        import re
        assert len(re.findall(r'<tr class="a-\w+">', h)) == 3

    def test_it_makes_no_platform_calls(self, client_app, stub_ads, monkeypatch):
        """The page reads the stored sweep. A page that hit Meta per view would
        throttle the moment two people opened it."""
        import app.platforms.meta as M
        called = []
        monkeypatch.setattr(M.MetaPlatform, "_request",
                            lambda self, u, p: called.append(u) or ({}, "no"))
        stub_ads([ad()])
        client_app.get("/?platform=Facebook")
        assert called == []

    def test_the_default_view_is_work_not_everything(self, client_app, stub_ads):
        stub_ads([ad(action="cut", name="do"), ad(action="hold", name="skip")])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert ">do<" in h and ">skip<" not in h

    def test_an_empty_store_says_so_rather_than_looking_broken(self, client_app, stub_ads):
        """And it names the WINDOW, because one window can be populated while another
        is not - the sweep covers them in turn."""
        stub_ads([])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert "data stored yet" in h
        assert "7-day" in h or "30-day" in h

    def test_the_kill_switch_withdraws_the_ad_view_entirely(self, client_app, monkeypatch):
        """With live data off there are no ads to show, so the platform falls back
        to its client list rather than offering an empty Ads tab."""
        from app import config
        monkeypatch.setattr(config, "DISABLE_LIVE_COLUMNS", True)
        h = page_body(client_app.get("/?platform=Facebook").data.decode("utf-8"))
        assert "What to work on" not in h, "the ad list must not render"
        assert ">Ads</a>" not in h, "and the tab must not be offered"

    def test_each_row_links_to_that_client(self, client_app, stub_ads):
        stub_ads([ad(client="Acme")])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert "/ad-review?client=Acme" in h

    def test_it_states_that_nothing_was_actioned(self, client_app, stub_ads):
        """Phase 1 recommends. A page listing 'Cut' 78 times must not read as a
        record of cuts already made."""
        stub_ads([ad()])
        # Collapse whitespace: the sentence wraps in the template, so a literal
        # match would fail on a line break rather than on the wording.
        h = " ".join(client_app.get("/?platform=Facebook").data.decode("utf-8").split())
        assert "Recommendations only" in h
        assert "does not touch an ad account" in h

    def test_a_junk_page_number_does_not_500(self, client_app, stub_ads):
        stub_ads([ad()])
        assert client_app.get("/?platform=Facebook&page=abc").status_code == 200

    def test_there_is_no_separate_ads_section_in_the_nav(self, client_app, stub_ads):
        """Opening Meta should BE Meta's ads. A standalone Ads entry would make the
        platform pages mean something different from what the team means by them."""
        from app.web import nav
        group_label, _key, items = nav.SECTIONS[0][1][0]
        # The platform is the GROUP; its ads are the first page under it. Only the
        # platforms we can answer for appear. The rest are hidden behind
        # nav.VISIBLE_PLATFORMS, not deleted - PLATFORMS still carries all four.
        assert group_label == "Meta"
        assert [lbl for _h, lbl, _k, _p in items][0] == "Ads"
        groups = [g[0] for g in nav.SECTIONS[0][1]]
        assert groups[0] == "Meta" and "Ads" not in groups
        assert set(groups) <= {"Meta", "Google", "TikTok"}
        assert [lbl for lbl, _p in nav.PLATFORMS] ==             ["Consolidated", "Meta", "Google", "TikTok"]

    def test_opening_meta_shows_meta_ads(self, client_app, stub_ads):
        stub_ads([ad(name="Some Meta Ad")])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert "Some Meta Ad" in h
        assert "What to work on" in h, "the bucket bar is the ad list's own nav"

    def test_the_meta_entry_stays_highlighted_on_its_ad_list(self, client_app, stub_ads):
        import re
        stub_ads([ad()])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        side = re.search(r'<aside class="side">(.*?)</aside>', h, re.S).group(1)
        assert re.findall(r'<a href="([^"]*)" class="on"', side) == ["/?platform=Facebook"]

    def test_the_client_roll_up_is_a_tab_away(self, client_app, sample_sweep, stub_ads):
        stub_ads([ad()])
        h = client_app.get("/?platform=Facebook&view=queue").data.decode("utf-8")
        assert "What to work on" not in h, "that is the client board"
        assert "META CPL" in h.upper()

    def test_the_old_ads_url_still_lands_somewhere_sensible(self, client_app):
        r = client_app.get("/ads")
        assert r.status_code == 302
        assert "platform=Facebook" in r.headers["Location"]

    def test_a_platform_with_no_ads_does_not_offer_the_tab(self, client_app, stub_ads):
        stub_ads([ad()])
        h = page_body(client_app.get("/?platform=TikTok").data.decode("utf-8"))
        assert "What to work on" not in h
        assert ">Ads</a>" not in h


class TestAdsManagerLink:
    """Every row links straight to that ad in Meta Ads Manager. `act` scopes the
    workspace and `selected_ad_ids` pre-selects the row, so it opens ready to edit
    rather than dropping someone into an account with thousands of ads."""

    def test_it_builds_the_deep_link(self):
        from app.platforms.meta import ads_manager_url
        u = ads_manager_url("1000000000000001", "10000000000000002")
        assert u.startswith("https://adsmanager.facebook.com/adsmanager/manage/ads?")
        assert "act=1000000000000001" in u
        assert "selected_ad_ids=10000000000000002" in u

    def test_the_link_is_the_plain_two_parameter_form_that_ads_manager_loads(self):
        from app.platforms.meta import ads_manager_url
        u = ads_manager_url("1000000000000001", "10000000000000002")
        assert u == ("https://adsmanager.facebook.com/adsmanager/manage/ads"
                     "?act=1000000000000001&selected_ad_ids=10000000000000002")
        for gone in ("filter_set", "date=", "nav_entry_point"):
            assert gone not in u

    def test_an_act_prefix_is_stripped(self):
        from app.platforms.meta import ads_manager_url
        assert "act=123&" in ads_manager_url("act_123", "456")

    def test_a_missing_or_bad_id_gives_no_link_at_all(self):
        """A link that opens the wrong account, or an account with nothing selected,
        is worse than no link - it looks like it worked."""
        from app.platforms.meta import ads_manager_url
        assert ads_manager_url(None, "456") is None
        assert ads_manager_url("123", None) is None
        assert ads_manager_url("abc", "456") is None
        assert ads_manager_url("123", "not-an-id") is None
        assert ads_manager_url("", "") is None

    def test_the_row_links_out_to_meta(self, client_app, stub_ads):
        stub_ads([dict(ad(), account_id="111", ad_id="222")])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert "adsmanager.facebook.com" in h
        assert "act=111" in h and "selected_ad_ids=222" in h

    def test_it_opens_in_a_new_tab_without_handing_over_the_opener(self, client_app, stub_ads):
        """target=_blank without rel=noopener lets the opened page reach back at
        window.opener."""
        stub_ads([dict(ad(), account_id="111", ad_id="222")])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert 'target="_blank" rel="noopener noreferrer"' in h

    def test_a_row_we_cannot_link_still_renders_its_name(self, client_app, stub_ads):
        stub_ads([dict(ad(name="Nameless"), account_id=None, ad_id="222")])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert "Nameless" in h and "adsmanager.facebook.com" not in h

    def test_the_destination_is_distinguishable_from_our_own_links(self, client_app, stub_ads):
        """The ad name leaves the app; the client name does not. They must not look
        the same."""
        stub_ads([dict(ad(client="Acme"), account_id="111", ad_id="222")])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert "opens Meta Ads Manager" in h
        assert "/ad-review?client=Acme" in h


class TestUrgencySortDirectionIsReal:
    """It used to sort by direction and then re-sort with a fixed key, discarding it.
    The header still flipped aria-sort and the arrow, so a screen reader was told the
    table had reordered when nothing had moved."""

    def _rows(self):
        return av.decorate([ad(action="cut", spend=900.0, name="c-big"),
                            ad(action="cut", spend=50.0, name="c-small"),
                            ad(action="scale", spend=10.0, name="s")])

    def test_ascending_is_rarest_verdict_first_then_most_urgent(self):
        out, _, _ = av.sort_rows(self._rows(), "urgency", "asc")
        assert [r["ad_name"] for r in out] == ["s", "c-big", "c-small"]

    def test_descending_actually_reverses(self):
        out, _, _ = av.sort_rows(self._rows(), "urgency", "desc")
        assert [r["ad_name"] for r in out] == ["c-small", "c-big", "s"]

    def test_the_most_frequent_verdict_sits_last(self):
        rows = av.decorate([ad(action="fix_targeting", name=f"a{i}") for i in range(5)] + [ad(action="cut", name=f"c{i}") for i in range(2)])
        out, _, _ = av.sort_rows(rows, "urgency", None)
        assert [r["action"] for r in out] == ["cut"] * 2 + ["fix_targeting"] * 5

    def test_the_two_directions_differ(self):
        a, _, _ = av.sort_rows(self._rows(), "urgency", "asc")
        d, _, _ = av.sort_rows(self._rows(), "urgency", "desc")
        assert [r["ad_name"] for r in a] != [r["ad_name"] for r in d]


class TestCampaignGrouping:

    def _rows(self):
        return av.decorate([
            ad(name="A", campaign="Cheap", campaign_id="c1", spend=100.0, leads=10),
            ad(name="B", campaign="Cheap", campaign_id="c1", spend=100.0, leads=10),
            ad(name="C", campaign="Dear", campaign_id="c2", spend=900.0, leads=3),
        ])

    def test_it_groups_by_campaign(self):
        g = av.by_campaign(self._rows())
        assert {x["name"] for x in g} == {"Cheap", "Dear"}
        assert sum(x["count"] for x in g) == 3

    def test_cost_per_lead_pools_within_the_campaign(self):
        g = {x["name"]: x for x in av.by_campaign(self._rows())}
        assert g["Cheap"]["cpl"] == pytest.approx(200 / 20)
        assert g["Dear"]["cpl"] == pytest.approx(900 / 3)

    def test_worst_campaign_comes_first(self):
        assert av.by_campaign(self._rows())[0]["name"] == "Dear"

    def test_a_campaign_with_no_leads_sorts_last_not_first(self):
        rows = av.decorate([ad(name="A", campaign="Known", campaign_id="c1",
                               spend=100.0, leads=5),
                            ad(name="B", campaign="Silent", campaign_id="c2",
                               spend=50.0, leads=0)])
        g = av.by_campaign(rows)
        assert g[0]["name"] == "Known", "unknown is not the same as expensive"
        assert g[-1]["cpl"] is None

    def test_ads_missing_a_campaign_are_kept_and_labelled(self):
        """Dropping them would hide ads from triage - the exact silent loss this
        codebase keeps paying for."""
        rows = av.decorate([ad(name="A", campaign=None, campaign_id=None)])
        g = av.by_campaign(rows)
        assert len(g) == 1 and g[0]["name"] == "No campaign recorded"

    def test_it_counts_what_needs_doing_per_campaign(self):
        rows = av.decorate([ad(name="A", action="cut", campaign_id="c1"),
                            ad(name="B", action="hold", campaign_id="c1")])
        assert av.by_campaign(rows)[0]["needs_action"] == 1

    def test_within_a_campaign_the_urgent_expensive_ad_is_first(self):
        rows = av.decorate([ad(name="quiet", action="hold", spend=10.0, campaign_id="c1"),
                            ad(name="small", action="cut", spend=50.0, campaign_id="c1"),
                            ad(name="big", action="cut", spend=900.0, campaign_id="c1")])
        assert [a["ad_name"] for a in av.by_campaign(rows)[0]["ads"]] == ["big", "small", "quiet"]

    def test_you_can_filter_to_one_campaign(self):
        rows = self._rows()
        out = av.apply_filters(rows, {"bucket": "all", "campaign": "Dear"})
        assert [r["ad_name"] for r in out] == ["C"]

    def test_search_reaches_campaign_names(self):
        out = av.apply_filters(self._rows(), {"bucket": "all", "q": "dear"})
        assert len(out) == 1

    def test_the_dropdown_lists_campaigns(self):
        assert av.facets(self._rows())["campaign"] == ["Cheap", "Dear"]


class TestCampaignSorting:

    def _groups(self):
        return [{"name": "Big", "spend": 48000.0, "cpl": 1935.0, "count": 19, "needs_action": 6},
                {"name": "Tiny", "spend": 298.0, "cpl": 298.0, "count": 8, "needs_action": 0},
                {"name": "Quiet", "spend": 5000.0, "cpl": None, "count": 4, "needs_action": 1}]

    def test_the_default_is_money_at_stake(self):
        out, key, _ = av.sort_campaigns(self._groups(), None, None)
        assert key == "spend"
        assert [g["name"] for g in out] == ["Big", "Quiet", "Tiny"]

    def test_you_can_still_rank_by_cost_per_lead(self):
        out, _, _ = av.sort_campaigns(self._groups(), "cpl", None)
        assert [g["name"] for g in out][:2] == ["Big", "Tiny"]

    def test_a_campaign_with_no_leads_sorts_last_not_first(self):
        out, _, _ = av.sort_campaigns(self._groups(), "cpl", None)
        assert out[-1]["name"] == "Quiet", "unknown is not the same as expensive"

    def test_you_can_rank_by_how_much_work_is_inside(self):
        out, _, _ = av.sort_campaigns(self._groups(), "todo", None)
        assert out[0]["name"] == "Big"

    def test_a_junk_sort_key_falls_back(self):
        out, key, _ = av.sort_campaigns(self._groups(), "nonsense", None)
        assert key == "spend" and len(out) == 3


class TestCampaignViewPage:
    @pytest.fixture
    def client_app(self):
        from app.web.app import app
        app.config.update(TESTING=True)
        return app.test_client()

    def test_the_view_renders_groups_not_rows(self, client_app, stub_ads):
        stub_ads([ad(name="A", campaign="Camp A", campaign_id="c1"),
                  ad(name="B", campaign="Camp B", campaign_id="c2")])
        h = client_app.get("/?platform=Facebook&view=campaign").data.decode("utf-8")
        assert "Camp A" in h and "Camp B" in h
        assert '<tr class="a-cut">' not in h, "the flat ad table must not render here"

    def test_the_bucket_bar_narrows_the_campaign_list(self, client_app, stub_ads):
        """A campaign's spend is the CAMPAIGN's. Summing only its actionable ads
        understates exactly the number this view exists to surface."""
        stub_ads([ad(name="A", action="cut", spend=100.0, campaign_id="c1", campaign="C"),
                  ad(name="B", action="hold", spend=900.0, campaign_id="c1", campaign="C")])
        h = client_app.get("/?platform=Facebook&view=campaign").data.decode("utf-8")
        # The tabs above this list used to be inert here: clicking Cut changed the URL
        # and nothing on the page. They filter now, so a bucket shows the campaigns
        # holding that work. Each campaign's own totals are still the whole
        # campaign's, which is what the card says.
        assert "$1,000" in h or "$600" in h

    def test_it_still_respects_the_other_filters(self, client_app, stub_ads):
        stub_ads([ad(name="A", manager="Ann", campaign="Hers", campaign_id="c1"),
                  ad(name="B", manager="Bob", campaign="His", campaign_id="c2")])
        h = client_app.get("/?platform=Facebook&view=campaign&am=Ann").data.decode("utf-8")
        # Scope to the rendered groups: the campaign dropdown legitimately lists
        # every campaign name, so a bare substring check would always find "His".
        import re
        # The campaign name now sits in the grid's name cell, as it does on the
        # client list - same markup, so the two rungs read the same way.
        names = re.findall(r'<span class="nm">.*?<b>(.*?)</b>', h, re.S)
        assert [n.strip() for n in names] == ["Hers"]

    def test_a_toggle_offers_both_lenses(self, client_app, stub_ads):
        """Ads and campaigns are two ways of looking at the same data, so they sit in
        one control - not mixed in with the client roll-ups, which answer a different
        question."""
        import re
        stub_ads([ad()])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        lens = re.search(r'<div class="vmenu"[^>]*>.*?</div>', h, re.S)
        assert lens, "the View by menu must render"
        labels = re.findall(r'>(By [a-z ]+)</a>', lens.group(0))
        # By client is second - it is the next thing anyone wants after the ads.
        assert labels[:3] == ["By ads", "By client", "By campaigns"]
        assert 'aria-current="true"' in lens.group(0)

    def test_the_toggle_is_not_duplicated_in_the_view_tabs(self, client_app, stub_ads):
        import re
        stub_ads([ad()])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        tabs = re.search(r'<div class="vmenu"[^>]*>.*?</div>', h, re.S).group(0)
        # One menu now, so "By campaigns" appears in it exactly once.
        assert tabs.lower().count("by campaigns") == 1

    def test_the_toggle_marks_the_campaign_lens_when_on_it(self, client_app, stub_ads):
        import re
        stub_ads([ad()])
        h = client_app.get("/?platform=Facebook&view=campaign").data.decode("utf-8")
        lens = re.search(r'<div class="vmenu"[^>]*>.*?</div>', h, re.S).group(0)
        assert 'aria-current="true"' in lens.split("By campaigns")[0][-120:]

    def test_filtering_from_the_campaign_lens_stays_on_campaigns(self, client_app, stub_ads):
        """The filter form must carry the lens you are looking through.

        A hardcoded view=ads in the hidden field meant every search, every dropdown
        and the Apply button silently dropped you back to the flat ad list - the
        toggle worked, and then the first thing you did with it undid it. The links
        all carried view=campaign, so nothing in the link-level tests could see it.
        """
        import re
        stub_ads([ad(campaign="Camp A", campaign_id="c1")])
        h = client_app.get("/?platform=Facebook&view=campaign").data.decode("utf-8")
        form = re.search(r'<form class="filters".*?</form>', h, re.S).group(0)
        hidden = re.findall(r'name="view" value="([^"]*)"', form)
        assert hidden == ["campaign"], f"form would submit view={hidden}"

    def test_the_campaign_lens_offers_campaign_sorts_on_mobile(self, client_app, stub_ads):
        """On a phone the header row is display:none, so the form's select IS the
        sort control. Offering the ad sort keys there sends a key sort_campaigns
        rejects, and the order silently snaps back to spend."""
        import re
        stub_ads([ad(campaign="Camp A", campaign_id="c1")])
        h = client_app.get("/?platform=Facebook&view=campaign").data.decode("utf-8")
        form = re.search(r'<form class="filters".*?</form>', h, re.S).group(0)
        menu = re.search(r'<select name="sort".*?</select>', form, re.S)
        offered = set(re.findall(r'<option value="([^"]*)"', menu.group(0)))
        assert offered == set(av.CAMPAIGN_SORTS), f"offered {sorted(offered)}"

    def test_every_campaign_sort_key_has_a_label(self):
        """The template used to hold its own label dict. Adding a key to
        CAMPAIGN_SORTS without adding it there raised KeyError mid-render."""
        assert set(av.CAMPAIGN_SORT_LABELS) == set(av.CAMPAIGN_SORTS)


# --- the LLM column ---------------------------------------------------------------
LATEST = {
    "vertical": {"value": "hvac", "source": "llm", "at": "2026-09-04T10:00:00+00:00"},
    "description": {"hook": "rusted unit", "format": "before_after",
                    "concept": "Upgrade old AC for rebates", "on_screen_offer": "REBATES UP TO $2,600",
                    "at": "2026-09-04T10:00:00+00:00"},
    "fit_checks": {"financing": {"offer": "financing", "exemplar_client": "Rival", "fits": False,
                                 "why": "no financing in their copy", "at": "2026-09-04T10:00:00+00:00"}},
    "suggestion": {"action": "try_concept", "reason": "Nothing in this account runs a rebate offer."},
}


class TestLLMSections:
    def test_only_categories_with_an_answer_appear_in_order(self):
        secs = av.llm_sections(LATEST)
        assert [s["key"] for s in secs] == ["vertical", "description", "fit_checks", "suggestion"]
        assert secs[0]["meta"] == "from the model, 4 Sep"
        assert ("format", "before after") in secs[1]["lines"]
        assert secs[2]["meta"] == "1 asked"
        assert secs[2]["lines"][0] == ("financing offer (from Rival)", "no - no financing in their copy")
        assert secs[3]["meta"] == "Take winning offer from similar client"

    def test_a_json_string_is_parsed_and_nothing_is_nothing(self):
        assert av.llm_sections(json.dumps(LATEST))[0]["key"] == "vertical"
        assert av.llm_sections(None) == [] and av.llm_sections({}) == []
        assert av.llm_sections("not json") == []


class TestTheLLMColumn:
    def test_an_ad_with_answers_gets_an_eye_and_a_panel(self, client_app, stub_ads):
        stub_ads([ad(name="Seen", llm_latest=LATEST)])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert '<th scope="col" class="llmc"' in h
        assert 'class="eye" aria-label="LLM analysis for this ad"' in h
        assert "Creative description" in h and "Upgrade old AC for rebates" in h
        assert "Fit checks" in h and "financing offer (from Rival)" in h

    def test_an_ad_without_answers_gets_a_dimmed_icon_and_no_panel(self, client_app, stub_ads):
        stub_ads([ad(name="Unseen")])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert 'class="eye dim"' in h
        assert 'class="llmp"' not in h

    def test_the_column_sits_last_after_frequency(self, client_app, stub_ads):
        stub_ads([ad(name="A")])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        head = h[h.index("<thead>"):h.index("</thead>")]
        assert head.rfind("Freq") < head.rfind('class="llmc"')


# --- short in the cell, full on hover ----------------------------------------------
def heads(html: str) -> list[str]:
    head = re.search(r"<thead>(.*?)</thead>", html, re.S)
    out = []
    for th in re.findall(r"<th[ >].*?</th>", head.group(1), re.S):
        label = re.sub(r"<[^>]+>", " ", th).replace("&#9650;", "").replace("&#9660;", "")
        out.append(" ".join(label.split()))
    return out


def cell(html: str, cls: str) -> str:
    m = re.search(r'<td class="%s"[^>]*>(.*?)</td>' % cls, html, re.S)
    assert m, f"no <td class={cls!r}> in the page"
    return m.group(1)


class TestShortInTheCellFullOnHover:

    ROW = dict(name="Seen", action="fix_targeting", cpm=80.0,
               suggestion_action="try_concept",
               suggestion_reason="Nothing in this account runs a 'free estimate' offer, and it is working for Harbor Air Dallas at 19.30% against these ads' 3.06%. Worth testing one.",
               creative_concept="Upgrade old AC for rebates", creative_format="before_after",
               creative_hook="a rusted outdoor unit", creative_offer="REBATES UP TO $2,600")

    def test_the_columns_run_verdict_ad_client_ai_tips_warnings_creative(self, client_app, stub_ads):
        stub_ads([ad(**self.ROW)])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert heads(h)[:7] == ["Verdict", "Status", "Ad", "Client", "Suggestions", "Warnings", "Creative"]
        assert heads(h)[-4:] == ["Freq", "All-clicks click-thru", "LP views of clicks", "LLM"]

    def test_the_verdict_cell_holds_the_pill_and_its_reason_only(self, client_app, stub_ads, monkeypatch):
        from app import config
        monkeypatch.setattr(config, "ENABLE_SANITY_BANDS", True)
        stub_ads([ad(**self.ROW)])
        vd = cell(client_app.get("/?platform=Facebook").data.decode("utf-8"), "vdc")
        assert 'class="vd v-fix_targeting"' in vd, "coloured by action, so every label gets a bubble"
        assert "Audience is expensive" in vd and "because" in vd
        for gone in ('class="san"', 'class="sug"', 'class="cc"', "Harbor Air", "Upgrade old AC"):
            assert gone not in vd, f"{gone} must not sit in the verdict cell"

    def test_the_ai_tip_is_the_short_phrase_with_the_sentence_on_hover(self, client_app, stub_ads):
        stub_ads([ad(**self.ROW)])
        tip = cell(client_app.get("/?platform=Facebook").data.decode("utf-8"), "tipc")
        assert 'class="tip-k">Take winning offer from similar client<' in tip
        assert 'class="pop-body"' in tip and "Harbor Air Dallas at 19.30%" in tip

    def test_warnings_are_chips_with_the_numbers_on_hover(self, client_app, stub_ads, monkeypatch):
        from app import config
        monkeypatch.setattr(config, "ENABLE_SANITY_BANDS", True)
        stub_ads([ad(**self.ROW)])
        w = cell(client_app.get("/?platform=Facebook").data.decode("utf-8"), "warnc")
        assert 'class="san">CPM<' in w
        assert "$80.00" in w and "$50.00" in w, "this ad and the target, on hover"

    def test_no_warning_means_an_empty_cell(self, client_app, stub_ads, monkeypatch):
        from app import config
        monkeypatch.setattr(config, "ENABLE_SANITY_BANDS", True)
        stub_ads([ad(name="Calm", cpm=30.0, ctr=0.02)])
        w = cell(client_app.get("/?platform=Facebook").data.decode("utf-8"), "warnc")
        assert w.strip() == ""

    def test_the_creative_is_an_icon_with_the_description_on_hover(self, client_app, stub_ads):
        stub_ads([ad(**self.ROW)])
        c = cell(client_app.get("/?platform=Facebook").data.decode("utf-8"), "crc")
        assert 'class="crb"' in c and "<svg" in c
        assert "before after" in c and "Upgrade old AC for rebates" in c and "REBATES UP TO $2,600" in c

    def test_an_ad_with_no_description_and_no_tip_says_none_in_both_cells(self, client_app, stub_ads):
        """None is a value: a grey 'none' and a struck film icon, each with its reason."""
        stub_ads([ad(name="Plain")])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert 'class="tip-k none">none<' in cell(h, "tipc")
        assert 'class="crb missing"' in cell(h, "crc")

    def test_the_campaign_view_carries_the_same_cells(self, client_app, stub_ads):
        stub_ads([ad(**self.ROW, campaign="Camp A", campaign_id="c1")])
        h = client_app.get("/?platform=Facebook&view=campaign").data.decode("utf-8")
        assert 'class="tiph">Suggestions</span>' in h and 'class="wrnh">Warnings</span>' in h
        assert 'class="vd v-fix_targeting"' in h
        assert 'data-l="Suggestions"' in h and 'class="tip-k">Take winning offer from similar client<' in h
        assert 'data-l="Creative"' in h and 'class="crb"' in h
        assert 'class="sug"' not in h and 'class="cc"' not in h

    def test_the_client_list_has_the_three_columns_too(self):
        """The client grid renders only on live data (never on the sample board), so the
        partial is rendered directly with the context the dashboard gives it."""
        from flask import render_template
        from app.web.app import app
        with app.test_request_context("/?platform=Facebook&view=queue"):
            h = render_template("_clients.html", rows=[], client_ads={}, is_manager=False,
                                window=7, ad_sort="urgency", ad_dir=None, ad_sorts=av.SORTS)
        assert 'class="tiph">Suggestions</span>' in h
        assert 'class="wrnh">Warnings</span>' in h
        assert 'class="crh" title="Creative description">Creative</span>' in h


class TestNoneIsAValue:
    """An ad with no tip says why; an ad with no description says why. Code only."""

    def test_no_tip_renders_a_none_bubble_with_the_stored_reason(self, client_app, stub_ads):
        stub_ads([ad(name="Quiet", action="watch", suggestion_note="The verdict is 'watch'. Tips are only made for ads whose verdict calls for a change, so there is nothing to suggest here.")])
        # a Watch ad sits outside the default "needs a decision" pile
        t = cell(client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8"), "tipc")
        assert 'class="tip-k none">none<' in t
        assert "nothing to suggest here" in t

    def test_an_older_row_without_a_note_still_gets_a_reason(self):
        r = av.decorate([ad(action="hold")])[0]
        assert "Too early to judge" in r["tip_note"]
        r = av.decorate([ad(action="cut", ns_cpm=None)])[0]
        assert "No comparable group" in r["tip_note"]
        r = av.decorate([ad(action="cut", ns_cpm=12.0)])[0]
        assert "withheld" in r["tip_note"] or "lacks" in r["tip_note"]

    def test_no_description_is_a_struck_film_icon_with_the_reason(self, client_app, stub_ads):
        stub_ads([ad(name="Plain", spend=40.0, image_hash="h1")])
        c = cell(client_app.get("/?platform=Facebook").data.decode("utf-8"), "crc")
        assert 'class="crb missing"' in c and "<svg" in c
        assert "Under $100 spent" in c

    def test_no_asset_at_all_says_so(self):
        r = av.decorate([ad(spend=500.0)])[0]
        assert "no media id and no image hash" in r["creative_note"]

    def test_many_warnings_collapse_to_one_chip(self, client_app, stub_ads, monkeypatch):
        from app import config
        monkeypatch.setattr(config, "ENABLE_SANITY_BANDS", True)
        stub_ads([ad(name="Bad", cpm=80.0, ctr=0.004, clicks_all=50, impressions=100_000)])
        w = cell(client_app.get("/?platform=Facebook").data.decode("utf-8"), "warnc")
        assert re.search(r'class="san">\d warnings<', w)
        assert w.count('class="san"') == 1, "one chip, the list is the hover"
        assert "CPM" in w and "against" in w

    def test_the_pill_is_the_hover_target_for_its_reason(self, client_app, stub_ads):
        stub_ads([ad(name="A", action="landing_page", reason="because")])
        vd = cell(client_app.get("/?platform=Facebook").data.decode("utf-8"), "vdc")
        assert ">Improve landing page content<" in vd, "a legacy row reads as its successor"
        assert 'class="just vpill" tabindex="0"><span class="vd v-landing_page">' in vd and 'title=' not in vd
        assert '<span class="jbody">because</span>' in vd and "jbtn" not in vd


class TestTheAITipFilter:
    def _rows(self):
        return [ad(name="c", suggestion_action="try_concept"),
                ad(name="t", suggestion_action="transfer_element"),
                ad(name="n")]

    def test_any_none_and_a_kind(self):
        rows = self._rows()
        assert [r["ad_name"] for r in av.apply_filters(rows, {"bucket": "all", "tip": "any"})] == ["c", "t"]
        assert [r["ad_name"] for r in av.apply_filters(rows, {"bucket": "all", "tip": "none"})] == ["n"]
        assert [r["ad_name"] for r in av.apply_filters(rows, {"bucket": "all", "tip": "transfer_element"})] == ["t"]
        assert len(av.apply_filters(rows, {"bucket": "all", "tip": ""})) == 3

    def test_the_facet_lists_the_states_then_the_kinds_present(self):
        f = av.facets(av.decorate(self._rows()))
        assert f["tip"][:2] == [("any", "Has a suggestion"), ("none", "No suggestion")]
        assert ("try_concept", "Take winning offer from similar client") in f["tip"]
        assert ("copy_variant", "Take ideas from same creative elsewhere") in f["tip"], \
            "every kind is offered, so the option exists before its first tip"

    def test_the_form_offers_it_on_the_ads_page_and_the_grouped_view(self, client_app, stub_ads):
        stub_ads(self._rows())
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert 'name="tip"' in h and ">Has a suggestion<" in h
        h = client_app.get("/?platform=Facebook&view=campaign&tip=any").data.decode("utf-8")
        assert 'name="tip"' in h


class TestClientTips:

    def _row(self, name, action, reason, key=None, source="e1"):
        return {"ad_id": name, "ad_name": name, "suggestion_action": action,
                "suggestion_reason": reason, "suggestion_source": source, "suggestion_key": key}

    def test_the_same_tip_on_two_ads_is_one_entry_naming_both(self):
        rows = [self._row("A", "try_concept", "tune-up for Polar Heating: 22% opt-in", "try_concept|e1|opt_in|tune_up"),
                self._row("B", "try_concept", "tune-up for Polar Heating: 22% opt-in", "try_concept|e1|opt_in|tune_up")]
        out = av.client_tips(rows)
        assert len(out) == 1 and len(out[0]["entries"]) == 1
        assert out[0]["entries"][0]["ads"] == ["A", "B"]

    def test_the_same_source_on_two_metrics_is_one_entry(self):
        rows = [self._row("A", "try_concept", "tune-up for Polar Heating: 22% opt-in", "try_concept|Polar Heating|tune_up"),
                self._row("B", "try_concept", "tune-up for Polar Heating: $23 per 1,000 views", "try_concept|Polar Heating|tune_up")]
        out = av.client_tips(rows)
        assert len(out[0]["entries"]) == 1 and out[0]["entries"][0]["ads"] == ["A", "B"]

    def test_groups_follow_the_fixed_order_with_their_headers(self):
        rows = [self._row("A", "copy_variant", "same creative", "copy_variant|e|ctr|body"),
                self._row("B", "transfer_element", "pricing", "transfer_element|e|opt_in|pricing"),
                self._row("C", "try_concept", "rebate", "try_concept|e|cpm|rebate"),
                self._row("D", "watch", None)]
        out = av.client_tips(rows)
        assert [g["key"] for g in out] == ["try_concept", "transfer_element", "copy_variant"]
        assert av.TIP_ORDER == ("try_concept", "creative_approach", "transfer_element", "copy_variant")
        assert av.TIP_HEADERS["creative_approach"] == "Take the winning creative approach from a client in the same industry"
        assert out[0]["title"] == "Take winning offer from a client in the same industry"
        assert out[1]["title"] == "Take winning idea from a client in a different industry"
        assert out[2]["title"] == "Take ideas from the same creative winning elsewhere"
        assert out[0]["label"] == "Take winning offer from similar client"

    def test_rows_without_a_key_dedupe_on_the_sentence(self):
        rows = [self._row("A", "try_concept", "same words"), self._row("B", "try_concept", "same words"),
                self._row("C", "try_concept", "other words")]
        out = av.client_tips(rows)
        assert [len(i["ads"]) for i in out[0]["entries"]] == [2, 1], "most ads first"

    def test_the_groups_render_through_jinja(self):
        from flask import render_template_string
        from app.web.app import app
        rows = [self._row("A", "try_concept", "r", "try_concept|e|opt_in|rebate")]
        with app.test_request_context("/"):
            out = render_template_string(
                "{% for g in tips %}{{ g.title }}={{ g.entries | length }}{% endfor %}",
                tips=av.client_tips(rows))
        assert out == "Take winning offer from a client in the same industry=1"


class TestMergedClientTips:

    def _row(self, name, key, ev, action="try_concept", reason="fallback"):
        return {"ad_id": name, "ad_name": name, "suggestion_action": action, "suggestion_key": key,
                "suggestion_reason": reason, "suggestion_source": "e", "suggestion_evidence": ev}

    def test_the_offer_cell_lists_the_winners_own_words(self):
        k = "try_concept|Polar Heating|tune_up"
        base = {"source_client": "Polar Heating", "offer": "tune_up", "seen": True, "metric": "opt_in",
                "their_value": 0.22, "our_value": 0.13, "source_ad_name": "TUP_Free", "source_ad_id": "w1"}
        rows = [self._row("A", k, {**base, "offer_text": "FREE CPS HVAC TUNE-UP ($900 VALUE SERVICE)",
                                   "offer_headline": "FREE CPS HVAC TUNE-UP \u2014 $900 VALUE!",
                                   "offer_copy": ["FREE CPS HVAC TUNE-UP ($900 VALUE SERVICE)", "Coil & Blower Cleaning included"]}),
                self._row("B", k, {**base, "source_ad_id": "w2", "source_ad_name": "TUP_Two", "offer_text": "$49 TUNE-UP, NO SERVICE FEE",
                                   "offer_copy": ["Only $49 for a full tune-up."]})]
        e = av.client_tips(rows)[0]["entries"][0]
        assert e["final"] == [{"t": "Create an ad with a Tune up offer for this client"}]
        assert e["what"] == [{"h": "What is in the reference ad?"}, {"sp": True}, {"h": "Winning offer:"}, {"t": "Tune up"}, {"sp": True},
                             {"b": ["In the creative: 'FREE CPS HVAC TUNE-UP ($900 VALUE SERVICE)'",
                                    "In the creative: '$49 TUNE-UP, NO SERVICE FEE'",
                                    "Headline: 'FREE CPS HVAC TUNE-UP \u2014 $900 VALUE!'",
                                    "In the copy: 'FREE CPS HVAC TUNE-UP ($900 VALUE SERVICE)'",
                                    "In the copy: 'Coil & Blower Cleaning included'",
                                    "In the copy: 'Only $49 for a full tune-up.'"]}]
        lines = e["reason"].split(chr(10))
        assert lines[2] == "Their offer: 'FREE CPS HVAC TUNE-UP ($900 VALUE SERVICE)'" and lines[3] == "Their offer: '$49 TUNE-UP, NO SERVICE FEE'"
        assert lines[-2] == "Worth testing one." and lines[-1].startswith("Referenced ad")

    def test_older_evidence_reads_the_winners_row_for_the_words(self):
        k = "try_concept|Polar Heating|tune_up"
        ev = {"source_client": "Polar Heating", "offer": "tune_up", "seen": True, "metric": "opt_in",
              "their_value": 0.22, "our_value": 0.13, "source_ad_name": "TUP_Free", "source_ad_id": "w1"}
        rows = [self._row("A", k, ev)]
        assert av.offer_sources_missing(rows) == ["w1"]
        found = {"w1": {"creative_offer": "FREE CPS HVAC TUNE-UP ($900 VALUE SERVICE)", "title": "Book today",
                        "body": "FREE tune-up worth $900. We are family owned."}}
        e = av.client_tips(rows, offer_details=found)[0]["entries"][0]
        assert {"b": ["In the creative: 'FREE CPS HVAC TUNE-UP ($900 VALUE SERVICE)'", "In the copy: 'FREE tune-up worth $900.'"]} in e["what"]
        assert "Seen on screen in their video." not in str(e["what"])
        # nothing to read: the old cell, unchanged
        e0 = av.client_tips(rows)[0]["entries"][0]
        assert e0["what"] == [{"h": "What is in the reference ad?"}, {"sp": True}, {"h": "Winning offer:"}, {"t": "Tune up"}], "no filler line when there are no words to show"
        assert av.offer_sources_missing([self._row("B", k, {**ev, "offer_copy": ["x"]})]) == []

    def test_two_metrics_fold_into_one_sentence(self):

        k = "try_concept|Polar Heating|tune_up"
        rows = [self._row(f"A{i}", k, {"source_client": "Polar Heating", "offer": "tune_up", "seen": True,
                                       "metric": "opt_in", "their_value": 0.2202, "our_value": 0.1373}) for i in range(3)]
        rows.append(self._row("B", k, {"source_client": "Polar Heating", "offer": "tune_up", "seen": True,
                                       "metric": "cpm", "their_value": 23.20, "our_value": 75.59}))
        out = av.client_tips(rows)
        assert len(out[0]["entries"]) == 1
        e = out[0]["entries"][0]
        assert e["reason"] == ("This account is missing an ad that runs a 'tune up' offer.\n"
                               "It is working for Polar Heating: $23.20 CPM against these ads' $75.59 "
                               "and 22.02% opt-in rate against these ads' 13.73%.\n"
                               "Worth testing one.")
        assert len(e["ads"]) == 4

    def test_differing_own_figures_show_as_a_range(self):
        k = "try_concept|Polar Heating|tune_up"
        rows = [self._row("A", k, {"source_client": "Polar Heating", "offer": "tune_up", "metric": "opt_in", "their_value": 0.22, "our_value": 0.05}),
                self._row("B", k, {"source_client": "Polar Heating", "offer": "tune_up", "metric": "opt_in", "their_value": 0.22, "our_value": 0.13})]
        e = av.client_tips(rows)[0]["entries"][0]
        assert "22.00% opt-in rate against these ads' 5.00% to 13.00%" in e["reason"]

    def test_transfer_advice_variants_are_listed_under_one_entry(self):
        k = "transfer_element|Foxy|offer_structure|Enjoy $600 OFF"
        base = {"source_client": "Foxy", "source_vertical": "flooring", "element": "offer_structure",
                "quote": "Enjoy $600 OFF", "metric": "opt_in", "their_value": 0.1538, "our_value": 0.0617}
        rows = [self._row("A", k, {**base, "apply": "Combine financing with a dollar discount."}, action="transfer_element"),
                self._row("B", k, {**base, "our_value": 0.0, "apply": "Replace the monthly price with a layered offer."}, action="transfer_element"),
                self._row("C", k, {**base, "apply": "Combine financing with a dollar discount."}, action="transfer_element")]
        g = av.client_tips(rows)[0]
        assert g["key"] == "transfer_element" and len(g["entries"]) == 1
        e = g["entries"][0]
        assert e["advice"] == ["Combine financing with a dollar discount."]
        assert "Their words: 'Enjoy $600 OFF'" in e["reason"] and "against these ads' 0.00% to 6.17%" in e["reason"]

    def test_a_same_creative_entry_names_where_and_what_differs(self):
        rows = [self._row("A", "copy_variant|t1", {"source_client": "Mine", "same_account": True, "metric": "ctr",
                                                    "their_value": 0.03, "our_value": 0.01, "source_ad_name": "Twin",
                                                    "diffs": [{"label": "the audience type", "theirs": "lla", "ours": "open_demo"}]}, action="copy_variant")]
        e = av.client_tips(rows)[0]["entries"][0]
        assert e["reason"].startswith("The same creative runs in this account with better results: 3.00% click-through rate (link clicks) against these ads' 1.00%.")
        assert "What differs: the audience type." in e["reason"]
        assert e["reason"].split("\n")[-1] == "Referenced ad: Twin"

    def test_rows_without_evidence_keep_their_own_sentence(self):
        rows = [self._row("A", "try_concept|X|rebate", None, reason="old sentence")]
        assert av.client_tips(rows)[0]["entries"][0]["reason"] == "old sentence"

    def test_a_merged_entry_renders_its_advice_list_through_jinja(self):
        """Walks the dict the way ad_review.html does (reason, advice, ads), so a key the
        template cannot reach fails here and not on the live client page."""
        from flask import render_template_string
        from app.web.app import app
        k = "transfer_element|Foxy|offer_structure|Enjoy $600 OFF"
        base = {"source_client": "Foxy", "source_vertical": "flooring", "element": "offer_structure",
                "quote": "Enjoy $600 OFF", "metric": "opt_in", "their_value": 0.15, "our_value": 0.06}
        rows = [self._row("A", k, {**base, "apply": "Combine financing with a discount."}, action="transfer_element"),
                self._row("B", k, {**base, "apply": "Layer the offer."}, action="transfer_element")]
        with app.test_request_context("/"):
            out = render_template_string(
                "{% for g in tips %}{% for t in g.entries %}{{ t.reason[:12] }}|"
                "{% if t.advice %}<ul class=\"adv\">{% for a in t.advice %}<li>{{ a }}</li>{% endfor %}</ul>{% endif %}"
                "|{{ t.ads | length }}{% endfor %}{% endfor %}",
                tips=av.client_tips(rows))
        assert out == 'Foxy (floori|<ul class="adv"><li>Combine financing with a discount.</li></ul>|2'

    def test_a_creative_approach_entry_carries_the_advantage_note_and_the_hypothesis(self):
        k = "creative_approach|Harbor Air Dallas"
        ev = {"source_client": "Harbor Air Dallas", "source_ad_name": "Harbor_vid", "metric": "ctr", "their_value": 0.12,
              "our_value": 0.01, "concept": "Warehouse showcase", "dynamic": True,
              "diffs": [{"label": "the hook", "theirs": "A man on a forklift", "ours": "x"},
                        {"label": "the main content", "theirs": "He walks the warehouse", "ours": "y"}],
              "likely_because": "Likely because the price is said in the first second.",
              "likely_evidence": "'only $39.99 a month'"}
        rows = [self._row("A", k, ev, action="creative_approach")]
        e = av.client_tips(rows)[0]["entries"][0]
        assert e["final"] == [{"t": "Copy the most likely reason why this ad's creative approach is working, which is "
                                    "likely because the price is said in the first second."},
                              {"t": "Evidence: 'only $39.99 a month'"}]
        assert e["what"] == [{"h": "What is in the reference ad?"}, {"sp": True}, {"h": "Creative: 'Warehouse showcase':"}, {"sp": True},
                             {"b": ["the hook: 'A man on a forklift'", "the main content: 'He walks the warehouse'"]},
                             {"sp": True}, {"t": av.ADVANTAGE_NOTE}]
        lines = e["reason"].split(chr(10))
        assert lines[-1].startswith("Referenced ad:")
        assert lines[-4:-1] == ["Likely because the price is said in the first second.", "Evidence: 'only $39.99 a month'", av.ADVANTAGE_NOTE]

    def test_the_hover_lists_the_main_content_and_the_one_offer(self):
        secs = av.llm_sections({"description": {"hook": "h", "main_content": "m", "format": "talking_head",
                                                 "offer": "$39.99 a month", "concept": "c", "at": None}})
        assert secs[0]["lines"] == [("hook", "h"), ("main content", "m"), ("format", "talking head"),
                                    ("offer", "$39.99 a month"), ("concept", "c")]
        old = av.llm_sections({"description": {"hook": "h", "concept": "c", "on_screen_offer": "REBATES"}})
        assert ("offer", "REBATES") in old[0]["lines"], "a description stored before 2026-09-09 still shows its offer"

    def test_a_creative_approach_entry_names_what_differs_and_their_creative(self):
        k = "creative_approach|w1"
        base = {"source_client": "Polar Heating", "concept": "Tech opens a rusted unit, price on screen",
                "diffs": [{"label": "the format", "theirs": "talking head", "ours": "slideshow"},
                          {"label": "the hook", "theirs": "price in the first second", "ours": "brand logo"}]}
        rows = [self._row("A", k, {**base, "metric": "cpm", "their_value": 20.0, "our_value": 60.0}, action="creative_approach"),
                self._row("B", k, {**base, "metric": "ctr", "their_value": 0.03, "our_value": 0.01}, action="creative_approach")]
        out = av.client_tips(rows)
        assert out[0]["key"] == "creative_approach" and len(out[0]["entries"]) == 1
        r = out[0]["entries"][0]["reason"]
        assert r.split("\n") == [
            "Polar Heating wins with a different creative approach: $20.00 CPM against these ads' $60.00 and 3.00% click-through rate (link clicks) against these ads' 1.00%.",
            "What differs: the format and the hook.",
            "Their creative 'Tech opens a rusted unit, price on screen':",
            "• the format: 'talking head'",
            "• the hook: 'price in the first second'",
        ], "no referenced-ad line when the evidence has no ad name or id"

    def test_two_winning_ads_from_one_client_are_one_entry_listing_both_creatives(self):
        k = "creative_approach|Harbor Air Dallas"
        a = {"source_client": "Harbor Air Dallas", "source_ad_id": "r1", "concept": "Warehouse inventory showcase",
             "metric": "ctr", "their_value": 0.1244, "our_value": 0.0055,
             "diffs": [{"label": "the hook", "theirs": "A man on a forklift", "ours": "x"}, {"label": "the format", "theirs": "talking_head", "ours": "b_roll"}]}
        b = {**a, "source_ad_id": "r2", "concept": "Generator season", "their_value": 0.1338, "our_value": 0.0067,
             "diffs": [{"label": "the hook", "theirs": "Boxes of generators", "ours": "x"}]}
        rows = [self._row("A", k, a, action="creative_approach"), self._row("B", k, b, action="creative_approach"),
                self._row("C", k, a, action="creative_approach")]
        out = av.client_tips(rows)
        assert len(out[0]["entries"]) == 1 and out[0]["entries"][0]["ads"] == ["A", "B", "C"]
        lines = out[0]["entries"][0]["reason"].split("\n")
        assert lines[0] == "Harbor Air Dallas wins with a different creative approach: 13.38% click-through rate (link clicks) against these ads' 0.55% to 0.67%."
        assert lines[1] == "What differs: the hook and the format."
        assert lines[2:] == ["Their creative 'Warehouse inventory showcase':", "• the hook: 'A man on a forklift'", "• the format: 'talking_head'",
                             "Their creative 'Generator season':", "• the hook: 'Boxes of generators'",
                             "Referenced ads: r1; r2 (Harbor Air Dallas)"]

    def test_a_same_creative_entry_lists_each_variable_once_and_one_referenced_ad(self):
        k = "copy_variant|Mine"
        a = {"source_client": "Mine", "same_account": True, "source_ad_id": "t1", "source_ad_name": "FQ__C11", "metric": "ctr",
             "their_value": 0.03, "our_value": 0.01,
             "diffs": [{"label": "the audience type", "theirs": "open_demo", "ours": ""}, {"label": "the spend level", "theirs": "mid", "ours": "low"}]}
        b = {**a, "source_ad_id": "t2", "source_ad_name": "FQ__C8",
             "diffs": [{"label": "the lead form", "theirs": "999", "ours": "111"}, {"label": "the spend level", "theirs": "high", "ours": "low"}]}
        rows = [self._row("A", k, a, action="copy_variant"), self._row("B", k, b, action="copy_variant")]
        lines = av.client_tips(rows)[0]["entries"][0]["reason"].split("\n")
        assert lines[1] == "What differs: the audience type, the spend level and the lead form."
        assert lines[2:] == ["• the audience type: theirs 'open_demo'", "• the spend level: theirs 'mid' / 'high'",
                             "• the lead form: theirs is a different form", "Referenced ad: FQ__C11"]

    def test_a_transfer_entry_lists_each_distinct_quote_once(self):
        k = "transfer_element|Foxy|offer_structure"
        base = {"source_client": "Foxy", "source_vertical": "flooring", "element": "offer_structure",
                "metric": "opt_in", "their_value": 0.15, "our_value": 0.06}
        rows = [self._row("A", k, {**base, "quote": "Enjoy $600 OFF"}, action="transfer_element"),
                self._row("B", k, {**base, "quote": "0 payments until 2027"}, action="transfer_element"),
                self._row("C", k, {**base, "quote": "Enjoy $600 OFF"}, action="transfer_element")]
        lines = av.client_tips(rows)[0]["entries"][0]["reason"].split("\n")
        assert lines[1:] == ["Their words: 'Enjoy $600 OFF'", "Borrow the structure, not the ad."]

    def test_the_offer_entry_ends_with_the_referenced_ad(self):
        k = "try_concept|Polar Heating|tune_up"
        rows = [self._row("A", k, {"source_client": "Polar Heating", "source_ad_id": "z1", "source_ad_name": "Fall Tune-Up $49", "offer": "tune_up",
                                   "metric": "opt_in", "their_value": 0.22, "our_value": 0.13}, action="try_concept")]
        lines = av.client_tips(rows)[0]["entries"][0]["reason"].split("\n")
        assert lines[-1] == "Referenced ad: Fall Tune-Up $49 (Polar Heating)"


class TestRankedTipsOnTheBoard:

    def _row(self, **kw):
        tips = [{"action": "copy_variant", "reason": "same creative", "source": "t1", "key": "copy_variant|t1",
                 "evidence": {"metric": "ctr", "rank": {"score": 1.1, "position": 1}}},
                {"action": "try_concept", "reason": "missing offer", "source": "e1", "key": "try_concept|Zero|tune_up",
                 "evidence": {"metric": "ctr", "source_client": "Zero", "offer": "tune_up",
                              "their_value": 0.03, "our_value": 0.01, "rank": {"score": 0.8, "position": 2}}}]
        return ad(name="A", suggestion_action="copy_variant", suggestion_reason="same creative",
                  suggestion_key="copy_variant|t1", suggestions=tips, **kw)

    def test_decorate_carries_every_tip_and_the_count(self):
        d = av.decorate([self._row()])[0]
        assert [t["label"] for t in d["tips"]] == ["Take ideas from same creative elsewhere", "Take winning offer from similar client"]
        assert d["tips"][1]["owner"] == "Ads manager" and d["tips"][0]["rank"]["position"] == 1
        assert d["suggestion_label"] == "Take ideas from same creative elsewhere" and d["tips_more"] == 1

    def test_the_filter_matches_a_kind_at_any_rank(self):
        rows = [self._row(), ad(name="B")]
        assert [r["ad_name"] for r in av.apply_filters(rows, {"tip": "try_concept"})] == ["A"]
        assert [r["ad_name"] for r in av.apply_filters(rows, {"tip": "copy_variant"})] == ["A"]
        assert [r["ad_name"] for r in av.apply_filters(rows, {"tip": "none"})] == ["B"]

    def test_a_row_from_before_the_list_still_reads_as_one_tip(self):
        r = ad(name="C", suggestion_action="try_concept", suggestion_reason="old", suggestion_key="k")
        assert [t["action"] for t in av.tips_of(r)] == ["try_concept"]

    def test_the_client_page_reads_the_second_tip_too(self):
        out = av.client_tips([self._row()])
        assert [g["key"] for g in out] == ["try_concept", "copy_variant"]
        assert "3.00% click-through rate (link clicks) against these ads' 1.00%" in out[0]["entries"][0]["reason"]

    def test_the_cell_shows_the_top_tip_and_a_count_and_the_hover_lists_all(self):
        from flask import render_template_string
        from app.web.app import app
        d = av.decorate([self._row()])[0]
        with app.test_request_context("/"):
            h = render_template_string('{% from "_adcells.html" import ai_tip %}{{ ai_tip(r) }}', r=d)
        assert 'class="tip-k">Take ideas from same creative elsewhere<' in h
        assert '<span class="tip-n" title="1 more tip">+1</span>' in h
        assert '1. Take ideas from same creative elsewhere &middot; Content' in h
        assert '2. Take winning offer from similar client &middot; Ads manager' in h
        assert "<p>Create an ad with a Tune up offer for this client</p>" in h and "missing offer" not in h

    def test_rows_with_stale_per_ad_keys_still_merge_on_the_evidence(self):
        a = {"source_client": "Harbor Air Dallas", "source_ad_id": "r1", "concept": "Warehouse", "metric": "ctr",
             "their_value": 0.1244, "our_value": 0.0055, "diffs": [{"label": "the hook", "theirs": "forklift", "ours": "x"}]}
        b = {**a, "source_ad_id": "r2", "their_value": 0.1338, "our_value": 0.0067}
        def row(name, key, ev):
            return {"ad_id": name, "ad_name": name, "suggestion_action": "creative_approach", "suggestion_key": key,
                    "suggestion_reason": "old", "suggestion_source": ev["source_ad_id"], "suggestion_evidence": ev}
        rows = [row("A", "creative_approach|r1", a), row("B", "creative_approach|r2", b)]
        out = av.client_tips(rows)
        assert len(out[0]["entries"]) == 1 and out[0]["entries"][0]["ads"] == ["A", "B"]

    def test_the_section_uses_the_action_sections_shape(self):
        import io, os
        css = io.open(os.path.join(os.path.dirname(av.__file__), "templates", "ad_review.html"), encoding="utf-8").read()
        assert ".tipgrp" not in css and "table.sug th{" in css
        assert ".pill.a-try_concept,.pill.a-creative_approach,.pill.a-transfer_element,.pill.a-copy_variant{" in css

    def test_two_winning_ads_with_the_same_creative_print_one_creative_line(self):
        a = {"source_client": "Harbor Air Dallas", "source_ad_id": "r1", "concept": "Warehouse", "metric": "ctr",
             "their_value": 0.1247, "our_value": 0.0055, "diffs": [{"label": "the hook", "theirs": "forklift", "ours": "x"}]}
        b = {**a, "source_ad_id": "r2", "their_value": 0.1337, "our_value": 0.0117}
        def row(name, ev):
            return {"ad_id": name, "ad_name": name, "suggestion_action": "creative_approach", "suggestion_key": "k",
                    "suggestion_reason": "old", "suggestion_source": ev["source_ad_id"], "suggestion_evidence": ev}
        lines = av.client_tips([row("A", a), row("B", b)])[0]["entries"][0]["reason"].split("\n")
        # one listed ad (the block's first), so one winner figure; the range is this client's
        assert lines[0].endswith("12.47% click-through rate (link clicks) against these ads' 0.55% to 1.17%.")
        assert lines[2:] == ["Their creative 'Warehouse':", "• the hook: 'forklift'", "Referenced ad: r1 (Harbor Air Dallas)"]

    def test_one_creative_in_two_ads_is_one_block_even_when_only_one_ad_differed_on_format(self):
        a = {"source_client": "Harbor Air Dallas", "source_ad_id": "r1", "source_ad_name": "HA Warehouse 1", "concept": "Warehouse", "metric": "ctr",
             "their_value": 0.1247, "our_value": 0.0055,
             "diffs": [{"label": "the hook", "theirs": "forklift", "ours": "x"}, {"label": "the format", "theirs": "talking_head", "ours": "b_roll"}]}
        b = {**a, "source_ad_id": "r2", "source_ad_name": "HA Warehouse 2", "their_value": 0.1337, "our_value": 0.0117,
             "diffs": [{"label": "the hook", "theirs": "forklift", "ours": "x"}]}
        def row(name, ev):
            return {"ad_id": name, "ad_name": name, "suggestion_action": "creative_approach", "suggestion_key": "k",
                    "suggestion_reason": "old", "suggestion_source": ev["source_ad_id"], "suggestion_evidence": ev}
        lines = av.client_tips([row("A", a), row("B", b)])[0]["entries"][0]["reason"].split("\n")
        assert lines[2:] == ["Their creative 'Warehouse':", "• the hook: 'forklift'", "• the format: 'talking_head'",
                             "Referenced ad: HA Warehouse 1 (Harbor Air Dallas)"]

    def test_ad_set_and_campaign_in_older_evidence_are_not_listed(self):
        a = {"source_client": "Mine", "same_account": True, "source_ad_id": "t1", "source_ad_name": "Twin", "metric": "ctr",
             "their_value": 0.03, "our_value": 0.01,
             "diffs": [{"label": "the ad set", "theirs": "AS2", "ours": "AS1"}, {"label": "the campaign", "theirs": "C2", "ours": "C1"},
                       {"label": "the spend level", "theirs": "mid", "ours": "low"}]}
        def row(name, ev):
            return {"ad_id": name, "ad_name": name, "suggestion_action": "copy_variant", "suggestion_key": "k",
                    "suggestion_reason": "old", "suggestion_source": "t1", "suggestion_evidence": ev}
        lines = av.client_tips([row("A", a)])[0]["entries"][0]["reason"].split(chr(10))
        assert lines[1:] == ["What differs: the spend level.", "• the spend level: theirs 'mid'", "Referenced ad: Twin"]


class TestColumnHovers:

    def test_the_help_is_keyed_by_label_and_unit(self):
        assert av.colhelp("CPM").startswith("CPM: what the platform charges")
        assert av.colhelp("Account median", "CPM").startswith("The middle CPM")
        assert av.colhelp("North Star", "click-thru").startswith("The click-through rate the best quarter")
        assert av.colhelp("Ad") == "" and av.colhelp("Client") == "" and av.colhelp("Campaign") == ""

    def test_every_numeric_header_on_the_ads_page_has_a_hover(self, client_app, stub_ads):
        stub_ads([ad(name="A", ns_cpm=20.0, ns_ctr=0.02, ns_n=40)])
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        head = h.split("<thead>", 1)[1].split("</thead>", 1)[0]
        ths = re.findall(r"<th[^>]*>.*?</th>", head, flags=re.S)
        def th_for(label):
            return next(t for t in ths if re.search(r">\s*" + re.escape(label) + r"\s*<", t) or f">{label}<" in t)
        for label in ("Spend", "CPL", "CPM", "Click-thru", "Opt-in", "Freq"):
            assert 'title="' in th_for(label), label
        assert "what the verdict is judged against" in th_for("Account median")
        assert 'title="' not in th_for("Ad").split(">", 1)[0] and 'title="' not in th_for("Client").split(">", 1)[0]

    def test_the_grouped_grids_carry_the_hovers_too(self, client_app, sample_sweep, stub_ads):
        stub_ads([ad(name="A")])
        for view in ("campaign", "client"):
            h = client_app.get(f"/?platform=Facebook&view={view}").data.decode("utf-8")
            assert 'title="How many times it was shown.">Impressions<' in h, view
            assert "CPM: what the platform charges to show it, per thousand views. Sort the ads inside each" in h, view


class TestClientRowTips:

    def _tips_rows(self):
        ev = {"source_client": "Polar Heating", "source_ad_id": "z1", "source_ad_name": "Fall Tune-Up", "offer": "tune_up",
              "metric": "opt_in", "their_value": 0.22, "our_value": 0.13}
        return [ad(name="A", client="Acme", suggestion_action="try_concept", suggestion_key="try_concept|Polar Heating|tune_up",
                   suggestion_reason="r", suggestion_evidence=ev,
                   suggestions=[{"action": "try_concept", "reason": "r", "source": "z1", "key": "try_concept|Polar Heating|tune_up", "evidence": ev}]),
                ad(name="B", client="Acme", suggestion_action="try_concept", suggestion_key="try_concept|Polar Heating|tune_up",
                   suggestion_reason="r", suggestion_evidence={**ev, "metric": "cpm", "their_value": 20.0, "our_value": 60.0},
                   suggestions=[{"action": "try_concept", "reason": "r", "source": "z1", "key": "try_concept|Polar Heating|tune_up",
                                 "evidence": {**ev, "metric": "cpm", "their_value": 20.0, "our_value": 60.0}}]),
                ad(name="C", client="Beta")]

    def test_by_client_carries_the_merged_tips_and_their_count(self):
        groups = av.by_client(av.decorate(self._tips_rows()))
        acme = groups["acme"]
        assert acme["tip_count"] == 1 and [g["key"] for g in acme["tips"]] == ["try_concept"]
        e = acme["tips"][0]["entries"][0]
        assert e["ads"] == ["A", "B"] and "$20.00 CPM against these ads' $60.00 and 22.00% opt-in rate against these ads' 13.00%" in e["reason"]
        assert groups["beta"]["tip_count"] == 0 and groups["beta"]["tips"] == []

    def test_the_client_row_renders_the_count_and_the_merged_hover(self):
        from flask import render_template
        from app.web.app import app
        rows = av.decorate(self._tips_rows())
        client_ads = av.by_client(rows)
        for g in client_ads.values():
            g["shown"], g["ad_sort"], g["ad_dir"] = g["ads"], "urgency", None
        board = [{"client": "Acme", "priority_class": "ok"}, {"client": "Beta", "priority_class": "ok"}]
        with app.test_request_context("/?platform=Facebook&view=client"):
            h = render_template("_clients.html", rows=board, client_ads=client_ads, is_manager=False,
                                window=7, ad_sort="urgency", ad_dir=None, ad_sorts=av.SORTS)
        acme = h.split("<b>Acme</b>", 1)[1].split("<b>Beta</b>", 1)[0]
        assert 'class="tip-k">1 suggestion<' in acme
        assert "Take winning offer from a client in the same industry" in acme
        assert "Applies to 2 ads: A, B" in acme
        assert "<p>Create an ad with a Tune up offer for this client</p>" in acme and "Referenced ad" not in acme
        beta = h.split("<b>Beta</b>", 1)[1]
        assert 'class="tip-k none">none<' in beta and "No suggestions" in beta

    def test_the_llm_panel_puts_the_tip_label_in_the_value_not_the_narrow_key(self):
        secs = av.llm_sections({"suggestions": [{"action": "creative_approach", "reason": "line one" + chr(10) + "line two"},
                                                {"action": "try_concept", "reason": "r2"}]})
        tips = next(s for s in secs if s["key"] == "suggestion")
        assert tips["lines"][0][0] == "1." and tips["lines"][0][1].startswith("Take winning creative approach" + chr(10) + "line one")
        assert tips["lines"][1] == ("2.", "Take winning offer from similar client" + chr(10) + "r2")


class TestAlreadyBetterThanTheNorthStar:

    def test_the_cells_carry_a_beats_flag_and_a_sentence_per_metric(self):
        ns = av.north_star_cells(ad(cpm=16.69, ctr=0.03, opt_in=0.20, ns_cpm=46.92,
                                    ns_ctr=0.02, ns_opt_in=0.10, ns_n=637,
                                    ns_note="top quarter of 637 comparable ads"))["ns"]
        assert ns["cpm_beats"] and ns["ctr_beats"] and ns["opt_in_beats"]
        assert ns["cpm_beats_note"] == ("This ad is already better than the North Star: "
                                        "its CPM is $16.69 and its North Star CPM is $46.92 "
                                        "(top quarter of 637 comparable ads).")
        assert "its click-through is 3.00% and its North Star click-through is 2.00%" in ns["ctr_beats_note"]
        assert "its opt-in is 20.00% and its North Star opt-in is 10.00%" in ns["opt_in_beats_note"]

    def test_worse_or_equal_is_not_better(self):
        worse = av.north_star_cells(ad(cpm=50.0, ctr=0.01, opt_in=0.05, ns_cpm=46.92,
                                       ns_ctr=0.02, ns_opt_in=0.10))["ns"]
        assert not worse["cpm_beats"] and not worse["ctr_beats"] and not worse["opt_in_beats"]
        equal = av.north_star_cells(ad(cpm=20.0, ctr=0.02, ns_cpm=20.0, ns_ctr=0.02))["ns"]
        assert not equal["cpm_beats"] and not equal["ctr_beats"]
        missing = av.north_star_cells(ad(cpm=None, ns_cpm=20.0))["ns"]
        assert not missing["cpm_beats"]

    def test_the_board_shows_a_star_instead_of_the_figure(self, client_app, stub_ads, monkeypatch):
        from app import config
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", True)
        stub_ads([ad(name="Better", cpm=16.69, ctr=0.03, ns_cpm=46.92, ns_ctr=0.02, ns_n=637,
                     ns_note="top quarter of 637 comparable ads"),
                  ad(name="Worse", cpm=50.0, ctr=0.01, ns_cpm=46.92, ns_ctr=0.02, ns_n=637,
                     ns_note="top quarter of 637 comparable ads")])
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        better = h.split("Better", 1)[1].split("</tr>", 1)[0]
        worse = h.split("Worse", 1)[1].split("</tr>", 1)[0]
        assert better.count('class="star"') == 2
        assert "$46.92" not in better.replace("its North Star CPM is $46.92", "")
        assert "its CPM is $16.69 and its North Star CPM is $46.92" in better
        assert "its click-through is 3.00% and its North Star click-through is 2.00%" in better
        assert 'class="star"' not in worse and "$46.92" in worse and "2.00%" in worse


class TestSuggestedChangesTable:

    def _row(self, name, key, ev, action):
        return {"ad_id": name, "ad_name": name, "suggestion_action": action, "suggestion_key": key,
                "suggestion_reason": "r", "suggestion_source": ev.get("source_ad_id"), "suggestion_evidence": ev}

    def _tips(self):
        offer = {"source_client": "Polar Heating", "source_ad_id": "z1", "source_ad_name": "Fall Tune-Up $49", "source_campaign": "Fall Offers",
                 "offer": "tune_up", "seen": True, "metric": "opt_in", "their_value": 0.22, "our_value": 0.13}
        creative = {"source_client": "Harbor Air Dallas", "source_ad_id": "r1", "source_ad_name": "HA Warehouse", "concept": "Warehouse inventory showcase",
                    "metric": "ctr", "their_value": 0.1244, "our_value": 0.0055,
                    "diffs": [{"label": "the hook", "theirs": "A man on a forklift", "ours": "x"}, {"label": "the format", "theirs": "talking_head", "ours": "b_roll"}]}
        transfer = {"source_client": "Foxy", "source_vertical": "flooring", "source_ad_id": "f1", "source_ad_name": "Foxy $600", "element": "offer_structure",
                    "quote": "Enjoy $600 OFF + 18 mos", "apply": "Combine financing with a dollar discount.", "metric": "opt_in", "their_value": 0.15, "our_value": 0.06}
        twin = {"source_client": "Acme", "same_account": True, "source_ad_id": "t1", "source_ad_name": "FQ__C11", "metric": "ctr",
                "their_value": 0.03, "our_value": 0.01,
                "diffs": [{"label": "the lead form", "theirs": "999", "ours": "111"}, {"label": "the spend level", "theirs": "mid", "ours": "low"}]}
        rows = [self._row("A", "try_concept|Polar Heating|tune_up", offer, "try_concept"),
                self._row("B", "try_concept|Polar Heating|tune_up", {**offer, "metric": "cpm", "their_value": 20.0, "our_value": 60.0}, "try_concept"),
                self._row("A", "creative_approach|Harbor Air Dallas", creative, "creative_approach"),
                self._row("C", "transfer_element|Foxy|offer_structure", transfer, "transfer_element"),
                self._row("D", "copy_variant|Acme", twin, "copy_variant")]
        return av.client_tips(rows)

    def test_the_offer_entry_has_the_winning_offer_the_reference_and_the_why(self):
        g = self._tips()[0]
        assert g["key"] == "try_concept" and g["what_header"] == "Suggestion Details"
        e = g["entries"][0]
        assert e["ref_ad"] == "Fall Tune-Up $49" and e["ref_client"] == "Polar Heating"
        assert e["final"] == [{"t": "Create an ad with a Tune up offer for this client"}]
        assert e["what"] == [{"h": "What is in the reference ad?"}, {"sp": True}, {"h": "Winning offer:"}, {"t": "Tune up"}], "no filler line (Sam, 2026-09-10)"
        assert e["why"] == "$20.00 CPM against these ads' $60.00 and 22.00% opt-in rate against these ads' 13.00%."
        assert e["why_lines"] == ["$20.00 CPM against these ads' $60.00", "22.00% opt-in rate against these ads' 13.00%"]
        assert e["ads"] == ["A", "B"]

    def test_the_creative_entry_lists_the_creative_without_their_creative(self):
        g = next(g for g in self._tips() if g["key"] == "creative_approach")
        e = g["entries"][0]
        assert g["what_header"] == "Suggestion Details"
        # no hypothesis from the model: the approach itself is the Final Suggestion
        assert e["final"] == [{"t": "Copy the creative approach of the reference ad: talking head, hook 'A man on a forklift'"}]
        assert e["what"] == [{"h": "What is in the reference ad?"}, {"sp": True}, {"h": "Creative: 'Warehouse inventory showcase':"}, {"sp": True},
                             {"b": ["the hook: 'A man on a forklift'", "the format: 'talking_head'"]}]
        assert e["ref_ads"] == ["HA Warehouse"] and e["ref_client"] == "Harbor Air Dallas"

    def test_the_transfer_entry_is_quote_advice_then_borrow(self):
        g = next(g for g in self._tips() if g["key"] == "transfer_element")
        e = g["entries"][0]
        assert g["what_header"] == "Suggestion Details"
        assert e["final"] == [{"t": "Combine financing with a dollar discount."}], "the advice is already the thing to do"
        assert e["what"] == [{"h": "What are they saying in the reference ad?"}, {"t": "'Enjoy $600 OFF + 18 mos'"},
                             {"t": "Borrow the structure, not the ad."}]
        assert e["ref_ad"] == "Foxy $600"

    def test_the_same_creative_entry_lists_what_differs(self):
        g = next(g for g in self._tips() if g["key"] == "copy_variant")
        e = g["entries"][0]
        assert g["what_header"] == "Suggestion Details"
        assert e["final"] == [{"t": "Keep the same creative but run different A/B tests by changing the lead form and "
                                    "the spend level one at a time, based on the reference ad"}]
        assert e["what"] == [{"h": "What's different in the reference ad?"},
                             {"b": ["the lead form: theirs is a different form", "the spend level: theirs 'mid'"]}]
        assert e["ref_ad"] == "FQ__C11" and e["ref_client"] == "Acme" and e["same_account"] is True
        assert e["why"] == "3.00% click-through rate (link clicks) against these ads' 1.00%."

    def test_the_section_renders_as_tables_above_the_quiet_toggle(self):
        from flask import render_template
        from app.web.app import app
        tips = self._tips()
        with app.test_request_context("/ad-review?client=Acme"):
            h = render_template("_suggestions.html", tips=tips)
        assert '<span class="st">Suggested New Ads and Changes</span>' in h and '<details class="sec" >' in h, "a collapsed bar"
        assert h.count("<table class=\"sug\">") == 4, "one section per kind, so each table carries its own fourth header"
        assert h.count('<th scope="col">Suggestion Details</th>') == 4, "the fourth column is Final Suggestion on every kind (Sam, 2026-09-14)"
        assert "Winning Offer" not in h and "Winning Creative" not in h and "Same creative, what differs?" not in h
        assert '<div class="grp">' not in h and "</h2>" not in h.split("</summary>", 1)[1], "no title above a table: the pill names the kind"
        assert h.count('<details class="more"><summary>More details</summary>') == 4, "the reference ad's details sit under a toggle in every cell"
        assert '<div class="fs">Create an ad with a Tune up offer for this client</div>' in h
        assert '<th scope="col">Referenced ad</th>' not in h and h.count('<div class="refh">Referenced ad</div>') == 4
        assert '<div class="rfa">Fall Tune-Up $49</div>' in h and '<div class="rfc">Fall Offers</div>' in h, "no account id: plain name"
        assert "<th scope=\"col\">Suggestions</th>" in h and "<th scope=\"col\">Tip</th>" not in h
        assert ('<ul class="wl"><li>$20.00 CPM against these ads&#39; $60.00</li>'
                '<li>22.00% opt-in rate against these ads&#39; 13.00%</li></ul>') in h
        assert '<div class="wh">What are they saying in the reference ad?</div>' in h and '<div class="wh">Creative: &#39;Warehouse inventory showcase&#39;:</div>' in h
        assert '<div class="wsp"></div>' in h and '<ul class="wl"><li>the hook: &#39;A man on a forklift&#39;</li>' in h
        assert "table.sug .pop .pop-body{left:auto;right:0}" in io.open(os.path.join(os.path.dirname(av.__file__), "templates", "ad_review.html"), encoding="utf-8").read()
        assert "<th scope=\"col\">Reference client</th>" not in h and h.count('<div class="refh rfch">Reference client</div>') == 4, \
            "the reference client sits under its ad (Sam, 2026-09-16)"
        assert '<span class="pill a-creative_approach">Take the winning creative approach from a client in the same industry</span>' in h
        assert 'class="tip-k">2 ads<' in h and "<p>A<br>B</p>" in h
        page = io.open(os.path.join(os.path.dirname(av.__file__), "templates", "ad_review.html"), encoding="utf-8").read()
        assert page.index('{% include "_suggestions.html" %}') > page.index("Nothing needs a decision in this account right now.")
        assert page.count("<details class=\"sec\">") >= 2, "Campaigns and Ads Breakdown are collapsible bars"
        assert page.index('{% include "_suggestions.html" %}') < page.index("{% set quiet = live.ads")
        assert "AI Tips</h2>" not in page

    def test_a_transfer_row_from_before_the_figures_were_stored_still_has_a_why(self):
        ev = {"source_client": "ACME COATINGS", "source_vertical": "flooring", "source_ad_id": "f1", "source_ad_name": "Concrete__$600OFF_C2 - Copy 18",
              "element": "offer_structure", "quote": "Enjoy $600 OFF + 18 mos with O paymts and O int until 2027",
              "apply": "Replace the vague mention of flexible payments with a specific discount.", "metric": "opt_in"}
        reason = ("ACME COATINGS (flooring) is winning with a different offer structure: 23.53% opt-in rate against your 10.67%." + chr(10)
                  + "Their words: 'Enjoy $600 OFF + 18 mos with O paymts and O int until 2027'" + chr(10)
                  + "Replace the vague mention of flexible payments with a specific discount." + chr(10) + "Borrow the structure, not the ad.")
        row = {"ad_id": "A", "ad_name": "A", "suggestion_action": "transfer_element", "suggestion_key": "k",
               "suggestion_reason": reason, "suggestion_source": "f1", "suggestion_evidence": ev}
        e = av.client_tips([row])[0]["entries"][0]
        assert e["why_lines"] == ["23.53% opt-in rate against these ads' 10.67%"]
        assert e["final"] == [{"t": "Replace the vague mention of flexible payments with a specific discount."}]
        assert e["what"] == [{"h": "What are they saying in the reference ad?"}, {"t": "'Enjoy $600 OFF + 18 mos with O paymts and O int until 2027'"},
                             {"t": "Borrow the structure, not the ad."}]
        assert e["ref_ad"] == "Concrete__$600OFF_C2 - Copy 18" and e["ref_client"] == "ACME COATINGS"

    def test_three_metrics_are_three_why_lines(self):
        assert av._cmps_from_reason("X wins: 1.27% to 10.64% click-through rate (link clicks) against these ads' 0.52% to 6.08%, "
                                    "2.86% to 23.53% opt-in rate against these ads' 0.00% to 9.16% and $38.88 to $90.48 CPM against these ads' $74.34 to $256.52.") == [
            "1.27% to 10.64% click-through rate (link clicks) against these ads' 0.52% to 6.08%",
            "2.86% to 23.53% opt-in rate against these ads' 0.00% to 9.16%",
            "$38.88 to $90.48 CPM against these ads' $74.34 to $256.52"]

    def test_three_pieces_of_advice_from_one_client_are_one_tip_with_one_piece(self):
        base = {"source_client": "Foxy", "source_vertical": "flooring", "source_ad_id": "f1", "source_ad_name": "Panel $1,299",
                "element": "offer_structure", "quote": "Electrical Panel Replacements Starting at $1,299",
                "metric": "opt_in", "their_value": 0.15, "our_value": 0.06}
        rows = [self._row("A", "k1", {**base, "apply": "Replace the discount with a 'starting at' price."}, "transfer_element"),
                self._row("B", "k2", {**base, "element": "pricing", "apply": "Replace the headline with a 'starting at' price."}, "transfer_element"),
                self._row("C", "k3", {**base, "apply": "Replace the discount with a 'starting at' price."}, "transfer_element")]
        out = av.client_tips(rows)
        assert len(out) == 1 and len(out[0]["entries"]) == 1
        e = out[0]["entries"][0]
        assert e["ads"] == ["A", "B", "C"]
        assert e["final"] == [{"t": "Replace the discount with a 'starting at' price."}]
        assert e["what"] == [{"h": "What are they saying in the reference ad?"}, {"t": "'Electrical Panel Replacements Starting at $1,299'"},
                             {"t": "Borrow the structure, not the ad."}]
        assert e["advice"] == ["Replace the discount with a 'starting at' price."]

    def test_two_offers_from_one_client_are_one_tip_showing_the_common_one(self):
        base = {"source_client": "Zero", "source_ad_id": "z1", "source_ad_name": "Z", "metric": "opt_in", "their_value": 0.2, "our_value": 0.1}
        rows = [self._row("A", "k", {**base, "offer": "tune_up"}, "try_concept"), self._row("B", "k", {**base, "offer": "rebate"}, "try_concept"),
                self._row("C", "k", {**base, "offer": "tune_up"}, "try_concept")]
        e = av.client_tips(rows)[0]["entries"][0]
        assert len(av.client_tips(rows)[0]["entries"]) == 1 and e["what"][3] == {"t": "Tune up"}

    def test_referenced_campaigns_are_filled_from_the_stored_rows_when_the_evidence_has_none(self):
        tips = self._tips()
        creative = next(g for g in tips if g["key"] == "creative_approach")
        assert creative["entries"][0]["refs"][0]["campaign"] == ""
        # every referenced ad that lacks a campaign OR an account (for the Meta link)
        assert av.referenced_ids(tips) == ["z1", "r1", "f1", "t1"]
        av.fill_campaigns(tips, {"r1": {"campaign": "RA Summer", "account_id": "act9"}, "f1": "Foxy Q3"})
        assert creative["entries"][0]["refs"][0]["campaign"] == "RA Summer" and creative["entries"][0]["refs"][0]["account_id"] == "act9"
        # r1 is complete; z1 and f1 have a campaign but no account, t1 neither: still wanted
        assert av.referenced_ids(tips) == ["z1", "f1", "t1"]

    def test_the_winner_s_figure_is_per_referenced_ad_and_only_this_client_s_side_is_a_range(self):
        base = {"source_client": "Harbor Air Dallas", "offer": "free_estimate", "metric": "ctr"}
        rows = [self._row("A", "k", {**base, "source_ad_id": "r1", "source_ad_name": "RA Gen3", "their_value": 0.1246, "our_value": 0.0055}, "try_concept"),
                self._row("B", "k", {**base, "source_ad_id": "r2", "source_ad_name": "RA Gen4", "their_value": 0.1335, "our_value": 0.0117}, "try_concept"),
                self._row("C", "k", {**base, "source_ad_id": "r1", "source_ad_name": "RA Gen3", "their_value": 0.1246, "our_value": 0.0080}, "try_concept")]
        e = av.client_tips(rows)[0]["entries"][0]
        assert e["ref_ads"] == ["RA Gen3"], "one referenced ad: the one the Final Suggestion is built from (Sam, 2026-09-16)"
        assert e["why_lines"] == ["13.35% click-through rate (link clicks) against these ads' 0.55% to 1.17%"]

    def test_one_referenced_ad_means_one_figure_even_when_the_block_folded_two_winners(self):
        a = {"source_client": "Harbor Air Dallas", "source_ad_id": "r1", "source_ad_name": "HA Warehouse", "concept": "Warehouse", "metric": "ctr",
             "their_value": 0.1246, "our_value": 0.0055, "diffs": [{"label": "the hook", "theirs": "forklift", "ours": "x"}]}
        b = {**a, "source_ad_id": "r2", "source_ad_name": "HA Warehouse copy", "their_value": 0.1335, "our_value": 0.0117}
        rows = [self._row("A", "k", a, "creative_approach"), self._row("B", "k", b, "creative_approach")]
        e = av.client_tips(rows)[0]["entries"][0]
        assert e["ref_ads"] == ["HA Warehouse"], "one block, one listed ad"
        assert e["why_lines"] == ["12.46% click-through rate (link clicks) against these ads' 0.55% to 1.17%"]

    def test_old_stored_sentences_still_yield_a_why_in_the_new_wording(self):
        assert av._cmps_from_reason("X wins: 23.53% opt-in rate against your 10.67%.") == ["23.53% opt-in rate against these ads' 10.67%"]


class TestRewordingOfStoredSentences:
    def test_a_stored_tip_sentence_is_shown_in_the_current_wording(self):
        r = ad(name="A", suggestion_action="try_concept", suggestion_reason="It is working for X: 22% opt-in rate against your 13%.",
               suggestions=[{"action": "try_concept", "reason": "It is working for X: 22% opt-in rate against your 13%.", "source": "z", "key": "k", "evidence": {}}])
        d = av.decorate([r])[0]
        assert d["tips"][0]["reason"] == "It is working for X: 22% opt-in rate against this ad's 13%."
        secs = av.llm_sections({"suggestions": [{"action": "try_concept", "reason": "x against your y"}]})
        assert secs[-1]["lines"][0][1].endswith("x against this ad's y")


class TestStepOneOfTheStatusPlan:

    def test_the_landing_page_tab_holds_page_speed_and_there_is_an_audience_tab(self):
        assert av.BUCKET_BY_KEY["page"][1][:4] == ("improve_landing_page", "improve_page_speed",
                                                    "landing_page", "fix_page_speed")
        assert av.BUCKET_BY_KEY["audience"][0] == "Audience"
        assert av.BUCKET_BY_KEY["audience"][1][:2] == ("fix_targeting", "broaden_audience")
        assert "scale" not in av.TIP_VERDICTS

    def test_the_two_new_figures_are_rates_and_blank_without_a_landing_page(self):
        d = av.decorate([ad(name="A", impressions=10_000, clicks=100, clicks_all=250, landing_page_views=85),
                         ad(name="B", impressions=10_000, clicks=100, clicks_all=None, landing_page_views=None)])
        assert d[0]["ctr_all"] == 2.5 and d[0]["lpv"] == 85.0
        assert d[1]["ctr_all"] is None and d[1]["lpv"] is None

    def test_the_columns_sit_before_llm_on_the_ads_table_and_in_the_grids(self, client_app, sample_sweep, stub_ads):
        stub_ads([ad(name="A", impressions=10_000, clicks=100, clicks_all=250, landing_page_views=85, confidence="low")])
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        head = h.split("<thead>", 1)[1].split("</thead>", 1)[0]
        assert head.index("All-clicks") < head.index("LP views") < head.index(">LLM</th>")
        assert 'data-l="All-clicks click-thru">2.50%' in h and 'data-l="LP views">85.00%' in h
        assert 'class="conf' not in h, "no confidence badges (Sam, 2026-09-08 night)"
        g = client_app.get("/?platform=Facebook&view=campaign").data.decode("utf-8")
        assert 'data-l="LP views">85.00%' in g and 'role="columnheader" title="Share of viewers who clicked anything' in g
        # the client grid only lists ads under clients on the board; the header is what this stub can show
        c = client_app.get("/?platform=Facebook&view=client").data.decode("utf-8")
        assert 'role="columnheader" title="Share of viewers who clicked anything' in c and ">LP views<" in c


class TestTheStatusCell:

    def _render(self, key, **item):
        from flask import render_template_string
        from app.web.app import app
        from datetime import datetime, timezone
        row = {"ad_id": "1", "ad_name": "A", "action": "cut", "ads_manager": "Casey"}
        items = {"1": item} if item else {}
        av.attach_status([row], items, datetime(2026, 9, 8, 12, tzinfo=timezone.utc), None)
        assert row["status_key"] == key
        with app.test_request_context("/"):
            return render_template_string('{% import "_adcells.html" as cells with context %}{{ cells.status(r, "/x") }}', r=row)

    def test_pending_is_a_dropdown_and_the_hours_nothing_else_visible(self):
        h = self._render("pending", status="pending", verdict_since="2026-09-07T05:00:00+00:00")
        assert h.count("<select") == 1 and '<span class="stact" hidden>' in h
        assert 'class="stq">for 31 hours</span>' in h and "Pending for" not in h and 'name="reason" value=""' in h
        assert 'name="reason"' in h and '<select name="reason"' not in h and "<textarea" not in h and "<button type=\"submit\">Save" not in h

    def test_done_carries_a_red_or_green_badge(self):
        assert '<span class="stb bad">Unconfirmed</span>' in self._render("done", status="done")
        assert '<span class="stb ok">Confirmed</span>' in self._render("confirmed", status="done", confirmed_at="2026-09-08T09:00:00+00:00")

    def test_rejected_shows_the_reason_under_the_dropdown(self):
        h = self._render("rejected", status="rejected", reject_reason="client", reject_note="Owner said keep")
        assert '<span class="stq" title="Owner said keep">Client instruction</span>' in h and "Rejected:" not in h

    def test_the_popup_is_on_every_page_once_with_the_reasons(self, client_app, stub_ads):
        stub_ads([ad(name="A", action="cut")])
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        assert h.count('id="rejmodal"') == 1 and '<option value="client">Client instruction</option>' in h
        assert 'id="rejgo"' in h and 'id="rejcancel"' in h


class TestSuggestionReferenceLinks:
    def test_a_referenced_ad_with_an_account_links_to_meta_not_the_profile(self):
        from flask import render_template
        from app.web.app import app
        ev = {"source_client": "Zero", "source_ad_id": "120001", "source_ad_name": "Z", "source_account_id": "555", "source_campaign": "C",
              "offer": "tune_up", "metric": "opt_in", "their_value": 0.2, "our_value": 0.1}
        rows = [{"ad_id": "A", "ad_name": "A", "suggestion_action": "try_concept", "suggestion_key": "k", "suggestion_reason": "r",
                 "suggestion_source": "120001", "suggestion_evidence": ev, "impressions": 1000, "clicks": 10, "leads": 1, "spend": 10.0}]
        tips = av.client_tips(rows)
        assert tips[0]["entries"][0]["refs"][0]["account_id"] == "555"
        with app.test_request_context("/"):
            h = render_template("_suggestions.html", tips=tips)
        assert 'class="out" href="https://adsmanager.facebook.com' in h and "/ad/120001" not in h


class TestColumnsSitUnderTheirHeaders:

    def _tpl(self, name):
        import pathlib
        return pathlib.Path(__file__).resolve().parents[1].joinpath("app", "web", "templates", name).read_text(encoding="utf-8")

    def test_ad_rows_share_the_header_row_padding(self):
        css = self._tpl("base.html")
        assert ".cxad{padding:7px 14px;" in css and "7px 30px" not in css, "extra left padding squeezes the ad row tracks"
        assert ".cxad > .cxname{padding-left:16px}" in css, "the indent lives inside the name cell"

    def test_the_client_page_centres_after_the_base_table_rules(self):
        css = self._tpl("ad_review.html")
        base = css.index("table.sug th{font-size")
        centre = css.index("table.sug th,table.sug td{text-align:center;vertical-align:middle}")
        assert centre > base and centre > css.index("table.sug td{padding")
        assert "table.sug .r{text-align:right}" not in css and "table.sug .pop{justify-content:flex-end}" in css
        assert css.index("table.sug .pop{justify-content:center}") > css.index("table.sug .pop{justify-content:flex-end}")
        assert css.index("table.stt th:nth-child(4)") > css.index("table.sug th:nth-child(3){text-align:left}")
        assert "table.sug{width:100%;min-width:900px;table-layout:fixed;" in css
        assert "details.sec{" not in css and "details.sec{" in self._tpl("base.html"), "one copy of the bar CSS, shared"

    def test_the_star_fills_its_cell_without_growing_the_row_and_the_subtitle_is_styled(self):
        css = self._tpl("ads.html")
        assert "td.ns .star{display:flex;align-items:center;justify-content:center;color:var(--accent);cursor:help;font-size:14px;" in css
        assert "line-height:1.25;margin:-9px -13px;padding:9px 13px}" in css, "cancels the cell padding exactly"
        assert "td.ns .star{display:inline;margin:0;padding:0;line-height:inherit}" in css, "a plain glyph again on phones"
        assert "details.sec>summary .st .sub{font-size:var(--t-xs)" in self._tpl("base.html")

    def test_the_ad_header_is_indented_like_its_values(self, client_app, stub_ads):
        stub_ads([ad(name="A", client="Acme", action="cut")])
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        assert '<th scope="col" class="adh"' in h
        assert "td.adnamec,th.adh{padding-left:18px}" in self._tpl("ads.html")


class TestTheFunnelSecondaryOnTheBoard:

    def _rows(self):
        return av.decorate([
            ad(name="Kept", action="keep", secondary_action="improve_landing_page",
               secondary_reason="CTR is high - but opt-in is low. The lead form is not."),
            ad(name="Slow", action="fix_targeting", secondary_action="improve_page_speed",
               secondary_reason="They leave before the page loads."),
            ad(name="Plain", action="keep"),
            ad(name="Cut", action="cut"),
        ])

    def test_decorate_carries_the_secondary_with_its_label_and_owner(self):
        rows = {r["ad_name"]: r for r in self._rows()}
        assert rows["Kept"]["secondary"] == {"action": "improve_landing_page", "label": "Improve landing page content",
                                             "owner": "Client success",
                                             "reason": "CTR is high - but opt-in is low. The lead form is not."}
        assert rows["Plain"]["secondary"] is None

    def test_the_landing_page_tab_lists_by_the_secondary(self):
        rows = self._rows()
        page = av.apply_filters(rows, {"bucket": "page"})
        assert sorted(r["ad_name"] for r in page) == ["Kept", "Slow"]
        counts = {k: n for k, _, n, _ in av.counts(rows)}
        assert counts["page"] == 2

    def test_needs_a_decision_never_counts_a_secondary(self):
        rows = self._rows()
        todo = av.apply_filters(rows, {"bucket": "todo"})
        assert [r["ad_name"] for r in todo] == ["Slow", "Cut"], "the kept ad is not a decision"
        counts = {k: n for k, _, n, _ in av.counts(rows)}
        assert counts["todo"] == 2

    def test_the_board_renders_the_second_pill(self, client_app, stub_ads):
        stub_ads([ad(name="Kept", action="keep", secondary_action="improve_landing_page",
                     secondary_reason="The lead form is not converting.")])
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        row = re.search(r'<tr class="a-keep">.*?</tr>', h, flags=re.S).group(0)
        assert 'class="vd sec v-improve_landing_page">Improve landing page content<' in row
        # both verdicts' reasoning sit in the one hover panel, each under its own name
        assert "<b>Improve landing page content</b> &mdash; The lead form is not converting." in row

    def test_the_secondary_gets_its_own_status_form(self):
        from datetime import datetime, timezone
        rows = self._rows()
        items = {"Kept#secondary": {"status": "done", "role": "secondary", "action": "improve_landing_page"}}
        av.attach_status(rows, items, datetime(2026, 9, 15, 12, tzinfo=timezone.utc), None)
        kept = next(r for r in rows if r["ad_name"] == "Kept")
        assert kept["status_key"] is None, "Working asks for nothing on the ad itself"
        assert kept["secondary_status"]["status_key"] == "done"
        plain = next(r for r in rows if r["ad_name"] == "Plain")
        assert plain["secondary_status"] is None

    def test_the_legacy_names_read_as_their_successors(self):
        assert av.label("rewrite") == "Improve image / headline"
        assert av.label("fix_page_speed") == "Improve page speed"
        assert av.label("improve_copy_offer") == "Improve ad copy / offer"
        assert av.owner("improve_landing_page") == "Client success"


class TestNoRoutingLine:
    def test_the_csm_routing_is_dropped_from_both_verdicts_of_a_stored_row(self):
        rows = av.decorate([ad(action="keep", reason="Fine. Route to the CSM.", secondary_action="improve_landing_page",
                               secondary_reason="They leave before the page loads - this is page speed, not the ad. Route to the CSM.")])
        assert rows[0]["reason"] == "Fine." and rows[0]["secondary"]["reason"].endswith("not the ad.")
        assert "Route to the CSM" not in str(rows[0])
