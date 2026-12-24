from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import refresh, snapshots
from tests.test_ads_view import ad

NOW = datetime(2026, 9, 15, 20, 0, tzinfo=timezone.utc)


class TestOneSweepAnHour:
    def test_the_loser_sleeps_until_an_hour_after_the_last_finished_sweep(self):
        secs, why = refresh.wait_after_blocked(NOW, NOW - timedelta(minutes=10), 3600, 180)
        assert secs == 3000 and "one interval" in why

    def test_a_stale_lock_keeps_the_short_retry(self):
        """A deploy killed the sweep mid-run: no finished sweep inside the interval."""
        assert refresh.wait_after_blocked(NOW, NOW - timedelta(hours=2), 3600, 180) == (180, "the last finished sweep is older than the interval")
        assert refresh.wait_after_blocked(NOW, None, 3600, 180) == (180, "no finished sweep on record")

    def test_never_less_than_a_minute(self):
        assert refresh.wait_after_blocked(NOW, NOW - timedelta(seconds=3590), 3600, 180)[0] == 60


@pytest.fixture
def client_app():
    from app.web.app import app
    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture
def stub_ads(monkeypatch):
    def _install(rows):
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: rows)
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r1", "finished_at": "2026-09-15T12:00:00+00:00"})
        monkeypatch.setattr(snapshots, "last_finished_any", lambda: {"run_id": "r1", "finished_at": "2026-09-15T12:00:00+00:00"})
        monkeypatch.setattr(snapshots, "open_verdict_status", lambda: ({}, True))
        monkeypatch.setattr(snapshots, "offer_details_for", lambda ids, w: {})
    return _install


class TestTheThemeSwitch:
    def test_every_page_carries_the_switch_and_applies_the_choice_before_paint(self, client_app, stub_ads):
        stub_ads([ad(name="A")])
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        head = h.split("</head>", 1)[0]
        assert "localStorage.getItem('theme')" in head and "setAttribute('data-theme',t)" in head, "applied in <head>, so no flash"
        for v in ("system", "light", "dark"):
            assert f'data-theme-set="{v}"' in h
        assert ".theme button.on{" in h and 'root.removeAttribute(\'data-theme\')' in h, "Auto removes the override"


class TestCsvDownloads:
    def test_the_ads_table_downloads_as_shown(self, client_app, stub_ads):
        stub_ads([ad(name="Do", action="cut", client="Acme", spend=300.0), ad(name="Skip", action="hold", client="Beta", spend=100.0),
                  ad(name="Also", action="rewrite", client="Acme", spend=200.0)])
        r = client_app.get("/export/ads.csv?platform=Facebook&bucket=all&sort=spend&dir=desc")
        assert r.status_code == 200 and r.mimetype == "text/csv" and 'filename="ads-7d-all-' in r.headers["Content-Disposition"]
        lines = r.data.decode("utf-8").splitlines()
        assert lines[0].startswith("Ad ID,Ad,Client,Campaign,Ads manager,Verdict,Reason,Status,Top suggestion,Exact edit,Since,Spend")
        assert [l.split(",")[1] for l in lines[1:]] == ["Do", "Also", "Skip"], "the page's sort"
        todo = client_app.get("/export/ads.csv?platform=Facebook&sort=spend&dir=desc").data.decode("utf-8").splitlines()
        assert [l.split(",")[1] for l in todo[1:]] == ["Do", "Also"], "the default bucket leaves the hold out, as the page does"
        assert "Meta link" in lines[0] and ",https://" in lines[1] or lines[1].endswith(",")

    def test_a_clients_suggestions_download(self, client_app, stub_ads):
        from tests.test_final_suggestion import OFFER
        rows = [ad(name="A", client="Acme", action="cut", suggestion_action="try_concept", suggestion_key="k",
                   suggestion_reason="r", suggestion_source="e", suggestion_evidence={**OFFER, "since": "2026-09-09", "exact_edit": "Add it."}),
                ad(name="B", client="Beta", action="cut")]
        stub_ads(rows)
        r = client_app.get("/export/suggestions.csv?client=Acme&days=7")
        assert r.status_code == 200 and r.mimetype == "text/csv" and 'filename="suggestions-acme-7d-' in r.headers["Content-Disposition"]
        lines = r.data.decode("utf-8").splitlines()
        assert lines[0] == "Kind,Final Suggestion,Exact edit,Since,Reference ad,Reference client,Reference campaign,Meta link,Why,Applies to (ads),Ads"
        assert len(lines) == 2 and "Create an ad with a Free estimate offer for this client" in lines[1] and "Add it." in lines[1] and "9 Sep" in lines[1]
        assert client_app.get("/export/suggestions.csv?client=Nobody").data.decode("utf-8").splitlines()[1:] == []

    def test_the_links_sit_on_the_pages(self, client_app, stub_ads):
        stub_ads([ad(name="A", action="cut")])
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        assert 'href="/export/ads.csv?platform=Facebook&amp;bucket=all" download>Download CSV</a>' in h


class TestDownloadButtons:

    def test_the_ads_board_carries_the_button_beside_filters_not_in_the_pager(self, client_app, stub_ads):
        stub_ads([ad(name="A", action="cut"), ad(name="B", action="cut")])
        h = client_app.get("/?platform=Facebook&bucket=all&page=2&per=1").data.decode("utf-8")
        fbar = h.split('<div class="fbar">', 1)[1].split('<div class="filters', 1)[0]
        assert '<a class="csvbtn" href="/export/ads.csv?platform=Facebook&amp;bucket=all&amp;per=1" download>Download CSV</a>' in fbar, \
            "the page number is dropped: the file is every page"
        pager = h.split('<nav class="pager"', 1)[1]
        assert "export/ads.csv" not in pager
        h2 = client_app.get("/?platform=Facebook&bucket=all&view=campaign").data.decode("utf-8")
        assert 'class="csvbtn"' in h2, "the campaigns view too"

    def test_the_client_board_downloads_as_shown(self, client_app, monkeypatch):
        from app import sample
        from app.web import app as webapp
        monkeypatch.setattr(webapp, "_load_rows", lambda: (sample.rows(), "sample", ""))
        h = client_app.get("/?preview=1&view=queue&sort=client&dir=asc").data.decode("utf-8")
        assert '<a class="csvbtn" href="/export/clients.csv?preview=1&amp;view=queue&amp;sort=client&amp;dir=asc" download>Download CSV</a>' in h
        r = client_app.get("/export/clients.csv?preview=1&view=queue&sort=client&dir=asc")
        assert r.status_code == 200 and r.mimetype == "text/csv" and 'filename="clients-' in r.headers["Content-Disposition"]
        lines = r.data.decode("utf-8").splitlines()
        assert lines[0] == "Client,Service,Client success,Ads manager,Region,Meta spend,Board spend,Meta CPL,Board CPL,CPM,Click-through %,Opt-in %,Impressions,Leads,To act on,Priority,Meta status"
        active = [r_ for r_ in sample.rows() if r_.is_active]
        assert len(lines) - 1 == len(active)
        names = [l.split(",")[0].strip('"') for l in lines[1:]]
        assert names == sorted(names, key=str.lower), "the page's sort"

    def test_the_suggestions_download_sits_in_the_section_bar(self, monkeypatch):
        from flask import render_template
        from app.web.app import app
        from app.web import ads_view
        from tests.test_latest_batch2 import sugg_row
        tips = ads_view.client_tips([sugg_row()], window_days=7)
        with app.test_request_context("/ad-review?client=Acme&days=7"):
            h = render_template("_suggestions.html", tips=tips, collapsed=False, sugg_csv="/export/suggestions.csv?client=Acme&days=7")
            plain = render_template("_suggestions.html", tips=tips, collapsed=False)
        bar = h.split("<summary>", 1)[1].split("</summary>", 1)[0]
        assert '<a class="secsv" href="/export/suggestions.csv?client=Acme&amp;days=7" download' in bar and "event.preventDefault()" in bar
        assert bar.index("secsv") < bar.index('class="sn"'), "right of the title, before the count"
        assert "secsv" not in plain, "the ad page includes the same partial without a client download"

    def test_the_ad_page_downloads_its_own_suggestions(self, client_app, monkeypatch):
        from tests.test_final_suggestion import OFFER
        row7 = ad(name="A", ad_id="120001", client="Acme", action="cut", window_days=7, client_key="acme", account_id="111",
                  suggestion_action="try_concept", suggestion_key="try_concept|Generator Team", suggestion_reason="r",
                  suggestion_source="e", suggestion_evidence={**OFFER, "since": "2026-09-09"})
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "ad_rows", lambda ad_id: [row7] if ad_id == "120001" else [])
        for name in ("ad_verdicts", "ad_changes", "verdict_status_for_ad", "daily_series"):
            monkeypatch.setattr(snapshots, name, lambda *a, **k: [])
        monkeypatch.setattr(snapshots, "open_verdict_status", lambda: ({}, True))
        monkeypatch.setattr(snapshots, "campaigns_for", lambda ids, w: {})
        monkeypatch.setattr(snapshots, "offer_details_for", lambda ids, w: {})
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: [row7])
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r-ad", "finished_at": "2026-09-16T12:00:00+00:00"})
        h = client_app.get("/ad/120001").data.decode("utf-8")
        assert '<a class="secsv" href="/export/suggestions.csv?ad_id=120001&amp;window=7" download' in h
        r = client_app.get("/export/suggestions.csv?ad_id=120001&window=7")
        assert r.status_code == 200 and 'filename="suggestions-ad-120001-7d-' in r.headers["Content-Disposition"]
        lines = r.data.decode("utf-8").splitlines()
        assert lines[0].startswith("Kind,Final Suggestion") and len(lines) == 2 and "Gen Sale" in lines[1]


class TestColumnChooser:
    def test_the_icon_sits_in_the_table_corner_with_its_dropdown_and_script(self, client_app, stub_ads):
        stub_ads([ad(name="A", action="cut")])
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        wrap = h.split('<div class="tablewrap frz"', 1)[1].split("<table", 1)[0]
        assert '<button type="button" class="colpick-btn" id="colpick-btn" aria-label="Choose columns"' in wrap
        assert '<div class="colpick" id="colpick" hidden role="dialog"' in wrap
        assert '<table id="adtbl">' in h and ".tablewrap thead th:first-child{padding-left:32px}" in h, "the icon overlays the first header's corner"
        assert ".colpick-btn{position:absolute;top:5px;left:5px" in h
        js = h.split("var KEY = 'adcols.hidden'", 1)[1]
        assert "tr.querySelector('[colspan]')" in js and "ok.textContent = 'Apply'" in js and "rs.textContent = 'Reset'" in js
        assert "localStorage.setItem(KEY" in js and "cb.checked = hidden.indexOf(l) < 0" in js, "all on unless hidden by the person"
