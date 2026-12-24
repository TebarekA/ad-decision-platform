"""What has to stay true: a new finished run replaces every kept table at once; what people
write between sweeps - the status column, the newest LLM answers, the 24-hour spend - is
read on every visit; the pages share one copy of each table; and the aggregate read is
shaped exactly like the history rows it replaces, with a spoken fallback when the view
is not there.
"""
from __future__ import annotations

import logging
from collections import Counter

import pytest
import requests

from app import config, snapshots
from tests.test_ads_view import ad

RUN = {"run_id": "r1", "finished_at": "2026-09-14T11:00:00+00:00"}
CHANGE = {"ad_id": "A", "client": "Acme", "client_key": "acme", "ad_name": "A", "campaign_name": "C1",
          "detected_at": "2026-09-02T15:00:00+00:00", "change_type": "stopped", "verdict_before": "cut"}
FIRST_SEEN = [{"ad_id": "A", "action": "cut", "captured_at": "2026-09-01T10:00:00+00:00",
               "client_key": "acme", "client": "Acme"}]


@pytest.fixture
def client_app():
    from app.web.app import app
    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture
def store(monkeypatch):
    """Every store read the four pages make, stubbed and counted. `state["run"]` is the
    id of the last finished sweep of any window; `state["book_run"]` the 7-day one."""
    calls: Counter = Counter()
    state = {"run": "r1", "book_run": "r1"}

    def counted(name, value):
        def f(*a, **k):
            calls[name] += 1
            return value
        monkeypatch.setattr(snapshots, name, f)

    monkeypatch.setattr(config, "ENABLE_ANALYTICS", True)
    monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
    monkeypatch.setattr(snapshots, "is_configured", lambda: True)
    monkeypatch.setattr(snapshots, "last_finished_run",
                        lambda *a, **k: {"run_id": state["book_run"], "finished_at": RUN["finished_at"]})
    monkeypatch.setattr(snapshots, "last_finished_any",
                        lambda: {"run_id": state["run"], "finished_at": RUN["finished_at"]})
    counted("current_ads", [ad(name="A", client="Acme", action="cut"), ad(name="B", client="Beta", action="keep")])
    counted("changes", [CHANGE])
    counted("ad_state_slim", ({"A": {"ad_id": "A", "active": False, "adset_name": "Set 1"}}, True))
    counted("verdict_first_seen", FIRST_SEEN)
    counted("all_verdict_status", [])
    counted("open_verdict_status", ({}, True))
    counted("llm_cost_rows", [])
    counted("llm_usd_last_24h", 0.0)
    counted("llm_responses", ([], 0))
    counted("daily_series", [])
    return state, calls


class TestTheChangeLog:
    def test_it_reads_the_log_and_the_state_once_per_sweep(self, client_app, store):
        state, calls = store
        for _ in range(2):
            h = client_app.get("/changes?view=all").data.decode("utf-8")
            assert '<span class="who">Set 1</span>' in h, "the ad set comes from the slim state"
            assert '<span class="st-stopped">stopped</span>' in h, "so does the standing now"
        assert calls["changes"] == 1 and calls["ad_state_slim"] == 1

    def test_a_new_finished_sweep_replaces_both(self, client_app, store):
        state, calls = store
        client_app.get("/changes?view=all")
        state["run"] = "r2"
        client_app.get("/changes?view=all")
        assert calls["changes"] == 2 and calls["ad_state_slim"] == 2

    def test_without_a_finished_run_it_reads_live_every_time(self, client_app, store, monkeypatch):
        state, calls = store
        monkeypatch.setattr(snapshots, "last_finished_any", lambda: None)
        client_app.get("/changes?view=all")
        client_app.get("/changes?view=all")
        assert calls["changes"] == 2


class TestAnalytics:
    def test_history_and_changes_once_status_every_visit(self, client_app, store):
        state, calls = store
        for _ in range(2):
            h = client_app.get("/analytics").data.decode("utf-8")
            assert "Does the team act on this?" in h
        assert calls["verdict_first_seen"] == 1 and calls["changes"] == 1 and calls["current_ads"] == 1
        assert calls["all_verdict_status"] == 2, "what people did is read on every visit"

    def test_the_agreement_panel_reads_the_first_seen_rows(self, client_app, store):
        import re
        h = client_app.get("/analytics").data.decode("utf-8")
        row = re.search(r"<tr>\s*<td>cut</td>(.*?)</tr>", h, re.S).group(1)
        cells = re.findall(r'<td class="n">(.*?)</td>', row, re.S)
        assert cells[0].strip() == "1" and cells[1].strip() == "1", cells

    def test_the_pages_share_one_change_log(self, client_app, store):
        state, calls = store
        client_app.get("/analytics")
        client_app.get("/changes?view=all")
        client_app.get("/changes?view=trends&client=Acme&from=2026-09-01&to=2026-09-08")
        assert calls["changes"] == 1


class TestTheTrendsClientList:
    def test_it_comes_from_the_shared_book(self, client_app, store):
        state, calls = store
        client_app.get("/?platform=Facebook&bucket=all")
        h = client_app.get("/changes").data.decode("utf-8")
        assert '<option value="Acme">' in h and '<option value="Beta">' in h
        assert calls["current_ads"] == 1, "the board had already built the book"


class TestTheLlmPage:
    def test_book_and_cost_rows_once_answers_every_visit(self, client_app, store):
        state, calls = store
        for _ in range(2):
            assert client_app.get("/llm").status_code == 200
        assert calls["current_ads"] == 1 and calls["llm_cost_rows"] == 1
        assert calls["llm_responses"] == 2 and calls["llm_usd_last_24h"] == 2


class TestTheStoreReads:
    @pytest.fixture
    def base(self, monkeypatch):
        monkeypatch.setattr(snapshots, "_base", lambda: ("https://x.supabase.co", "k"))

    def test_first_seen_rows_are_shaped_like_history_rows(self, base, monkeypatch):
        seen = []

        def fake(path, params, cap=20_000):
            seen.append((path, params))
            return [{"ad_id": "1", "action": "cut", "client_key": "a", "client": "A",
                     "first_at": "2026-09-01T00:00:00+00:00"}], True
        monkeypatch.setattr(snapshots, "_get_all", fake)
        rows = snapshots.verdict_first_seen(30)
        assert rows == [{"ad_id": "1", "action": "cut", "captured_at": "2026-09-01T00:00:00+00:00",
                         "client_key": "a", "client": "A"}]
        path, params = seen[0]
        assert path == "ad_verdict_first" and "first_at" in params["select"]
        assert params["last_at"].startswith("gte."), "the population is ads with a row in the window"
        assert params["order"] == "first_at.asc,ad_id.asc,action.asc,client_key.asc", \
            "a total order - ties in first_at would let pages skip and repeat rows"

    def test_a_missing_view_falls_back_to_the_full_history_and_says_so(self, base, monkeypatch, caplog):
        def missing(path, params, cap=20_000):
            raise requests.HTTPError("404 Client Error: relation ad_verdict_first does not exist")
        monkeypatch.setattr(snapshots, "_get_all", missing)
        monkeypatch.setattr(snapshots, "verdict_history", lambda days=30, *a, **k: [{"marker": days}])
        with caplog.at_level(logging.WARNING):
            assert snapshots.verdict_first_seen(30) == [{"marker": 30}]
        assert "ad_verdict_first" in caplog.text and "migrate_snapshots" in caplog.text

    def test_the_slim_state_reads_three_fields(self, base, monkeypatch):
        seen = []

        def fake(path, params, cap=20_000):
            seen.append((path, params))
            return [{"ad_id": "A", "active": True, "adset_name": "S"}], True
        monkeypatch.setattr(snapshots, "_get_all", fake)
        state, complete = snapshots.ad_state_slim()
        assert state == {"A": {"ad_id": "A", "active": True, "adset_name": "S"}} and complete
        assert seen[0][0] == "ad_state" and seen[0][1]["select"] == "ad_id,active,adset_name"

    def test_the_last_finished_sweep_of_any_window_is_by_finish_time(self, base, monkeypatch):
        seen = {}

        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return [{"run_id": "r9", "window_days": 30, "finished_at": "2026-09-14T15:28:52+00:00"}]

        def fake_get(url, headers=None, params=None, timeout=None):
            seen.update(params or {})
            return R()
        monkeypatch.setattr(snapshots.requests, "get", fake_get)
        assert snapshots.last_finished_any()["run_id"] == "r9"
        assert seen["order"] == "finished_at.desc" and seen["finished_at"] == "not.is.null"
