from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo

import pytest

from app import snapshots
from app.web import nav, trends_view as tv

ET = ZoneInfo("America/New_York")


def row(ad, day, spend, impr, clicks, leads, name=None):
    return {"ad_id": ad, "ad_name": name or f"Ad {ad}", "day": day, "spend": spend,
            "impressions": impr, "clicks": clicks, "leads": leads}


class TestTheSeries:
    def test_a_daily_point_is_totals_across_the_chosen_ads_not_a_mean_of_rates(self):
        rows = [row("a", "2026-09-01", 100.0, 10_000, 100, 10), row("b", "2026-09-01", 300.0, 10_000, 300, 15)]
        p = tv.series(rows, ["a", "b"])[0]
        assert p["date"] == "2026-09-01" and p["ads"] == 2 and p["spend"] == 400.0
        assert p["cpm"] == 20.0            # 400 / 20,000 * 1000
        assert p["ctr"] == 2.0             # 400 / 20,000
        assert p["opt_in"] == 6.25         # 25 / 400

    def test_unticked_ads_are_left_out_and_days_come_in_order(self):
        rows = [row("a", "2026-09-02", 10.0, 1000, 10, 1), row("b", "2026-09-02", 90.0, 1000, 90, 9),
                row("a", "2026-09-01", 10.0, 1000, 20, 2)]
        pts = tv.series(rows, ["a"])
        assert [p["date"] for p in pts] == ["2026-09-01", "2026-09-02"]
        assert pts[1]["ctr"] == 1.0 and pts[1]["ads"] == 1

    def test_no_impressions_is_a_gap_not_a_zero(self):
        pts = tv.series([row("a", "2026-09-01", 0.0, 0, 0, 0)], ["a"])
        assert pts[0]["cpm"] is None and pts[0]["ctr"] is None and pts[0]["opt_in"] is None

    def test_weekly_points_are_the_mean_of_the_week_s_daily_points_on_monday(self):
        rows = [row("a", "2026-09-01", 100.0, 10_000, 100, 10),    # Tuesday
                row("a", "2026-09-03", 100.0, 10_000, 300, 30),    # Thursday
                row("a", "2026-09-08", 100.0, 10_000, 200, 20)]
        pts = tv.series(rows, ["a"], "weekly")
        assert [p["date"] for p in pts] == ["2026-08-31", "2026-09-07"]
        assert pts[0]["ctr"] == 2.0 and pts[0]["days"] == 2 and pts[0]["spend"] == 200.0
        assert pts[1]["ctr"] == 2.0 and pts[1]["days"] == 1


class TestEveryTrackedMetric:

    def test_a_daily_point_carries_the_totals_and_the_cost_per_lead(self):
        rows = [row("a", "2026-09-01", 100.0, 10_000, 100, 10), row("b", "2026-09-01", 300.0, 10_000, 300, 15)]
        p = tv.series(rows, ["a", "b"])[0]
        assert p["impressions"] == 20_000 and p["clicks"] == 400 and p["leads"] == 25
        assert p["cpl"] == 16.0                      # 400 / 25, the board's own definition

    def test_no_leads_is_a_gap_in_cost_per_lead_not_a_zero(self):
        p = tv.series([row("a", "2026-09-01", 50.0, 1000, 10, 0)], ["a"])[0]
        assert p["cpl"] is None and p["leads"] == 0

    def test_a_weekly_point_sums_the_totals_and_averages_the_rates(self):
        rows = [row("a", "2026-09-01", 100.0, 10_000, 100, 10), row("a", "2026-09-03", 100.0, 10_000, 300, 20)]
        w = tv.series(rows, ["a"], "weekly")[0]
        assert w["impressions"] == 20_000 and w["clicks"] == 400 and w["leads"] == 30 and w["spend"] == 200.0
        assert w["cpl"] == 7.5                       # mean of 10.0 and 5.0

    def test_the_list_names_eight_metrics_with_four_on(self):
        assert [m[0] for m in tv.METRICS] == ["cpm", "ctr", "opt_in", "cpl", "spend", "impressions", "clicks", "leads"]
        assert tv.DEFAULT_ON == ("cpm", "ctr", "opt_in", "cpl")
        assert all(m[3] == "own" for m in tv.METRICS if m[0] in ("spend", "impressions", "clicks", "leads")), "totals draw on their own scale"


class TestTheControls:
    def test_the_ads_offered_are_the_distinct_ads_in_the_series_latest_name(self):
        rows = [row("b", "2026-09-01", 1, 1, 1, 1, "Old"), row("b", "2026-09-02", 1, 1, 1, 1, "New name"),
                row("a", "2026-09-01", 1, 1, 1, 1, "Alpha")]
        assert tv.ads_of(rows) == [{"id": "a", "name": "Alpha"}, {"id": "b", "name": "New name"}]

    def test_an_untouched_form_means_every_ad_and_an_empty_list_means_none(self):
        assert tv.selected_ads(None, ["a", "b"]) == ["a", "b"]
        assert tv.selected_ads([], ["a", "b"]) == []
        assert tv.selected_ads(["b", "zzz"], ["a", "b"]) == ["b"]

    def test_the_range_defaults_to_thirty_days_and_swaps_a_reversed_pair(self):
        today = date(2026, 9, 8)
        assert tv.clean_range(None, None, today) == ("2026-08-10", "2026-09-08")
        assert tv.clean_range("2026-09-05", "2026-09-01", today) == ("2026-09-01", "2026-09-05")
        assert tv.clean_range("garbage", "2026-09-01", today) == ("2026-08-10", "2026-09-08")


class TestTheMarks:
    def _changes(self):
        return [
            {"client": "Acme HVAC", "detected_at": "2026-09-03T02:30:00+00:00", "change_type": "stopped", "verdict_before": "cut",
             "ad_name": "Ad 1", "campaign_name": "C1"},                       # 22:30 on the 2nd, New York
            {"client": "Acme HVAC", "detected_at": "2026-09-03T15:00:00+00:00", "change_type": "renamed", "ad_name": "Ad 2"},
            {"client": "Acme HVAC", "detected_at": "2026-09-03T16:00:00+00:00", "change_type": "stopped", "verdict_before": "keep", "ad_name": "Ad 3"},
            {"client": "Acme HVAC", "detected_at": "2026-09-03T17:00:00+00:00", "change_type": "stopped", "verdict_before": "cut", "ad_name": "Ad 4"},
            {"client": "Acme HVAC", "detected_at": "2026-09-03T18:00:00+00:00", "change_type": "created", "ad_name": "Ad 5"},
            {"client": "Acme HVAC", "detected_at": "2026-09-03T19:00:00+00:00", "change_type": "relaunched", "verdict_before": "cut", "ad_name": "Ad 6"},
            {"client": "Acme HVAC", "detected_at": "2026-09-03T20:00:00+00:00", "change_type": "budget_increased", "verdict_before": "scale", "ad_name": "Ad 7"},
            {"client": "Acme HVAC", "detected_at": "2026-09-03T21:00:00+00:00", "change_type": "edited", "verdict_before": "cut", "ad_name": "Ad 8"},
            {"client": "Other Co", "detected_at": "2026-09-03T15:00:00+00:00", "change_type": "stopped", "ad_name": "X"},
            {"client": "Acme HVAC", "detected_at": "2026-08-01T15:00:00+00:00", "change_type": "stopped", "ad_name": "Old"},
        ]

    def test_changes_land_on_the_local_day_and_only_for_the_client_in_range(self):
        ck = snapshots.client_key("Acme HVAC")
        m = tv.changes_by_bucket(self._changes(), ck, "2026-09-01", "2026-09-30", "daily", ET,
                                 {"stopped": "Stopped", "renamed": "Renamed", "created": "New ad"})
        assert sorted(m) == ["2026-09-02", "2026-09-03"]
        assert m["2026-09-02"]["n"] == 1 and m["2026-09-02"]["suggested"]["types"][0]["ads"][0]["campaign"] == "C1"

    def test_the_hover_is_two_sections_of_counts_with_the_ads_behind_them(self):
        ck = snapshots.client_key("Acme HVAC")
        labels = {"stopped": "Stopped", "renamed": "Renamed", "created": "New ad", "relaunched": "Relaunched", "edited": "Edited", "budget_increased": "Budget increased"}
        d = tv.changes_by_bucket(self._changes(), ck, "2026-09-01", "2026-09-30", "daily", ET, labels)["2026-09-03"]
        assert d["n"] == 7
        assert d["suggested"]["n"] == 2
        assert [t["phrase"] for t in d["suggested"]["types"]] == ["1 ad stopped", "1 budget increased"]
        assert d["suggested"]["types"][0]["ads"][0]["ad"] == "Ad 4" and d["suggested"]["types"][1]["ads"][0]["ad"] == "Ad 7"
        assert d["other"]["n"] == 5
        assert {a["ad"] for t in d["other"]["types"] for a in t["ads"]} == {"Ad 2", "Ad 3", "Ad 5", "Ad 6", "Ad 8"}
        # types follow the change-type order given (CHANGE_TYPES in the app)
        assert [t["phrase"] for t in d["other"]["types"]] == ["1 ad stopped", "1 ad renamed", "1 new ad", "1 ad relaunched", "1 ad edited"]

    def test_the_phrases_read_as_a_person_would_say_them(self):
        assert tv.phrase("stopped", "Stopped", 3) == "3 ads stopped"
        assert tv.phrase("created", "New ad", 4) == "4 new ads"
        assert tv.phrase("created", "New ad", 1) == "1 new ad"
        assert tv.phrase("reassigned", "Ads manager changed", 2) == "2 ads manager changes"
        assert tv.phrase("edited", "Edited", 1) == "1 ad edited"
        assert tv.phrase("budget_increased", "Budget increased", 2) == "2 budgets increased"

    def test_weekly_marks_share_the_week_s_monday_with_the_points(self):
        changes = [{"client": "Acme", "detected_at": "2026-09-03T15:00:00+00:00", "change_type": "stopped", "ad_name": "A"}]
        m = tv.changes_by_bucket(changes, snapshots.client_key("Acme"), "2026-09-01", "2026-09-30", "weekly", ET, {})
        assert list(m) == ["2026-08-31"] and m["2026-08-31"]["n"] == 1


class TestTheRail:
    def test_change_history_sits_under_meta_after_llm_usage(self, monkeypatch):
        from app import config
        monkeypatch.setattr(config, "ENABLE_ANALYTICS", True)
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
        items = nav._platform_items("Facebook")
        assert [i[1] for i in items][-2:] == ["LLM Usage", "Change history"]
        assert items[-1][0] == "/changes" and items[-1][2] == "changes"


class TestThePage:
    @pytest.fixture
    def client_app(self):
        from app.web.app import app
        app.config.update(TESTING=True)
        return app.test_client()

    @pytest.fixture
    def stubbed(self, monkeypatch):
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: [{"client": "Acme HVAC", "ad_id": "1"}, {"client": "Beta", "ad_id": "2"}])
        monkeypatch.setattr(snapshots, "daily_series", lambda ck, s, u, window_days=7, **k: [
            row("a", "2026-09-01", 100.0, 10_000, 100, 10, "Alpha"), row("b", "2026-09-01", 300.0, 10_000, 300, 15, "Bravo"),
            row("a", "2026-09-02", 100.0, 10_000, 200, 10, "Alpha")])
        monkeypatch.setattr(snapshots, "changes", lambda *a, **k: [
            {"client": "Acme HVAC", "detected_at": "2026-09-02T15:00:00+00:00", "change_type": "stopped", "verdict_before": "cut",
             "ad_name": "Bravo", "campaign_name": "C1"}])
        monkeypatch.setattr(snapshots, "ad_state_slim", lambda: ({}, True))
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r1"})
        monkeypatch.setattr(snapshots, "last_finished_any", lambda: {"run_id": "r1"})

    def test_trends_is_the_default_and_the_log_is_view_all(self, client_app, stubbed):
        h = client_app.get("/changes").data.decode("utf-8")
        assert 'class="vl">View</span>' in h and ">Trends</a>" in h and ">All changes</a>" in h
        assert 'list="trclients"' in h, "the rail opens on Trends (Sam, 2026-09-08)"
        log = client_app.get("/changes?view=all").data.decode("utf-8")
        assert 'list="trclients"' not in log and "Date of Change" in log and 'name="view" value="all"' in log

    def test_the_trends_page_asks_for_a_client_first(self, client_app, stubbed):
        h = client_app.get("/changes?view=trends").data.decode("utf-8")
        assert 'list="trclients"' in h and '<option value="Acme HVAC">' in h and '<option value="Beta">' in h
        assert "Pick a client" in h and 'id="trendchart"' not in h

    def test_a_chosen_client_gets_its_ads_all_ticked_and_the_chart_data(self, client_app, stubbed):
        h = client_app.get("/changes?view=trends&client=Acme+HVAC&from=2026-09-01&to=2026-09-08").data.decode("utf-8")
        assert h.count('type="checkbox" name="ad"') == 2
        assert 'name="ad" value="a" checked>' in h and 'name="ad" value="b" checked>' in h
        assert 'id="trendchart"' in h and 'id="trend-data"' in h
        assert '"date": "2026-09-01"' in h and '"cpm": 20.0' in h
        assert '"2026-09-02": {' in h and '"phrase": "1 ad stopped"' in h and '"ad": "Bravo"' in h
        assert 'data-metric="cpm"' in h and 'data-metric="ctr"' in h and 'data-metric="opt_in"' in h
        assert "Select all" in h and "Deselect all" in h
        assert '<details class="adpick">' in h and "Filter by ads" in h, "collapsed by default"
        assert 'name="adsel_client" value="Acme HVAC"' in h

    def test_unticking_an_ad_changes_the_series(self, client_app, stubbed):
        q = "/changes?view=trends&client=Acme+HVAC&from=2026-09-01&to=2026-09-08&adsel_client=Acme+HVAC"
        h = client_app.get(q + "&adsel=1&ad=a").data.decode("utf-8")
        assert '"cpm": 10.0' in h and '"ads": 1' in h and "(1 of 2)" in h
        # the unticked list is the same selection said the short way
        h2 = client_app.get(q + "&skipsel=1&skip=b").data.decode("utf-8")
        assert '"cpm": 10.0' in h2 and "(1 of 2)" in h2

    def test_a_tick_list_made_for_another_client_is_ignored_so_every_ad_starts_ticked(self, client_app, stubbed):
        """Switching client with the old list in the query string deselected everything."""
        h = client_app.get("/changes?view=trends&client=Acme+HVAC&from=2026-09-01&to=2026-09-08"
                           "&adsel_client=Beta&adsel=1").data.decode("utf-8")
        assert "(2 of 2)" in h and '"ads": 2' in h

    def test_weekly_is_offered_and_buckets_on_monday(self, client_app, stubbed):
        h = client_app.get("/changes?view=trends&client=Acme+HVAC&from=2026-09-01&to=2026-09-08&grain=weekly").data.decode("utf-8")
        assert '"date": "2026-08-31"' in h and '"grain": "weekly"' in h and '"2026-08-31": {' in h

    def test_an_unknown_client_is_said_not_charted(self, client_app, stubbed):
        h = client_app.get("/changes?view=trends&client=Nobody").data.decode("utf-8")
        assert "No client called &#39;Nobody&#39;" in h and 'id="trendchart"' not in h

    def test_every_tracked_metric_is_offered_and_four_are_on(self, client_app, stubbed):
        import re
        h = client_app.get("/changes?view=trends&client=Acme+HVAC&from=2026-09-01&to=2026-09-08").data.decode("utf-8")
        tog = re.search(r'<div class="toggles"[^>]*>(.*?)</div>', h, re.S).group(1)
        inputs = re.findall(r"<input type=\"checkbox\" data-metric=\"(\w+)\" data-unit=\"([^\"]*)\" data-axis=\"(\w+)\" data-label=\"([^\"]*)\"( checked)?>", tog)
        assert [i[0] for i in inputs] == ["cpm", "ctr", "opt_in", "cpl", "spend", "impressions", "clicks", "leads"]
        assert [i[0] for i in inputs if i[4]] == ["cpm", "ctr", "opt_in", "cpl"]
        assert dict((i[0], i[2]) for i in inputs)["spend"] == "own" and "Spend <span class=\"faint\">($, own scale)</span>" in tog
        assert "Cost per lead <span class=\"faint\">($)</span>" in tog
        assert '"cpl": ' in h and '"impressions": 20000' in h, "the points carry the new metrics"
