"""`upsert_current_ads` strips a column PostgREST rejects and still counts the row.
That is correct - the row did land - but the row count alone then reads green while
every ns_* value was silently removed. The dropped set has to reach the caller so the
run summary can say so.
"""
from __future__ import annotations

import requests as rq

from app import snapshots

PG_MISSING = ('{"code":"PGRST204","message":"Could not find the '
              "'ns_cpm' column of 'ad_current' in the schema cache\"}")


class _Resp:
    def __init__(self, status: int, text: str):
        self.status_code, self.text, self.ok = status, text, status < 400

    def raise_for_status(self):
        if not self.ok:
            err = rq.HTTPError(str(self.status_code))
            err.response = self
            raise err


def _install(monkeypatch, bodies: list[tuple[int, str]]) -> list:
    """Fake PostgREST: answers each POST with the next (status, body), records payloads."""
    calls: list = []

    def post(url, headers=None, params=None, json=None, timeout=None):
        calls.append(json)
        status, text = bodies.pop(0)
        return _Resp(status, text)

    monkeypatch.setattr(snapshots, "_base", lambda: ("http://x", "k"))
    monkeypatch.setattr(snapshots.requests, "post", post)
    return calls


def test_the_dropped_column_is_named_in_the_report(monkeypatch):
    calls = _install(monkeypatch, [(400, PG_MISSING), (201, "")])
    report: dict = {}
    rows = [{"ad_id": "1", "window_days": 7, "run_id": "r", "ns_cpm": 30.0}]
    written = snapshots.upsert_current_ads(rows, report)
    assert written == 1, "the row still lands without the bad column"
    assert report["columns_dropped"] == ["ns_cpm"]
    assert "ns_cpm" not in calls[-1][0], "the retry must not carry the bad column"


def test_a_clean_write_reports_nothing_dropped(monkeypatch):
    _install(monkeypatch, [(201, "")])
    report: dict = {}
    snapshots.upsert_current_ads([{"ad_id": "1", "window_days": 7, "run_id": "r"}], report)
    assert report["columns_dropped"] == []


def test_an_unrelated_failure_is_not_mistaken_for_a_missing_column(monkeypatch):
    """Loose matching would silently discard a column that DOES exist."""
    _install(monkeypatch, [(500, "timeout while connecting")])
    report: dict = {}
    written = snapshots.upsert_current_ads(
        [{"ad_id": "1", "window_days": 7, "run_id": "r"}], report)
    assert written == 0
    assert report["columns_dropped"] == []


def test_the_run_summary_records_it(monkeypatch):
    """refresh.run_once must copy the report into summary['skipped'], so the
    sweep's own status carries the fact rather than a log line nobody reads."""
    from app import refresh
    src = open(refresh.__file__, encoding="utf-8").read()
    assert 'summary["skipped"]["columns_dropped"]' in src
    assert "upsert_current_ads(current_rows, write_report)" in src


class TestTheRunRowCarriesTheCounters:

    def _capture(self, monkeypatch, statuses):
        import requests as rq
        from app import snapshots
        sent = []

        class R:
            def __init__(self, code, text=""):
                self.status_code, self.text = code, text

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise rq.HTTPError(str(self.status_code))

        def fake_patch(url, headers=None, params=None, json=None, timeout=None):
            sent.append(dict(json))
            code = statuses.pop(0) if statuses else 204
            text = ("Could not find the 'postpass' column of 'snapshot_run'"
                    if code == 400 else "")
            return R(code, text)

        monkeypatch.setattr(snapshots, "_base", lambda: ("http://x", "k"))
        monkeypatch.setattr(rq, "patch", fake_patch)
        return sent

    def test_postpass_and_north_star_counters_are_written(self, monkeypatch):
        from app import snapshots
        sent = self._capture(monkeypatch, [204])
        ok = snapshots.finish_run("r1", {"clients_total": 3,
                                          "postpass": {"phash": {"fetched": 2}},
                                          "north_star": {"with_bucket": 9}})
        assert ok and sent[0]["postpass"] == {"phash": {"fetched": 2}}
        assert sent[0]["north_star"] == {"with_bucket": 9}

    def test_a_missing_column_does_not_leave_the_run_open(self, monkeypatch):
        """An unclosed run reads as abandoned on /sweepz - worse than a lost counter."""
        from app import snapshots
        sent = self._capture(monkeypatch, [400, 204])
        assert snapshots.finish_run("r1", {"postpass": {"a": 1}, "clients_total": 1})
        assert "postpass" in sent[0] and "postpass" not in sent[1]
        assert sent[1]["finished_at"]


class TestTheWebProcessLogs:
    def test_a_bare_root_logger_gets_one_handler(self, monkeypatch):
        import logging
        from app.web import app as web
        root = logging.getLogger()
        saved = list(root.handlers)
        try:
            root.handlers.clear()
            assert web.configure_logging() is True
            assert len(root.handlers) == 1
            assert web.configure_logging() is False, "never a second handler"
        finally:
            root.handlers[:] = saved


def test_the_same_ad_under_two_client_rows_is_written_once(monkeypatch):
    calls = _install(monkeypatch, [(201, "")])
    report: dict = {}
    rows = [{"ad_id": "1", "window_days": 7, "client": "ACME COATINGS", "run_id": "r"},
            {"ad_id": "2", "window_days": 7, "client": "Summit", "run_id": "r"},
            {"ad_id": "1", "window_days": 7, "client": "Acme Coatings (Columbus, OH)", "run_id": "r"}]
    written = snapshots.upsert_current_ads(rows, report)
    assert written == 2 and len(calls[0]) == 2
    assert [r["ad_id"] for r in calls[0]] == ["1", "2"], "first copy kept, order kept"
    assert report["duplicates_collapsed"] == 1 and report["rows_failed"] == 0


def test_the_same_ad_in_two_windows_is_two_rows(monkeypatch):
    calls = _install(monkeypatch, [(201, "")])
    rows = [{"ad_id": "1", "window_days": 7, "run_id": "r"}, {"ad_id": "1", "window_days": 30, "run_id": "r"}]
    assert snapshots.upsert_current_ads(rows, {}) == 2 and len(calls[0]) == 2


def test_a_failed_chunk_is_counted_as_rows_that_did_not_land(monkeypatch):
    _install(monkeypatch, [(409, '{"code":"21000","message":"ON CONFLICT DO UPDATE command cannot affect row a second time"}'),
                           (409, "again")])
    report: dict = {}
    written = snapshots.upsert_current_ads([{"ad_id": "1", "window_days": 7, "run_id": "r"}], report)
    assert written == 0 and report["rows_failed"] == 1


def test_the_run_summary_carries_the_write_outcome():
    import io as _io, os as _os
    from app import refresh
    src = _io.open(_os.path.join(_os.path.dirname(refresh.__file__), "refresh.py"), encoding="utf-8").read()
    assert 'summary["write"] = {"offered": len(current_rows)' in src
    assert 'summary["skipped"]["ad_rows_failed"]' in src
    from app import snapshots as sn
    ssrc = _io.open(_os.path.join(_os.path.dirname(sn.__file__), "snapshots.py"), encoding="utf-8").read()
    assert '"ads_written", "write", "history"' in ssrc, "finish_run persists both"


def test_infinite_and_nan_numbers_become_null_before_the_write(monkeypatch):
    """Run 20260907T180714Z: one tip with an infinite gap (subject at 0%) made json.dumps
    write `Infinity`, PostgREST answered 400, and 600 rows in three chunks were lost."""
    calls = _install(monkeypatch, [(201, "")])
    report: dict = {}
    rows = [{"ad_id": "1", "window_days": 7, "run_id": "r", "cpl": float("inf"),
             "suggestions": [{"evidence": {"gap": float("inf"), "rank": {"score": float("nan")}}}]}]
    assert snapshots.upsert_current_ads(rows, report) == 1
    sent = calls[0][0]
    assert sent["cpl"] is None and sent["suggestions"][0]["evidence"]["gap"] is None
    assert sent["suggestions"][0]["evidence"]["rank"]["score"] is None
    assert report["non_finite_replaced"] == 3
    import json
    json.dumps(calls[0], allow_nan=False)   # the body is real JSON
