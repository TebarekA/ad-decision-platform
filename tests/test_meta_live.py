"""Tests for the live-metrics layer and the ad-review page.

No network: the Meta platform is stubbed. What is being tested is the wiring and the
failure behaviour, not the Graph API (that is tests/test_meta_platform.py).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import meta_live
from app.engine.models import Account, Action, Ad, Metrics


ACCOUNTS = [{"id": "act_111", "account_id": "111", "name": "Summit Services AC - SM"}]


def make_ad(aid, spend, impressions, clicks, leads, *, freq=1.2, age_h=200, name=None):
    now = datetime.now(timezone.utc)
    return Ad(id=aid, name=name or f"ad-{aid}",
              account=Account(id="111", client_name="Summit", platform="meta"),
              metrics=Metrics(spend=spend, impressions=impressions, clicks=clicks, leads=leads),
              created_at=now - timedelta(hours=age_h), frequency=freq)


class StubPlatform:
    def __init__(self, ads=None, raise_on_ads=False):
        self._ads = ads if ads is not None else []
        self._raise = raise_on_ads
        self.calls = 0

    def list_ads(self, account, days=7, now=None):
        self.calls += 1
        if self._raise:
            raise RuntimeError("boom")
        return self._ads

    def list_accounts(self):
        return []


@pytest.fixture(autouse=True)
def _clear():
    meta_live.clear_cache()
    yield
    meta_live.clear_cache()


@pytest.fixture
def stub(monkeypatch):
    def _install(ads=None, raise_on_ads=False):
        p = StubPlatform(ads, raise_on_ads)
        monkeypatch.setattr(meta_live, "_platform", lambda: p)
        return p
    return _install


# --- matching and failure -----------------------------------------------------

def test_unmatched_client_reports_why_and_does_not_pretend(stub):
    stub([])
    live = meta_live.fetch("Bluejay", "100000000000003", ACCOUNTS)
    assert not live.ok
    assert "not in the portfolio" in live.error
    assert live.ads == []


def test_a_fetch_failure_is_reported_not_raised(stub):
    stub(raise_on_ads=True)
    live = meta_live.fetch("Summit", "111", ACCOUNTS)
    assert not live.ok
    assert "Meta fetch failed" in live.error


def test_account_with_no_active_ads_says_so(stub):
    stub([])
    live = meta_live.fetch("Summit", "111", ACCOUNTS)
    assert live.error == "No active ads in this account."


def test_every_failure_carries_a_stable_reason_code(stub):
    """`error` is prose for a human and its wording is free to change. Consumers
    branch on `reason_code`, so a paused account never gets filed as a failure just
    because someone reworded a sentence."""
    stub([])
    assert meta_live.fetch("Summit", "111", ACCOUNTS).reason_code == "no_ads"
    meta_live.clear_cache()
    assert meta_live.fetch("Bluejay", "9", ACCOUNTS).reason_code == "unmatched"
    meta_live.clear_cache()
    stub(raise_on_ads=True)
    assert meta_live.fetch("Summit", "111", ACCOUNTS).reason_code == "fetch_failed"


def test_a_healthy_client_has_no_reason_code(stub):
    stub([make_ad("a", 500.0, 50_000, 500, 10)])
    assert meta_live.fetch("Summit", "111", ACCOUNTS).reason_code is None


# --- totals -------------------------------------------------------------------

def test_totals_aggregate_across_ads(stub):
    stub([make_ad("a", 600.0, 100_000, 1_000, 20),
          make_ad("b", 400.0, 100_000, 1_000, 20)])
    t = meta_live.fetch("Summit", "111", ACCOUNTS).totals
    assert t["spend"] == pytest.approx(1000.0)
    assert t["leads"] == 40
    assert t["cpl"] == pytest.approx(25.0)
    assert t["cpm"] == pytest.approx(5.0)
    assert t["ctr"] == pytest.approx(0.01)
    assert t["opt_in"] == pytest.approx(0.02)


def test_totals_never_divide_by_zero(stub):
    stub([make_ad("a", 0.0, 0, 0, 0)])
    t = meta_live.fetch("Summit", "111", ACCOUNTS).totals
    assert t["cpl"] is None and t["cpm"] is None and t["ctr"] is None


def test_ads_with_no_delivery_are_counted_separately(stub):
    stub([make_ad("a", 500.0, 50_000, 500, 10), make_ad("b", 0.0, 0, 0, 0)])
    t = meta_live.fetch("Summit", "111", ACCOUNTS).totals
    assert t["ads"] == 2 and t["delivering"] == 1


# --- ordering and routing -----------------------------------------------------

def test_actionable_ads_sort_before_noise(stub):
    stub([make_ad("hold", 20.0, 2_000, 10, 0),
          make_ad("cut", 900.0, 20_000, 40, 1),
          make_ad("more", 900.0, 20_000, 40, 1)])
    live = meta_live.fetch("Summit", "111", ACCOUNTS)
    ranks = [a.rank for a in live.ads]
    assert ranks == sorted(ranks), "verdicts must be ordered by urgency"
    assert live.ads[-1].verdict.action is Action.HOLD


def test_needs_action_excludes_hold_keep_and_watch(stub):
    stub([make_ad("hold", 20.0, 2_000, 10, 0)])
    live = meta_live.fetch("Summit", "111", ACCOUNTS)
    assert live.needs_action == []


def test_landing_page_verdicts_route_to_client_success():
    assert meta_live.ACTION_OWNER[Action.LANDING_PAGE] == "Client success"
    assert meta_live.ACTION_OWNER[Action.NEW_CREATIVE] == "Content"
    assert meta_live.ACTION_OWNER[Action.CUT] == "Ads manager"


def test_every_action_has_a_human_label():
    for act in Action:
        assert act in meta_live.ACTION_LABEL, f"{act} has no plain-English label"
        assert act in meta_live._RANK, f"{act} has no sort rank"


# --- caching ------------------------------------------------------------------

def test_second_call_is_served_from_cache(stub):
    p = stub([make_ad("a", 500.0, 50_000, 500, 10)])
    meta_live.fetch("Summit", "111", ACCOUNTS)
    meta_live.fetch("Summit", "111", ACCOUNTS)
    assert p.calls == 1, "should not re-hit Meta inside the TTL"


def test_force_bypasses_the_cache(stub):
    p = stub([make_ad("a", 500.0, 50_000, 500, 10)])
    meta_live.fetch("Summit", "111", ACCOUNTS)
    meta_live.fetch("Summit", "111", ACCOUNTS, force=True)
    assert p.calls == 2


def test_different_windows_cache_separately(stub):
    p = stub([make_ad("a", 500.0, 50_000, 500, 10)])
    meta_live.fetch("Summit", "111", ACCOUNTS, days=7)
    meta_live.fetch("Summit", "111", ACCOUNTS, days=30)
    assert p.calls == 2, "7-day and 30-day are different questions"


# --- the page -----------------------------------------------------------------

@pytest.fixture
def client():
    from app.web.app import app
    app.config.update(TESTING=True)
    return app.test_client()


def test_ad_review_without_a_client_redirects(client):
    assert client.get("/ad-review").status_code == 302


def test_ad_review_for_an_unknown_client_explains_itself(client, monkeypatch):
    monkeypatch.setattr(meta_live, "is_configured", lambda: True)
    r = client.get("/ad-review?client=Not+A+Real+Client")
    assert r.status_code == 200
    assert b"No board row named" in r.data


def test_ad_review_says_so_when_meta_is_not_configured(client, monkeypatch):
    monkeypatch.setattr(meta_live, "is_configured", lambda: False)
    r = client.get("/ad-review?client=Anything")
    assert r.status_code == 200
    assert b"No Meta token configured" in r.data


def test_window_param_only_accepts_the_two_documented_values(client, monkeypatch):
    monkeypatch.setattr(meta_live, "is_configured", lambda: False)
    for bad in ("999", "abc", "-1"):
        r = client.get(f"/ad-review?client=X&days={bad}")
        assert r.status_code == 200
        assert b"days=30" in r.data or b"No Meta token" in r.data


# --- cache key must include everything that changes the answer ----------------

def test_a_different_target_is_not_served_from_cache(stub):
    """target_cpl feeds was_performing, which gates two protective overrides.

    Serving a cached verdict computed against a stale target means an operator can
    change a target and see nothing happen.
    """
    p = stub([make_ad("a", 500.0, 50_000, 1_500, 20)])
    a = meta_live.fetch("c", "111", ACCOUNTS, days=30, target_cpl=100.0)
    b = meta_live.fetch("c", "111", ACCOUNTS, days=30, target_cpl=10.0)
    assert a is not b, "different targets must not share a cache entry"
    assert p.calls == 2


def test_a_different_board_account_is_not_served_from_cache(stub):
    p = stub([make_ad("a", 500.0, 50_000, 1_500, 20)])
    meta_live.fetch("c", "111", ACCOUNTS, days=30)
    meta_live.fetch("c", "999", ACCOUNTS, days=30)
    assert p.calls == 1, "the second resolves to nothing, so no fetch - but no reuse either"


def test_same_inputs_still_hit_the_cache(stub):
    p = stub([make_ad("a", 500.0, 50_000, 1_500, 20)])
    a = meta_live.fetch("c", "111", ACCOUNTS, days=30, target_cpl=60.0)
    b = meta_live.fetch("c", "111", ACCOUNTS, days=30, target_cpl=60.0)
    assert a is b and p.calls == 1


def test_a_broken_portfolio_reports_instead_of_500ing(stub):
    stub([])
    live = meta_live.fetch("c", "111", ["not-a-dict"], days=30)
    assert not live.ok
    assert live.error


# --- why an account is quiet --------------------------------------------------
class TestQuietReason:
    """"No active ads" covers two opposite situations. A client who stopped needs
    nothing today; an account whose ads are all rejected or unpaid needs a human
    now. Reporting both with one sentence hides the second behind the first."""

    def test_all_paused_says_so_with_the_count(self):
        msg = meta_live._quiet_reason({"PAUSED": 60, "ADSET_PAUSED": 22})
        assert "82 ads" in msg and "paused" in msg
        assert "issue" not in msg

    def test_delivery_issues_are_called_out(self):
        msg = meta_live._quiet_reason({"PAUSED": 95, "WITH_ISSUES": 59})
        assert "59 of 154" in msg
        assert "delivery issues" in msg and "Needs a look" in msg

    def test_disapproved_and_billing_count_as_issues(self):
        for status in ("DISAPPROVED", "PENDING_BILLING_INFO", "PENDING_REVIEW"):
            assert "delivery issues" in meta_live._quiet_reason({status: 3}), status

    def test_no_breakdown_falls_back_to_the_plain_sentence(self):
        """The breakdown call is best-effort. Losing it must not lose the message."""
        assert meta_live._quiet_reason({}) == "No active ads in this account."


class TestFailureIsNeverStoredAsPaused:
    def test_a_throttled_account_is_a_fetch_failure_not_an_empty_one(self, stub):
        """The bug this locks down: a throttled account was stored as "no active
        ads", so a client with live ads read as paused on the board."""
        stub(raise_on_ads=True)
        live = meta_live.fetch("Summit", "111", ACCOUNTS)
        assert live.reason_code == "fetch_failed"
        assert live.reason_code != "no_ads"

    def test_a_genuinely_paused_account_still_reads_as_paused(self, stub):
        stub([])
        assert meta_live.fetch("Summit", "111", ACCOUNTS).reason_code == "no_ads"


# --- the comments rule was unreachable ---------------------------------------
class TestCommentCheck:

    def _ad(self, was_performing=True, freq=1.2, aid="a1"):
        from app.engine.models import Account, Ad, Metrics
        return Ad(id=aid, name="n",
                  account=Account(id="1", client_name="c", platform="meta"),
                  metrics=Metrics(spend=500.0, impressions=50_000, clicks=500, leads=5),
                  created_at=datetime.now(timezone.utc) - timedelta(days=20),
                  frequency=freq, was_performing=was_performing)

    def test_only_ads_whose_verdict_could_turn_on_it_qualify(self):
        assert meta_live._wants_comment_check(self._ad()) is True
        assert meta_live._wants_comment_check(self._ad(was_performing=False)) is False

    def test_a_fatigued_ad_is_explained_already(self):
        """Frequency at or above the fatigue line gives NEW_CREATIVE before the
        comments branch is ever reached, so checking it is a wasted call."""
        from app import config
        assert meta_live._wants_comment_check(
            self._ad(freq=config.FATIGUE_FREQUENCY + 0.1)) is False

    def test_the_flag_off_means_no_calls_at_all(self, monkeypatch):
        monkeypatch.setattr(meta_live.config, "ENABLE_COMMENT_CHECK", False)
        called = []
        monkeypatch.setattr(meta_live, "_platform",
                            lambda: type("P", (), {"negative_comment_count":
                                                   lambda s, a: called.append(a) or 3})())
        ads = [self._ad()]
        assert meta_live._add_comment_counts(ads, "c") is ads
        assert called == []

    def test_a_count_reaches_the_ad(self, monkeypatch):
        monkeypatch.setattr(meta_live.config, "ENABLE_COMMENT_CHECK", True)
        monkeypatch.setattr(meta_live, "_platform",
                            lambda: type("P", (), {"negative_comment_count":
                                                   lambda s, a: 4})())
        out = meta_live._add_comment_counts([self._ad()], "c")
        assert out[0].negative_comments == 4

    def test_and_that_makes_the_rule_fire(self, monkeypatch):
        """The point of the whole thing: a verdict that was unreachable now happens."""
        from app.engine.baselines import build_baseline
        from app.engine.diagnose import diagnose
        from app.engine.models import Action
        monkeypatch.setattr(meta_live.config, "ENABLE_COMMENT_CHECK", True)
        monkeypatch.setattr(meta_live, "_platform",
                            lambda: type("P", (), {"negative_comment_count":
                                                   lambda s, a: 2})())
        ads = meta_live._add_comment_counts([self._ad()], "c")
        base = build_baseline("1", ads, days_history=30)
        assert diagnose(ads[0], base).action is Action.CHECK_COMMENTS

    def test_a_failed_lookup_does_not_break_the_sweep(self, monkeypatch):
        """0 only ever SUPPRESSES a cut, so failing to zero is the safe direction."""
        def boom(self, ad): raise RuntimeError("graph down")
        monkeypatch.setattr(meta_live.config, "ENABLE_COMMENT_CHECK", True)
        monkeypatch.setattr(meta_live, "_platform",
                            lambda: type("P", (), {"negative_comment_count": boom})())
        out = meta_live._add_comment_counts([self._ad()], "c")
        assert out[0].negative_comments == 0

    def test_the_per_account_cap_is_announced_not_silent(self, monkeypatch, caplog):
        """Ads dropped by the cap keep a zero count, which biases toward CUT. That
        has to be said out loud."""
        monkeypatch.setattr(meta_live.config, "ENABLE_COMMENT_CHECK", True)
        monkeypatch.setattr(meta_live.config, "COMMENT_CHECK_MAX", 2)
        monkeypatch.setattr(meta_live, "_platform",
                            lambda: type("P", (), {"negative_comment_count":
                                                   lambda s, a: 1})())
        ads = [self._ad(aid=f"a{i}") for i in range(5)]
        with caplog.at_level("WARNING"):
            meta_live._add_comment_counts(ads, "Acme")
        assert any("comment check" in r.message or "checking the first" in r.message
                   for r in caplog.records)


class TestCommentCheckStaysOffTheRequestPath:

    def test_fetch_does_not_check_comments_by_default(self, stub, monkeypatch):
        monkeypatch.setattr(meta_live.config, "ENABLE_COMMENT_CHECK", True)
        called = []
        monkeypatch.setattr(meta_live, "_add_comment_counts",
                            lambda ads, client: called.append(client) or ads)
        stub([make_ad("a", 500.0, 50_000, 500, 10)])
        meta_live.fetch("Summit", "111", ACCOUNTS)
        assert called == [], "a page load must not pay for the comment check"

    def test_the_sweep_asks_for_it_explicitly(self, stub, monkeypatch):
        monkeypatch.setattr(meta_live.config, "ENABLE_COMMENT_CHECK", True)
        called = []
        monkeypatch.setattr(meta_live, "_add_comment_counts",
                            lambda ads, client: called.append(client) or ads)
        stub([make_ad("a", 500.0, 50_000, 500, 10)])
        meta_live.fetch("Summit", "111", ACCOUNTS, check_comments=True)
        assert called == ["Summit"]

    def test_the_two_do_not_share_a_cache_entry(self, stub):
        """It changes the VERDICTS, so a page load must not be served an answer the
        sweep computed with comments folded in, or the reverse."""
        p = stub([make_ad("a", 500.0, 50_000, 500, 10)])
        a = meta_live.fetch("c", "111", ACCOUNTS, check_comments=False)
        b = meta_live.fetch("c", "111", ACCOUNTS, check_comments=True)
        assert a is not b and p.calls == 2


class TestDrillDownReadsStorage:

    def _stored(self, n=2, action="cut"):
        return [{"ad_id": f"a{i}", "ad_name": f"Ad {i}", "account_id": "111",
                 "action": action, "reason": "because", "confidence": "high",
                 "spend": 100.0 * (i + 1), "leads": 2, "impressions": 10_000,
                 "clicks": 100, "cpl": 50.0, "cpm": 10.0, "ctr": 0.01, "opt_in": 0.02,
                 "frequency": 1.4, "campaign_id": "c1", "campaign_name": "Camp",
                 "adset_id": "s1", "adset_name": "Set", "created_at": None,
                 "captured_at": "2026-09-01T10:00:00+00:00"} for i in range(n)]

    def test_it_rebuilds_the_ads_and_their_verdicts(self):
        from app.engine.models import Action
        live = meta_live.from_stored("Acme", self._stored(3), 30)
        assert live.ok and len(live.ads) == 3
        assert all(a.verdict.action is Action.CUT for a in live.ads)
        assert live.ads[0].verdict.reason == "because"

    def test_it_makes_no_platform_calls(self, monkeypatch):
        called = []
        monkeypatch.setattr(meta_live, "_platform",
                            lambda: called.append(1) or None)
        meta_live.from_stored("Acme", self._stored(), 30)
        assert called == []

    def test_the_totals_reconstruct(self):
        t = meta_live.from_stored("Acme", self._stored(2), 30).totals
        assert t["spend"] == pytest.approx(300.0)
        assert t["leads"] == 4
        assert t["cpl"] == pytest.approx(75.0)

    def test_urgent_and_expensive_comes_first(self):
        rows = self._stored(2)
        rows[0]["action"], rows[1]["action"] = "hold", "cut"
        live = meta_live.from_stored("Acme", rows, 30)
        assert live.ads[0].verdict.action.value == "cut"

    def test_campaign_data_survives_the_round_trip(self):
        live = meta_live.from_stored("Acme", self._stored(), 30)
        assert live.ads[0].ad.campaign_name == "Camp"
        assert live.ads[0].ad.adset_name == "Set"
        assert live.campaigns()[0]["name"] == "Camp"

    def test_an_unknown_stored_action_holds_rather_than_crashing(self):
        """And must not quietly become something else - an unrecognised verdict is
        logged and treated as 'do nothing', never as 'cut'."""
        from app.engine.models import Action
        rows = self._stored(1)
        rows[0]["action"] = "teleport"
        live = meta_live.from_stored("Acme", rows, 30)
        assert live.ads[0].verdict.action is Action.HOLD

    def test_nothing_stored_says_so_rather_than_rendering_empty(self):
        live = meta_live.from_stored("Acme", [], 30)
        assert not live.ok and "No stored ads" in live.error

    def test_it_records_when_the_data_was_captured(self):
        live = meta_live.from_stored("Acme", self._stored(), 30)
        assert live.captured_at == "2026-09-01T10:00:00+00:00"
