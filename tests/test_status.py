from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app import snapshots, status as vs
from app.web import ads_view as av

NOW = "2026-09-08T12:00:00+00:00"
NOW_DT = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)


def st(ad_id="1", action="cut", active=True, **over):
    base = {"ad_id": ad_id, "ad_name": f"Ad {ad_id}", "client_key": "acme", "client": "Acme", "account_id": "act",
            "ads_manager": "Casey", "campaign_name": "C1", "action": action, "active": active}
    base.update(over)
    return base


class TestTheSweepSide:
    def test_an_actionable_verdict_opens_an_item_and_a_quiet_one_does_not(self):
        plan = vs.sync([st("1", "cut"), st("2", "keep"), st("3", "hold")], [], {}, NOW, "r1")
        assert [i["ad_id"] for i in plan["insert"]] == ["1"]
        item = plan["insert"][0]
        assert item["status"] == "pending" and item["verdict_since"] == NOW and item["action"] == "cut"
        assert item["ads_manager"] == "Casey" and item["opened_run"] == "r1"

    def test_the_same_verdict_again_opens_nothing(self):
        open_items = {"1": {"id": 7, "ad_id": "1", "action": "cut", "status": "pending"}}
        plan = vs.sync([st("1", "cut")], [], open_items, NOW, "r2")
        assert plan["insert"] == [] and plan["update"] == {}

    def test_a_changed_verdict_supersedes_the_item_and_opens_a_new_one(self):
        open_items = {"1": {"id": 7, "ad_id": "1", "action": "cut", "status": "pending"}}
        plan = vs.sync([st("1", "rewrite")], [], open_items, NOW, "r2")
        assert plan["update"] == {7: {"closed_at": NOW, "closed_reason": "superseded"}}
        assert [i["action"] for i in plan["insert"]] == ["rewrite"]

    def test_a_verdict_that_no_longer_asks_for_anything_just_closes(self):
        open_items = {"1": {"id": 7, "ad_id": "1", "action": "cut", "status": "done"}}
        plan = vs.sync([st("1", "keep")], [], open_items, NOW, "r2")
        assert plan["update"] == {7: {"closed_at": NOW, "closed_reason": "superseded"}} and plan["insert"] == []

    def test_a_matching_change_confirms_whatever_the_status_and_a_relaunch_does_not(self):
        open_items = {"1": {"id": 7, "ad_id": "1", "action": "cut", "status": "done"},
                      "2": {"id": 8, "ad_id": "2", "action": "scale", "status": "pending"},
                      "3": {"id": 9, "ad_id": "3", "action": "cut", "status": "pending"}}
        rows = [st("1", "cut", active=False), st("2", "scale"), st("3", "cut")]
        changes = [{"ad_id": "1", "change_type": "stopped", "detected_at": "2026-09-08T11:00:00+00:00"},
                   {"ad_id": "2", "change_type": "budget_increased", "detected_at": "2026-09-08T11:30:00+00:00"},
                   {"ad_id": "3", "change_type": "relaunched", "detected_at": "2026-09-08T11:30:00+00:00"}]
        plan = vs.sync(rows, changes, open_items, NOW, "r2")
        assert plan["update"][7]["confirmed_type"] == "stopped" and plan["update"][7]["confirmed_at"] == "2026-09-08T11:00:00+00:00"
        assert plan["update"][7]["closed_reason"] == "gone", "a stopped ad's item closes, confirmed"
        assert plan["update"][8] == {"confirmed_at": "2026-09-08T11:30:00+00:00", "confirmed_type": "budget_increased"}
        assert 9 not in plan["update"], "a relaunch confirms nothing"

    def test_the_sweep_never_touches_the_person_s_fields(self):
        open_items = {"1": {"id": 7, "ad_id": "1", "action": "cut", "status": "rejected", "reject_reason": "client"}}
        plan = vs.sync([st("1", "cut")], [{"ad_id": "1", "change_type": "stopped", "detected_at": NOW}], open_items, NOW, "r2")
        assert set(plan["update"][7]) == {"confirmed_at", "confirmed_type"}


class TestWhatTheCellSays:
    def test_pending_counts_hours_then_days(self):
        assert vs.hours_text("2026-09-07T05:00:00+00:00", NOW_DT) == "Pending for 31 hours"
        assert vs.hours_text("2026-09-04T12:00:00+00:00", NOW_DT) == "Pending for 4 days"
        assert vs.hours_text(None, NOW_DT) == "Pending"

    def test_the_four_states_and_the_hint(self):
        assert vs.describe(None, "cut", NOW_DT) == ("pending", "Pending", None)
        assert vs.describe(None, "keep", NOW_DT) == (None, "", None)
        assert vs.describe({"status": "done"}, "cut", NOW_DT) == ("done", "Done, not confirmed", None)
        assert vs.describe({"status": "done", "confirmed_at": "2026-09-05T14:10:00+00:00"}, "cut", NOW_DT) == ("confirmed", "Done and confirmed 05 Sep", None)
        assert vs.describe({"status": "rejected", "reject_reason": "client", "reject_note": "Owner said keep"}, "cut", NOW_DT) == ("rejected", "Rejected: Client instruction", "Owner said keep")
        key, note, hint = vs.describe({"status": "pending", "verdict_since": "2026-09-07T05:00:00+00:00", "confirmed_at": "2026-09-08T09:00:00+00:00"}, "cut", NOW_DT)
        assert key == "pending" and note == "Pending for 31 hours" and hint == "Changed in Meta 08 Sep, not marked"

    def test_attach_marks_editability_by_assignment_when_a_manager_is_looking(self):
        class U:
            is_admin = False
            manager = "Casey"
        rows = [{"ad_id": "1", "action": "cut", "ads_manager": "Casey"}, {"ad_id": "2", "action": "cut", "ads_manager": "Vera Quinn"}]
        av.attach_status(rows, {}, NOW_DT, U())
        assert rows[0]["status_editable"] is True and rows[1]["status_editable"] is False
        av.attach_status(rows, {}, NOW_DT, None)
        assert rows[1]["status_editable"] is True, "login off: everyone may set it"


class TestThePile:
    def _rows(self):
        rows = [{"ad_id": "1", "action": "cut", "spend": 100.0}, {"ad_id": "2", "action": "cut", "spend": 100.0},
                {"ad_id": "3", "action": "rewrite", "spend": 50.0}, {"ad_id": "4", "action": "keep", "spend": 10.0}]
        items = {"2": {"status": "done"}, "3": {"status": "rejected", "reject_reason": "testing"}}
        return av.attach_status(rows, items, NOW_DT, None)

    def test_needs_a_decision_counts_pending_only(self):
        c = {k: n for k, _, n, _ in av.counts(self._rows())}
        assert c["todo"] == 1 and c["cut"] == 2

    def test_done_and_rejected_stay_in_the_pile_at_the_bottom_of_their_verdict(self):
        rows = self._rows()
        # all three cut/rewrite ads stay; within cut, the Done one (2) sinks under the pending one (1)
        assert sorted(r["ad_id"] for r in av.apply_filters(rows, {"bucket": "todo"})) == ["1", "2", "3"]
        for r in rows:
            r["rank"] = 0 if r["action"] == "cut" else 7
        ordered, _, _ = av.sort_rows(av.apply_filters(rows, {"bucket": "todo"}), "urgency", None)
        assert [r["ad_id"] for r in ordered] == ["3", "1", "2"]
        rows[0]["spend"], rows[1]["spend"] = 10.0, 500.0          # the Done one spends more, still sinks
        ordered, _, _ = av.sort_rows(av.apply_filters(rows, {"bucket": "todo"}), "urgency", None)
        assert [r["ad_id"] for r in ordered][1:] == ["1", "2"]
        assert [r["ad_id"] for r in av.apply_filters(rows, {"bucket": "all", "status": "done"})] == ["2"]
        assert [r["ad_id"] for r in av.apply_filters(rows, {"bucket": "all", "status": "rejected"})] == ["3"]
        assert [r["ad_id"] for r in av.apply_filters(rows, {"bucket": "all", "status": "open"})] == ["1", "2"]


class TestTheRoute:
    @pytest.fixture
    def client_app(self):
        from app.web.app import app
        app.config.update(TESTING=True)
        return app.test_client()

    @pytest.fixture
    def recorder(self, monkeypatch):
        calls = []
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "set_verdict_status", lambda ad_id, fields, role="primary": calls.append((ad_id, fields)) or True)
        monkeypatch.setattr(snapshots, "open_verdict_status", lambda: ({"1": {"ad_id": "1", "action": "cut", "ads_manager": "Casey"}}, True))
        return calls

    def test_done_saves_at_once_with_who_and_when_and_returns_to_the_page(self, client_app, recorder):
        r = client_app.post("/status", data={"ad_id": "1", "status": "done", "next": "/?platform=Facebook&bucket=todo"})
        assert r.status_code == 302 and r.headers["Location"].endswith("/?platform=Facebook&bucket=todo")
        ad_id, fields = recorder[0]
        assert ad_id == "1" and fields["status"] == "done" and fields["status_by"] == "board" and fields["status_at"]
        assert fields["reject_reason"] is None

    def test_rejected_needs_a_reason_from_the_list(self, client_app, recorder):
        assert client_app.post("/status", data={"ad_id": "1", "status": "rejected", "next": "/"}).status_code == 400
        assert client_app.post("/status", data={"ad_id": "1", "status": "rejected", "reason": "whatever", "next": "/"}).status_code == 400
        assert recorder == []
        r = client_app.post("/status", data={"ad_id": "1", "status": "rejected", "reason": "client", "note": "Owner wants it live", "next": "/"})
        assert r.status_code == 302 and recorder[0][1]["reject_reason"] == "client" and recorder[0][1]["reject_note"] == "Owner wants it live"

    def test_an_unknown_status_or_an_offsite_next_is_refused_or_ignored(self, client_app, recorder):
        assert client_app.post("/status", data={"ad_id": "1", "status": "maybe", "next": "/"}).status_code == 400
        r = client_app.post("/status", data={"ad_id": "1", "status": "pending", "next": "https://evil.example/x"})
        assert r.status_code == 302 and "evil" not in r.headers["Location"]

    def test_the_board_shows_the_column_and_the_dropdown(self, client_app, recorder, monkeypatch):
        from tests.test_ads_view import ad
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: [ad(name="A", action="cut"), ad(name="B", action="keep")])
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r1", "finished_at": "2026-09-08T11:00:00+00:00"})
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        assert '<th scope="col" class="stc"' in h and 'class="stsel"' in h
        assert 'name="ad_id" value="A"' in h and "Pending" in h
        assert '<option value="client">Client instruction</option>' in h
        assert ".rejmodal{" in h and "\n.stf{" in h, "the status cell's styles are on the page"
        # the keep ad has no status: a dash
        b = h.split('name="ad_id" value="A"', 1)[1]
        assert 'data-l="Status"><span class="faint">' in b or 'data-l="Status"' in b


class TestTheSecondaryRole:

    def test_a_kept_ad_with_a_funnel_verdict_opens_one_secondary_item(self):
        plan = vs.sync([st("1", "keep", secondary_action="improve_landing_page")], [], {}, NOW, "r1")
        assert [(i["role"], i["action"]) for i in plan["insert"]] == [("secondary", "improve_landing_page")]

    def test_an_actionable_primary_and_a_secondary_open_two(self):
        plan = vs.sync([st("1", "fix_targeting", secondary_action="improve_page_speed")], [], {}, NOW, "r1")
        assert sorted((i["role"], i["action"]) for i in plan["insert"]) == [
            ("primary", "fix_targeting"), ("secondary", "improve_page_speed")]

    def test_an_edit_confirms_the_secondary_and_a_stop_does_not(self):
        open_items = {"1#secondary": {"id": 7, "ad_id": "1", "role": "secondary", "action": "improve_landing_page", "status": "pending"}}
        plan = vs.sync([st("1", "keep", secondary_action="improve_landing_page")],
                       [{"ad_id": "1", "change_type": "edited", "detected_at": "2026-09-08T11:00:00+00:00"}],
                       open_items, NOW, "r2")
        assert plan["update"][7] == {"confirmed_at": "2026-09-08T11:00:00+00:00", "confirmed_type": "edited"}
        plan = vs.sync([st("1", "keep", secondary_action="improve_landing_page")],
                       [{"ad_id": "1", "change_type": "stopped", "detected_at": NOW}],
                       {"1#secondary": {"id": 8, "ad_id": "1", "role": "secondary", "action": "improve_landing_page", "status": "pending"}}, NOW, "r2")
        assert 8 not in plan["update"]

    def test_the_secondary_going_away_supersedes_its_item_only(self):
        open_items = {"1": {"id": 7, "ad_id": "1", "action": "fix_targeting", "status": "pending"},
                      "1#secondary": {"id": 9, "ad_id": "1", "role": "secondary", "action": "improve_landing_page", "status": "pending"}}
        plan = vs.sync([st("1", "fix_targeting")], [], open_items, NOW, "r2")
        assert plan["update"] == {9: {"closed_at": NOW, "closed_reason": "superseded"}} and plan["insert"] == []

    def test_open_items_are_keyed_by_role(self, monkeypatch):
        rows = [{"ad_id": "1", "role": "primary", "action": "cut"},
                {"ad_id": "1", "role": "secondary", "action": "improve_page_speed"},
                {"ad_id": "2", "action": "cut"}]
        monkeypatch.setattr(snapshots, "_base", lambda: ("u", "k"))
        monkeypatch.setattr(snapshots, "_get_all", lambda *a, **k: (rows, True))
        items, complete = snapshots.open_verdict_status()
        assert complete and set(items) == {"1", "1#secondary", "2"}
        assert items["1#secondary"]["action"] == "improve_page_speed"
        assert vs.item_key("1") == "1" and vs.item_key("1", "secondary") == "1#secondary"
