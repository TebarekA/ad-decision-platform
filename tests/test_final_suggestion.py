from __future__ import annotations

from flask import render_template, render_template_string

from app.web import ads_view as av
from tests.test_ads_view import ad


def row(name, key, ev, action, reason="stored sentence"):
    return {"ad_id": name, "ad_name": name, "suggestion_action": action, "suggestion_key": key,
            "suggestion_reason": reason, "suggestion_source": "e", "suggestion_evidence": ev}


def entry(rows):
    return av.client_tips(rows)[0]["entries"][0]


OFFER = {"source_client": "Generator Team", "source_ad_id": "g1", "source_ad_name": "Gen Sale", "offer": "free_estimate",
         "metric": "opt_in", "their_value": 0.22, "our_value": 0.13, "offer_text": '"$3.39/day"',
         "offer_headline": "Home Generator Sale | Get a Free Quote",
         "offer_copy": ["Stay safe, connected, and worry-free.", "Get your Free Quote today."]}
CREATIVE = {"source_client": "AirWest", "source_ad_id": "a1", "source_ad_name": "Hiring", "concept": "Plumber recruitment and hiring",
            "metric": "cpm", "their_value": 20.0, "our_value": 60.0, "dynamic": True,
            "diffs": [{"label": "the format", "theirs": "text_card", "ours": "video"},
                      {"label": "the hook", "theirs": "WE ARE NOW HIRING!", "ours": "x"},
                      {"label": "the main content", "theirs": "A Plumber position in Mendenhall, MS", "ours": "y"},
                      {"label": "the call-to-action button", "theirs": "APPLY_NOW", "ours": "LEARN_MORE"}],
            "likely_because": "Likely because the recruitment-focused messaging targets a different intent.",
            "likely_evidence": "Frame 1: Large green and white text stating 'WE ARE NOW HIRING!'"}
TRANSFER = {"source_client": "Foxy", "source_vertical": "flooring", "source_ad_id": "f1", "source_ad_name": "Foxy $99",
            "element": "pricing", "quote": "as low as $99/mo.", "metric": "opt_in", "their_value": 0.15, "our_value": 0.06,
            "apply": "The HVAC ad should replace the generic mention of flexible payment plans with a specific, low monthly starting price."}
TWIN = {"source_client": "Summit AC", "same_account": False, "source_ad_id": "t1", "source_ad_name": "Summit ES", "metric": "ctr",
        "their_value": 0.03, "our_value": 0.01,
        "diffs": [{"label": "the ad copy", "theirs": "Atencion propietarios de McAllen!", "ours": "Hi"},
                  {"label": "the lead form", "theirs": "999", "ours": "111"},
                  {"label": "the spend level", "theirs": "mid", "ours": "low"}]}


class TestTheFourSentences:
    def test_same_industry_offer(self):
        e = entry([row("A", "k", OFFER, "try_concept")])
        assert e["final"] == [{"t": "Create an ad with a Free estimate offer for this client"}]
        assert e["final_text"] == "Create an ad with a Free estimate offer for this client"
        assert e["what"] == [{"h": "What is in the reference ad?"}, {"sp": True}, {"h": "Winning offer:"}, {"t": "Free estimate"}, {"sp": True},
                             {"b": ["In the creative: '\"$3.39/day\"'", "Headline: 'Home Generator Sale | Get a Free Quote'",
                                    "In the copy: 'Stay safe, connected, and worry-free.'", "In the copy: 'Get your Free Quote today.'"]}]

    def test_creative_with_the_models_hypothesis(self):
        e = entry([row("A", "k", CREATIVE, "creative_approach")])
        assert e["final"] == [{"t": "Copy the most likely reason why this ad's creative approach is working, which is "
                                    "likely because the recruitment-focused messaging targets a different intent."},
                              {"t": "Evidence: Frame 1: Large green and white text stating 'WE ARE NOW HIRING!'"}]
        assert e["what"] == [{"h": "What is in the reference ad?"}, {"sp": True}, {"h": "Creative: 'Plumber recruitment and hiring':"}, {"sp": True},
                             {"b": ["the format: 'text_card'", "the hook: 'WE ARE NOW HIRING!'",
                                    "the main content: 'A Plumber position in Mendenhall, MS'",
                                    "the call-to-action button: 'APPLY_NOW'"]},
                             {"sp": True}, {"t": av.ADVANTAGE_NOTE}]
        assert "Likely because" not in str(e["what"]), "the hypothesis is not repeated under the details"

    def test_different_industry_offer(self):
        e = entry([row("A", "k", TRANSFER, "transfer_element")])
        assert e["final"] == [{"t": TRANSFER["apply"]}]
        assert e["what"] == [{"h": "What are they saying in the reference ad?"}, {"t": "'as low as $99/mo.'"},
                             {"t": "Borrow the structure, not the ad."}]

    def test_same_creative_elsewhere(self):
        e = entry([row("A", "k", TWIN, "copy_variant")])
        assert e["final"] == [{"t": "Keep the same creative but run different A/B tests by changing the ad copy, "
                                    "based on the reference ad"}]
        assert e["what"] == [{"h": "What's different in the reference ad?"},
                             {"b": ["the ad copy: theirs 'Atencion propietarios de McAllen!'",
                                    "the lead form: theirs is a different form", "the spend level: theirs 'mid'"]}]


class TestTheFallbacks:
    def test_a_creative_without_a_hypothesis_names_the_approach(self):
        ev = {k: v for k, v in CREATIVE.items() if k not in ("likely_because", "likely_evidence")}
        e = entry([row("A", "k", ev, "creative_approach")])
        assert e["final"] == [{"t": "Copy the creative approach of the reference ad: text card, hook 'WE ARE NOW HIRING!'"}]

    def test_a_second_winning_creative_keeps_its_hypothesis_under_the_details(self):
        second = {**CREATIVE, "source_ad_id": "a2", "concept": "Generator season",
                  "diffs": [{"label": "the hook", "theirs": "Boxes of generators", "ours": "x"}],
                  "likely_because": "Likely because the stock is shown.", "likely_evidence": None}
        e = entry([row("A", "k", CREATIVE, "creative_approach"), row("B", "k", second, "creative_approach")])
        assert e["final"][0]["t"].endswith("targets a different intent.")
        assert {"t": "Likely because the stock is shown."} in e["what"]

    def test_a_different_industry_offer_without_advice_takes_the_structure(self):
        ev = {k: v for k, v in TRANSFER.items() if k != "apply"}
        e = entry([row("A", "k", ev, "transfer_element")])
        assert e["final"] == [{"t": "Take the structure of their idea: 'as low as $99/mo.'"}]

    def test_a_same_creative_with_nothing_visible_differing(self):
        ev = {**TWIN, "diffs": []}
        e = entry([row("A", "k", ev, "copy_variant")])
        assert e["final"] == [{"t": "Keep the same creative; nothing we can see differs between the two ads, "
                                    "so test the targeting or the timing."}]
        assert e["what"] == [], "nothing to put under More details"

    def test_an_offer_starting_with_a_vowel_gets_an(self):
        e = entry([row("A", "k", {**OFFER, "offer": "extended_warranty"}, "try_concept")])
        assert e["final"] == [{"t": "Create an ad with an Extended warranty offer for this client"}]

    def test_a_row_from_before_the_evidence_keeps_its_stored_sentence(self):
        e = entry([row("A", "k", None, "try_concept", reason="old sentence")])
        assert e["final"] == [{"t": "old sentence"}] and e["final_text"] == "old sentence" and e["what"] == []


class TestTheBoardHovers:
    def test_the_ad_row_hover_shows_the_final_suggestion_and_nothing_else(self):
        from app.web.app import app
        d = av.decorate([ad(name="A", action="cut", suggestion_action="try_concept", suggestion_key="k",
                            suggestion_reason="This account is missing an ad that runs a 'free estimate' offer.",
                            suggestion_source="e", suggestion_evidence=OFFER)])[0]
        assert d["tips"][0]["final_text"] == "Create an ad with a Free estimate offer for this client"
        with app.test_request_context("/"):
            h = render_template_string('{% from "_adcells.html" import ai_tip %}{{ ai_tip(r) }}', r=d)
        assert "<p>Create an ad with a Free estimate offer for this client</p>" in h
        assert "missing an ad" not in h and "More details" not in h
        assert '<p class="rfl">Reference ad: Gen Sale</p>' in h

    def test_the_ad_row_hover_links_the_reference_ad_into_meta(self):
        from app.web.app import app
        # both ids numeric, as Meta's are - the link helper refuses anything else on purpose
        ev = {**OFFER, "source_ad_id": "120001", "source_account_id": "act_77"}
        d = av.decorate([ad(name="A", action="cut", suggestion_action="try_concept", suggestion_key="k",
                            suggestion_reason="r", suggestion_source="e", suggestion_evidence=ev)])[0]
        assert d["tips"][0]["refs"] == [{"ad": "Gen Sale", "id": "120001", "account_id": "act_77", "campaign": "", "platform": None}]
        with app.test_request_context("/"):
            h = render_template_string('{% from "_adcells.html" import ai_tip %}{{ ai_tip(r) }}', r=d)
        assert 'Reference ad: <a class="out" href="https://' in h and "120001" in h.split("Reference ad:", 1)[1]
        assert 'target="_blank" rel="noopener noreferrer"' in h and ">Gen Sale<" in h

    def test_the_reference_ads_account_comes_from_the_book_when_the_evidence_lacks_it(self):
        rows = [ad(name="A", action="cut", suggestion_action="try_concept", suggestion_key="k",
                   suggestion_reason="r", suggestion_source="e", suggestion_evidence=OFFER),
                ad(name="Gen Sale", client="Generator Team", account_id="act_99", ad_id="g1")]
        d = av.decorate(rows)[0]
        assert d["tips"][0]["refs"][0]["account_id"] == "act_99"
        groups = av.by_client(av.decorate(rows))
        ref = groups["acme"]["tips"][0]["entries"][0]["refs"][0]
        assert ref["account_id"] == "act_99", "the client-row hover can link too"

    def test_the_client_row_hover_shows_the_final_suggestions_only(self):
        from app.web.app import app
        groups = av.client_tips([row("A", "k1", OFFER, "try_concept"), row("B", "k2", TWIN, "copy_variant")])
        with app.test_request_context("/"):
            h = render_template_string('{% from "_adcells.html" import client_tips %}{{ client_tips(g, 2) }}', g=groups)
        assert "<p>Create an ad with a Free estimate offer for this client</p>" in h
        assert "<p>Keep the same creative but run different A/B tests by changing the ad copy, based on the reference ad</p>" in h
        assert "theirs" not in h and "More details" not in h and "What's different in the reference ad?" not in h
        assert h.count('<p class="rfl">Reference ad: ') == 2 and "Summit ES" in h and "Gen Sale" in h

    def test_a_legacy_tip_on_the_board_still_shows_its_sentence(self):
        d = av.decorate([ad(name="A", action="cut", suggestion_action="try_concept", suggestion_key="k",
                            suggestion_reason="old sentence against your figures", suggestion_source="e")])[0]
        assert d["tips"][0]["final_text"] == "old sentence against this ad's figures"


class TestWhichVariablesAndWhichFigure:

    def _twin(self, metric, theirs, ours, labels):
        return {**TWIN, "metric": metric, "their_value": theirs, "our_value": ours,
                "diffs": [{"label": l, "theirs": "x", "ours": "y"} for l in labels]}

    def test_an_opt_in_gain_points_at_the_lead_form_and_the_destination(self):
        labels = ["the lead form", "the ad copy", "the headline", "the call-to-action button", "the destination",
                  "the campaign objective", "the spend level", "the audience type"]
        e = entry([row("A", "k", self._twin("opt_in", 0.0989, 0.03, labels), "copy_variant")])
        assert e["final"][0]["t"] == ("Keep the same creative but run different A/B tests by changing the lead form and "
                                      "the destination one at a time, based on the reference ad")
        assert len(e["what"][1]["b"]) == 8, "every difference still listed under More details"

    def test_a_cpm_gain_points_at_the_audience_and_the_objective(self):
        labels = ["the lead form", "the ad copy", "the campaign objective", "the audience type"]
        e = entry([row("A", "k", self._twin("cpm", 10.0, 30.0, labels), "copy_variant")])
        assert "changing the audience type and the campaign objective one at a time" in e["final"][0]["t"]

    def test_the_biggest_gain_decides_when_several_metrics_are_compared(self):
        labels = ["the lead form", "the headline", "the audience type"]
        rows = [row("A", "k", self._twin("ctr", 0.036, 0.02, labels), "copy_variant"),        # 1.8x
                row("B", "k", self._twin("opt_in", 0.0989, 0.02, labels), "copy_variant")]    # 4.9x
        e = entry(rows)
        assert e["final"][0]["t"].startswith("Keep the same creative but run different A/B tests by changing the lead form and the headline")
        assert e["why_lines"] == ["9.89% opt-in rate against these ads' 2.00%",
                                  "3.60% click-through rate (link clicks) against these ads' 2.00%"]

    def test_no_related_difference_means_the_first_two_as_they_come(self):
        e = entry([row("A", "k", self._twin("ctr", 0.03, 0.01, ["the spend level", "the audience type", "the lead form"]), "copy_variant")])
        assert "changing the spend level and the audience type one at a time" in e["final"][0]["t"]

    def test_the_why_column_names_no_ad_and_takes_the_best_figure(self):
        a = {**TWIN, "source_ad_id": "t1", "source_ad_name": "FQ_Eng_AC_$39.99pm", "metric": "opt_in", "their_value": 0.0836, "our_value": 0.0071}
        b = {**TWIN, "source_ad_id": "t2", "source_ad_name": "FQ_Eng_FS_0 Down", "metric": "opt_in", "their_value": 0.0989, "our_value": 0.0552}
        c = {**TWIN, "source_ad_id": "t1", "source_ad_name": "FQ_Eng_AC_$39.99pm", "metric": "cpm", "their_value": 10.08, "our_value": 40.18}
        e = entry([row("A", "k", a, "copy_variant"), row("B", "k", b, "copy_variant"), row("C", "k", c, "copy_variant")])
        assert e["why_lines"] == ["$10.08 CPM against these ads' $40.18", "9.89% opt-in rate against these ads' 0.71% to 5.52%"]
        assert "FQ_Eng" not in e["why"]


class TestThePages:
    def test_the_table_leads_with_the_sentence_and_hides_the_details(self):
        from app.web.app import app
        tips = av.client_tips([row("A", "k1", OFFER, "try_concept"), row("A", "k2", CREATIVE, "creative_approach"),
                               row("A", "k3", TRANSFER, "transfer_element"), row("A", "k4", {**TWIN, "diffs": []}, "copy_variant")])
        with app.test_request_context("/ad-review?client=Acme"):
            h = render_template("_suggestions.html", tips=tips)
        assert h.count('<th scope="col">Suggestion Details</th>') == 4
        assert '<div class="fs">Create an ad with a Free estimate offer for this client</div>' in h
        assert '<div class="fs">Evidence: Frame 1: Large green and white text stating &#39;WE ARE NOW HIRING!&#39;</div>' in h
        assert h.count('<details class="more"><summary>More details</summary>') == 3, "no toggle when there is nothing under it"
        assert '<div class="wh">What is in the reference ad?</div>' in h and '<div class="wh">Winning offer:</div>' in h
        assert "<details class=\"more\"><summary>More details</summary><div class=\"md\">" in h
        assert h.index('<div class="fs">Create an ad') < h.index('<div class="wh">Winning offer:</div>'), "the sentence comes first"

    def test_both_pages_style_the_toggle(self):
        import io, os
        for page in ("ad.html", "ad_review.html"):
            css = io.open(os.path.join(os.path.dirname(av.__file__), "templates", page), encoding="utf-8").read()
            assert "table.sug details.more summary{" in css and "table.sug details.more[open] summary::before" in css, page
