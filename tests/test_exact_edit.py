"""The safety of the feature is the validation: every quoted string verbatim in one of the
two ads, no number that is not in them, no settings named, bounded length; anything else
is withheld and the Final Suggestion stands alone. The same-creative kind is composed in
code. Answers are cached on the pair and ride along with a kept suggestion.
"""
from __future__ import annotations

from app import config, exact_edit as xe, postpass
from tests.test_postpass import _row

SUBJECT = _row("1", action="cut", ns_cpm=10.0, title="Tune-up special", body="Book your AC tune-up today. Family owned.",
               cta_type="LEARN_MORE", creative_hook="A brand logo over a static unit", creative_main="A tech opens a unit",
               creative_format="talking_head", destination="lead_form", lead_gen_form_id="77", audience_type="open_demo",
               objective="lead", spend_band="mid")
REF = _row("9", client="Polar Heating", client_key="zero", title="FREE CPS HVAC TUNE-UP - $900 VALUE!",
           body="FREE tune-up worth $900. Coil & Blower Cleaning included. Only $49 for a full tune-up.",
           cta_type="LEARN_MORE", creative_hook="The price said aloud in the first second", creative_main="He walks the warehouse",
           creative_format="talking_head", creative_transcript="only $39.99 a month, no money down")
EV = {"source_ad_id": "9", "offer": "tune_up", "offer_text": "FREE CPS HVAC TUNE-UP ($900 VALUE SERVICE)",
      "offer_headline": "FREE CPS HVAC TUNE-UP - $900 VALUE!", "offer_copy": ["FREE tune-up worth $900."],
      "metric": "opt_in", "their_value": 0.22, "our_value": 0.13}


class TestValidation:
    def test_a_paragraph_that_quotes_both_ads_verbatim_passes(self):
        t = ("Add a free tune-up offer to this ad: replace the headline 'Tune-up special' with a headline that "
             "promises a free tune-up at [your price], and open the ad copy with 'FREE tune-up worth' followed by "
             "your own value, keeping the rest of the copy as it is.")
        ok, why = xe.validate(t, SUBJECT, REF, EV)
        assert ok == t and why == ""

    def test_a_quote_that_is_in_neither_ad_withholds_it(self):
        t = "Replace the headline 'Tune-up special' with 'FREE TUNE-UP, LIMITED TIME' and keep the copy as it is today."
        ok, why = xe.validate(t, SUBJECT, REF, EV)
        assert ok is None and why.startswith("quote not verbatim")

    def test_a_number_from_nowhere_withholds_it(self):
        t = "Replace the headline 'Tune-up special' with a $79 tune-up line and keep the rest of the copy exactly as it is."
        ok, why = xe.validate(t, SUBJECT, REF, EV)
        assert ok is None and why == "foreign number: $79"

    def test_a_number_from_the_reference_ad_is_another_business_s_price(self):
        t = "Replace the headline 'Tune-up special' with the reference's $49 tune-up line and keep the copy as it is today."
        ok, why = xe.validate(t, SUBJECT, REF, EV)
        assert ok is None and why == "foreign number: $49"

    def test_this_ads_own_number_and_a_placeholder_are_fine(self):
        subject = {**SUBJECT, "body": "Book your $89 AC tune-up today. Family owned."}
        t = "Keep the $89 price in the ad copy and add the headline 'FREE tune-up worth $900.' rewritten as a free quote at [your price]."
        ok, why = xe.validate(t, subject, REF, EV)
        assert ok is None and why == "foreign number: $900", "the quoted reference headline carries its price"
        t = "Keep the $89 price in the ad copy and add a headline offering a free quote at [your price] in place of 'Tune-up special'."
        assert xe.validate(t, subject, REF, EV)[0]

    def test_the_reference_clients_name_is_not_a_line_for_this_client(self):
        ref = {**REF, "client": "Harbor Air Dallas", "creative_transcript": "This is Colin from Harbor Air, your AC is out?"}
        t = "Rewrite the spoken words so the technician opens with 'This is Colin from Harbor Air, your AC is out?' and keep the hook."
        assert xe.validate(t, SUBJECT, ref, EV)[0] is None, "the quote is verbatim but it is their name"
        t = "Rewrite the spoken words so the technician opens by answering a call, as the reference does, and keep the hook 'A brand logo over a static unit'."
        assert xe.validate(t, SUBJECT, ref, EV)[0]

    def test_naming_a_setting_withholds_it(self):
        t = "Replace the headline 'Tune-up special' with 'FREE tune-up worth $900.' and narrow the audience to homeowners over 35."
        ok, why = xe.validate(t, SUBJECT, REF, EV)
        assert ok is None and why == "names a setting: audience"

    def test_length_is_bounded(self):
        assert xe.validate("Replace the headline.", SUBJECT, REF, EV)[1].startswith("length")
        assert xe.validate(" ".join(["word"] * 90), SUBJECT, REF, EV)[1].startswith("length")
        assert xe.validate("", SUBJECT, REF, EV) == (None, "empty")

    def test_curly_quotes_are_read_like_straight_ones(self):
        """Curly single quotes are existing text (checked verbatim); curly double quotes are new text."""
        t = "Replace the headline ‘Tune-up special’ with “FREE tune-up at [your price]” and keep the rest of the copy exactly as it is."
        assert xe.quoted_spans(t) == [("Tune-up special", True), ("FREE tune-up at [your price]", False)]
        assert xe.validate(t, SUBJECT, REF, EV)[0]
        t = "Replace the headline ‘Tune-up madness’ with “FREE tune-up at [your price]” and keep the rest of the copy exactly as it is."
        assert xe.validate(t, SUBJECT, REF, EV)[1].startswith("quote not verbatim")


class TestTheSameCreativeEdit:
    def test_two_variables_one_at_a_time_with_the_references_values(self):
        ev = {"metric": "opt_in", "their_value": 0.1, "our_value": 0.02,
              "diffs": [{"label": "the lead form", "theirs": "999", "ours": "111"},
                        {"label": "the destination", "theirs": "lead_form", "ours": "website"},
                        {"label": "the headline", "theirs": "A", "ours": "B"}],
              "test_vars": ["the lead form", "the destination"]}
        assert xe.same_creative_edit(ev, "opt-in rate") == (
            "Duplicate this ad and change one thing: switch the lead form to the one the reference ad uses. "
            "If that lifts opt-in rate, duplicate again and change the destination from 'website' to 'lead_form'. "
            "Keep the creative and the headline as they are.")

    def test_one_variable_and_an_empty_current_value(self):
        ev = {"metric": "ctr", "their_value": 0.03, "our_value": 0.01,
              "diffs": [{"label": "the headline", "theirs": "Free quote today", "ours": ""}]}
        assert xe.same_creative_edit(ev, "click-through rate") == (
            "Duplicate this ad and change one thing: set the headline to 'Free quote today'. Keep the creative as they are.")

    def test_nothing_to_change_still_says_what_to_test(self):
        text = xe.same_creative_edit({"diffs": []}, "x")
        assert text.startswith("Duplicate this ad and keep the creative exactly as it is; change one thing only: the audience")


class TestThePromptAndTheKey:
    def test_the_prompt_carries_both_ads_sections_and_the_rules(self):
        p = xe.prompt_for("try_concept", SUBJECT, REF, EV)
        for needle in ("Ad A (reference, performs better)", "Ad B (this ad)", "Headline: Tune-up special",
                       "Headline: FREE CPS HVAC TUNE-UP - $900 VALUE!", "Spoken words: only $39.99 a month",
                       "Suggestion: Create an ad with a tune up offer for this client",
                       "Never mention the audience", "in single quotes", "curly double quotes", "[your price]",
                       "Never carry Ad A's company or people's names", "Advantage+"):
            assert needle in p, needle

    def test_the_suggestion_line_per_kind(self):
        assert xe.suggestion_line("creative_approach", {"likely_because": "Likely because the price is said first."}) == \
            "Copy the most likely reason why the reference ad's creative approach is working, which is likely because the price is said first."
        assert xe.suggestion_line("transfer_element", {"quote": "as low as $99/mo."}) == "Take the structure of their idea: 'as low as $99/mo.'"
        assert xe.suggestion_line("transfer_element", {"apply": "Replace the vague plan with a price."}) == "Replace the vague plan with a price."

    def test_the_key_moves_with_the_words_not_the_figures(self):
        k1 = xe.edit_key("m", "try_concept", SUBJECT, REF, EV)
        assert k1 == xe.edit_key("m", "try_concept", SUBJECT, REF, {**EV, "their_value": 0.9, "our_value": 0.01})
        assert k1 != xe.edit_key("m", "try_concept", {**SUBJECT, "title": "New headline"}, REF, EV)
        assert k1 != xe.edit_key("m", "creative_approach", SUBJECT, REF, EV)


class FakeLLM:
    enabled = True
    model = "fake"

    def __init__(self, answer=None, cached=None):
        self.answer, self._cached, self.asked = answer, cached, 0

    def cached(self, key, meta=None):
        return self._cached

    def ask(self, prompt, images=(), schema_hint="", meta=None, audio=None, cache_key=None):
        self.asked += 1
        return self.answer


GOOD = ("Add a free tune-up offer to this ad: replace the headline 'Tune-up special' with a headline that promises a "
        "free tune-up at [your price], and open the ad copy with 'FREE tune-up worth' followed by your own value, "
        "keeping the rest of the copy as it is.")


def _tip(kind="try_concept", ev=None):
    return {"action": kind, "reason": "r", "source": "9", "key": "k", "evidence": dict(ev or EV)}


class TestTheSweepStep:
    def test_a_valid_answer_is_attached_and_counted(self, monkeypatch):
        import app.llm as llm_mod
        monkeypatch.setattr(config, "EXACT_EDIT_MAX_PER_RUN", 80)
        llm = FakeLLM(answer={"exact_edit": GOOD})
        monkeypatch.setattr(llm_mod, "exact_edit", lambda l, kind, s, r, ev, cache_key, meta=None: l.ask("p", cache_key=cache_key))
        row = {**SUBJECT, "suggestions": [_tip()]}
        stats: dict = {}
        postpass._exact_edits(row, {"9": REF, "1": row}, llm, stats, {"new": 0})
        assert row["suggestions"][0]["evidence"]["exact_edit"] == GOOD and stats["exact_attached"] == 1

    def test_an_answer_that_fails_validation_is_withheld_and_counted(self, monkeypatch):
        import app.llm as llm_mod
        llm = FakeLLM(answer={"exact_edit": "Replace the headline with 'INVENTED WORDS' and cut the budget by half, starting today."})
        monkeypatch.setattr(llm_mod, "exact_edit", lambda l, kind, s, r, ev, cache_key, meta=None, feedback=None: l.ask("p"))
        row = {**SUBJECT, "suggestions": [_tip()]}
        stats: dict = {}
        postpass._exact_edits(row, {"9": REF}, llm, stats, {"new": 0})
        # refused, asked again with the reason (twice), still refused: withheld, counted, the reason kept
        assert "exact_edit" not in row["suggestions"][0]["evidence"] and stats["exact_unusable"] == 1
        assert stats["exact_retried"] == 2 and row["suggestions"][0]["evidence"]["exact_note"]

    def test_a_cached_answer_costs_no_question(self):
        llm = FakeLLM(cached={"exact_edit": GOOD})
        row = {**SUBJECT, "suggestions": [_tip()]}
        postpass._exact_edits(row, {"9": REF}, llm, {}, {"new": 0})
        assert llm.asked == 0 and row["suggestions"][0]["evidence"]["exact_edit"] == GOOD

    def test_the_budget_and_the_missing_winner_row_are_counted(self, monkeypatch):
        monkeypatch.setattr(config, "EXACT_EDIT_MAX_PER_RUN", 0)
        row = {**SUBJECT, "suggestions": [_tip()]}
        stats: dict = {}
        postpass._exact_edits(row, {"9": REF}, FakeLLM(answer={"exact_edit": GOOD}), stats, {"new": 0})
        assert stats["exact_not_reached"] == 1
        stats = {}
        postpass._exact_edits({**SUBJECT, "suggestions": [_tip()]}, {}, FakeLLM(answer={"exact_edit": GOOD}), stats, {"new": 0})
        assert stats["exact_no_winner_row"] == 1

    def test_the_same_creative_kind_needs_no_model(self):
        ev = {"source_ad_id": "9", "metric": "opt_in", "their_value": 0.1, "our_value": 0.02,
              "diffs": [{"label": "the lead form", "theirs": "999", "ours": "111"}]}
        row = {**SUBJECT, "suggestions": [_tip("copy_variant", ev)]}
        stats: dict = {}
        postpass._exact_edits(row, {}, None, stats, {"new": 0})
        assert row["suggestions"][0]["evidence"]["exact_edit"].startswith("Duplicate this ad and change one thing: switch the lead form")
        assert stats["exact_attached"] == 1

    def test_with_the_model_off_the_three_written_kinds_are_counted_not_invented(self):
        stats: dict = {}
        postpass._exact_edits({**SUBJECT, "suggestions": [_tip()]}, {"9": REF}, None, stats, {"new": 0})
        assert stats["exact_model_off"] == 1

    def test_the_flag_gates_the_step_in_the_sweep(self, monkeypatch):
        called = []
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", True)
        monkeypatch.setattr(config, "ENABLE_EXACT_EDITS", False)
        monkeypatch.setattr(postpass, "_exact_edits", lambda *a, **k: called.append(1))
        monkeypatch.setattr(postpass.recommend, "suggestions_for", lambda *a, **k: [])
        monkeypatch.setattr(postpass.northstar, "exemplars_by_metric", lambda *a, **k: {"ctr": []})
        monkeypatch.setattr(postpass.northstar, "find_twins", lambda *a, **k: [])
        postpass.step_suggest([_row("1", action="cut", ns_cpm=10.0)], 7, llm=None)
        assert called == []

    def test_a_kept_suggestion_carries_last_sweeps_edit(self):
        from app.engine.models import Action, Verdict
        prev = {"try_concept": {"action": "try_concept", "evidence": {"source_ad_id": "9", "offer": "tune_up", "since": "2026-09-09",
                                                                      "exact_edit": GOOD, "exact_edit_v": 1, "rank": {"position": 1, "score": 1.0}}}}
        out = [Verdict(Action.TRY_CONCEPT, "r", evidence={"source_ad_id": "9", "offer": "tune_up", "rank": {"position": 1, "score": 1.0}})]
        kept = postpass._hold_still(out, prev, False, "2026-09-15", {"kept": 0, "replaced": 0, "new": 0, "dropped": 0, "rerolled": 0})
        assert kept[0].evidence["exact_edit"] == GOOD


class TestThePage:
    def test_the_cell_shows_the_exact_edit_under_the_final_suggestion(self):
        from flask import render_template
        from app.web import ads_view as av
        from app.web.app import app
        from tests.test_final_suggestion import OFFER, row
        tips = av.client_tips([row("A", "k", {**OFFER, "exact_edit": GOOD, "since": "2026-09-09"}, "try_concept")])
        assert tips[0]["entries"][0]["exact"] == GOOD
        with app.test_request_context("/ad-review?client=Acme"):
            h = render_template("_suggestions.html", tips=tips)
        i_final = h.index('<div class="fs">Create an ad with a Free estimate offer for this client</div>')
        i_exact = h.index('<div class="fs exact"><span class="xl">Exact Edit:</span> ')
        i_since = h.index('<div class="since">Since 9 Sep</div>')
        assert i_final < i_exact < i_since
        with app.test_request_context("/ad-review?client=Acme"):
            plain = render_template("_suggestions.html", tips=av.client_tips([row("A", "k", OFFER, "try_concept")]))
        assert "Exact Edit:" not in plain, "no paragraph, no label"


class TestValidationTraps:

    def test_a_word_containing_a_setting_word_is_not_a_setting(self):
        t = "Replace the headline 'Tune-up special' with 'FREE tune-up worth' plus your value - the Replacement wording stays out of the copy."
        assert xe.validate(t, SUBJECT, REF, EV)[0], "Replacement is not placement"

    def test_a_setting_word_inside_the_ads_own_quoted_words_is_fine(self):
        ref = {**REF, "body": "Spend less on cooling this summer. FREE tune-up worth a lot."}
        t = "Open the ad copy with 'Spend less on cooling this summer.' and keep the headline 'Tune-up special' as it is today."
        assert xe.validate(t, SUBJECT, ref, EV)[0]

    def test_contractions_inside_a_quote_are_words_not_quote_marks(self):
        ref = {**REF, "body": "Your AC doesn't have to stop working before it's time to replace it."}
        t = ("Add a copy variant 'Your AC doesn't have to stop working before it's time to replace it.' and keep "
             "the headline 'Tune-up special' as it is today.")
        assert xe.validate(t, SUBJECT, ref, EV)[0]
        assert [s for s, _ in xe.quoted_spans(t)] == ["Your AC doesn't have to stop working before it's time to replace it.", "Tune-up special"]

    def test_two_quotes_in_a_row_do_not_bleed_into_each_other(self):
        t = "Replace the headline 'Tune-up special' with 'FREE tune-up worth' plus your value. Shorten the copy to 'Book your AC tune-up today.' as well."
        assert [s for s, _ in xe.quoted_spans(t)] == ["Tune-up special", "FREE tune-up worth", "Book your AC tune-up today."]
        assert xe.validate(t, SUBJECT, REF, EV)[0]

    def test_new_text_in_double_quotes_need_not_exist_anywhere(self):
        t = 'Replace the headline \'Tune-up special\' with "Get a Full HVAC System Tune-Up for [your price]" and keep the ad copy as it is today.'
        assert xe.validate(t, SUBJECT, REF, EV)[0]
        assert xe.quoted_spans(t) == [("Tune-up special", True), ("Get a Full HVAC System Tune-Up for [your price]", False)]

    def test_new_text_still_may_not_carry_another_business_s_number(self):
        t = 'Replace the headline \'Tune-up special\' with "Get a Full HVAC System Tune-Up for $49.95" and keep the ad copy as it is today.'
        assert xe.validate(t, SUBJECT, REF, EV) == (None, "foreign number: $49.95")

    def test_a_claimed_quote_that_is_not_in_the_ad_is_still_withheld(self):
        t = "Replace the headline 'Tune-up madness' with \"Free tune-up at [your price]\" and keep the ad copy as it is today."
        assert xe.validate(t, SUBJECT, REF, EV)[1].startswith("quote not verbatim")


class TestTradeWordsAreNotNames:
    def test_a_reference_name_word_this_ad_already_uses_is_not_a_brand(self):
        subj = {**SUBJECT, "client": "Original Trio", "body": "Garage door repair and new garage doors installed in a day"}
        ref = {**REF, "client": "Sample Garage Door Repair"}
        t = "Rewrite the headline 'Tune-up special' to the new headline “Garage door repair booked today, done today” and keep the copy."
        text, why = xe.validate(t, subj, ref, {})
        assert text and why == "", why
        # a real brand word that this ad never uses still refuses
        ref2 = {**REF, "client": "Zenora Garage Door"}
        assert xe.validate("Rewrite the headline 'Tune-up special' to the new headline “Zenora quality garage doors”.", subj, ref2, {})[0] is None
