from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import snapshots
from app.web import ad_view, analytics_view as anv
from tests.test_ads_view import ad

DAY3, DAY2, DAY1 = ((datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%d") for n in (3, 2, 1))


class TestStreaks:
    def test_consecutive_sweeps_with_one_verdict_fold_into_a_streak_newest_first(self):
        rows = [{"captured_at": "2026-09-01T10:00:00+00:00", "action": "keep", "reason": "a", "confidence": "high"},
                {"captured_at": "2026-09-01T11:00:00+00:00", "action": "keep", "reason": "b", "confidence": "high"},
                {"captured_at": "2026-09-02T10:00:00+00:00", "action": "cut", "reason": "c", "confidence": "low"},
                {"captured_at": "2026-09-03T10:00:00+00:00", "action": "keep", "reason": "d", "confidence": "high"}]
        s = ad_view.streaks(rows)
        assert [(x["action"], x["sweeps"]) for x in s] == [("keep", 1), ("cut", 1), ("keep", 2)]
        assert s[2]["since"] == "2026-09-01T10:00:00+00:00" and s[2]["until"] == "2026-09-01T11:00:00+00:00" and s[2]["reason"] == "b"
        assert s[0]["label"] == "Working" and s[1]["label"] == "Cut"


class TestStatusFigures:
    def test_counts_by_verdict_and_the_reasons(self):
        from datetime import datetime, timezone
        now = datetime(2026, 9, 8, 12, tzinfo=timezone.utc)
        items = [{"action": "cut", "status": "pending", "verdict_since": "2026-09-05T10:00:00+00:00"},
                 {"action": "cut", "status": "pending", "verdict_since": "2026-09-08T10:00:00+00:00"},
                 {"action": "cut", "status": "done", "confirmed_at": "2026-09-07T10:00:00+00:00"},
                 {"action": "cut", "status": "done"},
                 {"action": "cut", "status": "rejected", "reject_reason": "client"},
                 {"action": "scale", "status": "rejected", "reject_reason": "client"},
                 {"action": "scale", "status": "pending", "verdict_since": "2026-09-01T10:00:00+00:00", "closed_at": "2026-09-02T10:00:00+00:00"}]
        f = anv.status_figures(items, now)
        cut = next(r for r in f["by_verdict"] if r["verdict"] == "cut")
        assert (cut["n"], cut["pending"], cut["stale"], cut["done"], cut["confirmed"], cut["rejected"]) == (5, 2, 1, 1, 1, 1)
        scale = next(r for r in f["by_verdict"] if r["verdict"] == "scale")
        assert scale["pending"] == 0, "superseded while pending is not the team's doing"
        assert f["reasons"] == [("Client instruction", 2)] and f["total"] == 7


class TestThePage:
    @pytest.fixture
    def client_app(self):
        from app.web.app import app
        app.config.update(TESTING=True)
        return app.test_client()

    @pytest.fixture
    def stubbed(self, monkeypatch):
        row7 = ad(name="Fall Tune-Up", ad_id="120001", action="cut", confidence="low", impressions=20_000, clicks=200, clicks_all=300, leads=4,
                  landing_page_views=None, campaign="Fall", body="Book now", title="Tune-up $49", cta_type="LEARN_MORE",
                  creative_concept="Tech opens a unit", creative_hook="A rusted unit", creative_format="talking_head",
                  window_days=7, account_id="111222333", adset_budget=50.0, adset_budget_kind="daily", client_key="acme")
        row30 = {**row7, "window_days": 30, "spend": 400.0}
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "ad_rows", lambda ad_id: [row7, row30] if ad_id == "120001" else [])
        monkeypatch.setattr(snapshots, "ad_verdicts", lambda ad_id, w=7: [
            {"captured_at": DAY3 + "T10:00:00+00:00", "action": "keep", "reason": "fine", "confidence": "high"},
            {"captured_at": DAY2 + "T10:00:00+00:00", "action": "cut", "reason": "costly", "confidence": "low"}])
        monkeypatch.setattr(snapshots, "ad_changes", lambda ad_id: [
            {"ad_id": ad_id, "client": "Acme", "detected_at": DAY2 + "T15:00:00+00:00", "change_type": "edited", "verdict_before": "cut", "ad_name": "Fall Tune-Up"}])
        monkeypatch.setattr(snapshots, "verdict_status_for_ad", lambda ad_id: [
            {"action": "cut", "verdict_since": DAY2 + "T10:00:00+00:00", "status": "done", "status_by": "board", "confirmed_at": None, "closed_at": None}])
        monkeypatch.setattr(snapshots, "open_verdict_status", lambda: ({"120001": {"ad_id": "120001", "action": "cut", "status": "done", "verdict_since": DAY2 + "T10:00:00+00:00"}}, True))
        monkeypatch.setattr(snapshots, "daily_series", lambda ck, s, u, window_days=7, **k: [
            {"ad_id": "120001", "ad_name": "Fall Tune-Up", "day": DAY3, "spend": 100.0, "impressions": 10_000, "clicks": 100, "leads": 2},
            {"ad_id": "120001", "ad_name": "Fall Tune-Up", "day": DAY2, "spend": 100.0, "impressions": 10_000, "clicks": 120, "leads": 3}])
        monkeypatch.setattr(snapshots, "campaigns_for", lambda ids, w: {})
        monkeypatch.setattr(snapshots, "offer_details_for", lambda ids, w: {})
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: [row7])
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r1", "finished_at": DAY1 + "T11:00:00+00:00"})

    def test_the_page_carries_every_section(self, client_app, stubbed):
        r = client_app.get("/ad/120001")
        assert r.status_code == 200
        h = r.data.decode("utf-8")
        for needle in ("Last 7 days", "Last 30 days", "Current Verdict and Status", 'class="stsel"', "Status history", "Verdict history",
                       "Changes", ">Edited<", "Trend", 'id="trendchart"', "Current Creative and Settings", "Tech opens a unit", "AI Answers",
                       "Open in Meta Ads Manager", 'href="/ad-review?client=Acme'):
            assert needle in h, needle
        assert 'class="conf' not in h and '<span class="stb bad">Unconfirmed</span>' in h
        assert f'"date": "{DAY3}"' in h and f'"{DAY2}": {{' in h

    def test_every_section_under_the_cards_is_a_collapsed_bar(self, client_app, stubbed):
        h = client_app.get("/ad/120001").data.decode("utf-8")
        bars = h.count('<details class="sec"')
        assert bars >= 7 and '<details class="sec" open' not in h, bars
        assert '<h2 class="ch">' not in h, "no bare section titles left"
        for title in ("Current Verdict and Status", "Current Creative and Settings"):
            assert '<span class="st">' + title + '</span>' in h, title
        for title, sub in (("Trend", "Historical Change of Metrics"), ("Changes", "Changes Made to this ad on Meta"),
                           ("Verdict history", "History of what verdicts the system assigned to this ad"),
                           ("Status history", "History of what actions the agents took on each verdict"),
                           ("AI Answers", "Every answer by AI for this Ad")):
            assert f'<span class="st">{title} <span class="sub">({sub})</span></span>' in h, title
        order = ["Current Verdict and Status", "Suggested New Ads and Changes", "Trend <span",
                 "Changes <span", "Verdict history <span", "Status history <span", "AI Answers <span", "Current Creative and Settings"]
        # the stub has no suggestions, so that bar is absent here; every bar present must be in order
        present = [t for t in order if ('<span class="st">' + t) in h]
        assert len(present) >= 7 and present == [t for t in order if t in present]
        idx = [h.index('<span class="st">' + t) for t in present]
        assert idx == sorted(idx), present
        assert "new Event('resize')" in h, "opening the Trend bar redraws the chart"
    def test_the_verdict_card_names_every_part_it_shows(self, client_app, stubbed):
        h = client_app.get("/ad/120001").data.decode("utf-8")
        card = h.split('class="card verdict"')[1].split("</details>")[0]
        assert '<span class="vlab">Current verdicts:</span>' in card
        assert '<span class="vlab">Verdict reasoning:</span>' in card
        assert '<div class="who">Assign to Ads manager</div>' in card
        assert "&rarr;" not in card, "an arrow read as the verdict pointing somewhere"
        assert '<div class="vh">Verdict</div><div class="vh">Action taken?</div>' in card
        assert card.count('class="stsel"') == 1, "one dropdown, because there is one verdict"

    def test_a_second_verdict_gets_its_own_row_and_its_own_dropdown(self, client_app, stubbed):
        for r in snapshots.ad_rows("120001"):
            r["secondary_action"] = "landing_page"
            r["secondary_reason"] = "half the clicks never arrive"
        h = client_app.get("/ad/120001").data.decode("utf-8")
        card = h.split('class="card verdict"')[1].split("</details>")[0]
        # both verdicts listed, both reasons given, and a dropdown against each
        assert card.count('class="rv"') == 2 and "half the clicks never arrive" in card
        assert card.count('name="role" value="primary"') == 1
        assert card.count('name="role" value="secondary"') == 1
        assert card.count('class="stsel"') == 2

    def test_the_creative_block_shows_main_content_offer_and_spoken_words(self, client_app, stubbed, monkeypatch):
        rows = snapshots.ad_rows("120001")
        for r in rows:
            r["creative_main"] = "A tech walks the yard naming the rebates"
            r["creative_offer"] = "$39.99 a month, zero down"
            r["creative_transcript"] = "Only $39.99 a month and zero down."
        monkeypatch.setattr(snapshots, "ad_rows", lambda ad_id: rows if ad_id == "120001" else [])
        h = client_app.get("/ad/120001").data.decode("utf-8")
        for needle in ("Main content</span><span>A tech walks the yard naming the rebates",
                       "Offer in the creative</span><span>$39.99 a month, zero down",
                       "Spoken words</span><span>Only $39.99 a month and zero down."):
            assert needle in h, needle
        assert "On-screen offer" not in h

    def test_every_page_opens_on_seven_days_and_thirty_is_one_click_away(self, client_app, stubbed):
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        assert 'aria-current="true">7d</a>' in h, "7 days is the page a visitor lands on"
        assert "window=30" in h and '<input type="hidden" name="window"' not in h
        h30 = client_app.get("/?platform=Facebook&bucket=all&window=30").data.decode("utf-8")
        assert '<input type="hidden" name="window" value="30">' in h30, "a filter form on the 30-day page keeps the window"
        assert 'aria-current="true">30d</a>' in h30

    def test_the_ad_page_leads_with_the_default_window(self, client_app, stubbed):
        h = client_app.get("/ad/120001").data.decode("utf-8")
        assert h.index("Last 7 days") < h.index("Last 30 days")
        assert 'href="/ad-review?client=Acme&amp;days=7"' in h

    def test_the_trend_chart_says_it_is_a_trailing_average_where_nobody_can_miss_it(self, client_app, stubbed):
        import pathlib
        h = client_app.get("/ad/120001").data.decode("utf-8")
        assert '<div class="trendnote" role="note">' in h and "<b>Every point is a 7-day trailing average</b>" in h
        tpl = pathlib.Path(__file__).resolve().parents[1].joinpath("app", "web", "templates")
        assert '<div class="trendnote" role="note">' in tpl.joinpath("_trends.html").read_text(encoding="utf-8"), "the client trends page carries the same note"
        assert ".trendnote{" in tpl.joinpath("_trend_style.html").read_text(encoding="utf-8")

    def test_the_ad_page_offers_every_tracked_metric_with_four_on_and_theme_colours(self, client_app, stubbed):
        import pathlib, re
        h = client_app.get("/ad/120001").data.decode("utf-8")
        tog = re.search(r'<div class="toggles"[^>]*>(.*?)</div>', h, re.S).group(1)
        keys = re.findall(r'data-metric="(\w+)"', tog)
        assert keys == ["cpm", "ctr", "opt_in", "cpl", "spend", "impressions", "clicks", "leads"]
        assert [k for k in keys if f'data-metric="{k}" data-unit' in tog and re.search(rf'data-metric="{k}"[^>]*checked>', tog)] == ["cpm", "ctr", "opt_in", "cpl"]
        css = pathlib.Path(__file__).resolve().parents[1].joinpath("app", "web", "templates", "_trend_style.html").read_text(encoding="utf-8")
        assert css.count("--tr-cpm:") == 3, "a light value on :root and a dark value under both dark selectors"
        assert "#facc15}" not in css.split("@media", 1)[0], "no fixed dark-theme yellow on the light palette"
        assert "#trendchart .ln-cpl{stroke:var(--tr-cpl)}" in css and ".tg-leads{color:var(--tr-leads)}" in css

    def test_the_suggestions_bar_sits_third_when_the_ad_has_tips(self, client_app, stubbed, monkeypatch):
        rows = snapshots.ad_rows("120001")
        tip = {"action": "try_concept", "reason": "This account is missing an ad that runs a rebate offer.",
               "source": "w1", "key": "try_concept|Rival",
               "evidence": {"source_ad_id": "w1", "source_ad_name": "Win", "source_client": "Rival", "offer": "rebate",
                            "metric": "opt_in", "their_value": 0.2, "our_value": 0.1, "offer_copy": ["Rebates up to $2,600"]}}
        for r in rows:
            r["suggestions"] = [tip]
        monkeypatch.setattr(snapshots, "ad_rows", lambda ad_id: rows if ad_id == "120001" else [])
        h = client_app.get("/ad/120001").data.decode("utf-8")
        titles = [t.split("<")[0].strip() for t in h.split('<span class="st">')[1:]]
        assert titles == ["Current Verdict and Status", "Suggested New Ads and Changes",
                          "Trend", "Changes", "Verdict history", "Suggestions history", "Status history", "AI Answers", "Current Creative and Settings"]
        assert "Rebates up to $2,600" in h

    def test_an_unknown_ad_is_a_404_with_a_sentence(self, client_app, stubbed):
        r = client_app.get("/ad/nope")
        assert r.status_code == 404 and "No stored ad with that id" in r.data.decode("utf-8")

    def test_the_name_opens_meta_and_the_icon_opens_the_page(self, client_app, stubbed):
        meta = ('href="https://adsmanager.facebook.com/adsmanager/manage/ads?act=111222333'
                '&amp;selected_ad_ids=120001" target="_blank" rel="noopener noreferrer" title="Open this ad in Meta Ads Manager">'
                'Fall Tune-Up<span class="ext"')
        # bucket=all: the ad's status is Done, so it has left the Needs-a-decision pile
        for url in ("/?platform=Facebook&bucket=all", "/?platform=Facebook&view=campaign&bucket=all"):
            h = client_app.get(url).data.decode("utf-8")
            assert meta in h, url
            assert 'class="adpg" href="/ad/120001"' in h, url
            assert 'class="adlink" href="/ad/120001">Fall Tune-Up</a>' not in h, url

    def test_without_an_account_the_name_falls_back_to_the_page(self, client_app, stubbed, monkeypatch):
        rows = snapshots.current_ads()
        for r in rows:
            r["account_id"] = None
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: rows)
        for url in ("/?platform=Facebook&bucket=all", "/?platform=Facebook&view=campaign&bucket=all"):
            h = client_app.get(url).data.decode("utf-8")
            assert 'class="adlink" href="/ad/120001">Fall Tune-Up</a>' in h, url
            assert 'class="adpg" href="/ad/120001"' in h and "adsmanager.facebook.com" not in h, url

    def test_every_scrolling_table_is_a_frozen_header_frame(self, client_app, sample_sweep, stubbed):
        import pathlib
        tpl = pathlib.Path(__file__).resolve().parents[1].joinpath("app", "web", "templates")
        base = tpl.joinpath("base.html").read_text(encoding="utf-8")
        assert "position:sticky" not in base.split(".frz thead th{")[1].split("}")[0]
        assert "querySelectorAll('.frz')" in base and "translateY(" in base and "r.height - hh" in base
        assert "querySelector('.topbar')" in base and "top - r.top" in base
        for name in ("ads.html", "dashboard.html"):
            css = tpl.joinpath(name).read_text(encoding="utf-8")
            assert "overflow-x:auto;overflow-y:visible}" in css and "  overflow:auto}" not in css, name
        assert ".cx{" in base and "box-shadow:var(--shadow);overflow-x:auto}" in base
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        assert 'class="tablewrap frz"' in h
        assert 'class="cx cxcli frz' in client_app.get("/?platform=Facebook&view=client&bucket=all").data.decode("utf-8")
        assert 'class="cx cxcamp frz"' in client_app.get("/?platform=Facebook&view=campaign&bucket=all").data.decode("utf-8")
        assert 'class="sugwrap frz"' in client_app.get("/ad/120001").data.decode("utf-8")


class TestTheAnalyticsPanel:
    @pytest.fixture
    def client_app(self):
        from app.web.app import app
        app.config.update(TESTING=True)
        return app.test_client()

    def test_the_panel_renders_when_there_are_items(self, client_app, monkeypatch):
        from app import config
        monkeypatch.setattr(config, "ENABLE_ANALYTICS", True)
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: [ad(name="A", action="cut", region="TX")])
        monkeypatch.setattr(snapshots, "verdict_history", lambda days=30: [])
        monkeypatch.setattr(snapshots, "verdict_first_seen", lambda days=30: [])
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r1"})
        monkeypatch.setattr(snapshots, "last_finished_any", lambda: {"run_id": "r1"})
        monkeypatch.setattr(snapshots, "changes", lambda *a, **k: [])
        monkeypatch.setattr(snapshots, "all_verdict_status", lambda days=30: [
            {"action": "cut", "status": "done", "confirmed_at": "2026-09-07T10:00:00+00:00", "client_key": "acme"},
            {"action": "cut", "status": "rejected", "reject_reason": "testing", "client_key": "acme"}])
        h = client_app.get("/analytics?platform=Facebook").data.decode("utf-8")
        assert "What the team did with it" in h and "Done and confirmed" in h and "<b>Testing</b> 1" in h
