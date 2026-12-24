"""Read-only, per ad, by category; a shared answer appears under every ad it applies to
and says so. Off means a note, never a 404.
"""
from __future__ import annotations

import pytest

from app import config
from app.web import llm_view

ROWS = [
    {"id": 3, "created_at": "2026-09-04T12:00:00+00:00", "job": "fit_check", "scope": "ad",
     "subject_ad_id": "B", "exemplar_ad_id": "A", "client_key": "zen", "client": "Zenith",
     "ad_name": "B", "run_id": "r2", "window_days": 7, "inputs": "financing for Zenith",
     "response": {"fits": False, "why": "no financing anywhere"}, "tokens_in": 500,
     "tokens_out": 40, "usd": 0.00037},
    {"id": 2, "created_at": "2026-09-04T11:00:00+00:00", "job": "describe", "scope": "creative",
     "scope_key": "ig:ig9", "subject_ad_id": "A", "client_key": "acme", "client": "Acme",
     "ad_name": "A", "run_id": "r1", "window_days": 7, "inputs": "3 frames; A",
     "response": {"hook": "rusted unit", "format": "before_after",
                  "concept": "Upgrade old AC for rebates", "on_screen_offer": "REBATES UP TO $2,600"},
     "tokens_in": 4800, "tokens_out": 150, "usd": 0.0029},
    {"id": 1, "created_at": "2026-09-04T10:00:00+00:00", "job": "vertical", "scope": "client",
     "scope_key": "acme", "client_key": "acme", "client": "Acme", "run_id": "r1",
     "window_days": 7, "inputs": "Acme; 3 copies", "response": {"vertical": "hvac"},
     "tokens_in": 101, "tokens_out": 7, "usd": 0.0001},
]
ADS = [
    {"ad_id": "A", "ad_name": "A", "client": "Acme", "client_key": "acme", "instagram_media_id": "ig9"},
    {"ad_id": "A2", "ad_name": "A2", "client": "Acme", "client_key": "acme", "instagram_media_id": "ig9"},
    {"ad_id": "B", "ad_name": "B", "client": "Zenith", "client_key": "zen"},
]


class TestGrouping:
    def test_a_creative_answer_sits_under_every_ad_sharing_it_and_says_so(self):
        by = {g["ad_id"]: g for g in llm_view.group_by_ad(ROWS, ADS)}
        assert "describe" in by["A"]["categories"] and "describe" in by["A2"]["categories"]
        assert by["A"]["categories"]["describe"][0]["shared"] == 1
        assert "describe" not in by["B"]["categories"]

    def test_a_client_answer_sits_under_each_of_its_ads(self):
        by = {g["ad_id"]: g for g in llm_view.group_by_ad(ROWS, ADS)}
        assert by["A"]["categories"]["vertical"][0]["lines"] == [("trade", "hvac")]
        assert "vertical" in by["A2"]["categories"] and "vertical" not in by["B"]["categories"]

    def test_an_ad_answer_sits_under_its_subject_only(self):
        by = {g["ad_id"]: g for g in llm_view.group_by_ad(ROWS, ADS)}
        fc = by["B"]["categories"]["fit_check"][0]
        assert fc["shared"] == 0 and fc["lines"] == [("fits", "no"), ("why", "no financing anywhere")]
        assert "fit_check" not in by["A"]["categories"]

    def test_the_newest_ad_comes_first_and_categories_keep_their_order(self):
        groups = llm_view.group_by_ad(ROWS, ADS)
        assert groups[0]["ad_id"] == "B", "its fit check is the newest answer"
        assert list(groups[1]["categories"]) == ["vertical", "describe"]

    def test_without_ad_rows_answers_fall_back_to_subject_or_client(self):
        groups = llm_view.group_by_ad(ROWS, [])
        keys = {(g["ad_id"], g["client"]) for g in groups}
        assert ("B", "Zenith") in keys and ("A", "Acme") in keys
        assert (None, "Acme") in keys, "a client answer with no ads is a client group"

    def test_a_fan_out_is_capped_and_the_rest_counted(self):
        many = [{"ad_id": f"x{i}", "client_key": "acme", "client": "Acme"} for i in range(60)]
        groups = llm_view.group_by_ad([ROWS[2]], many)
        assert len(groups) == llm_view.MAX_FAN_OUT
        assert groups[0]["categories"]["vertical"][0]["more"] == 20


@pytest.fixture
def client_app():
    from app.web.app import app
    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture
def stub(monkeypatch):
    from app import snapshots
    monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
    monkeypatch.setattr(snapshots, "is_configured", lambda: True)
    monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: ADS)
    monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r1"})
    monkeypatch.setattr(snapshots, "last_finished_any", lambda: {"run_id": "r1"})
    monkeypatch.setattr(snapshots, "llm_cost_rows", lambda *a, **k: ROWS)
    monkeypatch.setattr(snapshots, "llm_usd_last_24h", lambda: 0.5)

    def _install(rows, total=None):
        monkeypatch.setattr(snapshots, "llm_responses",
                            lambda **k: (rows, total if total is not None else len(rows)))
    return _install


class TestThePage:
    def test_off_means_a_note_not_a_404(self, client_app, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", False)
        r = client_app.get("/llm")
        assert r.status_code == 200 and "switched off" in r.data.decode("utf-8")

    def test_it_renders_answers_per_ad_by_category(self, client_app, stub):
        stub(ROWS)
        h = client_app.get("/llm?platform=Facebook").data.decode("utf-8")
        assert "Zenith" in h and "Acme" in h
        assert "Creative description" in h and "Upgrade old AC for rebates" in h
        assert "Fit check" in h and "no financing anywhere" in h
        assert "shared with 1 other ad" in h
        assert 'name="job"' in h and 'name="client"' in h

    def test_nothing_stored_says_so(self, client_app, stub):
        stub([])
        assert "No LLM answers stored yet" in client_app.get("/llm").data.decode("utf-8")

    def test_it_pages_and_states_the_total(self, client_app, stub):
        stub(ROWS, total=250)
        h = client_app.get("/llm?page=2").data.decode("utf-8")
        assert "250 answers stored" in h and "Older" in h and "Newer" in h

    def test_it_is_read_only(self, client_app, stub):
        stub(ROWS)
        assert client_app.post("/llm").status_code == 405


class TestTheSpendPanel:
    """Cost, from the same stored rows the guard reads - no vendor, no new credential."""

    NOW = __import__("datetime").datetime(2026, 9, 4, 12, 0, tzinfo=__import__("datetime").timezone.utc)

    def _rows(self):
        from datetime import timedelta
        n = self.NOW
        return [
            {"created_at": (n - timedelta(hours=1)).isoformat(), "job": "fit_check", "usd": 0.01, "client": "Acme"},
            {"created_at": (n - timedelta(hours=30)).isoformat(), "job": "describe", "usd": 0.02, "client": "Acme"},
            {"created_at": (n - timedelta(days=10)).isoformat(), "job": "describe", "usd": 0.03, "client": "Zenith"},
            {"created_at": "not a date", "job": "vertical", "usd": 9.0, "client": "Broken"},
        ]

    def test_the_windows_nest_and_ignore_unparseable_rows(self):
        c = llm_view.cost_summary(self._rows(), now=self.NOW, day_cap=10.0, run_cap=1.0)
        assert c["today"] == {"usd": 0.01, "calls": 1}
        assert c["day"] == {"usd": 0.01, "calls": 1}
        assert c["week"] == {"usd": 0.03, "calls": 2}
        assert c["month"] == {"usd": 0.06, "calls": 3}

    def test_the_guard_figure_wins_over_the_computed_one(self):
        c = llm_view.cost_summary(self._rows(), now=self.NOW, day_cap=10.0, run_cap=1.0, spent_24h=5.0)
        assert c["day_guard_usd"] == 5.0 and c["day_pct"] == 50

    def test_by_kind_and_by_client_sort_by_money(self):
        c = llm_view.cost_summary(self._rows(), now=self.NOW)
        assert [j["job"] for j in c["by_job"]] == ["describe", "fit_check"]
        assert c["by_job"][0]["usd"] == 0.05 and c["by_job"][0]["label"] == "Creative description"
        assert c["by_client"][0]["client"] == "Acme" and c["by_client"][0]["usd"] == 0.03

    def test_fourteen_days_oldest_first_with_today_last(self):
        c = llm_view.cost_summary(self._rows(), now=self.NOW)
        assert len(c["by_day"]) == 14
        assert c["by_day"][-1]["day"] == "4 Sep" and c["by_day"][-1]["usd"] == 0.01
        assert c["by_day"][-2]["usd"] == 0.02, "yesterday's answer is yesterday's money"
        assert c["by_day_max"] == 0.03

    def test_the_page_shows_the_panel(self, client_app, stub):
        stub(ROWS)
        h = client_app.get("/llm").data.decode("utf-8")
        assert "<h2>Spend</h2>" in h and "the guard" in h
        assert "$0.50" in h and "5% of the $10 daily cap" in h
