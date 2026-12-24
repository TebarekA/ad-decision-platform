"""The agreement panel reads the shadow history, and its numbers line up with their headers."""
from __future__ import annotations

import pytest

from app import config
from app.web import analytics_view


HISTORY = [
    {"ad_id": "A", "action": "cut", "captured_at": "2026-09-02T10:00:00+00:00", "client_key": "acme"},
    {"ad_id": "A", "action": "cut", "captured_at": "2026-09-03T10:00:00+00:00", "client_key": "acme"},
    {"ad_id": "B", "action": "cut", "captured_at": "2026-09-02T10:00:00+00:00", "client_key": "zen"},
]
CHANGES = [{"ad_id": "A", "change_type": "stopped", "detected_at": "2026-09-03T14:00:00+00:00"}]
CURRENT = [{"ad_id": "B", "action": "cut", "captured_at": "2026-09-04T10:00:00+00:00",
            "client": "Zenith", "client_key": "zen", "spend": 50, "region": "TX", "cpm": 20.0}]


class TestTheFunctionWithHistory:
    def test_a_stop_after_the_first_verdict_counts_as_acted_on(self):
        lag = analytics_view.cut_lag(HISTORY, CHANGES)
        row = {r["verdict"]: r for r in lag["by_verdict"]}["cut"]
        assert row["said"] == 2 and row["acted"] == 1
        assert row["median_lag_hours"] == 28.0, "from the FIRST verdict, not the latest"

    def test_current_rows_alone_can_never_show_an_action(self):
        """The bug, pinned: the stopped ad is not current, and the current one is
        stamped after the change."""
        lag = analytics_view.cut_lag(CURRENT, CHANGES)
        assert all(r["acted"] == 0 for r in lag["by_verdict"])


@pytest.fixture
def client_app():
    from app.web.app import app
    app.config.update(TESTING=True)
    return app.test_client()


class TestThePage:
    def test_acted_on_is_not_zero_when_the_history_says_otherwise(self, client_app, monkeypatch):
        from app import snapshots
        monkeypatch.setattr(config, "ENABLE_ANALYTICS", True)
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: CURRENT)
        monkeypatch.setattr(snapshots, "verdict_history", lambda *a, **k: HISTORY)
        monkeypatch.setattr(snapshots, "verdict_first_seen", lambda *a, **k: HISTORY)
        monkeypatch.setattr(snapshots, "changes", lambda *a, **k: CHANGES)
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r1"})
        monkeypatch.setattr(snapshots, "last_finished_any", lambda: {"run_id": "r1"})
        monkeypatch.setattr(snapshots, "all_verdict_status", lambda *a, **k: [])
        h = client_app.get("/analytics?platform=Facebook").data.decode("utf-8")
        assert "Does the team act on this?" in h
        import re
        row = re.search(r"<tr>\s*<td>cut</td>(.*?)</tr>", h, re.S).group(1)
        cells = re.findall(r'<td class="n">(.*?)</td>', row, re.S)
        assert cells[0].strip() == "2" and cells[1].strip() == "1", cells

    def test_number_headers_are_right_aligned_like_their_numbers(self, client_app, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_ANALYTICS", True)
        h = client_app.get("/analytics").data.decode("utf-8")
        assert "th.n,td.n{text-align:right" in h


class TestActsOn:

    def test_the_mapping(self):
        from app.web.analytics_view import acts_on
        assert acts_on("stopped", "cut") and not acts_on("stopped", "keep") and not acts_on("stopped", "scale")
        assert acts_on("budget_increased", "scale") and not acts_on("budget_increased", "cut")
        assert not acts_on("relaunched", "scale") and not acts_on("relaunched", "cut")
        assert acts_on("edited", "soften") and acts_on("edited", "fix_targeting") and not acts_on("edited", "cut")
        assert not acts_on("renamed", "cut") and not acts_on(None, "cut") and not acts_on("stopped", None)

    def test_a_relaunch_of_a_cut_ad_is_not_agreement(self):
        from app.web import analytics_view as av
        verdicts = [{"ad_id": "A", "action": "cut", "captured_at": "2026-09-01T10:00:00+00:00"},
                    {"ad_id": "B", "action": "scale", "captured_at": "2026-09-01T10:00:00+00:00"}]
        changes = [{"ad_id": "A", "change_type": "relaunched", "detected_at": "2026-09-03T14:00:00+00:00"},
                   {"ad_id": "B", "change_type": "budget_increased", "detected_at": "2026-09-03T14:00:00+00:00"}]
        by = {r["verdict"]: r for r in av.cut_lag(verdicts, changes)["by_verdict"]}
        assert by["cut"]["acted"] == 0 and by["scale"]["acted"] == 1
