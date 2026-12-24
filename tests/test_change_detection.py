"""The change history's diff, pinned by the bug that filled it with repeats."""
from __future__ import annotations

from app import refresh, snapshots


def _row(ad_id="1", **over):
    base = {
        "ad_id": ad_id, "account_id": "act", "client_key": "clienta",
        "client": "Client A", "ads_manager": "Mgr", "campaign_id": "c1",
        "campaign_name": "Camp", "adset_id": "s1", "adset_name": "Set",
        "ad_name": "Ad", "created_at": "2026-08-01T00:00:00+00:00",
        "last_edited_at": "2026-08-01T00:00:00+00:00",
        "action": "hold", "reason": "why", "confidence": "low",
    }
    base.update(over)
    return base


class TestDuplicateAdRows:
    def test_a_duplicated_ad_yields_one_change_and_one_state_row(self):
        """The same ad swept under two roster rows is still ONE ad."""
        rows = [_row("77"), _row("77", client_key="clientb", client="Client B")]
        changes, state = refresh.detect_changes(rows, {}, {"meta:clienta", "meta:clientb"}, "r1")
        assert [c["change_type"] for c in changes] == ["created"]
        assert [s["ad_id"] for s in state] == ["77"]

    def test_the_state_upsert_never_sends_the_same_ad_twice(self, monkeypatch):
        """Belt and braces at the writer: a duplicate key in ONE upsert payload takes
        the whole chunk down in Postgres, so the payload is deduped before posting."""
        sent = []

        class _R:
            def raise_for_status(self):
                return None

        monkeypatch.setattr(snapshots, "_base", lambda: ("http://x", "k"))
        monkeypatch.setattr(snapshots.requests, "post",
                            lambda url, headers=None, params=None, json=None, timeout=None:
                            sent.append(json) or _R())
        n = snapshots.upsert_ad_state([{"ad_id": "9", "client": "A"},
                                       {"ad_id": "9", "client": "B"},
                                       {"ad_id": "10", "client": "C"}])
        assert n == 2
        ids = [r["ad_id"] for chunk in sent for r in chunk]
        assert sorted(ids) == ["10", "9"]


class TestTheDiffItself:
    def test_known_ad_with_no_differences_writes_nothing(self):
        prior = {"77": {**_row("77"), "active": True,
                        "first_seen_at": "2026-08-01T00:00:00+00:00"}}
        changes, state = refresh.detect_changes([_row("77")], prior, {"meta:clienta"}, "r1")
        assert changes == []
        assert len(state) == 1 and state[0]["active"] is True

    def test_a_missing_ad_is_stopped_only_when_its_client_pull_succeeded(self):
        prior = {"77": {**_row("77"), "active": True}}
        # The client's account errored this pass: silence, never a stop.
        changes, _ = refresh.detect_changes([], prior, set(), "r1")
        assert changes == []
        # The pull succeeded and the ad is gone: that is a stop.
        changes, state = refresh.detect_changes([], prior, {"meta:clienta"}, "r1")
        assert [c["change_type"] for c in changes] == ["stopped"]
        assert state[0]["active"] is False

    def test_verdict_before_comes_from_the_replaced_state(self):
        prior = {"77": {**_row("77"), "active": True, "action": "cut",
                        "reason": "was bleeding"}}
        changes, _ = refresh.detect_changes([], prior, {"meta:clienta"}, "r1")
        assert changes[0]["verdict_before"] == "cut"
        assert changes[0]["verdict_before_reason"] == "was bleeding"


class TestBudgetIncrease:

    def test_a_higher_budget_than_last_sweep_is_logged_with_both_amounts(self):
        prior = {"1": {**_row("1"), "active": True, "adset_budget": 50.0, "adset_budget_kind": "daily"}}
        changes, state = refresh.detect_changes([_row("1", adset_budget=75.0, adset_budget_kind="daily")], prior, {"meta:clienta"}, "r2")
        kinds = [c["change_type"] for c in changes]
        assert kinds == ["budget_increased"]
        assert changes[0]["detail"] == "$50.00 -> $75.00 daily"
        assert state[0]["adset_budget"] == 75.0 and state[0]["adset_budget_kind"] == "daily"

    def test_a_lower_budget_is_a_decrease_and_a_first_reading_is_nothing(self):
        prior = {"1": {**_row("1"), "active": True, "adset_budget": 75.0}, "2": {**_row("2"), "active": True}}
        changes, _ = refresh.detect_changes([_row("1", adset_budget=50.0), _row("2", adset_budget=90.0)], prior, {"meta:clienta"}, "r2")
        assert [(c["ad_id"], c["change_type"]) for c in changes] == [("1", "budget_decreased")]
        assert changes[0]["detail"] == "$75.00 -> $50.00"
        assert dict(refresh.CHANGE_TYPES)["budget_decreased"] == "Budget decreased"

    def test_the_change_type_has_a_label(self):
        assert dict(refresh.CHANGE_TYPES)["budget_increased"] == "Budget increased"


class TestWhereTheBudgetLives:
    def test_the_ad_set_s_budget_wins_then_the_campaign_s(self):
        from app.platforms.meta import budget_of
        assert budget_of({"daily_budget": "5425"}, {"daily_budget": "99900"}) == (54.25, "daily")
        assert budget_of({"lifetime_budget": "250000"}, {}) == (2500.0, "lifetime")
        assert budget_of({}, {"daily_budget": "12000"}) == (120.0, "campaign daily")
        assert budget_of({"daily_budget": "0"}, {"lifetime_budget": "80000"}) == (800.0, "campaign lifetime")
        assert budget_of({}, {}) == (None, None) and budget_of(None, None) == (None, None)
