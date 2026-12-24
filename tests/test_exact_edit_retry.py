from __future__ import annotations

from types import SimpleNamespace

import pytest

from app import config, exact_edit as xe, postpass


def subject():
    return {"ad_id": "1", "ad_name": "B", "client": "Acme Heating", "client_key": "acme", "title": "Tune up",
            "body": "Book a tune up today", "creative_offer": "", "creative_hook": "", "creative_concept": "",
            "transcript": "", "cta_type": "LEARN_MORE", "objective": "OUTCOME_LEADS", "is_dynamic": False}


def reference():
    return {"ad_id": "9", "ad_name": "A", "client": "Polar Cooling", "title": "Free tune-up", "body": "Get your free tune-up now",
            "creative_offer": "free tune-up", "creative_hook": "", "creative_concept": "", "transcript": "", "cta_type": "LEARN_MORE"}


VALID = "Rewrite the headline 'Tune up' to the new headline “Free tune-up for your home this season”."
BAD = "Change the audience to homeowners and raise the budget for the week."


def fake_llm(answers):
    """Answers in order; records every prompt's feedback."""
    calls = []

    def ask(llm, kind, subj, ref, ev, cache_key, meta=None, feedback=None):
        calls.append({"key": cache_key, "feedback": feedback})
        a = answers.pop(0) if answers else None
        return {"exact_edit": a} if a else None
    llm = SimpleNamespace(enabled=True, model="m", cached=lambda key, meta=None: None, calls=calls, ask_fn=ask)
    return llm


def run(monkeypatch, answers, retries=2):
    import app.llm as llm_mod
    llm = fake_llm(list(answers))
    monkeypatch.setattr(llm_mod, "exact_edit", llm.ask_fn)
    monkeypatch.setattr(config, "EXACT_EDIT_RETRIES", retries)
    monkeypatch.setattr(config, "EXACT_EDIT_MAX_PER_RUN", 50)
    row = {**subject(), "suggestions": [{"action": "try_concept", "key": "k", "reason": "r",
                                         "evidence": {"source_ad_id": "9", "source_client": "Polar Cooling", "offer": "tune_up"}}]}
    stats: dict = {}
    postpass._exact_edits(row, {"9": reference()}, llm, stats, {"new": 0})
    return row["suggestions"][0]["evidence"], stats, llm.calls


class TestTheRetry:
    def test_a_refused_paragraph_is_asked_again_with_the_reason_and_kept_when_it_passes(self, monkeypatch):
        ev, stats, calls = run(monkeypatch, [BAD, VALID])
        assert ev["exact_edit"] == VALID and "exact_note" not in ev
        assert stats == {"exact_retried": 1, "exact_attached": 1}
        assert len(calls) == 2 and calls[1]["key"].endswith("|retry1") and calls[1]["feedback"].startswith("names a setting: audience")

    def test_still_refused_after_the_retries_leaves_the_reason_on_the_tip(self, monkeypatch):
        ev, stats, calls = run(monkeypatch, [BAD, BAD, BAD])
        assert "exact_edit" not in ev and ev["exact_note"].startswith("names a setting")
        assert stats == {"exact_retried": 2, "exact_unusable": 1} and len(calls) == 3

    def test_a_model_failure_on_the_retry_is_counted_and_stops(self, monkeypatch):
        ev, stats, calls = run(monkeypatch, [BAD, None])
        assert stats == {"exact_model_failed": 1, "exact_unusable": 1} and ev["exact_note"]

    def test_the_prompt_carries_the_feedback_only_when_given(self):
        base = xe.prompt_for("try_concept", subject(), reference(), {"offer": "tune_up"})
        again = xe.prompt_for("try_concept", subject(), reference(), {"offer": "tune_up"}, feedback="length 4")
        assert "refused" not in base and again.startswith(base) and again.rstrip().endswith("keeping every other rule.")
        assert "refused by the checks for this reason: length 4" in again


class TestTheNoDifferencePair:
    def test_the_same_creative_with_nothing_different_still_gets_an_edit(self):
        text = xe.same_creative_edit({"diffs": []}, "click-through rate")
        assert text.startswith("Duplicate this ad and keep the creative exactly as it is; change one thing only: the audience")
        assert "click-through rate" in text and "schedule" in text

    def test_a_pair_with_differences_keeps_the_stepwise_line(self):
        ev = {"diffs": [{"label": "the audience type", "ours": "open", "theirs": "lookalike"}], "test_vars": ["the audience type"]}
        assert xe.same_creative_edit(ev, "leads").startswith("Duplicate this ad and change one thing: change the audience type from 'open' to 'lookalike'.")


class TestTheSettings:
    def test_the_budget_and_retries_default_to_cover_a_whole_book(self):
        import importlib
        import os
        assert "EXACT_EDIT_MAX_PER_RUN" not in os.environ and config.EXACT_EDIT_MAX_PER_RUN == 300
        assert config.EXACT_EDIT_RETRIES == 2
        importlib.import_module("app.config")
