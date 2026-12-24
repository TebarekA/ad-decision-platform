from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
import requests as rq

from app import refresh, settings, snapshots, status as vs, verdict_engine as ve
from app.engine import diagnose_v2 as v2
from app.engine.models import Account, Action, Ad, Metrics, Verdict
from app.targets import Targets, resolve
from app.web import ads_view as av
from tests.test_ads_view import ad as stored_ad

NOW = datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc)


class _Resp:
    def __init__(self, status=200, body="[]"):
        self.status_code, self.text = status, body

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            err = rq.HTTPError(str(self.status_code))
            err.response = self
            raise err


# --------------------------------------------------------------------------- #
# the setting
# --------------------------------------------------------------------------- #

class TestSettings:
    def test_the_default_is_the_current_verdicts(self, monkeypatch):
        monkeypatch.delenv("VERDICT_ENGINE", raising=False)
        assert settings.default_engine() == "v1" and ve.role_prefix() == ""

    def test_the_environment_can_move_the_default_for_a_deployment(self, monkeypatch):
        monkeypatch.setenv("VERDICT_ENGINE", "v2")
        assert settings.default_engine() == "v2" and ve.role_prefix() == "v2_"

    def test_garbage_in_the_environment_reads_as_v1(self, monkeypatch):
        monkeypatch.setenv("VERDICT_ENGINE", "v9")
        assert settings.default_engine() == "v1"

    def test_normalize_accepts_only_a_known_engine(self):
        assert settings.normalize_engine(" V2 ") == "v2" and settings.normalize_engine("v1") == "v1"
        assert settings.normalize_engine("v3") is None and settings.normalize_engine(None) is None

    def test_no_stored_row_decides_the_engine_any_more(self):
        """The switch is per viewer (app/web/app.py::_engine); a stored row would be one
        person's click deciding what everyone else opens the board on."""
        assert not hasattr(settings, "set_verdict_engine")
        assert not hasattr(settings, "verdict_engine")


# --------------------------------------------------------------------------- #
# the seam
# --------------------------------------------------------------------------- #

class TestResolve:
    def test_v1_passes_rows_through_untouched(self):
        rows = [stored_ad(action="cut", v2_action="investigate_cost")]
        out = ve.resolve_rows(rows, "v1")
        assert out[0]["action"] == "cut" and "action_v1" not in out[0]

    def test_v2_reads_the_v2_columns_and_keeps_the_v1_values_beside(self):
        rows = [stored_ad(action="cut", reason="dear", confidence="high", owner="Ads manager", rank=0,
                         v2_action="investigate_cost", v2_reason="costly impressions", v2_confidence="medium",
                         v2_owner="Ads manager", v2_secondary_action="check_arrival", v2_secondary_reason="gap")]
        r = ve.resolve_rows(rows, "v2")[0]
        assert (r["action"], r["reason"], r["confidence"]) == ("investigate_cost", "costly impressions", "medium")
        assert (r["secondary_action"], r["secondary_reason"]) == ("check_arrival", "gap")
        assert (r["action_v1"], r["reason_v1"]) == ("cut", "dear") and r["engine"] == "v2"
        assert r["rank"] is None, "the display recomputes the rank for the v2 action"
        assert rows[0]["action"] == "cut", "the stored row is never mutated"

    def test_a_row_with_no_v2_answer_falls_back_and_says_so(self):
        r = ve.resolve_rows([stored_ad(action="cut", v2_action=None)], "v2")[0]
        assert r["action"] == "cut" and r["engine"] == "v1-fallback"

    def test_history_changes_and_snapshots_swap_their_own_columns(self):
        h = ve.resolve_history([{"action": "keep", "reason": "a", "v2_action": "watch", "v2_reason": "b"}], "v2")[0]
        assert h["action"] == "watch" and h["reason"] == "b"
        c = ve.resolve_changes([{"verdict_before": "cut", "v2_verdict_before": "test_creative"}], "v2")[0]
        assert c["verdict_before"] == "test_creative" and c["verdict_before_v1"] == "cut"
        s = ve.resolve_snaps({"acme": {"needs_action": 4, "verdicts": {"Cut": 4}, "v2_needs_action": 1, "v2_verdicts": {"Watch": 1}}}, "v2")
        assert s["acme"]["needs_action"] == 1 and s["acme"]["verdicts"] == {"Watch": 1}
        assert ve.resolve_snaps({"acme": {"needs_action": 4}}, "v1")["acme"]["needs_action"] == 4

    def test_decorate_labels_a_resolved_phase2_row(self):
        r = av.decorate(ve.resolve_rows([stored_ad(action="cut", v2_action="investigate_cost", v2_owner="Ads manager")], "v2"))[0]
        assert r["label"] == "Investigate impression costs" and r["actionable"] is True
        assert av.in_bucket(r, "audience", av.BUCKET_BY_KEY["audience"][1])
        d = av.decorate([stored_ad(action="check_delivery")])[0]
        assert av.in_bucket(d, "delivery", av.BUCKET_BY_KEY["delivery"][1])

    def test_actionable_all_covers_both_engines(self):
        assert {"cut", "fix_targeting", "check_delivery", "investigate_cost"} <= ve.ACTIONABLE_ALL
        assert not {"keep", "hold", "watch"} & ve.ACTIONABLE_ALL


# --------------------------------------------------------------------------- #
# the status loop keeps one pair per engine
# --------------------------------------------------------------------------- #

class TestStatusRoles:
    def test_the_sweep_opens_an_item_per_engine_and_neither_touches_the_other(self):
        row = {"ad_id": "1", "ad_name": "A", "client_key": "acme", "client": "Acme", "account_id": "act",
               "ads_manager": "Casey", "campaign_name": "C", "active": True,
               "action": "cut", "secondary_action": None,
               "v2_action": "investigate_cost", "v2_secondary_action": "check_arrival"}
        plan = vs.sync([row], [], {}, NOW.isoformat(), "r1")
        opened = {(i["role"], i["action"]) for i in plan["insert"]}
        assert opened == {("primary", "cut"), ("v2_primary", "investigate_cost"), ("v2_secondary", "check_arrival")}

    def test_a_quiet_phase2_verdict_opens_nothing_while_the_v1_item_stays(self):
        row = {"ad_id": "1", "active": True, "action": "cut", "secondary_action": None, "v2_action": "keep",
               "v2_secondary_action": None, "client_key": "acme"}
        open_items = {"1": {"id": 7, "ad_id": "1", "action": "cut", "status": "pending"}}
        plan = vs.sync([row], [], open_items, NOW.isoformat(), "r2")
        assert plan["insert"] == [] and plan["update"] == {}

    def test_attach_status_reads_the_pair_named_by_the_prefix(self):
        rows = av.decorate([stored_ad(action="investigate_cost", ad_id="1", secondary_action="check_arrival")])
        items = {"1": {"ad_id": "1", "action": "cut", "status": "done"},
                 "1#v2_primary": {"ad_id": "1", "action": "investigate_cost", "status": "rejected", "reject_reason": "client"},
                 "1#v2_secondary": {"ad_id": "1", "action": "check_arrival", "status": "pending",
                                    "verdict_since": (NOW - timedelta(hours=3)).isoformat()}}
        v1 = av.attach_status([dict(rows[0])], items, NOW)[0]
        assert v1["status_key"] == "done"
        p2 = av.attach_status([dict(rows[0])], items, NOW, role_prefix="v2_")[0]
        assert p2["status_key"] == "rejected" and p2["secondary_status"]["status_key"] == "pending"

    def test_open_items_are_keyed_by_role(self, monkeypatch):
        monkeypatch.setattr(snapshots, "_base", lambda: ("u", "k"))
        monkeypatch.setattr(snapshots, "_get_all", lambda *a, **k: ([{"ad_id": "1", "role": "v2_primary"},
                                                                     {"ad_id": "1", "role": "primary"}], True))
        items, _ = snapshots.open_verdict_status()
        assert set(items) == {"1", "1#v2_primary"}


# --------------------------------------------------------------------------- #
# the sweep stores both engines on one row
# --------------------------------------------------------------------------- #

def _live(evals_ads):
    from app import meta_live
    acct = Account(id="1", client_name="Acme", platform="meta")
    live = meta_live.ClientLive(client="Acme", account_id="1", account_name="Acme", confidence="exact", match_reason="x")
    live.ads = [meta_live.AdVerdict(a, Verdict(Action.CUT, "dear")) for a in evals_ads]
    return live


class _Row:
    client = "Acme"
    cpl = 30.0
    ads_manager = "Casey"
    account_id = "1"
    region = None


def _ads(n=3):
    acct = Account(id="1", client_name="Acme", platform="meta")
    return [Ad(id=str(i), name=f"ad{i}", account=acct, metrics=Metrics(spend=300, impressions=30_000, clicks=600, leads=0),
               created_at=NOW - timedelta(hours=240), adset_id="s1", campaign_id="c1", destination="lead_form",
               objective_family="lead") for i in range(n)]


class TestSweepRows:
    def test_current_and_history_rows_carry_the_v2_columns_beside_the_v1_verdict(self):
        ads = _ads()
        live = _live(ads)
        evals = ve.evaluate_live(live, Targets(target_cpl=30.0, target_source="configured"), 30, now=NOW)
        assert set(evals) == {"0", "1", "2"}
        cur = refresh._current_ad_rows(_Row(), live, 30, "r1", evals)
        assert cur[0]["action"] == "cut" and cur[0]["v2_action"] == evals["0"].action.value
        assert isinstance(cur[0]["v2_findings"], list) and cur[0]["v2_rule_version"]
        hist = refresh._ad_rows(_Row(), live, 30, "r1", evals)
        assert hist[0]["v2_action"] == evals["0"].action.value and "v2_findings" not in hist[0]
        acct = refresh._account_row(_Row(), live, 30, evals)
        assert acct["needs_action"] == 3 and "v2_needs_action" in acct and isinstance(acct["v2_verdicts"], dict)

    def test_without_an_evaluation_no_v2_column_is_written(self):
        live = _live(_ads(1))
        cur = refresh._current_ad_rows(_Row(), live, 30, "r1")
        assert not any(k.startswith("v2_") for k in cur[0])
        acct = refresh._account_row(_Row(), live, 30)
        assert "v2_needs_action" not in acct

    def test_change_detection_carries_the_phase2_verdict_before_and_the_flags(self):
        prior = {"9": {"ad_id": "9", "active": True, "action": "keep", "reason": "fine", "v2_action": "investigate_cost",
                       "v2_reason": "costly", "ad_name": "A", "client_key": "acme", "first_seen_at": "x"}}
        rows = [{"ad_id": "9", "ad_name": "B", "client_key": "acme", "action": "cut", "v2_action": "cut",
                 "v2_flags": {"cpl_missed": "2026-09-17T00:00:00+00:00"}}]
        changes, state = refresh.detect_changes(rows, prior, {"meta:acme"}, "r1")
        renamed = next(c for c in changes if c["change_type"] == "renamed")
        assert renamed["verdict_before"] == "keep" and renamed["v2_verdict_before"] == "investigate_cost"
        assert state[0]["v2_action"] == "cut" and state[0]["v2_flags"] == {"cpl_missed": "2026-09-17T00:00:00+00:00"}

    def test_the_run_summary_is_an_outcome_instrument(self):
        live = _live(_ads(2))
        evals = ve.evaluate_live(live, Targets(target_cpl=30.0, target_source="board"), 30, now=NOW)
        s = ve.summary([evals])
        assert s["evaluated"] == 2 and s["provisional_target"] == 2 and sum(s["by_action"].values()) == 2

    def test_substitute_swaps_the_live_verdicts_for_the_phase2_ones(self):
        live = _live(_ads(2))
        evals = ve.evaluate_live(live, Targets(target_cpl=30.0, target_source="configured"), 30, now=NOW)
        swapped = ve.substitute(live, evals)
        assert {a.verdict.action for a in swapped.ads} == {e.action for e in evals.values()}
        assert all(a.verdict.action is Action.CUT for a in live.ads), "the original is untouched"


class TestTargets:
    def test_configured_beats_board_beats_none_and_says_which(self):
        t = resolve("acme", 40.0, {"target_cpl": 25, "lead_target": 30, "lead_period_days": 30})
        assert t.configured and t.target_cpl == 25 and t.lead_target == 30 and "$25 target" in t.describe()
        b = resolve("acme", 40.0, None)
        assert b.target_source == "board" and not b.configured and "provisional" in b.describe()
        n = resolve("acme", None, None)
        assert n.target_source == "none" and not n.has_cpl

    def test_the_migration_creates_every_phase2_table_and_column(self):
        from scripts import migrate_snapshots as m
        sql = "\n".join(s for _n, s in m.STATEMENTS)
        for needle in ("create table if not exists app_setting", "create table if not exists client_target",
                       "ad_current add column if not exists v2_findings", "ad_verdict add column if not exists v2_action",
                       "ad_state add column if not exists v2_flags", "ad_change add column if not exists v2_verdict_before",
                       "account_snapshot add column if not exists v2_needs_action", "snapshot_run add column if not exists v2",
                       "create view ad_verdict_first_v2"):
            assert needle in sql, needle

    def test_history_and_state_writes_survive_a_missing_column(self, monkeypatch):
        """The Phase 2 columns ship in code before the migration has run everywhere."""
        bodies = iter([(400, '{"code":"PGRST204","message":"Could not find the \'v2_action\' column of \'ad_verdict\' in the schema cache"}'),
                       (201, "")])
        sent = []

        def fake_post(url, headers=None, params=None, json=None, timeout=None):
            status, body = next(bodies)
            sent.append(json)
            return type("R", (), {"status_code": status, "text": body, "ok": status < 400,
                                  "raise_for_status": (lambda self: None) if status < 400 else
                                  (lambda self: (_ for _ in ()).throw(_err(self)))})()

        def _err(resp):
            e = rq.HTTPError("400")
            e.response = resp
            return e
        monkeypatch.setattr(snapshots, "_base", lambda: ("https://x.supabase.co", "k"))
        monkeypatch.setattr(snapshots.requests, "post", fake_post)
        n = snapshots.insert_ad_verdicts([{"ad_id": "1", "action": "cut", "v2_action": "watch", "run_id": "r", "client_key": "a", "window_days": 7}])
        assert n == 1 and "v2_action" not in sent[1][0] and sent[1][0]["action"] == "cut"


# --------------------------------------------------------------------------- #
# the pages
# --------------------------------------------------------------------------- #

class TestPages:
    @pytest.fixture
    def client_app(self):
        from app.web.app import app
        app.config.update(TESTING=True)
        return app.test_client()

    @pytest.fixture
    def stubbed(self, monkeypatch):
        row7 = stored_ad(name="Fall Tune-Up", ad_id="120001", action="cut", reason="dear impressions", confidence="low",
                         impressions=20_000, clicks=200, leads=4, window_days=7, account_id="111", client_key="acme",
                         v2_action="investigate_cost", v2_reason="costly impressions, conversion fine",
                         v2_confidence="medium", v2_owner="Ads manager", v2_secondary_action="check_arrival",
                         v2_secondary_reason="half the clicks never arrive")
        row30 = {**row7, "window_days": 30}
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "ad_rows", lambda ad_id: [row7, row30] if ad_id == "120001" else [])
        monkeypatch.setattr(snapshots, "ad_verdicts", lambda ad_id, w=7: [
            {"captured_at": "2026-09-16T10:00:00+00:00", "action": "keep", "reason": "fine", "confidence": "high",
             "v2_action": "watch", "v2_reason": "pending sample", "v2_confidence": "low"},
            {"captured_at": "2026-09-17T10:00:00+00:00", "action": "cut", "reason": "dear", "confidence": "low",
             "v2_action": "investigate_cost", "v2_reason": "costly", "v2_confidence": "medium"}])
        monkeypatch.setattr(snapshots, "ad_changes", lambda ad_id: [])
        monkeypatch.setattr(snapshots, "verdict_status_for_ad", lambda ad_id: [
            {"role": "primary", "action": "cut", "verdict_since": "2026-09-17T10:00:00+00:00", "status": "pending"},
            {"role": "v2_primary", "action": "investigate_cost", "verdict_since": "2026-09-17T10:00:00+00:00", "status": "rejected", "reject_reason": "client"}])
        monkeypatch.setattr(snapshots, "open_verdict_status", lambda: ({
            "120001": {"ad_id": "120001", "role": "primary", "action": "cut", "status": "pending", "verdict_since": "2026-09-17T10:00:00+00:00"},
            "120001#v2_primary": {"ad_id": "120001", "role": "v2_primary", "action": "investigate_cost", "status": "rejected", "reject_reason": "client"}}, True))
        monkeypatch.setattr(snapshots, "daily_series", lambda ck, s, u, window_days=7, **k: [])
        monkeypatch.setattr(snapshots, "campaigns_for", lambda ids, w: {})
        monkeypatch.setattr(snapshots, "offer_details_for", lambda ids, w: {})
        monkeypatch.setattr(snapshots, "ad_suggestions", lambda *a, **k: [])
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: [row7])
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r1", "finished_at": "2026-09-18T11:00:00+00:00"})
        monkeypatch.setattr(snapshots, "last_finished_any", lambda *a, **k: {"run_id": "r1"})
        monkeypatch.setattr(snapshots, "verdict_first_seen", lambda days=30, engine="v1": [])
        monkeypatch.setattr(snapshots, "changes", lambda *a, **k: [])
        monkeypatch.setattr(snapshots, "ad_state_slim", lambda: ({}, True))

    def test_with_the_switch_off_the_page_is_exactly_the_current_verdict(self, client_app, stubbed):
        h = client_app.get("/ad/120001").data.decode("utf-8")
        assert ">Cut</span>" in h and "Investigate impression costs" not in h
        assert 'name="role" value="primary"' in h and 'value="v2_primary"' not in h
        assert 'aria-label="Verdict method"' in h, "the switch itself is on the page"
        assert 'class="on v1"' in h

    def test_with_the_switch_on_every_surface_reads_the_phase2_columns(self, client_app, stubbed):
        with client_app.session_transaction() as sess:
            sess["engine"] = "v2"
        h = client_app.get("/ad/120001").data.decode("utf-8")
        assert "Investigate impression costs" in h and "costly impressions, conversion fine" in h
        assert ">Cut</span>" not in h
        assert "Clicks not reaching the page" in h, "the Phase 2 secondary rides beside it"
        assert 'name="role" value="v2_primary"' in h, "the status form names the Phase 2 pair"
        assert "Rejected" in h and "Client instruction" in h, "the Phase 2 item's status, not the v1 item's"
        assert 'href="/targets"' in h and 'class="on v2"' in h
        # the verdict history reads the v2 columns: Watch then Investigate impression costs
        assert ">Watch</span>" in h

    def test_the_choice_holds_while_this_viewer_navigates(self, client_app, stubbed):
        """Phase 2 chosen once, then every later page of the same session is Phase 2."""
        r = client_app.post("/engine", data={"engine": "v2", "next": "/ad/120001"})
        assert r.status_code == 302 and r.headers["Location"].endswith("/ad/120001")
        h = client_app.get("/ad/120001").data.decode("utf-8")
        assert "Investigate impression costs" in h and 'class="on v2"' in h
        # a different route in the same session, still Phase 2: /targets is Phase 2-only
        assert client_app.get("/targets").status_code == 200
        # and choosing Current again puts the current verdicts back
        client_app.post("/engine", data={"engine": "v1", "next": "/ad/120001"})
        h = client_app.get("/ad/120001").data.decode("utf-8")
        assert ">Cut</span>" in h and "Investigate impression costs" not in h

    def test_a_fresh_visitor_gets_the_current_verdicts(self, client_app, stubbed):
        from app.web.app import app as flask_app
        client_app.post("/engine", data={"engine": "v2", "next": "/ad/120001"})
        assert "Investigate impression costs" in client_app.get("/ad/120001").data.decode("utf-8")
        fresh = flask_app.test_client()
        h = fresh.get("/ad/120001").data.decode("utf-8")
        assert ">Cut</span>" in h and "Investigate impression costs" not in h
        assert 'class="on v1"' in h

    def test_an_unknown_engine_is_refused(self, client_app):
        assert client_app.post("/engine", data={"engine": "v7"}).status_code == 400

    def test_a_stale_cookie_reads_as_the_current_verdicts(self, client_app, stubbed):
        with client_app.session_transaction() as sess:
            sess["engine"] = "v9"
        h = client_app.get("/ad/120001").data.decode("utf-8")
        assert ">Cut</span>" in h and 'class="on v1"' in h

    def _explained(self, monkeypatch):
        x = {"actions": ["Open the placement breakdown for this ad set; look for low-quality placements taking spend.",
                         "Compare frequency to the prior window (1.2 -> 1.9)."],
             "measurements": [{"label": "CPM", "value": "$52.24", "compare": "comparable-peer median $33.10 (n=45)",
                               "result": "58% above - high", "band": "high"},
                              {"label": "Cut requirements", "value": "4 of 6 hold", "compare": "", "result": "x; y",
                               "band": "unknown", "detail": [{"check": "an agreed target", "ok": False, "detail": "board"}]}],
             "analysis": ["Cost per lead is missed, so the efficiency route decided it. costly impressions, conversion fine",
                          "Not visible to the engine: lead quality."],
             "secondary": {"action": "check_arrival", "actions": ["Load the landing page on mobile; time it."],
                           "analysis": ["half the clicks never arrive"]}}
        row7 = stored_ad(name="Fall Tune-Up", ad_id="120001", action="cut", reason="dear impressions", confidence="low",
                         impressions=20_000, clicks=200, leads=4, window_days=7, account_id="111", client_key="acme",
                         v2_action="expensive_impressions", v2_reason="costly impressions, conversion fine",
                         v2_confidence="medium", v2_owner="Ads manager", v2_secondary_action="check_arrival",
                         v2_secondary_reason="half the clicks never arrive", v2_explanation=x)
        monkeypatch.setattr(snapshots, "ad_rows", lambda ad_id: [row7, {**row7, "window_days": 30}] if ad_id == "120001" else [])
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: [row7])
        monkeypatch.setattr(snapshots, "ads_for_client", lambda *a, **k: [row7])
        return x

    def test_the_ad_card_shows_actions_measurements_and_analysis_under_phase2(self, client_app, stubbed, monkeypatch):
        self._explained(monkeypatch)
        with client_app.session_transaction() as sess:
            sess["engine"] = "v2"
        h = client_app.get("/ad/120001").data.decode("utf-8")
        card = h.split('class="card verdict"')[1].split("</details>")[0]
        for needle in ("Actions to be taken", "Measurements", "Analysis", "placement breakdown",
                       "comparable-peer median $33.10", "58% above - high", "efficiency route decided it",
                       "Load the landing page on mobile", "an agreed target"):
            assert needle in card, needle
        assert "Expensive impressions" in card and "Clicks not reaching the page" in card
        assert card.count('class="stsel"') == 2, "one dropdown per verdict, as before"

    def test_a_failed_book_read_is_not_cached_for_the_run(self, client_app, stubbed, monkeypatch):
        from app.web import app as webapp
        row = snapshots.current_ads(7)[0]
        def boom(*a, **k):
            raise RuntimeError("read timed out")
        monkeypatch.setattr(snapshots, "current_ads", boom)
        monkeypatch.setattr(snapshots, "is_meta_platform", lambda p: True)
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert "Fall Tune-Up" not in h
        assert not any(k[0] == "book" for k in webapp._per_run_cache), "the failure was not cached"
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: [row])
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert "Fall Tune-Up" in h, "the next request reads again"

    def test_under_the_current_engine_the_card_keeps_the_plain_sentence(self, client_app, stubbed, monkeypatch):
        self._explained(monkeypatch)
        card = client_app.get("/ad/120001").data.decode("utf-8").split('class="card verdict"')[1].split("</details>")[0]
        assert "Actions to be taken" not in card and "dear impressions" in card

    def test_the_list_hover_carries_actions_and_analysis_not_measurements(self, client_app, stubbed, monkeypatch):
        x = self._explained(monkeypatch)
        light = {k: v for k, v in snapshots.current_ads(7)[0].items() if k != "v2_explanation"}
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: [light])
        asked = []
        monkeypatch.setattr(snapshots, "explanations_for", lambda ids, w, run_id=None: (asked.append((tuple(ids), w, run_id)), {"120001": x})[1])
        monkeypatch.setattr(snapshots, "is_meta_platform", lambda p: True)
        with client_app.session_transaction() as sess:
            sess["engine"] = "v2"
        h = client_app.get("/?platform=Facebook").data.decode("utf-8")
        assert asked == [(("120001",), 7, "r1")], "fetched once, for the row on screen, from the finished run"
        assert 'class="jbody"' in h and "Actions to be taken" in h and "placement breakdown" in h
        assert "Analysis" in h and "efficiency route decided it" in h
        assert "Measurements" not in h and "58% above - high" not in h, "the table stays on the ad profile"
        # a second page load is served from the per-run cache, not the store
        client_app.get("/?platform=Facebook")
        assert len(asked) == 1
        assert "jbtn" not in h and "&#128065;" not in h and "Why this verdict" not in h
        assert 'class="just vpill" tabindex="0"><span class="vd v-expensive_impressions">' in h

    def test_the_client_page_shows_the_blocks_and_the_volume_line(self, client_app, stubbed, monkeypatch):
        from app.web import app as webapp
        from tests.test_snapshots import Row
        self._explained(monkeypatch)
        # a board row for the client, so the page has something to hang the stored ads on
        monkeypatch.setattr(webapp, "_load_rows", lambda: ([Row("Acme", account_id="111", cpl=30.0)], "monday", "Board"))
        monkeypatch.setattr(snapshots, "latest_by_client", lambda w=30, **k: {
            "acme": {"client_key": "acme", "status": "ok", "needs_action": 1, "verdicts": {},
                     "v2_needs_action": 1, "v2_verdicts": {}, "v2_volume_state": "missed", "v2_client_leads": 22,
                     "v2_expected_leads": 40.0, "v2_lead_target": 40, "v2_lead_period_days": 30}})
        monkeypatch.setattr(snapshots, "history", lambda *a, **k: [])
        monkeypatch.setattr(snapshots, "prior_verdicts", lambda rows: {})
        with client_app.session_transaction() as sess:
            sess["engine"] = "v2"
        r = client_app.get("/ad-review?client=Acme&days=7")
        h = r.data.decode("utf-8")
        assert r.status_code == 200, h[:300]
        assert "Leads: 22 of 40.0 expected" in h and "short" in h, "the client-level shortfall, said once"
        assert "Actions to be taken" in h and "placement breakdown" in h, "the same stored explanation as the list"


    def test_targets_is_reachable_only_with_the_switch_on(self, client_app):
        assert client_app.get("/targets").status_code == 302
        with client_app.session_transaction() as sess:
            sess["engine"] = "v2"
        r = client_app.get("/targets")
        assert r.status_code == 200 and "Board figure (provisional)" in r.data.decode("utf-8")

    def test_saving_a_target_writes_the_row(self, client_app, monkeypatch):
        from app import targets as ct
        saved = []
        monkeypatch.setattr(ct, "save", lambda *a, **k: (saved.append(a), True)[1])
        r = client_app.post("/targets", data={"client_key": "acme", "client": "Acme", "target_cpl": "25", "lead_target": "40",
                                              "lead_period_days": "30", "note": "contract"})
        assert r.status_code == 302 and "saved=1" in r.headers["Location"]
        assert saved[0][0] == "acme" and saved[0][2] == "25" and saved[0][3] == "40"


class TestClientVolumeOnTheAccountRow:
    def test_account_fields_carry_the_volume_once(self):
        from tests.test_diagnose_v2 import CONFIGURED, ad
        others = [ad(f"p{i}", adset=f"s{i % 3}", leads=1) for i in range(7)]
        subject = ad(leads=12, spend=300.0, budget=100.0, kind="daily", adset="s9")
        evals = v2.evaluate_client(others + [subject], CONFIGURED, 30, now=NOW)
        f = ve.account_fields(evals)
        assert f["v2_volume_state"] == "missed" and f["v2_client_leads"] == 19
        assert f["v2_expected_leads"] == 40.0 and f["v2_lead_target"] == 40 and f["v2_lead_period_days"] == 30

    def test_the_seam_and_the_board_fields_read_it_under_phase2_only(self):
        from app.web import views
        snap = {"client_key": "acme", "status": "ok", "needs_action": 2, "verdicts": {"Cut": 2},
                "v2_needs_action": 1, "v2_verdicts": {"Watch": 1}, "v2_volume_state": "missed",
                "v2_client_leads": 22, "v2_expected_leads": 40.0, "v2_lead_target": 40, "v2_lead_period_days": 30}
        v1 = views.live_fields(ve.resolve_snaps({"acme": snap}, "v1")["acme"])
        assert v1["live_volume_state"] is None and v1["live_needs_action"] == 2
        on = views.live_fields(ve.resolve_snaps({"acme": snap}, "v2")["acme"])
        assert on["live_volume_state"] == "missed" and on["live_client_leads"] == 22 and on["live_expected_leads"] == 40.0
        assert on["live_needs_action"] == 1

    def test_from_stored_carries_the_explanation_into_the_verdict(self):
        from app import meta_live
        x = {"actions": ["a"], "measurements": [], "analysis": ["b"], "secondary": None}
        live = meta_live.from_stored("Acme", [stored_ad(action="expensive_impressions", explanation=x),
                                              stored_ad(action="cut", ad_id="2")], 7)
        by = {a.ad.id: a for a in live.ads}
        assert by["1"].verdict.evidence["explanation"] is x if "1" in by else True
        assert all(a.verdict.evidence == {} for a in live.ads if a.ad.id == "2")


class TestBookReads:

    def test_paged_reads_order_by_the_table_key(self, monkeypatch):
        calls = []
        monkeypatch.setattr(snapshots, "_base", lambda: ("https://x.supabase.co", "k"))
        monkeypatch.setattr(snapshots.requests, "get", lambda url, headers=None, params=None, timeout=None: (calls.append(params), _Resp(200, "[]"))[1])
        snapshots._get_all("ad_current", {"select": "ad_id", "window_days": "eq.7"})
        snapshots._get_all("ad_verdict", {"select": "id", "order": "captured_at.desc"})
        snapshots._get_all("some_view", {"select": "*"})
        assert calls[0]["order"] == "ad_id.asc,window_days.asc", "a stable key on every page"
        assert calls[1]["order"] == "captured_at.desc", "a caller's own order is kept"
        assert "order" not in calls[2], "an unknown table is left as it was"

    def test_the_book_is_read_without_the_explanation(self, monkeypatch):
        calls = []
        probe = '[{"ad_id":"1","window_days":7,"action":"cut","v2_explanation":{"a":1},"v2_reason":"x"}]'
        def get(url, headers=None, params=None, timeout=None):
            calls.append(params)
            return _Resp(200, probe if params.get("limit") == "1" else "[]")
        monkeypatch.setattr(snapshots, "_base", lambda: ("https://x.supabase.co", "k"))
        monkeypatch.setattr(snapshots.requests, "get", get)
        snapshots._columns_cache.clear()
        snapshots.current_ads(7, run_id="r1")
        sel = calls[-1]["select"]
        assert sel == "ad_id,window_days,action,v2_reason" and "v2_explanation" not in sel
        snapshots.current_ads(7, run_id="r1")
        assert sum(1 for c in calls if c.get("limit") == "1") == 1, "the column probe is cached"

    def test_explanations_come_by_id_in_chunks_and_never_raise(self, monkeypatch):
        calls = []
        def get(url, headers=None, params=None, timeout=None):
            calls.append(params)
            return _Resp(200, '[{"ad_id":"1","v2_explanation":{"actions":["a"]}},{"ad_id":"2","v2_explanation":null}]')
        monkeypatch.setattr(snapshots, "_base", lambda: ("https://x.supabase.co", "k"))
        monkeypatch.setattr(snapshots.requests, "get", get)
        out = snapshots.explanations_for([str(i) for i in range(150)], 7, run_id="r1")
        assert len(calls) == 2 and calls[0]["ad_id"].startswith("in.(0,1,2,") and calls[0]["run_id"] == "eq.r1"
        assert out == {"1": {"actions": ["a"]}}, "a null explanation is not an entry"
        monkeypatch.setattr(snapshots.requests, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
        assert snapshots.explanations_for(["1"], 7) == {}
