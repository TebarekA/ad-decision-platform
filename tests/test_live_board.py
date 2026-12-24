"""Tests for the live columns on the triage board."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import snapshots
from app.web import views


class Row:

    def __init__(self, client, cpl=None, spend=None, platform="Facebook",
                 manager="Casey", region="PA", csm="Dana", active=True):
        self.client, self.cpl, self.spend = client, cpl, spend
        self.platform, self.ads_manager, self.region, self.csm = platform, manager, region, csm
        self.status = self.service_status = self.payment_status = None
        self.board_priority = self.board_group = None
        self.account_id = None
        self.unmapped = {}
        self._active = active

    @property
    def is_active(self):
        return self._active


def snap(client, *, cpl=None, cpm=None, ctr=None, opt_in=None, spend=None,
         status="ok", needs_action=0, captured_at=None, detail=None):
    return {
        "client_key": snapshots.client_key(client), "client": client,
        "status": status, "detail": detail,
        "cpl": cpl, "cpm": cpm, "ctr": ctr, "opt_in": opt_in, "spend": spend,
        "leads": 10, "ads": 5, "delivering": 4, "needs_action": needs_action,
        "verdicts": {"Cut": needs_action} if needs_action else {},
        "captured_at": captured_at or datetime.now(timezone.utc).isoformat(),
        "account_id": "111", "confidence": "NAME_EXACT",
    }


def snaps(*pairs):
    return {s["client_key"]: s for s in pairs}


# --- the two-baseline rule ----------------------------------------------------
class TestBaselinesAreNeverPooled:
    def test_live_median_uses_only_live_numbers(self):
        rows = [Row("A", cpl=10.0), Row("B", cpl=10.0), Row("C", cpl=10.0)]
        s = snaps(snap("A", cpl=100.0), snap("B", cpl=200.0), snap("C", cpl=300.0))
        assert views.live_book_median(rows, s) == 200.0
        assert views.book_median(rows) == 10.0

    def test_a_client_without_a_snapshot_does_not_enter_the_live_median(self):
        rows = [Row("A", cpl=10.0), Row("B", cpl=10.0)]
        assert views.live_book_median(rows, snaps(snap("A", cpl=50.0))) == 50.0

    def test_a_failed_snapshot_does_not_enter_the_live_median(self):
        """An unmatched client has no number, not a zero."""
        rows = [Row("A"), Row("B")]
        s = snaps(snap("A", cpl=50.0), snap("B", status="unmatched"))
        assert views.live_book_median(rows, s) == 50.0

    def test_inactive_rows_are_excluded_from_the_live_median(self):
        rows = [Row("A", ), Row("B", active=False)]
        s = snaps(snap("A", cpl=50.0), snap("B", cpl=500.0))
        assert views.live_book_median(rows, s) == 50.0

    def test_no_live_data_gives_no_live_median_rather_than_zero(self):
        assert views.live_book_median([Row("A", cpl=10.0)], {}) is None


class TestSeverityUsesTheMatchingBaseline:
    def test_a_row_with_live_data_is_judged_on_live(self):
        """Board says this client is fine; Meta says it is 3x the live median. The
        live verdict wins, and the row records that it did."""
        rows = [Row("A", cpl=10.0)]
        out = views.to_view(rows, baseline=10.0,
                            snaps=snaps(snap("A", cpl=300.0)), live_baseline=100.0)
        assert out[0]["priority_class"] == "bad"
        assert out[0]["priority_source"] == "meta"

    def test_a_row_without_live_data_falls_back_to_the_board(self):
        out = views.to_view([Row("A", cpl=300.0)], baseline=100.0,
                            snaps={}, live_baseline=100.0)
        assert out[0]["priority_class"] == "bad"
        assert out[0]["priority_source"] == "monday"

    def test_a_row_with_neither_says_so(self):
        out = views.to_view([Row("A")], baseline=100.0, snaps={}, live_baseline=100.0)
        assert out[0]["priority_source"] == "none"
        assert out[0]["priority_class"] == "none"

    def test_live_is_not_judged_against_the_board_baseline(self):
        """The regression that would matter: a live CPL of 60 against a live median of
        100 is healthy, but against the board's median of 20 it would read as a
        three-times-over emergency. Each number meets its own median."""
        out = views.to_view([Row("A", cpl=20.0)], baseline=20.0,
                            snaps=snaps(snap("A", cpl=60.0)), live_baseline=100.0)
        assert out[0]["priority_class"] == "good"


# --- what a row carries -------------------------------------------------------
class TestRowFields:
    def test_live_metrics_are_scaled_for_display(self):
        out = views.to_view([Row("A")], None,
                            snaps=snaps(snap("A", ctr=0.0295, opt_in=0.10)))
        assert out[0]["live_ctr"] == pytest.approx(2.95)
        assert out[0]["live_opt_in"] == pytest.approx(10.0)

    def test_a_client_never_swept_reads_as_unknown_not_zero(self):
        out = views.to_view([Row("A", spend=500.0)], None, snaps={})
        assert out[0]["live_status"] == "none"
        assert out[0]["live_spend"] is None
        assert out[0]["live_cpl"] is None
        assert out[0]["spend"] == 500.0, "the board figure must survive"

    def test_an_unmatched_client_carries_the_reason(self):
        out = views.to_view([Row("A")], None,
                            snaps=snaps(snap("A", status="unmatched",
                                             detail="not in the portfolio")))
        assert out[0]["live_status"] == "unmatched"
        assert "portfolio" in out[0]["live_detail"]
        assert out[0]["live_cpl"] is None

    def test_a_failed_snapshot_exposes_no_metrics(self):
        """Guards against a status change leaking numbers from a run that errored."""
        out = views.to_view([Row("A")], None,
                            snaps=snaps(snap("A", cpl=99.0, status="error")))
        assert out[0]["live_cpl"] is None

    def test_staleness_is_flagged_when_the_caller_supplies_a_check(self):
        old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        out = views.to_view([Row("A")], None,
                            snaps=snaps(snap("A", cpl=50.0, captured_at=old)),
                            stale_fn=snapshots.is_stale)
        assert out[0]["live_stale"] is True

    def test_the_board_number_is_never_overwritten_by_the_live_one(self):
        """One field, one owner. Both are carried; neither replaces the other."""
        out = views.to_view([Row("A", cpl=25.0, spend=1000.0)], None,
                            snaps=snaps(snap("A", cpl=75.0, spend=4000.0)))
        assert out[0]["cpl"] == 25.0 and out[0]["live_cpl"] == 75.0
        assert out[0]["spend"] == 1000.0 and out[0]["live_spend"] == 4000.0


class TestGroupRollUps:
    def _view(self):
        rows = [Row("A", cpl=10.0, manager="Casey"), Row("B", cpl=10.0, manager="Casey"),
                Row("C", cpl=10.0, manager="Alex")]
        s = snaps(snap("A", cpl=40.0, cpm=20.0, ctr=0.01, opt_in=0.10, spend=1000.0, needs_action=2),
                  snap("B", cpl=60.0, cpm=30.0, ctr=0.02, opt_in=0.20, spend=2000.0, needs_action=1),
                  snap("C", cpl=200.0, cpm=50.0, ctr=0.005, opt_in=0.05, spend=500.0, needs_action=4))
        return views.to_view(rows, 10.0, snaps=s, live_baseline=60.0)

    def test_each_group_carries_the_whole_live_ladder(self):
        gs = {g["name"]: g for g in views.group(self._view(), "ads_manager")}
        assert gs["Casey"]["live_median"] == 50.0
        assert gs["Casey"]["live_cpm"] == 25.0
        assert gs["Casey"]["live_ctr"] == pytest.approx(1.5)
        assert gs["Casey"]["live_opt_in"] == pytest.approx(15.0)
        assert gs["Casey"]["live_spend"] == 3000.0
        assert gs["Casey"]["live_needs_action"] == 3

    def test_groups_rank_on_the_live_median_when_there_is_one(self):
        """'This ads manager has a better lead cost' has to be answered from Meta's
        numbers, not from a column typed by hand once a week."""
        gs = views.group(self._view(), "ads_manager")
        assert [g["name"] for g in gs] == ["Alex", "Casey"]

    def test_a_group_reports_how_many_of_its_rows_are_live(self):
        rows = [Row("A", cpl=10.0), Row("B", cpl=10.0)]
        v = views.to_view(rows, 10.0, snaps=snaps(snap("A", cpl=40.0)), live_baseline=40.0)
        g = views.group(v, "ads_manager")[0]
        assert g["with_live"] == 1 and g["count"] == 2

    def test_groups_fall_back_to_the_board_median_with_no_live_data(self):
        rows = [Row("A", cpl=10.0, manager="Casey"), Row("B", cpl=90.0, manager="Alex")]
        gs = views.group(views.to_view(rows, 50.0, snaps={}), "ads_manager")
        assert [g["name"] for g in gs] == ["Alex", "Casey"]
        assert gs[0]["live_median"] is None


class TestSorting:
    def test_every_live_sort_key_maps_to_a_real_field(self):
        out = views.to_view([Row("A")], None, snaps=snaps(snap("A", cpl=1.0)))
        for key, (field, _dir) in views.SORTS.items():
            assert field in out[0], f"sort key {key} points at a field no row carries"

    def test_rate_columns_open_worst_first(self):
        """A LOW click-through or opt-in is the problem, so the first click on those
        headers must surface the worst, not the best."""
        assert views.SORTS["live_ctr"][1] == "asc"
        assert views.SORTS["live_optin"][1] == "asc"
        assert views.SORTS["live_cpl"][1] == "desc"
        assert views.SORTS["live_cpm"][1] == "desc"

    def test_rows_with_no_live_value_sort_last_in_both_directions(self):
        rows = views.to_view([Row("A"), Row("B")], None,
                             snaps=snaps(snap("A", cpl=50.0)))
        for direction in ("asc", "desc"):
            out, _, _ = views.sort_view(list(rows), "live_cpl", direction)
            assert out[0]["client"] == "A", "unknown must never rank as best or worst"


# --- the page -----------------------------------------------------------------
@pytest.fixture
def client_app():
    from app.web.app import app
    app.config.update(TESTING=True)
    return app.test_client()


class TestThePage:
    def test_the_sample_board_never_shows_live_data(self, client_app, monkeypatch):
        """Sample clients are invented. Joining them to real stored figures would put
        a real client's spend on a page whose banner says the numbers are made up -
        and would leave the board's own sort headers pointing at live columns that
        cannot exist for those rows.
        """
        called = []
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "latest_by_client",
                            lambda *a, **k: called.append(1) or {})
        body = client_app.get("/?preview=1").data.decode("utf-8")
        assert called == [], "the sample board must not read the snapshot store"
        assert "Live from Meta" not in body

    def test_the_kill_switch_takes_the_columns_off_without_a_redeploy(
            self, client_app, monkeypatch):
        from app import config
        monkeypatch.setattr(config, "DISABLE_LIVE_COLUMNS", True)
        called = []
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "latest_by_client",
                            lambda *a, **k: called.append(1) or {})
        client_app.get("/")
        assert called == [], "DISABLE_LIVE_COLUMNS must stop the read, not just the render"

    def test_sweepz_reports_the_outcome_not_the_credentials(self, client_app, monkeypatch):
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "latest_by_client", lambda *a, **k: {
            "a": {"status": "ok", "captured_at": datetime.now(timezone.utc).isoformat()},
            "b": {"status": "unmatched", "captured_at": None}})
        monkeypatch.setattr(snapshots, "last_run", lambda *a, **k: {"run_id": "r1"})
        body = client_app.get("/sweepz").get_json()
        assert body["stored_clients"] == 2
        assert body["by_status"] == {"ok": 1, "unmatched": 1}
        assert body["stale"] == 1, "a snapshot with no timestamp counts as stale"

    def test_sweepz_says_so_when_there_is_no_store(self, client_app, monkeypatch):
        monkeypatch.setattr(snapshots, "is_configured", lambda: False)
        body = client_app.get("/sweepz").get_json()
        assert body["configured"] is False and "SUPABASE" in body["reason"]


class TestFilterAndPillAgree:

    def _setup(self):
        # Board says both are fine. Meta says A is three times the live median.
        rows = [Row("A", cpl=10.0), Row("B", cpl=10.0)]
        s = snaps(snap("A", cpl=300.0), snap("B", cpl=100.0))
        return rows, s, 100.0

    def test_the_filter_selects_what_the_pill_shows(self):
        rows, s, live_base = self._setup()
        params = {"flag": "bad", "_baseline": 10.0, "_snaps": s,
                  "_live_baseline": live_base}
        picked = {r.client for r in views.apply_filters(rows, params)}
        shown = {r["client"] for r in views.to_view(rows, 10.0, snaps=s,
                                                    live_baseline=live_base)
                 if r["priority_class"] == "bad"}
        assert picked == shown == {"A"}

    def test_with_no_live_data_the_filter_still_uses_the_board(self):
        rows = [Row("A", cpl=300.0), Row("B", cpl=10.0)]
        params = {"flag": "bad", "_baseline": 100.0, "_snaps": {},
                  "_live_baseline": None}
        assert [r.client for r in views.apply_filters(rows, params)] == ["A"]

    def test_classify_row_prefers_live_only_when_both_sides_exist(self):
        """No live baseline means no live comparison - falling back to the board is
        correct, silently comparing a live number to a board median is not."""
        row = Row("A", cpl=10.0)
        s = snaps(snap("A", cpl=300.0))
        assert views.classify_row(row, 10.0, s, None) == views.classify(10.0, 10.0)
        assert views.classify_row(row, 10.0, s, 100.0) == views.classify(300.0, 100.0)


class TestLikeForLikeComparison:
    """The KPI card puts Meta's median next to the board's. Those two numbers must
    describe the SAME clients. Comparing a live median over the Facebook rows against
    a board median over every row - Facebook, TikTok and YouTube - would put two
    populations side by side and present the difference as a data-quality gap.
    """

    def test_the_board_figure_covers_only_the_clients_with_live_data(self):
        from app.web.app import _live_stats
        shown = views.to_view(
            [Row("A", cpl=10.0, spend=100.0), Row("B", cpl=90.0, spend=900.0),
             Row("C", cpl=50.0, spend=500.0, platform="YouTube")],
            50.0,
            snaps=snaps(snap("A", cpl=40.0, spend=400.0),
                        snap("B", cpl=60.0, spend=600.0)),
            live_baseline=50.0)
        st = _live_stats(shown, 50.0, 7)
        assert st["covered"] == 2
        assert st["board_cpl_here"] == 50.0, "median of 10 and 90, not of all three"
        assert st["board_spend_here"] == 1000.0, "the YouTube row must not be counted"
        assert st["spend"] == 1000.0

    def test_a_covered_client_with_no_board_figure_is_excluded_from_the_board_median(self):
        from app.web.app import _live_stats
        shown = views.to_view([Row("A", cpl=10.0), Row("B")], 10.0,
                              snaps=snaps(snap("A", cpl=40.0), snap("B", cpl=60.0)),
                              live_baseline=50.0)
        st = _live_stats(shown, 50.0, 7)
        assert st["covered"] == 2 and st["board_cpl_count"] == 1
        assert st["board_cpl_here"] == 10.0

    def test_no_board_figures_at_all_reads_as_none_not_zero(self):
        from app.web.app import _live_stats
        shown = views.to_view([Row("A")], None, snaps=snaps(snap("A", cpl=40.0)),
                              live_baseline=40.0)
        st = _live_stats(shown, 40.0, 7)
        assert st["board_cpl_here"] is None and st["board_spend_here"] is None


class TestSweepStateIsDistinguishable:
    """"Running", "finished" and "died halfway" all leave accounts_written null.
    Reporting them as one state is how a container killed mid-sweep reads exactly
    like a sweep that visited every client and stored nothing."""

    def _get(self, client_app, monkeypatch, run, lease):
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "latest_by_client", lambda *a, **k: {})
        monkeypatch.setattr(snapshots, "last_run", lambda *a, **k: run)
        monkeypatch.setattr(snapshots, "lease_state", lambda *a, **k: lease)
        return client_app.get("/sweepz").get_json()

    def _started(self, minutes_ago):
        return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()

    def _lease(self, minutes_ahead):
        return {"name": "meta_sweep", "holder": "h",
                "expires_at": (datetime.now(timezone.utc)
                               + timedelta(minutes=minutes_ahead)).isoformat()}

    def test_finished(self, client_app, monkeypatch):
        run = {"started_at": self._started(30), "finished_at": self._started(20),
               "accounts_written": 110}
        assert self._get(client_app, monkeypatch, run, None)["run_state"] == "finished"

    def test_running(self, client_app, monkeypatch):
        run = {"started_at": self._started(2), "finished_at": None}
        d = self._get(client_app, monkeypatch, run, self._lease(4))
        assert d["run_state"] == "running" and d["lease_live"] is True

    def test_abandoned(self, client_app, monkeypatch):
        run = {"started_at": self._started(90), "finished_at": None}
        d = self._get(client_app, monkeypatch, run, self._lease(-60))
        assert d["run_state"] == "abandoned" and d["lease_live"] is False

    def test_never_run(self, client_app, monkeypatch):
        assert self._get(client_app, monkeypatch, None, None)["run_state"] == "never_run"

    def test_the_endpoint_watches_the_lease_the_sweep_actually_takes(self):
        """A second literal would silently diverge and /sweepz would report on a
        lease nothing ever takes."""
        from app.refresh import LEASE
        from app.web.app import refresh_lease_name
        assert refresh_lease_name() == LEASE


class TestAggregatesAreWeightedNotAveragedRatios:

    def _live(self, ads):
        from app.meta_live import AdVerdict, ClientLive
        from app.engine.models import Account, Ad, Metrics, Verdict, Action
        from datetime import datetime, timezone
        live = ClientLive(client="c", account_id="1", account_name="A",
                          confidence="x", match_reason="x")
        acct = Account(id="1", client_name="c", platform="meta")
        live.ads = [AdVerdict(
            Ad(id=str(i), name=f"ad{i}", account=acct,
               metrics=Metrics(spend=s, impressions=im, clicks=cl, leads=le),
               created_at=datetime.now(timezone.utc)),
            Verdict(action=Action.KEEP, reason="r"))
            for i, (s, im, cl, le) in enumerate(ads)]
        return live

    def test_cpl_pools_spend_and_leads(self):
        t = self._live([(10.0, 1000, 50, 2), (1000.0, 50_000, 900, 19)]).totals
        assert t["cpl"] == pytest.approx(1010 / 21)
        assert t["cpl"] != pytest.approx((5.0 + 52.63) / 2, rel=0.05)

    def test_ctr_pools_clicks_and_impressions(self):
        t = self._live([(10.0, 1000, 50, 2), (1000.0, 50_000, 900, 19)]).totals
        assert t["ctr"] == pytest.approx(950 / 51_000)

    def test_opt_in_pools_leads_and_clicks(self):
        t = self._live([(10.0, 1000, 50, 2), (1000.0, 50_000, 900, 19)]).totals
        assert t["opt_in"] == pytest.approx(21 / 950)

    def test_cpm_pools_spend_and_impressions(self):
        t = self._live([(10.0, 1000, 50, 2), (1000.0, 50_000, 900, 19)]).totals
        assert t["cpm"] == pytest.approx(1010 / 51_000 * 1000)

    def test_one_expensive_ad_moves_the_client_number(self):
        """The point of pooling: a big bad ad SHOULD drag the account figure."""
        good = self._live([(100.0, 10_000, 200, 10)]).totals
        withbad = self._live([(100.0, 10_000, 200, 10), (900.0, 20_000, 300, 2)]).totals
        assert withbad["cpl"] > good["cpl"] * 2


class TestTheLadderSaysWhichStatisticItIs:

    def test_the_label_names_the_population(self, client_app, sample_sweep):
        h = client_app.get("/?platform=Facebook&view=queue&window=30").data.decode("utf-8")
        assert "Typical client" in h
        # The population rides in the metric grid as "Clients = N" - the card says
        # how many clients its medians describe.
        assert "Clients =" in h
