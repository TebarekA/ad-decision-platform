from __future__ import annotations

import pytest

from app import snapshots, suggestion_history as sh
from app.web import ads_view as av
from tests.test_ads_view import ad
from tests.test_final_suggestion import OFFER

NOW = "2026-09-16T20:00:00+00:00"


def row(ad_id="1", kind="try_concept", key="try_concept|Generator Team", ev=None):
    return {"ad_id": ad_id, "client_key": "acme",
            "suggestions": [{"action": kind, "key": key, "reason": "r", "evidence": {**OFFER, "since": "2026-09-09"} if ev is None else ev}]}


class TestTheSweepSide:
    def test_one_row_per_ad_identity_and_referenced_ad_with_the_first_date_from_the_evidence(self):
        rows = sh.rows_for([row("1"), row("2", ev={**OFFER, "source_ad_id": "g2"}), row("1")], 7, "r1", NOW)
        assert [(r["ad_id"], r["identity"], r["source_ad_id"]) for r in rows] == [("1", "try_concept|Generator Team", "g1"), ("2", "try_concept|Generator Team", "g2")]
        assert rows[0]["first_at"] == "2026-09-09T00:00:00+00:00" and rows[0]["last_at"] == NOW and rows[0]["run_first"] == rows[0]["run_last"] == "r1"
        assert rows[1]["first_at"] == NOW, "no since on the evidence: first seen now"
        assert rows[0]["kind"] == "try_concept" and rows[0]["evidence"]["offer"] == "free_estimate" and rows[0]["window_days"] == 7

    def test_the_upsert_merges_on_the_pair_key(self, monkeypatch):
        import requests
        calls = []

        class R:
            def raise_for_status(self):
                pass
        monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
        monkeypatch.setenv("SUPABASE_SERVICE_KEY", "k")
        monkeypatch.setattr(requests, "post", lambda url, headers=None, params=None, json=None, timeout=None: calls.append((url, headers, params, len(json))) or R())
        assert snapshots.upsert_ad_suggestions(sh.rows_for([row("1")], 7, "r1", NOW)) == 1
        url, headers, params, n = calls[0]
        assert url.endswith("/rest/v1/ad_suggestion") and params == {"on_conflict": "ad_id,window_days,identity,source_ad_id"}
        assert headers["Prefer"] == "resolution=merge-duplicates,return=minimal" and n == 1


class TestThePage:
    def test_the_view_says_the_suggestion_the_way_the_page_does_and_marks_the_current_one(self):
        stored = [{"identity": "try_concept|Generator Team", "kind": "try_concept", "source_ad_id": "g1",
                   "evidence": {**OFFER, "exact_edit": "Add it."}, "first_at": "2026-09-09T00:00:00+00:00", "last_at": NOW},
                  {"identity": "copy_variant|x", "kind": "copy_variant", "source_ad_id": "z",
                   "evidence": '{"source_client": "Acme", "source_ad_name": "Old twin", "diffs": []}', "first_at": "2026-09-01T00:00:00+00:00", "last_at": "2026-09-03T00:00:00+00:00"}]
        v = av.suggestion_history(stored, ["try_concept|Generator Team"])
        assert v[0]["final_text"] == "Create an ad with a Free estimate offer for this client" and v[0]["exact"] == "Add it."
        assert v[0]["ref_ad"] == "Gen Sale" and v[0]["ref_client"] == "Generator Team" and v[0]["current"] is True
        assert v[1]["label"] and v[1]["ref_ad"] == "Old twin" and v[1]["current"] is False, "evidence stored as text still reads"

    def test_the_ad_page_carries_the_section_under_the_verdict_history(self, monkeypatch):
        from app.web.app import app
        row7 = ad(name="A", ad_id="120001", client="Acme", action="cut", window_days=7, client_key="acme", account_id="111")
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "ad_rows", lambda ad_id: [row7] if ad_id == "120001" else [])
        for name in ("ad_verdicts", "ad_changes", "verdict_status_for_ad", "daily_series"):
            monkeypatch.setattr(snapshots, name, lambda *a, **k: [])
        monkeypatch.setattr(snapshots, "open_verdict_status", lambda: ({}, True))
        monkeypatch.setattr(snapshots, "campaigns_for", lambda ids, w: {})
        monkeypatch.setattr(snapshots, "offer_details_for", lambda ids, w: {})
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: [row7])
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r-h", "finished_at": "2026-09-16T12:00:00+00:00"})
        monkeypatch.setattr(snapshots, "ad_suggestions", lambda ad_id, w=7: [
            {"identity": "try_concept|Generator Team", "kind": "try_concept", "source_ad_id": "g1", "evidence": {**OFFER, "exact_edit": "Add it."},
             "first_at": "2026-09-09T00:00:00+00:00", "last_at": NOW}])
        app.config.update(TESTING=True)
        h = app.test_client().get("/ad/120001").data.decode("utf-8")
        i_v, i_s, i_t = h.index("Verdict history <span"), h.index("Suggestions history <span"), h.index("AI Answers")
        assert i_v < i_s < i_t, "its own section, right under Verdict history"
        assert '<span class="sub">(All suggestions previously given for this ad)</span>' in h
        sec = h[i_s:i_t]
        assert "Gen Sale" in sec and "Generator Team" in sec and "Create an ad with a Free estimate offer for this client" in sec and "Add it." in sec
        assert 'class="thumb"' not in sec and "<th>First suggested</th><th>Last seen</th>" in sec


class TestLeaveAlone:
    def test_a_kept_ad_with_landing_page_work_is_not_left_alone(self):
        rows = av.decorate([ad(name="quiet", action="keep"),
                            ad(name="page", action="keep", secondary_action="improve_landing_page", secondary_reason="slow"),
                            ad(name="watch", action="watch")])
        assert [r["ad_name"] for r in av.apply_filters(rows, {"bucket": "quiet"})] == ["quiet", "watch"]
        assert [r["ad_name"] for r in av.apply_filters(rows, {"bucket": "page"})] == ["page"], "it sits on the Landing page tab"
        assert len(av.apply_filters(rows, {"bucket": "all"})) == 3
        counts = {k: n for k, _l, n, _s in av.counts(rows)}
        assert counts["quiet"] == 2 and counts["page"] == 1
