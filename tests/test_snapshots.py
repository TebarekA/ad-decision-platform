"""Tests for the stored-snapshot layer and the sweep that fills it.

No network. What is being tested is the wiring, the join key, the skip accounting and
the failure behaviour - not Supabase or the Graph API.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import refresh, snapshots
from app.engine.models import Account, Ad, Metrics, Verdict, Action


# --- the join key -------------------------------------------------------------
class TestClientKey:
    def test_case_and_spacing_do_not_break_the_join(self):
        assert snapshots.client_key("  Summit Services  ") == snapshots.client_key("summit services")

    def test_punctuation_is_deleted_not_collapsed(self):
        """The bug this exists to prevent: "A/C" collapsing to "a c" while the same
        client typed "AC" stays "ac", so a client the board lists once never joins."""
        assert snapshots.client_key("Summit Services A/C") == snapshots.client_key("Summit Services AC")
        assert snapshots.client_key("Smith & Sons") == snapshots.client_key("Smith and Sons".replace(" and ", " "))

    def test_empty_is_empty_not_an_exception(self):
        assert snapshots.client_key(None) == ""
        assert snapshots.client_key("   ") == ""

    def test_distinct_clients_stay_distinct(self):
        assert snapshots.client_key("Air Rescue Pros") != snapshots.client_key("Air Rescue")


class TestStaleness:
    def test_a_missing_timestamp_is_stale_not_fresh(self):
        """Unknown age must never read as current. A blank captured_at showing as
        fresh is how a week-old number gets presented as live."""
        assert snapshots.is_stale(None) is True
        assert snapshots.is_stale("not-a-date") is True

    def test_recent_is_not_stale(self):
        now = datetime.now(timezone.utc)
        assert snapshots.is_stale(now.isoformat(), now=now) is False

    def test_beyond_the_window_is_stale(self):
        now = datetime.now(timezone.utc)
        old = (now - snapshots.STALE_AFTER - timedelta(minutes=1)).isoformat()
        assert snapshots.is_stale(old, now=now) is True

    def test_postgrest_timestamps_parse(self):
        assert snapshots.parse_ts("2026-08-29T23:29:24.44332+00:00") is not None
        assert snapshots.parse_ts("2026-08-29T23:29:24Z") is not None


class TestPlatformGate:
    def test_only_meta_labels_count(self):
        assert snapshots.is_meta_platform("Facebook")
        assert snapshots.is_meta_platform("meta")
        assert not snapshots.is_meta_platform("YouTube")
        assert not snapshots.is_meta_platform("TikTok")
        assert not snapshots.is_meta_platform(None)


# --- the sweep's target selection --------------------------------------------
class Row:
    def __init__(self, client, platform="Facebook", account_id=None, active=True, cpl=None):
        self.client, self.platform, self.account_id = client, platform, account_id
        self._active, self.cpl = active, cpl

    @property
    def is_active(self):
        return self._active


class TestTargets:
    def test_inactive_rows_are_not_swept(self):
        rows = [Row("A"), Row("B", active=False)]
        assert [r.client for r in refresh.targets(rows)] == ["A"]

    def test_non_meta_services_are_not_swept(self):
        rows = [Row("A"), Row("B", platform="YouTube"), Row("C", platform="TikTok")]
        assert [r.client for r in refresh.targets(rows)] == ["A"]

    def test_one_client_on_two_boards_is_swept_once(self):
        """Same client, same Meta account, one snapshot row. Sweeping both would just
        have the second overwrite the first while paying twice at the API."""
        rows = [Row("Crestview"), Row("crestview")]
        assert len(refresh.targets(rows)) == 1

    def test_the_row_carrying_an_account_number_wins(self):
        """Only that row can match by id instead of by name, which is the difference
        between a confident match and a guess."""
        rows = [Row("Crestview"), Row("Crestview", account_id="123")]
        picked = refresh.targets(rows)
        assert len(picked) == 1 and picked[0].account_id == "123"

    def test_a_nameless_row_is_skipped_rather_than_keyed_as_blank(self):
        assert refresh.targets([Row(""), Row(None), Row("A")]) != []
        assert len(refresh.targets([Row(""), Row(None), Row("A")])) == 1


# --- the sweep's gates and accounting ----------------------------------------
class TestSweepGates:
    def test_the_flag_off_is_reported_not_silent(self, monkeypatch):
        monkeypatch.setattr(refresh.config, "ENABLE_SNAPSHOT_REFRESH", False)
        s = refresh.run_once()
        assert s["skipped"]["flag_disabled"] == 1
        assert "ENABLE_SNAPSHOT_REFRESH" in s["detail"]

    def test_missing_meta_credentials_name_themselves(self, monkeypatch):
        monkeypatch.setattr(refresh.config, "ENABLE_SNAPSHOT_REFRESH", True)
        monkeypatch.setattr(refresh.meta_live, "is_configured", lambda: False)
        monkeypatch.setattr(refresh.config, "missing", lambda g: ["META_ACCESS_TOKEN"])
        s = refresh.run_once()
        assert "no_credentials:meta" in s["skipped"]
        assert "META_ACCESS_TOKEN" in s["detail"]

    def test_a_held_lease_skips_the_cycle_instead_of_double_sweeping(self, monkeypatch):
        monkeypatch.setattr(refresh.config, "ENABLE_SNAPSHOT_REFRESH", True)
        monkeypatch.setattr(refresh.meta_live, "is_configured", lambda: True)
        monkeypatch.setattr(refresh.monday, "is_configured", lambda: True)
        monkeypatch.setattr(refresh.snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(refresh.snapshots, "acquire_lease", lambda *a, **k: False)
        s = refresh.run_once()
        assert "lease_held" in s["skipped"]

    def test_no_store_refuses_rather_than_sweeping_into_nowhere(self, monkeypatch):
        monkeypatch.setattr(refresh.config, "ENABLE_SNAPSHOT_REFRESH", True)
        monkeypatch.setattr(refresh.meta_live, "is_configured", lambda: True)
        monkeypatch.setattr(refresh.monday, "is_configured", lambda: True)
        monkeypatch.setattr(refresh.snapshots, "is_configured", lambda: False)
        monkeypatch.setattr(refresh.config, "missing", lambda g: ["SUPABASE_URL"])
        s = refresh.run_once()
        assert "no_credentials:supabase" in s["skipped"]


# --- row shaping --------------------------------------------------------------
def make_live(ok=True, ads=None, status_error=None, account_id="111"):
    """A minimal stand-in for meta_live.ClientLive."""
    from app.meta_live import AdVerdict, ClientLive
    live = ClientLive(client="c", account_id=account_id, account_name="Acct",
                      confidence="NAME_EXACT", match_reason="name")
    if status_error:
        live.error = status_error
    if ads:
        live.ads = ads
    return live


def make_av(spend, impressions, clicks, leads, action=Action.CUT):
    acct = Account(id="111", client_name="c", platform="meta")
    ad = Ad(id="a1", name="Ad One", account=acct,
            metrics=Metrics(spend=spend, impressions=impressions, clicks=clicks, leads=leads),
            created_at=datetime.now(timezone.utc) - timedelta(hours=300), frequency=1.4)
    from app.meta_live import AdVerdict
    return AdVerdict(ad, Verdict(action=action, reason="because"))


class TestRowShaping:
    def test_an_unmatched_client_stores_why_not_a_blank(self):
        live = make_live(account_id=None, status_error="not in the portfolio")
        row = refresh._account_row(Row("Acme"), live, 30)
        assert row["status"] == "unmatched"
        assert "portfolio" in row["detail"]
        assert row.get("cpl") is None

    def test_a_paused_account_is_paused_not_an_error(self):
        """A matched account with nothing running is benign. Filing it as an error
        puts it in the same count as a real failure and sends the team looking for a
        problem that is not there."""
        live = make_live(status_error="No active ads in this account.")
        live.reason_code = "no_ads"
        row = refresh._account_row(Row("Acme"), live, 30)
        assert row["status"] == "no_ads"
        assert row["detail"]

    def test_a_real_fetch_failure_is_still_an_error(self):
        live = make_live(status_error="Meta fetch failed: 500")
        live.reason_code = "fetch_failed"
        assert refresh._account_row(Row("Acme"), live, 30)["status"] == "error"

    def test_a_healthy_client_stores_the_whole_metric_ladder(self):
        live = make_live(ads=[make_av(1000.0, 200_000, 2_000, 40)])
        row = refresh._account_row(Row("Acme"), live, 30)
        assert row["status"] == "ok"
        assert row["cpl"] == pytest.approx(25.0)
        assert row["cpm"] == pytest.approx(5.0)
        assert row["ctr"] == pytest.approx(0.01)
        assert row["opt_in"] == pytest.approx(0.02)
        assert row["client_key"] == snapshots.client_key("Acme")

    def test_history_records_only_ads_that_delivered(self):
        """An ad with no impressions always diagnoses to 'hold: no impressions yet'.
        Storing thousands of those would multiply the history to say nothing."""
        rows = refresh._ad_rows(
            Row("Acme"),
            make_live(ads=[make_av(500.0, 50_000, 500, 10), make_av(0.0, 0, 0, 0)]),
            30, "run1")
        assert len(rows) == 1
        assert rows[0]["impressions"] == 50_000

    def test_a_long_verdict_sentence_is_stored_whole(self):
        from app.meta_live import AdVerdict
        long_reason = ("CPM is $30.00 against this account's median $10.00 (higher by 200%), and CTR is "
                       "1.00% against this account's median 4.00% (lower by 75%). ") * 4
        av = make_av(500.0, 50_000, 500, 10)
        av = AdVerdict(av.ad, Verdict(action=Action.CUT, reason=long_reason,
                                      secondary=Verdict(action=Action.LANDING_PAGE, reason=long_reason)))
        rows = refresh._ad_rows(Row("Acme"), make_live(ads=[av]), 30, "run1")
        cur = refresh._current_ad_rows(Row("Acme"), make_live(ads=[av]), 30, "run1")
        assert len(long_reason) > 500, "the shape that used to be cut"
        for r in (rows[0], cur[0]):
            assert r["reason"] == long_reason.strip()
            assert r["secondary_reason"] == long_reason.strip()

    def test_a_missing_metric_is_stored_as_null_never_zero(self):
        """Zero leads and unknown leads lead to opposite decisions."""
        rows = refresh._ad_rows(Row("Acme"),
                                make_live(ads=[make_av(500.0, 50_000, 500, 0)]),
                                30, "run1")
        assert rows[0]["cpl"] is None
        assert rows[0]["leads"] == 0


# --- the ragged-batch bug -----------------------------------------------------
class TestBatchAlignment:
    """PostgREST rejects a bulk body whose objects have different keys - 400, whole
    batch, "All object keys must match". Account rows are legitimately ragged: a
    matched client carries the full metric ladder, an unmatched one carries a status
    and a reason. The first write test passed on five clients only because all five
    were matched, so the sample never exercised the mixed shape.
    """

    def test_every_row_ends_up_with_the_same_keys(self):
        rows = [{"a": 1, "b": 2}, {"a": 3}, {"c": 4}]
        out = snapshots._align(rows)
        assert {frozenset(r) for r in out} == {frozenset({"a", "b", "c"})}

    def test_absent_keys_become_null_not_dropped(self):
        out = snapshots._align([{"a": 1, "b": 2}, {"a": 3}])
        assert out[1]["b"] is None

    def test_present_values_survive_alignment(self):
        out = snapshots._align([{"a": 1, "b": 2}, {"a": 3}])
        assert out[0]["a"] == 1 and out[0]["b"] == 2 and out[1]["a"] == 3

    def test_a_real_mixed_sweep_batch_aligns(self):
        """The exact shape that failed: an ok row with the full ladder next to an
        unmatched row that has no metrics at all."""
        ok = {"client_key": "a", "window_days": 30, "status": "ok", "cpl": 40.0,
              "cpm": 20.0, "ctr": 0.01, "opt_in": 0.1, "verdicts": {"Cut": 1}}
        unmatched = {"client_key": "b", "window_days": 30, "status": "unmatched",
                     "detail": "not in the portfolio"}
        out = snapshots._align([ok, unmatched])
        assert len({frozenset(r) for r in out}) == 1
        assert out[1]["cpl"] is None and out[1]["detail"] == "not in the portfolio"
        assert out[0]["detail"] is None

    def test_an_empty_batch_is_not_an_error(self):
        assert snapshots._align([]) == []


class TestRunLogCarriesTheOutcome:
    """`accounts_written` is the number that separates a sweep that worked from one
    that visited every client and stored nothing. It was missing from the first cut
    of finish_run, so the run log reported null for exactly the field the log exists
    to record."""

    def test_finish_run_sends_the_outcome_fields(self, monkeypatch):
        sent = {}

        class FakeResp:
            def raise_for_status(self): pass

        def fake_patch(url, **kw):
            sent.update(kw.get("json") or {})
            return FakeResp()

        monkeypatch.setattr(snapshots, "_base", lambda: ("http://x", "k"))
        monkeypatch.setattr(snapshots.requests, "patch", fake_patch)
        summary = refresh.empty_summary()
        summary.update(clients_total=110, clients_ok=83, accounts_written=110,
                       verdicts_written=1410, ads_seen=1410, history=True)
        assert snapshots.finish_run("r1", summary) is True
        for field in ("clients_total", "clients_ok", "accounts_written",
                      "verdicts_written", "ads_seen", "history"):
            assert field in sent, f"{field} never reaches the run log"
        assert sent["accounts_written"] == 110
        assert sent["finished_at"]


# --- lease lifecycle ----------------------------------------------------------
class TestLeaseIsLive:
    def test_a_future_expiry_is_held(self):
        exp = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        assert snapshots.lease_is_live({"expires_at": exp}) is True

    def test_a_past_expiry_is_free(self):
        exp = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        assert snapshots.lease_is_live({"expires_at": exp}) is False

    def test_missing_or_unparseable_counts_as_free(self):
        """The safe direction. Treating a dead lease as held would stall every
        sweep until a human noticed."""
        assert snapshots.lease_is_live(None) is False
        assert snapshots.lease_is_live({}) is False
        assert snapshots.lease_is_live({"expires_at": "not-a-date"}) is False

    def test_it_is_not_the_staleness_window(self):
        """is_stale answers 'is this snapshot too old to trust' against six hours.
        A lease expiring in two minutes is live; that answer must not come from the
        snapshot-staleness rule."""
        exp = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
        assert snapshots.lease_is_live({"expires_at": exp}) is True
        assert snapshots.is_stale(exp) is False


class TestAbandonedRun:
    def _run(self, minutes_ago, finished=None):
        started = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        return {"started_at": started.isoformat(), "finished_at": finished}

    def test_a_finished_run_is_never_abandoned(self):
        r = self._run(600, finished="2026-08-29T23:50:13+00:00")
        assert snapshots.abandoned_run(r, lease_holder_live=False) is False

    def test_a_running_sweep_holding_the_lease_is_not_abandoned(self):
        assert snapshots.abandoned_run(self._run(5), lease_holder_live=True) is False

    def test_an_old_unfinished_run_with_no_live_lease_is_abandoned(self):
        """The exact state a deploy leaves behind: container killed mid-sweep, the
        row never closed, the lease long expired."""
        assert snapshots.abandoned_run(self._run(60), lease_holder_live=False) is True

    def test_a_recent_unfinished_run_is_given_grace(self):
        """Between the lease lapsing and the next renewal there is a window where a
        healthy sweep briefly has no live lease. It must not be declared dead."""
        assert snapshots.abandoned_run(self._run(2), lease_holder_live=False) is False

    def test_no_run_at_all_is_not_abandoned(self):
        assert snapshots.abandoned_run(None, lease_holder_live=False) is False


class TestLeaseRenewal:
    def test_losing_the_lease_reports_false_so_the_sweep_stops(self, monkeypatch):
        class R:
            def raise_for_status(self): pass
            def json(self): return []          # no row matched our holder filter
        monkeypatch.setattr(snapshots, "_base", lambda: ("http://x", "k"))
        monkeypatch.setattr(snapshots.requests, "patch", lambda *a, **k: R())
        assert snapshots.renew_lease("meta_sweep", "me", 300) is False

    def test_still_holding_it_reports_true(self, monkeypatch):
        class R:
            def raise_for_status(self): pass
            def json(self): return [{"name": "meta_sweep", "holder": "me"}]
        monkeypatch.setattr(snapshots, "_base", lambda: ("http://x", "k"))
        monkeypatch.setattr(snapshots.requests, "patch", lambda *a, **k: R())
        assert snapshots.renew_lease("meta_sweep", "me", 300) is True

    def test_a_network_blip_does_not_abort_a_healthy_sweep(self, monkeypatch):
        """If we really are dead the lease expires on its own. Killing a working
        sweep over one failed HTTP call trades a real outage for a phantom one."""
        def boom(*a, **k): raise RuntimeError("connection reset")
        monkeypatch.setattr(snapshots, "_base", lambda: ("http://x", "k"))
        monkeypatch.setattr(snapshots.requests, "patch", boom)
        assert snapshots.renew_lease("meta_sweep", "me", 300) is True


class TestReadsPaginate:

    def _session(self, monkeypatch, total, page=1000):
        seen = []

        class R:
            def __init__(self, rows): self._rows = rows; self.status_code = 206
            def raise_for_status(self): pass
            def json(self): return self._rows

        def fake_get(url, headers=None, params=None, timeout=None):
            rng = (headers or {}).get("Range", "0-999")
            start = int(rng.split("-")[0])
            seen.append(start)
            return R([{"i": i} for i in range(start, min(start + page, total))])

        monkeypatch.setattr(snapshots, "_base", lambda: ("http://x", "k"))
        monkeypatch.setattr(snapshots.requests, "get", fake_get)
        return seen

    def test_it_walks_past_the_first_page(self, monkeypatch):
        seen = self._session(monkeypatch, total=1711)
        rows, complete = snapshots._get_all("ad_current", {})
        assert len(rows) == 1711 and complete
        assert seen == [0, 1000]

    def test_a_single_short_page_stops_immediately(self, monkeypatch):
        seen = self._session(monkeypatch, total=40)
        rows, complete = snapshots._get_all("ad_current", {})
        assert len(rows) == 40 and complete and seen == [0]

    def test_an_exact_multiple_still_terminates(self, monkeypatch):
        """1,000 rows exactly looks identical to a truncated page - the loop has to
        ask once more rather than guess."""
        seen = self._session(monkeypatch, total=2000)
        rows, complete = snapshots._get_all("ad_current", {})
        assert len(rows) == 2000 and complete
        assert seen == [0, 1000, 2000]

    def test_hitting_the_cap_reports_incomplete_rather_than_pretending(self, monkeypatch):
        """A partial list presented as the whole thing is the failure. Say so."""
        self._session(monkeypatch, total=10_000)
        rows, complete = snapshots._get_all("ad_current", {}, cap=2000)
        assert len(rows) == 2000 and complete is False

    def test_no_store_is_not_an_error(self, monkeypatch):
        monkeypatch.setattr(snapshots, "_base", lambda: None)
        assert snapshots._get_all("ad_current", {}) == ([], True)


class TestOneLeasePerCycle:

    def _setup(self, monkeypatch, acquired=True):
        calls = {"acquire": 0, "release": 0, "runs": []}
        monkeypatch.setattr(refresh.config, "SNAPSHOT_WINDOWS", (7, 30))
        monkeypatch.setattr(refresh.snapshots, "acquire_lease",
                            lambda *a, **k: calls.__setitem__("acquire", calls["acquire"] + 1) or acquired)
        monkeypatch.setattr(refresh.snapshots, "release_lease",
                            lambda *a, **k: calls.__setitem__("release", calls["release"] + 1))

        def fake_run(window_days=30, **kw):
            calls["runs"].append((window_days, kw.get("own_lease")))
            return refresh.empty_summary()

        monkeypatch.setattr(refresh, "run_once", fake_run)
        return calls

    def test_the_lease_is_taken_once_for_every_window(self, monkeypatch):
        calls = self._setup(monkeypatch)
        refresh.run_cycle()
        assert calls["acquire"] == 1, "one lease, not one per window"
        assert calls["release"] == 1
        assert [w for w, _ in calls["runs"]] == [7, 30]

    def test_the_windows_do_not_take_their_own(self, monkeypatch):
        calls = self._setup(monkeypatch)
        refresh.run_cycle()
        assert all(own is False for _, own in calls["runs"])

    def test_seven_days_runs_first(self, monkeypatch):
        """The board opens on 7, so it is the one that must not be stale."""
        calls = self._setup(monkeypatch)
        refresh.run_cycle()
        assert calls["runs"][0][0] == 7

    def test_a_held_lease_runs_nothing_at_all(self, monkeypatch):
        calls = self._setup(monkeypatch, acquired=False)
        out = refresh.run_cycle()
        assert calls["runs"] == []
        assert "lease_held" in out[0]["skipped"]

    def test_the_lease_is_released_even_when_a_window_raises(self, monkeypatch):
        calls = self._setup(monkeypatch)
        def boom(**kw):
            raise RuntimeError("meta down")
        monkeypatch.setattr(refresh, "run_once", boom)
        with pytest.raises(RuntimeError):
            refresh.run_cycle()
        assert calls["release"] == 1, "a crash must not strand the lease"

class TestOfferDetailsForOlderTips:
    def test_it_reads_the_winners_words_from_the_stored_rows_in_chunks(self, monkeypatch):
        from app import snapshots
        calls = []

        def fake_get_all(path, params, cap=20_000):
            calls.append((path, params))
            ids = params["ad_id"][4:-1].split(",")
            return [{"ad_id": i, "creative_offer": f"OFFER {i}", "title": f"T {i}", "body": f"B {i}"} for i in ids], True
        monkeypatch.setattr(snapshots, "_get_all", fake_get_all)
        out = snapshots.offer_details_for([str(i) for i in range(150)] + [None, ""], 7)
        assert len(out) == 150 and out["7"] == {"creative_offer": "OFFER 7", "title": "T 7", "body": "B 7"}
        assert len(calls) == 2 and calls[0][0] == "ad_current"
        assert calls[0][1]["select"] == "ad_id,creative_offer,title,body" and calls[0][1]["window_days"] == "eq.7"
        assert snapshots.offer_details_for([], 7) == {}
