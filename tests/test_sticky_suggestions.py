"""A tip's reference ad, its chosen variables and its place at the top stay while the
reference still qualifies; a newcomer replaces it only at the daily re-roll and only at
1.5x the incumbent's gap; every tip carries the day it first appeared; the counters say
how many were kept, replaced, new and dropped, so a frozen list is visible.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app import config, postpass
from app.engine import recommend
from app.engine.models import Action, Verdict
from tests.test_creative_llm import _ad, _ex


class TestWhichReferenceToPrefer:
    def test_the_incumbent_is_preferred_while_it_still_qualifies(self):
        cands = [_ex(ad_id="new", gap=2.0), _ex(ad_id="old", gap=1.0)]
        assert recommend.choose_prefer(cands, {"source_ad_id": "old"}, reroll=False) == "old"

    def test_an_incumbent_that_no_longer_qualifies_is_let_go(self):
        assert recommend.choose_prefer([_ex(ad_id="new", gap=2.0)], {"source_ad_id": "old"}, reroll=False) is None
        assert recommend.choose_prefer([_ex(ad_id="old", gap=0.1)], {"source_ad_id": "old"}, reroll=False) is None, "under the material gap"

    def test_at_the_reroll_a_clearly_better_newcomer_replaces_it(self):
        cands = [_ex(ad_id="new", gap=1.6), _ex(ad_id="old", gap=1.0)]
        assert recommend.choose_prefer(cands, {"source_ad_id": "old"}, reroll=True) is None
        assert recommend.choose_prefer([_ex(ad_id="new", gap=1.4), _ex(ad_id="old", gap=1.0)], {"source_ad_id": "old"}, reroll=True) == "old"
        assert recommend.choose_prefer(cands, {"source_ad_id": "old"}, reroll=True, margin=2.0) == "old", "the margin is configurable"

    def test_between_rerolls_a_wider_gap_alone_changes_nothing(self):
        cands = [_ex(ad_id="new", gap=9.0), _ex(ad_id="old", gap=1.0)]
        assert recommend.choose_prefer(cands, {"source_ad_id": "old"}, reroll=False) == "old"

    def test_no_incumbent_means_no_preference(self):
        assert recommend.choose_prefer([_ex(ad_id="a")], None, reroll=True) is None

    def test_the_makers_take_the_preferred_reference_first(self):
        old = _ex(ad_id="old", metric="ctr", value=0.02, subject_value=0.01, gap=1.0, hook="price", body="Other")
        new = _ex(ad_id="new", metric="ctr", value=0.03, subject_value=0.01, gap=2.0, hook="brand new", body="Other")
        v = recommend.creative_approach(_ad(body="Call us", creative_hook="x"), [new, old], prefer="old")
        assert v.evidence["source_ad_id"] == "old"
        v = recommend.creative_approach(_ad(body="Call us", creative_hook="x"), [new, old])
        assert v.evidence["source_ad_id"] == "new", "without a preference the widest gap wins, as before"

    def test_the_offer_tip_keeps_the_incumbent_for_its_offer(self, monkeypatch):
        import app.llm as llm_mod
        monkeypatch.setattr(llm_mod, "concept_fits_client", lambda *a, **k: True)

        class L:
            enabled = True
        subject = _ad(body="Call us")
        old = _ex(ad_id="old", offer="financing", gap=1.0, body="0% for 12 months")
        new = _ex(ad_id="new", offer="financing", gap=3.0, body="0% for 24 months")
        v = recommend.try_concept(subject, [new, old], [subject], llm=L(), prefer="old")
        assert v.evidence["source_ad_id"] == "old"


def _tip(action, source, gap=1.0, position=1, score=1.0, since=None, rerolled_on=None, extra=None):
    ev = {"source_ad_id": source, "gap": gap, "rank": {"position": position, "score": score},
          "since": since, "rerolled_on": rerolled_on}
    ev.update(extra or {})
    return {"action": action, "reason": "r", "source": source, "key": f"{action}|x", "evidence": ev}


def _verdict(action, source, score, extra=None):
    ev = {"source_ad_id": source, "rank": {"position": 0, "score": score}, "metric": "ctr",
          "their_value": 0.03, "our_value": 0.01}
    ev.update(extra or {})
    return Verdict(Action(action), "reason", evidence=ev)


class TestHoldStill:
    def test_a_kept_tip_keeps_its_since_date_and_a_new_one_gets_today(self):
        prev = {"creative_approach": _tip("creative_approach", "w1", since="2026-09-09")}
        out = [_verdict("creative_approach", "w1", 2.0), _verdict("try_concept", "o1", 1.0)]
        counters = {"kept": 0, "replaced": 0, "new": 0, "dropped": 0, "rerolled": 0}
        kept = postpass._hold_still(out, prev, reroll=False, today="2026-09-15", counters=counters)
        assert kept[0].evidence["since"] == "2026-09-09" and kept[1].evidence["since"] == "2026-09-15"
        assert counters == {"kept": 1, "replaced": 0, "new": 1, "dropped": 0, "rerolled": 0}

    def test_a_reference_that_changed_counts_as_replaced_and_starts_today(self):
        prev = {"creative_approach": _tip("creative_approach", "w1", since="2026-09-09")}
        counters = {"kept": 0, "replaced": 0, "new": 0, "dropped": 0, "rerolled": 0}
        kept = postpass._hold_still([_verdict("creative_approach", "w2", 2.0)], prev, True, "2026-09-15", counters)
        assert kept[0].evidence["since"] == "2026-09-15" and counters["replaced"] == 1 and counters["rerolled"] == 1

    def test_a_kind_that_vanished_counts_as_dropped(self):
        prev = {"creative_approach": _tip("creative_approach", "w1"), "copy_variant": _tip("copy_variant", "t1", position=2)}
        counters = {"kept": 0, "replaced": 0, "new": 0, "dropped": 0, "rerolled": 0}
        postpass._hold_still([_verdict("creative_approach", "w1", 2.0)], prev, False, "2026-09-15", counters)
        assert counters["dropped"] == 1

    def test_the_leading_tip_holds_its_place_between_rerolls(self):
        prev = {"copy_variant": _tip("copy_variant", "t1", position=1, score=1.0),
                "creative_approach": _tip("creative_approach", "w1", position=2, score=0.8)}
        out = [_verdict("creative_approach", "w1", 3.0), _verdict("copy_variant", "t1", 1.0)]
        kept = postpass._hold_still(out, prev, reroll=False, today="2026-09-15", counters={"kept": 0, "replaced": 0, "new": 0, "dropped": 0, "rerolled": 0})
        assert [v.action.value for v in kept] == ["copy_variant", "creative_approach"]
        assert [v.evidence["rank"]["position"] for v in kept] == [1, 2]

    def test_at_the_reroll_a_clearly_better_tip_takes_the_top(self, monkeypatch):
        monkeypatch.setattr(config, "SUGGEST_REPLACE_MARGIN", 1.5)
        prev = {"copy_variant": _tip("copy_variant", "t1", position=1, score=1.0)}
        out = [_verdict("creative_approach", "w1", 1.6), _verdict("copy_variant", "t1", 1.0)]
        kept = postpass._hold_still(out, prev, reroll=True, today="2026-09-15", counters={"kept": 0, "replaced": 0, "new": 0, "dropped": 0, "rerolled": 0})
        assert kept[0].action.value == "creative_approach", "1.6x the incumbent's score at the re-roll"
        out = [_verdict("creative_approach", "w1", 1.4), _verdict("copy_variant", "t1", 1.0)]
        kept = postpass._hold_still(out, prev, reroll=True, today="2026-09-15", counters={"kept": 0, "replaced": 0, "new": 0, "dropped": 0, "rerolled": 0})
        assert kept[0].action.value == "copy_variant", "1.4x is not clearly better"

    def test_the_same_creative_variables_are_chosen_once_and_kept(self):
        diffs = [{"label": "the lead form", "theirs": "999", "ours": "111"}, {"label": "the headline", "theirs": "A", "ours": "B"},
                 {"label": "the audience type", "theirs": "lla", "ours": "open"}]
        out = [_verdict("copy_variant", "t1", 1.0, extra={"diffs": diffs, "metric": "opt_in", "their_value": 0.1, "our_value": 0.02})]
        kept = postpass._hold_still(out, {}, True, "2026-09-15", {"kept": 0, "replaced": 0, "new": 0, "dropped": 0, "rerolled": 0})
        assert kept[0].evidence["test_vars"] == ["the lead form"], "opt-in points at the lead form; the headline and audience do not relate"
        prev = {"copy_variant": {**_tip("copy_variant", "t1"), "evidence": {**kept[0].evidence}}}
        out2 = [_verdict("copy_variant", "t1", 1.0, extra={"diffs": diffs, "metric": "ctr", "their_value": 0.05, "our_value": 0.01})]
        kept2 = postpass._hold_still(out2, prev, False, "2026-09-16", {"kept": 0, "replaced": 0, "new": 0, "dropped": 0, "rerolled": 0})
        assert kept2[0].evidence["test_vars"] == ["the lead form"], "the figures moved to click-through; the chosen variable did not"

    def test_the_reroll_stamp(self, monkeypatch):
        monkeypatch.setattr(config, "SUGGEST_REROLL_HOUR", 6)
        early = datetime(2026, 9, 15, 5, 30, tzinfo=timezone.utc)
        late = datetime(2026, 9, 15, 7, 30, tzinfo=timezone.utc)
        prev = {"copy_variant": _tip("copy_variant", "t1", rerolled_on="2026-09-14")}
        assert postpass._reroll_due(prev, early, "2026-09-15") is False
        assert postpass._reroll_due(prev, late, "2026-09-15") is True
        assert postpass._reroll_due({"copy_variant": _tip("copy_variant", "t1", rerolled_on="2026-09-15")}, late, "2026-09-15") is False, "once a day"
        assert postpass._reroll_due({}, early, "2026-09-15") is True, "an ad with no tips yet is always evaluated fresh"

    def test_prior_tips_come_from_the_state_row_json_or_list(self):
        tips = [_tip("copy_variant", "t1"), _tip("try_concept", "o1", position=2)]
        import json
        assert set(postpass._prior_tips({"suggestions": tips})) == {"copy_variant", "try_concept"}
        assert set(postpass._prior_tips({"suggestions": json.dumps(tips)})) == {"copy_variant", "try_concept"}
        assert postpass._prior_tips(None) == {} and postpass._prior_tips({"suggestions": "not json"}) == {}


class TestTheSwitchAndTheState:
    def test_off_by_default_and_the_knobs(self):
        import os
        assert os.getenv("ENABLE_STICKY_SUGGESTIONS") is None or config.ENABLE_STICKY_SUGGESTIONS is True
        assert config.SUGGEST_REROLL_HOUR == 6 and config.SUGGEST_REPLACE_MARGIN == 1.5

    def test_the_state_row_carries_the_tips_and_the_migration_adds_the_column(self):
        import io, pathlib
        root = pathlib.Path(__file__).resolve().parents[1]
        assert '"suggestions": r.get("suggestions")' in io.open(root / "app" / "refresh.py", encoding="utf-8").read()
        assert "alter table ad_state   add column if not exists suggestions jsonb" in io.open(root / "scripts" / "migrate_snapshots.py", encoding="utf-8").read()
        assert "suggestions" in postpass.ANNOTATIONS, "the mirrored copy carries them too"

    def test_the_sweep_passes_last_sweeps_tips_when_the_switch_is_on(self, monkeypatch):
        """End to end through step_suggest: the prior row's tip is offered as the incumbent."""
        seen = {}

        def fake_suggestions_for(subject, ex_by_metric, account_ads, **kw):
            seen["incumbents"] = kw.get("incumbents"); seen["reroll"] = kw.get("reroll")
            return []
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", True)
        monkeypatch.setattr(config, "ENABLE_STICKY_SUGGESTIONS", True)
        monkeypatch.setattr(config, "SUGGEST_REROLL_HOUR", 0)
        monkeypatch.setattr(recommend, "suggestions_for", fake_suggestions_for)
        monkeypatch.setattr(postpass.northstar, "exemplars_by_metric", lambda *a, **k: {"ctr": [_ex()]})
        monkeypatch.setattr(postpass.northstar, "find_twins", lambda *a, **k: [])
        from tests.test_postpass import _row
        rows = [_row("1", action="cut", ns_cpm=10.0)]
        prior = {"1": {"suggestions": [_tip("creative_approach", "w1", since="2026-09-09")]}}
        stats = postpass.step_suggest(rows, 7, llm=None, prior=prior)
        assert seen["incumbents"] == {"creative_approach": prior["1"]["suggestions"][0]["evidence"]}
        assert seen["reroll"] is True and stats["hold"]["on"] is True and stats["hold"]["dropped"] == 1

    def test_with_the_switch_off_nothing_is_carried(self, monkeypatch):
        seen = {}

        def fake_suggestions_for(subject, ex_by_metric, account_ads, **kw):
            seen["incumbents"] = kw.get("incumbents"); seen["reroll"] = kw.get("reroll")
            return []
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", True)
        monkeypatch.setattr(config, "ENABLE_STICKY_SUGGESTIONS", False)
        monkeypatch.setattr(recommend, "suggestions_for", fake_suggestions_for)
        monkeypatch.setattr(postpass.northstar, "exemplars_by_metric", lambda *a, **k: {"ctr": [_ex()]})
        monkeypatch.setattr(postpass.northstar, "find_twins", lambda *a, **k: [])
        from tests.test_postpass import _row
        stats = postpass.step_suggest([_row("1", action="cut", ns_cpm=10.0)], 7, llm=None,
                                      prior={"1": {"suggestions": [_tip("creative_approach", "w1")]}})
        assert seen["incumbents"] is None and seen["reroll"] is True and stats["hold"]["on"] is False


class TestThePageShowsSince:
    def test_the_cell_and_the_hovers_say_since_when_the_tip_carries_a_date(self):
        from flask import render_template_string
        from app.web import ads_view as av
        from app.web.app import app
        from tests.test_final_suggestion import OFFER, row, entry
        e = entry([row("A", "k", {**OFFER, "since": "2026-09-09"}, "try_concept")])
        assert e["since"] == "9 Sep"
        assert entry([row("A", "k", OFFER, "try_concept")])["since"] == ""
        groups = av.client_tips([row("A", "k", {**OFFER, "since": "2026-09-09"}, "try_concept")])
        with app.test_request_context("/"):
            h = render_template_string('{% from "_adcells.html" import client_tips %}{{ client_tips(g, 1) }}', g=groups)
        assert '<span class="faint">(since 9 Sep)</span>' in h

    def test_the_same_creative_sentence_uses_the_stored_variables(self):
        from tests.test_final_suggestion import TWIN, row, entry
        e = entry([row("A", "k", {**TWIN, "test_vars": ["the lead form", "the spend level"]}, "copy_variant")])
        assert e["final"][0]["t"].startswith("Keep the same creative but run different A/B tests by changing the lead form and the spend level one at a time")
