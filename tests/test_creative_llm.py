"""Tests for the asset layer, the LLM layer, and the cross-account recommendations.

The theme running through all three: when a dependency is missing, a flag is off, or a
model refuses, the system must produce NOTHING and COUNT it - never a plausible-looking
answer, and never a silent absence.
"""
from __future__ import annotations

import io as _io
import random
from datetime import timedelta

import pytest

from app import config
from app.engine.models import Account, Ad, Exemplar, Metrics
from tests.conftest import NOW

pil = pytest.importorskip("PIL", reason="Pillow is optional; asset tests need it")
from PIL import Image, ImageDraw  # noqa: E402

from app import creative, llm  # noqa: E402
from app.engine import recommend, sanity  # noqa: E402


def jpeg(seed: int, size=(1080, 1080), quality=88) -> bytes:
    """A deterministic image with real structure.

    Flat colours and monotonic gradients both hash to all zeros by definition, so a
    test built on them proves nothing about the hash.
    """
    random.seed(seed)
    im = Image.new("RGB", size, (240, 240, 240))
    d = ImageDraw.Draw(im)
    for _ in range(14):
        x, y = random.randint(0, size[0] - 200), random.randint(0, size[1] - 200)
        d.rectangle([x, y, x + random.randint(60, 240), y + random.randint(60, 240)],
                    fill=tuple(random.randint(0, 255) for _ in range(3)))
    buf = _io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


class TestPerceptualHash:
    def test_the_same_asset_hashes_identically(self):
        assert creative.dhash(jpeg(1)) == creative.dhash(jpeg(1))

    def test_unrelated_assets_are_far_apart(self):
        d = creative.hamming(creative.dhash(jpeg(1)), creative.dhash(jpeg(2)))
        assert d > config.PHASH_MATCH_DISTANCE

    def test_a_resized_recompressed_copy_still_matches(self):
        """The real cross-account case. `video_id` is account-scoped and `image_hash`
        is per-upload, so the same creative in two accounts shares no id at all - this
        is the only thing that matches them."""
        original = jpeg(3)
        smaller = Image.open(_io.BytesIO(original)).resize((540, 540))
        buf = _io.BytesIO()
        smaller.save(buf, "JPEG", quality=60)
        assert creative.same_asset(creative.dhash(original),
                                   creative.dhash(buf.getvalue()))

    def test_undecodable_bytes_give_no_hash_rather_than_a_wrong_one(self):
        assert creative.dhash(b"not an image at all") is None

    def test_a_missing_hash_never_counts_as_a_match(self):
        h = creative.dhash(jpeg(4))
        assert creative.same_asset(None, h) is False
        assert creative.same_asset(h, None) is False
        assert creative.hamming(None, h) is None


class TestLLMDegradesLoudly:
    def test_it_is_off_unless_explicitly_enabled(self):
        assert config.ENABLE_LLM_ANALYSIS is False

    def test_every_job_returns_nothing_when_off(self):
        c = llm.LLM(api_key="")
        assert c.enabled is False
        assert c.ask("anything") is None
        assert llm.classify_vertical(c, "Acme Heating", ["we fix furnaces"]) is None
        assert llm.describe_creative(c, [b"frame"]) is None
        assert llm.transferable_element(c, "a", "hvac", "b", "roofing") is None

    def test_the_guardrail_withholds_rather_than_permits_when_it_cannot_run(self):
        """A withheld good suggestion costs one missed idea. A shown bad one costs the
        tool's credibility with the person we most need."""
        c = llm.LLM(api_key="")
        assert llm.concept_fits_client(c, "financing", "Acme", "hvac", ["x"]) is False

    def test_skips_are_counted_not_silent(self):
        c = llm.LLM(api_key="")
        c.ask("one")
        c.ask("two")
        assert c.summary()["disabled"] == 2

    def test_the_cache_key_is_the_exact_input(self):
        c = llm.LLM(api_key="k")
        same = c._key_for("prompt", [b"img"])
        assert same == c._key_for("prompt", [b"img"])
        assert same != c._key_for("prompt v2", [b"img"])
        assert same != c._key_for("prompt", [b"other"])

    def test_a_fenced_json_reply_is_still_parsed(self):
        payload = {"candidates": [{"content": {"parts": [
            {"text": '```json\n{"vertical": "hvac"}\n```'}]}}]}
        assert llm._first_json(payload) == {"vertical": "hvac"}

    def test_a_non_json_reply_is_discarded_rather_than_guessed_at(self):
        payload = {"candidates": [{"content": {"parts": [{"text": "probably hvac"}]}}]}
        assert llm._first_json(payload) is None

    def test_a_vertical_outside_the_allowed_list_is_discarded(self):
        """An open-ended answer would create a vertical with one member, which is a
        bucket of one and worse than no vertical at all."""
        class Fake(llm.LLM):
            @property
            def enabled(self):
                return True

            def ask(self, *a, **kw):
                return {"vertical": "artisanal_yurt_repair"}

        assert llm.classify_vertical(Fake(api_key="k"), "X", ["y"]) is None


def _ad(**kw):
    acct = kw.pop("account", None) or Account(
        id="a1", client_name="Mine", platform="meta", vertical="hvac")
    return Ad(id=kw.pop("id", "s1"), name="sub", account=acct,
              metrics=Metrics(spend=500, impressions=50_000, clicks=400, leads=8),
              created_at=NOW - timedelta(days=9), **kw)


def _ex(**kw):
    base = dict(ad_id="e1", ad_name="winner", account_id="a2", client_name="Rival",
                metric="opt_in", value=0.09, subject_value=0.02, gap=3.5, vertical="hvac")
    base.update(kw)
    return Exemplar(**base)


class TestRecommendations:
    def test_a_same_account_twin_with_different_copy_names_it(self):
        h = creative.dhash(jpeg(7))
        v = recommend.copy_variant(
            _ad(phash=h, body="Call us today", title="T", cta_type="LEARN_MORE"),
            [_ex(phash=h, body="0% interest for 12 months", title="T", cta_type="LEARN_MORE",
                 same_account=True)])
        assert v.action.value == "copy_variant"
        assert v.reason.startswith("The same creative runs in this account with better results")
        assert "the ad copy: theirs '0% interest for 12 months' vs yours 'Call us today'" in v.reason
        assert v.evidence["diffs"][0]["label"] == "the ad copy" and v.evidence["same_account"] is True
        assert not v.is_destructive

    def test_every_visible_setting_is_compared_not_only_the_copy(self):
        h = creative.dhash(jpeg(8))
        v = recommend.copy_variant(
            _ad(phash=h, body="Same", title="T", cta_type="LEARN_MORE", audience_type="open_demo",
                adset_name="AS1 Open Demo", lead_gen_form_id="111"),
            [_ex(phash=h, body="Same", title="T", cta_type="LEARN_MORE", audience_type="lla",
                 adset_name="AS2 LLA", lead_gen_form_id="999", same_account=True, ad_name="Twin A")])
        lines = v.reason.split("\n")
        assert "• the audience type: theirs 'lla' vs yours 'open_demo'" in lines
        assert "• the lead form: theirs is a different form" in lines
        assert "the ad set" not in v.reason and "AS2 LLA" not in v.reason
        assert "the ad copy" not in v.reason
        assert lines[-1] == "Referenced ad: Twin A"

    def test_nothing_visible_differs_is_said_as_targeting(self):
        h = creative.dhash(jpeg(9))
        v = recommend.copy_variant(_ad(phash=h, body="A"), [_ex(phash=h, body="A", same_account=True)])
        assert "Nothing we can see differs" in v.reason and "targeting or the timing" in v.reason

    def test_a_dynamic_creative_compares_settings_only_and_says_so(self):
        h = creative.dhash(jpeg(10))
        v = recommend.copy_variant(
            _ad(phash=h, body="A", is_dynamic=True, destination="lead_form"),
            [_ex(phash=h, body="B", destination="landing_page")])
        assert "the destination" in v.reason and "the ad copy" not in v.reason
        assert "Advantage+" in v.reason

    def test_an_unmatched_creative_produces_nothing(self):
        assert recommend.copy_variant(_ad(phash=creative.dhash(jpeg(11)), body="A"), []) is None

    def test_a_trivial_gap_is_not_worth_anyone_s_attention(self):
        h = creative.dhash(jpeg(12))
        assert recommend.copy_variant(_ad(phash=h, body="A"), [_ex(phash=h, body="B", gap=0.01)]) is None

    def test_model_dependent_suggestions_withhold_when_the_llm_is_off(self):
        h = creative.dhash(jpeg(13))
        subject = _ad(phash=h, body="A")
        assert recommend.try_concept(subject, [_ex(offer="financing")], [subject],
                                     llm=None) is None
        assert recommend.transfer_element(subject, [_ex(body="x", vertical="roofing")],
                                          llm=None) is None

    def test_no_suggestion_is_ever_destructive(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_COPY_VARIANT", True)
        h = creative.dhash(jpeg(14))
        out = recommend.suggestions_for(
            _ad(phash=h, body="A"), {}, [_ad(phash=h, body="A")], llm=None,
            twins=[_ex(phash=h, body="B", same_account=True)])
        assert out and not any(v.is_destructive for v in out)


class TestSanityBands:
    def test_they_are_off_by_default(self):
        assert config.ENABLE_SANITY_BANDS is False
        assert sanity.annotate(_ad()) == []

    def test_a_lead_form_ad_is_not_judged_on_landing_page_views(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_SANITY_BANDS", True)
        ad = Ad(id="x", name="x",
                account=Account(id="a", client_name="C", platform="meta"),
                metrics=Metrics(spend=500, impressions=100_000, clicks=1_200,
                                leads=40, clicks_all=2_600),
                created_at=NOW)
        metrics = {m["metric"] for m in sanity.annotate(ad)}
        assert "Landing page views" not in metrics
        assert "CTR (all)" in metrics

    def test_they_never_return_an_action(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_SANITY_BANDS", True)
        for mark in sanity.annotate(_ad()):
            assert mark["state"] in ("good", "watch", "bad")


class TestSanityBandsReachTheBoard:

    def _row(self, **kw):
        base = {"cpm": 52.0, "ctr": 0.012, "impressions": 100_000, "clicks": 1_200,
                "clicks_all": 2_600, "leads": 40, "destination": "lead_form"}
        base.update(kw)
        return base

    def test_off_by_default_yields_nothing(self):
        assert sanity.annotate_row(self._row()) == []

    def test_a_lead_form_row_never_gets_a_landing_page_band(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_SANITY_BANDS", True)
        marks = sanity.annotate_row(self._row(landing_page_views=1))
        assert "Landing page views" not in {m["metric"] for m in marks}
        assert {m["metric"] for m in marks} == {"CPM", "CTR (all)", "CTR (link)"}

    def test_a_landing_page_row_does(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_SANITY_BANDS", True)
        marks = {m["metric"]: m for m in sanity.annotate_row(
            self._row(destination="landing_page", landing_page_views=400))}
        assert marks["Landing page views"]["state"] == "bad"

    def test_decorate_carries_the_bands_onto_the_row(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_SANITY_BANDS", True)
        from app.web import ads_view
        row = ads_view.decorate([{"ad_id": "1", "action": "keep", **self._row()}])[0]
        assert "sanity" in row and any(m["metric"] == "CPM" for m in row["sanity"])
        # cpm 52 > 50 is bad; ctr_all 2.6% and ctr 1.2% both clear their floors
        assert [m["metric"] for m in row["sanity_bad"]] == ["CPM"]
        assert row["action"] == "keep", "a band never changes the verdict"


class TestThinkingModelReplies:

    def test_a_thought_part_before_the_answer_is_skipped(self):
        payload = {"candidates": [{"content": {"parts": [
            {"thought": True, "text": "reasoning..."},
            {"text": '{\n  "', "thoughtSignature": "EoIM"},
            {"text": '{"vertical": "hvac"}'}]}}]}
        assert llm._first_json(payload) == {"vertical": "hvac"}

    def test_a_truncated_only_reply_is_none_not_a_guess(self):
        payload = {"candidates": [{"content": {"parts": [{"text": '{\n  "'}]}}]}
        assert llm._first_json(payload) is None

    def test_the_request_turns_thinking_off_for_classification(self, monkeypatch):
        sent = {}

        class R:
            ok, status_code = True, 200

            @staticmethod
            def json():
                return {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]}

        class S:
            def post(self, url, params=None, json=None, timeout=None):
                sent.update(json)
                return R()

        c = llm.LLM(api_key="k", session=S())
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
        assert c.ask("q") == {"ok": True}
        gc = sent["generationConfig"]
        assert gc["thinkingConfig"] == {"thinkingBudget": 0}
        assert gc["maxOutputTokens"] >= 1024


class TestSpendGuardrails:
    """Dollars, not calls. The sweep runs hourly, so an unbounded run is an unbounded day."""

    class _Session:
        def __init__(self, tin=2_000, tout=300, ok=True):
            self.tin, self.tout, self.ok, self.posts = tin, tout, ok, 0

        def post(self, url, params=None, json=None, timeout=None):
            self.posts += 1
            s = self

            class R:
                ok, status_code, text = s.ok, (200 if s.ok else 500), "boom"

                @staticmethod
                def json():
                    return {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}],
                            "usageMetadata": {"promptTokenCount": s.tin,
                                              "candidatesTokenCount": s.tout,
                                              "thoughtsTokenCount": 100}}
            return R()

    def _on(self, monkeypatch, **caps):
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
        for k, v in caps.items():
            monkeypatch.setattr(config, k, v)

    def test_cost_is_billed_from_the_usage_metadata_thinking_included(self, monkeypatch):
        self._on(monkeypatch)
        c = llm.LLM(api_key="k", session=self._Session(tin=2_000, tout=300))
        c.ask("p1")
        assert c.tokens_in == 2_000 and c.tokens_out == 400
        assert c.usd == pytest.approx((2_000 * config.LLM_PRICE_IN_PER_M
                                       + 400 * config.LLM_PRICE_OUT_PER_M) / 1e6)
        assert c.summary()["usd"] > 0

    def test_the_per_run_ceiling_stops_calls_and_counts_them(self, monkeypatch):
        self._on(monkeypatch, LLM_MAX_USD_PER_RUN=0.005)   # ~2 calls' worth
        sess = self._Session(tin=2_000, tout=300)
        c = llm.LLM(api_key="k", session=sess)
        for i in range(10):
            c.ask(f"prompt {i}")
        assert sess.posts < 10, "the ceiling must actually stop calls"
        assert c.stats["capped_usd"] == 10 - sess.posts
        assert c.usd <= 0.005

    def test_the_daily_ceiling_counts_what_earlier_runs_spent(self, monkeypatch):
        self._on(monkeypatch, LLM_MAX_USD_PER_DAY=10.0)
        sess = self._Session()
        c = llm.LLM(api_key="k", session=sess, day_spent_usd=9.999)
        assert c.ask("p") is None
        assert sess.posts == 0 and c.stats["capped_usd"] == 1

    def test_an_unreadable_daily_total_refuses_rather_than_assumes_zero(self, monkeypatch):
        """A spend total we cannot see is not one we can stay under."""
        self._on(monkeypatch)
        sess = self._Session()
        c = llm.LLM(api_key="k", session=sess, day_spent_usd=None)
        assert c.ask("p") is None
        assert sess.posts == 0 and c.stats["capped_usd"] == 1

    def test_consecutive_failures_trip_the_breaker(self, monkeypatch):
        self._on(monkeypatch, LLM_MAX_CONSECUTIVE_ERRORS=3)
        sess = self._Session(ok=False)
        c = llm.LLM(api_key="k", session=sess)
        for i in range(8):
            c.ask(f"p{i}")
        assert sess.posts == 3
        assert c.stats["breaker"] == 5 and c.stats["error"] == 3

    def test_a_success_resets_the_breaker(self, monkeypatch):
        self._on(monkeypatch, LLM_MAX_CONSECUTIVE_ERRORS=2)
        sess = self._Session(ok=False)
        c = llm.LLM(api_key="k", session=sess)
        c.ask("a")
        sess.ok = True
        c.ask("b")
        assert c._consecutive_errors == 0

    def test_the_run_summary_carries_the_spend(self, monkeypatch):
        self._on(monkeypatch)
        c = llm.LLM(api_key="k", session=self._Session())
        c.ask("p")
        s = c.summary()
        assert {"usd", "tokens_in", "tokens_out", "day_usd_before"} <= set(s)
        assert s["day_usd_before"] == 0.0


class TestGoogleQuota:

    class _S:
        def __init__(self, quota_id):
            self.q = quota_id; self.posts = 0

        def post(self, url, params=None, json=None, timeout=None):
            self.posts += 1
            q = self.q

            class R:
                ok, status_code, text = False, 429, "quota"

                @staticmethod
                def json():
                    return {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                      "details": [{"violations": [{"quotaId": q, "quotaValue": "20"}]}]}}
            return R()

    def test_a_daily_quota_stops_the_run_after_one_call(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
        s = self._S("GenerateRequestsPerDayPerProjectPerModel-FreeTier")
        c = llm.LLM(api_key="k", session=s)
        for i in range(6):
            c.ask(f"p{i}")
        assert s.posts == 1, "a daily quota is not something to retry"
        assert c.stats["quota"] == 1 and c.stats["breaker"] == 5
        assert c.summary()["quota_hit"] is True

    def test_a_per_minute_quota_is_an_ordinary_failure(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
        monkeypatch.setattr(config, "LLM_MAX_CONSECUTIVE_ERRORS", 3)
        s = self._S("GenerateRequestsPerMinutePerProjectPerModel")
        c = llm.LLM(api_key="k", session=s)
        for i in range(6):
            c.ask(f"p{i}")
        assert s.posts == 3, "the breaker, not the quota rule, stops it"

    def test_a_429_is_never_billed(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
        c = llm.LLM(api_key="k", session=self._S("GenerateRequestsPerDayPerProjectPerModel-FreeTier"))
        c.ask("p")
        assert c.usd == 0.0


class _Sess:
    """A Gemini that answers `reply` with real-looking usage numbers."""

    def __init__(self, reply='{"ok": true}', ok=True):
        self.reply, self.ok, self.posts = reply, ok, 0

    def post(self, url, params=None, json=None, timeout=None):
        self.posts += 1
        s = self

        class R:
            ok, status_code, text = s.ok, (200 if s.ok else 500), "boom"

            @staticmethod
            def json():
                return {"candidates": [{"content": {"parts": [{"text": s.reply}]}}],
                        "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 40}}
        return R()


class FakeStore:
    def __init__(self):
        self.rows, self.gets = [], 0

    def get(self, h):
        self.gets += 1
        for r in reversed(self.rows):
            if r["input_hash"] == h:
                return {"response": r["response"], "created_at": "2026-09-04T00:00:00+00:00"}
        return None

    def put(self, row):
        self.rows.append(dict(row))
        return True


class TestAnswersAreRememberedForever:

    def _llm(self, monkeypatch, store, sess=None):
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
        return llm.LLM(api_key="k", session=sess or _Sess(), store=store,
                       run_id="r1", window_days=7)

    def test_the_same_question_across_two_runs_is_one_call(self, monkeypatch):
        store = FakeStore()
        s1 = _Sess(); self._llm(monkeypatch, store, s1).ask("who are you")
        s2 = _Sess(); second = self._llm(monkeypatch, store, s2)
        assert second.ask("who are you") == {"ok": True}
        assert s1.posts == 1 and s2.posts == 0
        assert second.stats["cached_db"] == 1 and len(store.rows) == 1

    def test_a_no_is_an_answer_and_is_remembered(self, monkeypatch):
        store = FakeStore()
        s1 = _Sess(reply='{"fits": false, "why": "commercial only"}')
        c1 = self._llm(monkeypatch, store, s1)
        assert llm.concept_fits_client(c1, "financing", "Acme", "hvac", ["x"]) is False
        s2 = _Sess(reply='{"fits": true}')
        c2 = self._llm(monkeypatch, store, s2)
        assert llm.concept_fits_client(c2, "financing", "Acme", "hvac", ["x"]) is False
        assert s2.posts == 0, "the stored no was reused, not re-asked"

    def test_an_error_is_never_remembered(self, monkeypatch):
        store = FakeStore()
        self._llm(monkeypatch, store, _Sess(ok=False)).ask("p")
        assert store.rows == []

    def test_a_changed_input_is_a_new_question(self, monkeypatch):
        store = FakeStore(); s = _Sess()
        c = self._llm(monkeypatch, store, s)
        c.ask("p"); c.ask("p v2")
        assert s.posts == 2 and len(store.rows) == 2

    def test_the_stored_row_carries_attribution_and_cost(self, monkeypatch):
        store = FakeStore()
        c = self._llm(monkeypatch, store)
        c.ask("p", meta={"job": "fit_check", "scope": "ad", "subject_ad_id": "a1",
                         "exemplar_ad_id": "e9", "client_key": "acme", "client": "Acme",
                         "inputs": "financing for Acme"})
        row = store.rows[0]
        assert row["job"] == "fit_check" and row["subject_ad_id"] == "a1"
        assert row["exemplar_ad_id"] == "e9" and row["client_key"] == "acme"
        assert row["run_id"] == "r1" and row["window_days"] == 7
        assert row["tokens_in"] == 500 and row["tokens_out"] == 40 and row["usd"] > 0
        assert row["response"] == {"ok": True} and row["model"] == c.model

    def test_served_records_live_and_cached_answers_alike(self, monkeypatch):
        store = FakeStore()
        c = self._llm(monkeypatch, store)
        c.ask("p", meta={"job": "vertical", "scope_key": "acme"})
        c.ask("p", meta={"job": "vertical", "scope_key": "acme"})
        assert [s["cached"] for s in c.served] == [False, True]
        assert all(s["job"] == "vertical" and s["at"] for s in c.served)

    def test_a_failed_write_is_counted_and_the_answer_still_used(self, monkeypatch):
        class Broken(FakeStore):
            def put(self, row):
                return False
        c = self._llm(monkeypatch, Broken())
        assert c.ask("p") == {"ok": True}
        assert c.stats["not_remembered"] == 1

    def test_the_model_is_part_of_the_question(self):
        a = llm.LLM(api_key="k", model="m-a")._key_for("p", [])
        b = llm.LLM(api_key="k", model="m-b")._key_for("p", [])
        assert a != b

    def test_every_job_attaches_its_kind(self, monkeypatch):
        store = FakeStore()
        c = self._llm(monkeypatch, store, _Sess(reply='{"vertical": "hvac"}'))
        llm.classify_vertical(c, "Acme Heating", ["furnace repair"], meta={"scope_key": "acme"})
        assert store.rows[-1]["job"] == "vertical" and store.rows[-1]["scope"] == "client"
        c = self._llm(monkeypatch, store, _Sess(reply='{"element": "cta", "detail": "d"}'))
        llm.transferable_element(c, "win", "roofing", "lose", "hvac", meta={"subject_ad_id": "s"})
        assert store.rows[-1]["job"] == "transfer_element" and store.rows[-1]["subject_ad_id"] == "s"


class TestFewerQuestions:

    class _LLM:
        enabled = True

        def __init__(self, fits=False):
            self.asked, self.fits, self.served = [], fits, []

        def ask(self, prompt, images=(), schema_hint="", meta=None):
            self.asked.append(meta or {})
            return {"fits": self.fits, "why": "w"}

    def test_five_financing_exemplars_are_one_question(self):
        subject = _ad(body="ours")
        exs = [_ex(ad_id=f"e{i}", offer="financing", gap=0.5 + i / 10, body=f"b{i}")
               for i in range(5)]
        l = self._LLM(fits=False)
        stats = {}
        assert recommend.try_concept(subject, exs, [subject], llm=l, stats=stats) is None
        assert len(l.asked) == 1 and l.asked[0]["offer"] == "financing"
        assert l.asked[0]["exemplar_ad_id"] == "e4", "the widest gap is the example"
        assert stats["fit_withheld"] == 1

    def test_an_offer_the_account_already_runs_is_never_asked(self):
        subject = _ad(body="ours", offer="financing")
        l = self._LLM(fits=True)
        assert recommend.try_concept(subject, [_ex(offer="financing")], [subject], llm=l) is None
        assert l.asked == []

    def test_a_yes_on_the_widest_gap_stops_there(self):
        subject = _ad(body="ours")
        exs = [_ex(ad_id="a", offer="rebate", gap=0.4), _ex(ad_id="b", offer="financing", gap=2.0)]
        l = self._LLM(fits=True)
        v = recommend.try_concept(subject, exs, [subject], llm=l)
        assert v is not None and v.evidence["offer"] == "financing"
        assert len(l.asked) == 1

    def test_the_question_carries_who_asked_about_whom(self):
        subject = _ad(body="ours")
        l = self._LLM(fits=True)
        recommend.try_concept(subject, [_ex(ad_id="e1", offer="rebate")], [subject], llm=l)
        m = l.asked[0]
        assert m["subject_ad_id"] == "s1" and m["exemplar_ad_id"] == "e1"
        assert m["exemplar_client"] == "Rival" and m["client"] == "Mine" and m["client_key"]

    def test_every_maker_runs_and_the_list_is_ranked(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_COPY_VARIANT", True)
        h = creative.dhash(jpeg(21))
        subject = _ad(phash=h, body="A")
        l = self._LLM(fits=True)
        out = recommend.suggestions_for(
            subject, {"opt_in": [_ex(phash=h, body="B", offer="financing", gap=0.5)]}, [subject], llm=l,
            twins=[_ex(phash=h, body="B", same_account=True, gap=0.3)])
        assert sorted(v.action.value for v in out) == ["copy_variant", "try_concept"]
        assert len(l.asked) == 1, "the model is still asked once per offer"
        # opt-in points at the offer: 0.5 x 1.0 beats the same-account twin's 0.3 x 0.9 x 1.25
        assert [v.action.value for v in out] == ["try_concept", "copy_variant"]
        assert out[0].evidence["rank"]["position"] == 1 and out[1].evidence["rank"]["score"] == 0.3375

    def test_copy_variant_can_be_switched_off_without_a_redeploy(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_COPY_VARIANT", False)
        h = creative.dhash(jpeg(22))
        subject = _ad(phash=h, body="A")
        stats = {}
        out = recommend.suggestions_for(
            subject, {"opt_in": [_ex(phash=h, body="B")]}, [subject], llm=None, stats=stats,
            twins=[_ex(phash=h, body="B", same_account=True)])
        assert out == [] and stats["copy_variant_off"] == 1


class TestTransferNamesTheThing:

    WIN = "Only $99/month, 0% for 24 months on a new roof. Book your free inspection today."

    class _L:
        enabled = True

        def __init__(self, out):
            self.out, self.served = out, []

        def ask(self, prompt, images=(), schema_hint="", meta=None):
            return self.out

    def _ex(self):
        return _ex(body=self.WIN, vertical="roofing", metric="opt_in")

    def test_a_verbatim_quote_reaches_the_sentence(self):
        l = self._L({"element": "pricing", "quote": "$99/month, 0% for 24 months",
                     "apply": "State a monthly figure instead of the total price."})
        v = recommend.transfer_element(_ad(body="New AC from $4,800 installed"), [self._ex()], llm=l)
        assert v is not None and v.action.value == "transfer_element"
        assert "'$99/month, 0% for 24 months'" in v.reason
        assert "State a monthly figure" in v.reason and "Borrow the structure" in v.reason
        assert "opt-in" in v.reason
        assert v.evidence["quote"] == "$99/month, 0% for 24 months"

    def test_a_quote_not_in_the_winner_is_withheld_and_counted(self):
        l = self._L({"element": "pricing", "quote": "$49/month for life", "apply": "x"})
        stats = {}
        assert recommend.transfer_element(_ad(body="ours"), [self._ex()], llm=l, stats=stats) is None
        assert stats["quote_not_verbatim"] == 1

    def test_case_whitespace_and_quote_marks_are_tolerated(self):
        l = self._L({"element": "urgency", "quote": '"BOOK  your Free inspection TODAY"', "apply": "x"})
        v = recommend.transfer_element(_ad(body="ours"), [self._ex()], llm=l)
        assert v is not None and "BOOK  your Free inspection TODAY" in v.reason

    def test_the_old_shape_without_a_quote_is_withheld(self):
        l = self._L({"element": "cta", "detail": "a stronger call to action"})
        assert recommend.transfer_element(_ad(body="ours"), [self._ex()], llm=l) is None

    def test_an_overlong_quote_is_not_a_quote(self):
        l = self._L({"element": "proof", "quote": self.WIN * 3, "apply": "x"})
        assert recommend.transfer_element(_ad(body="ours"), [self._ex()], llm=l) is None


class TestTheOfferOnTheScreen:

    class _L:
        enabled = True

        def __init__(self, fits=True):
            self.asked, self.fits, self.served = [], fits, []

        def ask(self, prompt, images=(), schema_hint="", meta=None):
            self.asked.append(meta or {})
            return {"fits": self.fits, "why": "w"}

    def test_an_account_running_the_offer_on_screen_is_not_told_to_try_it(self):
        subject = _ad(body="ours", screen_offer="rebate")
        l = self._L()
        assert recommend.try_concept(subject, [_ex(offer="rebate")], [subject], llm=l) is None
        assert l.asked == []

    def test_an_exemplar_whose_offer_is_only_on_screen_still_teaches(self):
        subject = _ad(body="ours")
        l = self._L()
        v = recommend.try_concept(subject, [_ex(offer=None, screen_offer="financing")], [subject], llm=l)
        assert v is not None and v.evidence["offer"] == "financing"
        assert v.evidence["offer_source"] == "screen"
        assert "seen on screen" not in v.reason, "a standard note that added nothing (Sam, 2026-09-10)"
        assert l.asked[0]["source"] == "screen"


class TestTheSecondFrame:

    def test_copy_variant_matches_on_the_opening_frame_when_the_middle_differs(self):
        h1, h2 = creative.dhash(jpeg(31)), creative.dhash(jpeg(32))
        hook = creative.dhash(jpeg(33))
        v = recommend.copy_variant(
            _ad(phash=h1, phash2=hook, body="A", title="T", cta_type="LEARN_MORE"),
            [_ex(phash=h2, phash2=hook, body="B", title="T", cta_type="LEARN_MORE")])
        assert v is not None and v.evidence["diffs"][0]["label"] == "the ad copy"

    def test_the_cache_hashes_the_opening_frame_without_a_second_download(self, monkeypatch):
        frames = [jpeg(41), jpeg(42), jpeg(43)]
        monkeypatch.setattr(creative, "ig_media", lambda platform, mid: {"kind": "video", "url": "u"})
        monkeypatch.setattr(creative, "_get_bytes", lambda url: b"mp4")
        monkeypatch.setattr(creative, "video_frames", lambda data, **k: frames)
        cache = creative.AssetCache()
        assert cache.phash_for_video(None, "ig1") == creative.dhash(frames[1])
        assert cache.phash_first_for_video(None, "ig1") == creative.dhash(frames[0])
        assert cache.stats["fetched"] == 1, "one download serves both hashes"

    def test_near_pairs_counts_matches_by_frame_across_creatives(self):
        same, other = creative.dhash(jpeg(51)), creative.dhash(jpeg(52))
        rows = [
            {"ad_id": "1", "creative_id": "c1", "account_id": "a", "phash": same, "phash2": None},
            {"ad_id": "2", "creative_id": "c1", "account_id": "a", "phash": same, "phash2": None},   # same creative
            {"ad_id": "3", "creative_id": "c2", "account_id": "b", "phash": same, "phash2": None},   # a different one, same look
            {"ad_id": "4", "creative_id": "c3", "account_id": "b", "phash": other, "phash2": same},  # matches nothing on either
        ]
        res = creative.near_pairs(rows)
        assert res["creatives"] == 3
        assert res["counts"] == {"phash": 1, "phash2": 0, "both": 0}
        assert res["pairs"][0]["same_account"] is False


class TestFfmpegIsFoundOrSaidToBeMissing:

    def test_the_env_override_wins(self, monkeypatch, tmp_path):
        fake = tmp_path / "ffmpeg"
        fake.write_bytes(b"x")
        monkeypatch.setenv("FFMPEG_BINARY", str(fake))
        assert creative._find_ffmpeg() == (str(fake), "FFMPEG_BINARY")

    def test_a_missing_binary_is_named_not_swallowed(self, monkeypatch, caplog):
        monkeypatch.setattr(creative, "_FFMPEG", None)
        monkeypatch.setattr(creative, "_FFMPEG_SOURCE", "no ffmpeg - test")
        monkeypatch.setattr(creative, "_warned_no_ffmpeg", False)
        ok, why = creative.available()
        assert ok is False and "no ffmpeg - test" in why
        with caplog.at_level("WARNING", logger="creative"):
            assert creative.video_frames(b"mp4bytes") == []
            assert creative.video_frames(b"mp4bytes") == []
        assert sum("no ffmpeg" in r.message for r in caplog.records) == 1, "once per process"

    def test_an_instagram_image_is_one_frame_and_still_hashed(self, monkeypatch):
        monkeypatch.setattr(creative, "ig_media", lambda platform, mid: {"kind": "image", "url": "u"})
        monkeypatch.setattr(creative, "_get_bytes", lambda url: jpeg(61))
        cache = creative.AssetCache()
        frames = cache.frames_for_video(None, "ig-img")
        assert len(frames) == 1
        assert cache.phash_for_video(None, "ig-img") == creative.dhash(jpeg(61))
        assert cache.stats["fetched"] == 1 and cache.stats["failed"] == 0

    def test_ig_media_classifies_video_image_and_the_rest(self):
        class P:
            def __init__(self, row): self.row = row
            def _get_object(self, mid, fields=""): return self.row, None
        assert creative.ig_media(P({"media_type": "VIDEO", "media_url": "v"}), "1") == {"kind": "video", "url": "v"}
        assert creative.ig_media(P({"media_type": "IMAGE", "media_url": "i"}), "1") == {"kind": "image", "url": "i"}
        assert creative.ig_media(P({"media_type": "CAROUSEL_ALBUM", "media_url": "c"}), "1") is None
        assert creative.ig_media(P({"media_type": "VIDEO"}), "1") is None, "no url is no asset"


class TestTheSentenceNamesItsMetric:

    class _L:
        enabled = True

        def __init__(self, out):
            self.out, self.served = out, []

        def ask(self, prompt, images=(), schema_hint="", meta=None):
            return self.out

    def test_try_concept_says_what_is_missing_and_which_metric(self):
        v = recommend.try_concept(_ad(body="ours"), [_ex(offer="tune_up", metric="opt_in", value=0.2216, subject_value=0.1026)],
                                  [_ad(body="ours")], llm=self._L({"fits": True}))
        assert v.reason.startswith("This account is missing an ad that runs a 'tune up' offer.")
        assert "22.16% opt-in rate against this ad's 10.26%" in v.reason

    def test_a_cost_metric_carries_its_unit(self):
        v = recommend.try_concept(_ad(body="ours"), [_ex(offer="tune_up", metric="cpm", value=23.24, subject_value=76.01)],
                                  [_ad(body="ours")], llm=self._L({"fits": True}))
        assert "$23.24 CPM against this ad's $76.01" in v.reason

    def test_copy_variant_names_the_rate(self):
        h = creative.dhash(jpeg(71))
        v = recommend.copy_variant(
            _ad(phash=h, body="Call us", title="T", cta_type="LEARN_MORE"),
            [_ex(phash=h, body="0% interest", title="T", cta_type="LEARN_MORE", metric="ctr", value=0.03, subject_value=0.01)])
        assert "3.00% click-through rate (link clicks) against this ad's 1.00%" in v.reason

    def test_the_same_creative_tip_is_on_by_default(self):
        assert config.ENABLE_COPY_VARIANT is True


class TestTwins:

    def _pop(self):
        from app.engine.models import Account
        from datetime import timedelta
        h = creative.dhash(jpeg(81))
        mine = Account(id="a1", client_name="Mine", platform="meta", vertical="hvac")
        other = Account(id="a2", client_name="Rival", platform="meta", vertical="roofing")
        def ad(i, acct, clicks, phash=h, **kw):
            return Ad(id=f"t{i}", name=f"T{i}", account=acct,
                      metrics=Metrics(spend=500, impressions=50_000, clicks=clicks, leads=8),
                      created_at=NOW - timedelta(days=9), phash=phash, body=f"b{i}", **kw)
        subject = ad(0, mine, 400)
        return subject, [subject, ad(1, mine, 800), ad(2, other, 900), ad(3, mine, 800, phash=creative.dhash(jpeg(82))),
                         ad(4, mine, 800, phash=h) , ad(5, other, 900, phash=h)]

    def test_a_same_account_twin_is_found_and_marked(self):
        from app.engine import northstar
        subject, pop = self._pop()
        twins = northstar.find_twins(subject, pop, 7)
        ids = {t.ad_id: t for t in twins}
        assert "t1" in ids and ids["t1"].same_account is True
        assert "t3" not in ids, "a different creative is not a twin"
        assert all(t.gap >= 0.15 for t in twins)

    def test_a_cross_account_twin_must_stand_in_its_own_account(self):
        from app.engine import northstar
        subject, pop = self._pop()
        twins = {t.ad_id: t for t in northstar.find_twins(subject, pop, 7)}
        # t2 and t5 are Rival's only ads at 900 clicks each, so each is at its median: kept
        assert "t2" in twins and twins["t2"].same_account is False

    def test_hold_and_watch_twins_are_not_examples(self):
        from app.engine import northstar
        from app.engine.models import Action
        subject, pop = self._pop()
        twins = {t.ad_id for t in northstar.find_twins(subject, pop, 7, verdicts={"t1": Action.WATCH})}
        assert "t1" not in twins


class TestCreativeApproach:

    def test_a_cpm_winner_leads_with_the_format_and_the_hook(self):
        v = recommend.creative_approach(
            _ad(body="Call us", creative_format="slideshow", creative_hook="brand logo"),
            [_ex(metric="cpm", value=20.0, subject_value=60.0, gap=2.0, format="talking head",
                 hook="price in the first second", concept="Tech opens a rusted unit", body="Call us")])
        assert v.action.value == "creative_approach" and not v.is_destructive
        assert v.reason.split("\n") == [
            "Rival wins on CPM with a different creative approach: $20.00 CPM against this ad's $60.00.",
            "What differs: the format and the hook.",
            "• the format: theirs 'talking head' vs yours 'slideshow'",
            "• the hook: theirs 'price in the first second' vs yours 'brand logo'",
            "Their creative: 'Tech opens a rusted unit'.",
            "Referenced ad: winner (Rival)",
        ], "one part per line (Sam, 2026-09-07), the referenced ad last"
        assert [d["label"] for d in v.evidence["diffs"]][:2] == ["the format", "the hook"]

    def test_a_ctr_winner_leads_with_the_hook_and_the_copy(self):
        v = recommend.creative_approach(
            _ad(body="Call us today", title="T", cta_type="LEARN_MORE", creative_format="talking head", creative_hook="brand logo"),
            [_ex(metric="ctr", value=0.03, subject_value=0.01, gap=2.0, format="slideshow",
                 hook="a question", body="Is your AC ready for July?", title="T", cta_type="GET_QUOTE")])
        labels = [d["label"] for d in v.evidence["diffs"]]
        assert labels == ["the hook", "the ad copy", "the call-to-action button", "the format"]
        assert "wins on click-through" in v.reason

    def test_an_opt_in_winner_is_the_offer_s_job_not_this_one(self):
        assert recommend.creative_approach(
            _ad(body="A", creative_hook="x"), [_ex(metric="opt_in", hook="y", body="B")]) is None

    def test_the_same_approach_everywhere_visible_is_nothing_and_counted(self):
        stats = {}
        assert recommend.creative_approach(
            _ad(body="Same", creative_format="f", creative_hook="h"),
            [_ex(metric="cpm", value=20.0, subject_value=60.0, gap=2.0, format="f", hook="h", body="Same")],
            stats=stats) is None
        assert stats["approach_same"] == 1

    def test_an_undescribed_winner_with_matching_copy_is_skipped_and_counted(self):
        stats = {}
        assert recommend.creative_approach(
            _ad(body="Same"), [_ex(metric="ctr", value=0.03, subject_value=0.01, gap=2.0, body="Same")],
            stats=stats) is None
        assert stats["approach_undescribed"] == 1

    def test_an_undescribed_winner_with_different_copy_still_fires_on_the_copy(self):
        v = recommend.creative_approach(
            _ad(body="Call us"), [_ex(metric="ctr", value=0.03, subject_value=0.01, gap=2.0, body="Is your AC ready?")])
        assert v is not None and [d["label"] for d in v.evidence["diffs"]] == ["the ad copy"]

    def test_dynamic_creative_compares_the_creative_only(self):
        v = recommend.creative_approach(
            _ad(body="A", is_dynamic=True, creative_hook="brand"),
            [_ex(metric="cpm", value=20.0, subject_value=60.0, gap=2.0, hook="price", body="B")])
        assert [d["label"] for d in v.evidence["diffs"]] == ["the hook"] and "Advantage+" in v.reason

    def test_it_runs_after_the_concept_tip_and_before_the_other_trade(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_COPY_VARIANT", True)
        monkeypatch.setattr(config, "ENABLE_CREATIVE_APPROACH", True)
        subject = _ad(body="A", creative_hook="brand")
        exs = {"cpm": [_ex(metric="cpm", value=20.0, subject_value=60.0, gap=2.0, hook="price", body="A", offer="financing")]}
        # the model is off, so the concept tip withholds and this one is next
        out = recommend.suggestions_for(subject, exs, [subject], transfer_exemplars=[_ex(body="x", vertical="roofing")], llm=None)
        assert [v.action.value for v in out] == ["creative_approach"]

    def test_it_can_be_switched_off_without_a_redeploy(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_APPROACH", False)
        stats = {}
        subject = _ad(body="A", creative_hook="brand")
        exs = {"cpm": [_ex(metric="cpm", value=20.0, subject_value=60.0, gap=2.0, hook="price", body="A")]}
        out = recommend.suggestions_for(subject, exs, [subject], llm=None, stats=stats)
        assert out == [] and stats["creative_approach_off"] == 1


class TestRankedTips:

    def _v(self, action, metric, gap, same_account=False):
        from app.engine.models import Action, Verdict
        return Verdict(Action(action), "r", evidence={"metric": metric, "gap": gap,
                                                      "same_account": same_account, "source_ad_id": "x"})

    def test_a_bigger_same_creative_gap_outranks_the_offer(self):
        out = recommend.rank_tips(_ad(), [self._v("try_concept", "ctr", 0.4),
                                          self._v("copy_variant", "ctr", 0.9, same_account=True)])
        assert [v.action.value for v in out] == ["copy_variant", "try_concept"]
        assert out[0].evidence["rank"] == {"score": 1.125, "gap": 0.9, "lever": 1.0, "locality": 1.25, "position": 1}

    def test_the_reverse_gap_ranks_the_offer_first(self):
        out = recommend.rank_tips(_ad(), [self._v("try_concept", "ctr", 0.9),
                                          self._v("copy_variant", "ctr", 0.4, same_account=True)])
        assert [v.action.value for v in out] == ["try_concept", "copy_variant"]

    def test_cpm_and_ctr_point_at_the_creative_and_opt_in_at_the_offer(self):
        eq = lambda m: [v.action.value for v in recommend.rank_tips(
            _ad(), [self._v("try_concept", m, 0.5), self._v("creative_approach", m, 0.5)])]
        assert eq("cpm") == ["creative_approach", "try_concept"]
        assert eq("ctr") == ["creative_approach", "try_concept"]
        assert eq("opt_in") == ["try_concept", "creative_approach"]

    def test_a_different_trade_ranks_below_a_like_for_like_tip_at_equal_gap(self):
        out = recommend.rank_tips(_ad(), [self._v("transfer_element", "opt_in", 0.8),
                                          self._v("try_concept", "opt_in", 0.5)])
        assert [v.action.value for v in out] == ["try_concept", "transfer_element"]
        assert out[1].evidence["rank"]["lever"] == 0.6

    def test_the_same_account_counts_for_more_than_another_account(self):
        out = recommend.rank_tips(_ad(), [self._v("copy_variant", "ctr", 0.5, same_account=False),
                                          self._v("creative_approach", "ctr", 0.45),
                                          self._v("copy_variant", "ctr", 0.42, same_account=True)])
        assert [round(v.evidence["rank"]["score"], 3) for v in out] == [0.525, 0.5, 0.45]

    def test_no_more_than_three_and_ties_follow_the_kind_order(self, monkeypatch):
        monkeypatch.setattr(config, "MAX_TIPS_PER_AD", 3)
        tips = [self._v(k, "opt_in", 0.0) for k in ("transfer_element", "creative_approach", "try_concept", "copy_variant")]
        out = recommend.rank_tips(_ad(), tips)
        assert [v.action.value for v in out] == ["copy_variant", "try_concept", "creative_approach"]

    def test_a_gap_is_computed_from_the_values_when_not_stored(self):
        from app.engine.models import Action, Verdict
        v = Verdict(Action.TRY_CONCEPT, "r", evidence={"metric": "cpm", "their_value": 20.0, "our_value": 60.0})
        out = recommend.rank_tips(_ad(), [v])
        assert out[0].evidence["rank"]["gap"] == round(2 / 3, 4)

    def test_a_subject_at_zero_ranks_high_but_finite(self):
        from app.engine.models import Action, Verdict
        v = Verdict(Action.TRY_CONCEPT, "r", evidence={"metric": "opt_in", "their_value": 0.2, "our_value": 0.0, "gap": float("inf")})
        out = recommend.rank_tips(_ad(), [v])
        rk = out[0].evidence["rank"]
        assert rk["gap"] == 10.0 and rk["score"] == 10.0 and out[0].evidence["gap"] == 10.0
        import json
        json.dumps(out[0].evidence, allow_nan=False)


class TestTheReferencedAd:

    def test_the_offer_tip_names_the_referenced_ad(self):
        class L:
            enabled = True
            def ask(self, *a, **kw): return {"fits": True, "why": "w"}
        subject = _ad(body="ours")
        v = recommend.try_concept(subject, [_ex(ad_name="Fall Tune-Up $49", offer="tune_up")], [subject], llm=L())
        assert v.reason.split("\n")[-1] == "Referenced ad: Fall Tune-Up $49 (Rival)"

    def test_the_transfer_tip_stores_both_figures_and_the_campaign(self):
        class L:
            enabled = True
            def ask(self, *a, **kw):
                return {"element": "pricing", "quote": "$99/month", "apply": "State a monthly figure."}
        subject = _ad(body="ours")
        v = recommend.transfer_element(subject, [_ex(body="Only $99/month, 0% for 24 months", vertical="roofing",
                                                     metric="opt_in", value=0.09, subject_value=0.02, gap=3.5, campaign_name="Roof Q3")], llm=L())
        assert v.evidence["their_value"] == 0.09 and v.evidence["our_value"] == 0.02 and v.evidence["gap"] == 3.5
        assert v.evidence["source_campaign"] == "Roof Q3"

class TestTheDescriptionHearsTheAd:

    class _Fake(llm.LLM):
        def __init__(self):
            super().__init__(api_key="k")
            self.calls = []

        def ask(self, prompt, images=(), schema_hint="", meta=None, **kw):
            self.calls.append({"prompt": prompt, "images": list(images), "hint": schema_hint, "meta": meta, **kw})
            return {"hook": "h", "main_content": "m", "offer": "$39.99 a month", "format": "b_roll",
                    "concept": "c", "transcript": "Only $39.99 a month."}

    def test_eight_frames_and_the_sound_go_in_one_question_asking_for_every_field(self):
        c = self._Fake()
        out = llm.describe_creative(c, [b"f"] * 8, "AC_Vid", "Call us", audio=b"aac")
        assert out["main_content"] == "m" and out["transcript"].startswith("Only")
        call = c.calls[0]
        p = call["prompt"]
        assert p.startswith("These are 8 frames sampled in order") and "followed by its soundtrack" in p
        assert "Treat the pictures and the sound as ONE creative" in p
        for key in ("hook", "main_content", "offer", "format", "concept", "transcript"):
            assert key in p
        assert "spoken_offer" not in p and "on_screen_offer" not in p, "one offer, shown or spoken"
        assert call["audio"] == b"aac" and len(call["images"]) == 8
        assert call["meta"]["job"] == "describe" and "+ audio" in call["meta"]["inputs"]

    def test_without_a_soundtrack_the_frames_go_alone(self):
        c = self._Fake()
        llm.describe_creative(c, [b"f"] * 3, "x", "y")
        p = c.calls[0]["prompt"]
        assert "audio" not in c.calls[0] and "soundtrack. Treat" not in p
        assert p.startswith("These are 3 frames sampled in order")

    def test_an_image_is_described_as_its_single_frame(self):
        c = self._Fake()
        llm.describe_creative(c, [b"one"], "img", "")
        assert c.calls[0]["prompt"].startswith("This is the single frame of one image advertisement")


class TestSoundInTheRequestAndAnExplicitKey:
    def _session(self, sent):
        class R:
            ok, status_code = True, 200

            @staticmethod
            def json():
                return {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]}

        class S:
            def post(self, url, params=None, json=None, timeout=None):
                sent.update(json)
                return R()
        return S()

    def test_the_sound_is_part_of_the_question_and_of_the_request(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
        sent = {}
        c = llm.LLM(api_key="k", session=self._session(sent))
        assert c._key_for("p", [b"i"]) != c._key_for("p", [b"i"], audio=b"a"), "a different soundtrack is a different question"
        assert c._key_for("p", [b"i"], audio=b"a") == c._key_for("p", [b"i"], audio=b"a")
        assert c.ask("q", images=[b"i"], audio=b"aac-bytes") == {"ok": True}
        parts = sent["contents"][0]["parts"]
        assert parts[0] == {"text": "q"}
        assert parts[1]["inline_data"]["mime_type"] == "image/jpeg"
        assert parts[2]["inline_data"]["mime_type"] == "audio/aac"

    def test_an_explicit_key_replaces_the_input_hash_and_can_be_looked_up_without_asking(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)
        sent = {}
        c = llm.LLM(api_key="k", session=self._session(sent))
        assert c.cached("pair-1") is None and c.stats["cached"] == 0, "a miss is not a hit"
        assert c.ask("q with frames", images=[b"i"], cache_key="pair-1") == {"ok": True}
        assert c.calls == 1
        assert c.cached("pair-1") == {"ok": True} and c.stats["cached"] == 1
        assert c.ask("a DIFFERENT prompt, same pair", images=[b"other"], cache_key="pair-1") == {"ok": True}
        assert c.calls == 1, "the key, not the pixels, is the question"

    def test_cached_reads_the_store_and_serves_the_answer_with_its_attribution(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LLM_ANALYSIS", True)

        class Store:
            def get(self, k):
                return {"response": {"element": "hook"}, "created_at": "2026-09-09T10:00:00+00:00"} if k == "pair-2" else None

            def put(self, row):
                return True
        c = llm.LLM(api_key="k", store=Store())
        assert c.cached("pair-2", meta={"job": "likely_because"}) == {"element": "hook"}
        assert c.stats["cached_db"] == 1 and c.served[-1]["cached"] is True and c.served[-1]["job"] == "likely_because"


class TestAttributeDifference:
    class _Fake(llm.LLM):
        def __init__(self):
            super().__init__(api_key="k")
            self.calls = []

        def ask(self, prompt, images=(), schema_hint="", meta=None, **kw):
            self.calls.append({"prompt": prompt, "images": list(images), "hint": schema_hint, "meta": meta, **kw})
            return {"element": "hook", "likely_because": "Likely because x", "evidence": "y"}

    def test_both_creatives_frames_and_words_go_in_without_any_figure(self):
        c = self._Fake()
        win = {"frames": [b"a1", b"a2"], "transcript": "Only $39.99", "body": "Call", "title": "Sale", "cta": "get quote"}
        sub = {"frames": [b"b1", b"b2", b"b3"], "transcript": None, "body": "We do AC", "title": None, "cta": "learn more"}
        out = llm.attribute_difference(c, win, sub, "click-through rate", cache_key="pair-9", meta={"subject_ad_id": "s"})
        assert out["element"] == "hook"
        call = c.calls[0]
        p = call["prompt"]
        assert "Ad A is winning on click-through rate" in p and "first 2 frames are Ad A" in p and "next 3 frames are Ad B" in p
        assert "spoken: Only $39.99 | copy: Call | headline: Sale | button: get quote" in p
        assert "spoken: (none) | copy: We do AC | headline: (none) | button: learn more" in p
        assert "say nothing about the figures" in p and "0.0" not in p
        assert call["images"] == [b"a1", b"a2", b"b1", b"b2", b"b3"] and call["cache_key"] == "pair-9"
        assert "likely_because" in call["hint"] and call["meta"]["job"] == "likely_because"

    def test_a_side_without_frames_is_no_question(self):
        c = self._Fake()
        assert llm.attribute_difference(c, {"frames": []}, {"frames": [b"x"]}, "CPM", cache_key="k") is None
        assert c.calls == []


class TestSixFieldsAndTheButton:

    def test_the_main_content_sits_after_the_hook_on_click_through(self):
        v = recommend.creative_approach(
            _ad(body="Same", creative_hook="logo", creative_main="a list of services"),
            [_ex(metric="ctr", value=0.03, subject_value=0.01, gap=2.0, hook="price first",
                 main_content="a tech walks the yard naming the rebates", body="Same")])
        assert [d["label"] for d in v.evidence["diffs"]] == ["the hook", "the main content"]
        assert "• the main content: theirs 'a tech walks the yard naming the rebates' vs yours 'a list of services'" in v.reason

    def test_the_main_content_sits_third_on_cpm(self):
        v = recommend.creative_approach(
            _ad(creative_format="b_roll", creative_hook="logo", creative_main="services"),
            [_ex(metric="cpm", value=20.0, subject_value=60.0, gap=2.0, format="talking_head", hook="price",
                 main_content="walks the yard")])
        assert [d["label"] for d in v.evidence["diffs"]] == ["the format", "the hook", "the main content"]

    def test_the_button_is_compared_on_advantage_plus_creative(self):
        v = recommend.creative_approach(
            _ad(body="A", title="T", is_dynamic=True, cta_type="LEARN_MORE", creative_hook="logo"),
            [_ex(metric="ctr", value=0.03, subject_value=0.01, gap=2.0, hook="price", body="B", title="U", cta_type="GET_QUOTE")])
        labels = [d["label"] for d in v.evidence["diffs"]]
        assert labels == ["the hook", "the call-to-action button"], "copy and headline skipped, the button kept"
        assert "The copy and headline vary automatically (Advantage+), so they were not compared." in v.reason

    def test_a_rotating_button_is_left_out(self):
        v = recommend.creative_approach(
            _ad(is_dynamic=True, cta_type="LEARN_MORE", creative_hook="logo"),
            [_ex(metric="ctr", value=0.03, subject_value=0.01, gap=2.0, hook="price", cta_type="GET_QUOTE", cta_dynamic=True)])
        assert [d["label"] for d in v.evidence["diffs"]] == ["the hook"]

    def test_the_same_creative_twin_compares_the_button_when_the_copy_rotates(self):
        h = creative.dhash(jpeg(12))
        v = recommend.copy_variant(
            _ad(phash=h, body="A", is_dynamic=True, cta_type="LEARN_MORE", destination="lead_form"),
            [_ex(phash=h, body="B", cta_type="GET_QUOTE", destination="lead_form")])
        assert "the call-to-action button" in v.reason and "the ad copy" not in v.reason
        assert "so only the button and the settings were compared" in v.reason

    def test_the_other_trade_reads_the_winner_s_spoken_words_and_may_quote_them(self):
        words = recommend._ad_words("Body copy", "Head", "GET_QUOTE", "Zero down for twelve months")
        assert words.split(chr(10)) == ["Body copy", "Headline: Head", "Button: get quote",
                                        "Spoken in the video: Zero down for twelve months"]
        assert recommend._ad_words(None, None, None, None) == ""

        class Fake:
            enabled = True

            def __init__(self):
                self.prompts = []

            def ask(self, prompt, images=(), schema_hint="", meta=None, **kw):
                self.prompts.append(prompt)
                return {"element": "pricing", "quote": "Zero down for twelve months", "apply": "Say the terms."}
        f = Fake()
        v = recommend.transfer_element(
            _ad(body="We fix AC"),
            [_ex(metric="opt_in", value=0.2, subject_value=0.05, gap=3.0, body="Roofs done right", vertical="roofing",
                 transcript="Zero down for twelve months")], llm=f)
        assert v is not None and "Their words: 'Zero down for twelve months'" in v.reason
        assert "Spoken in the video: Zero down for twelve months" in f.prompts[0]


class TestEightFramesForTheModelFullFramesForTheHash:
    def test_the_points_keep_both_fingerprint_anchors_where_the_cache_reads_them(self):
        pts = config.VIDEO_FRAME_POINTS
        assert len(pts) == 8 and pts[0] == 0.05, "the opening fingerprint reads frames[0]"
        assert pts[len(pts) // 2] == 0.5, "the middle fingerprint reads frames[len // 2]"
        assert list(pts) == sorted(pts)

    def test_model_frames_are_downscaled_and_the_hashes_still_read_the_full_frame(self, monkeypatch):
        full = [jpeg(71, (1080, 1920)), jpeg(72, (1080, 1920)), jpeg(73, (1080, 1920))]
        monkeypatch.setattr(creative, "ig_media", lambda platform, mid: {"kind": "video", "url": "u"})
        monkeypatch.setattr(creative, "_get_bytes", lambda url: b"mp4")
        monkeypatch.setattr(creative, "video_frames", lambda data, **k: full)
        monkeypatch.setattr(creative, "audio_track", lambda data: b"aac")
        monkeypatch.setattr(config, "ENABLE_AUDIO_TRANSCRIPT", True)
        cache = creative.AssetCache()
        frames = cache.frames_for_video(None, "ig1")
        assert len(frames) == 3
        for f in frames:
            assert max(Image.open(_io.BytesIO(f)).size) <= config.MODEL_FRAME_PX
        assert cache.phash_for_video(None, "ig1") == creative.dhash(full[1])
        assert cache.phash_first_for_video(None, "ig1") == creative.dhash(full[0])
        assert cache.audio_for_video(None, "ig1") == b"aac"
        assert cache.stats["fetched"] == 1 and cache.stats["audio"] == 1, "one download for all of it"

    def test_audio_is_not_extracted_when_switched_off(self, monkeypatch):
        monkeypatch.setattr(creative, "ig_media", lambda platform, mid: {"kind": "video", "url": "u"})
        monkeypatch.setattr(creative, "_get_bytes", lambda url: b"mp4")
        monkeypatch.setattr(creative, "video_frames", lambda data, **k: [jpeg(74), jpeg(75), jpeg(76)])

        def boom(data):
            raise AssertionError("audio_track must not run when the flag is off")
        monkeypatch.setattr(creative, "audio_track", boom)
        monkeypatch.setattr(config, "ENABLE_AUDIO_TRANSCRIPT", False)
        cache = creative.AssetCache()
        assert len(cache.frames_for_video(None, "ig2")) == 3 and cache.audio_for_video(None, "ig2") is None

    def test_model_frame_shrinks_a_large_frame_and_leaves_a_small_one_alone(self):
        big = jpeg(77, (1080, 1920))
        small = jpeg(78, (300, 300))
        out = creative.model_frame(big)
        assert len(out) < len(big) and max(Image.open(_io.BytesIO(out)).size) == config.MODEL_FRAME_PX
        assert creative.model_frame(small) == small and creative.model_frame(None) is None

    def test_no_sound_is_none_with_a_reason_never_garbage(self, caplog):
        assert creative.audio_track(b"") is None
        if creative._FFMPEG:
            with caplog.at_level("INFO", logger="creative"):
                assert creative.audio_track(b"this is not a video") is None
            assert any("audio" in r.message for r in caplog.records)

class TestTheOfferInItsOwnWords:

    BODY = ("\U0001f389 FREE CPS HVAC TUNE-UP \U0001f389 ($900 VALUE SERVICE)\n\nKeep your HVAC system efficient and reliable "
            "with our professional tune-up service!\n\n\u2705 Full System Inspection \u2705 Coil & Blower Cleaning \u2705 Freon & Airflow Check\n"
            "Book now. Limited slots.")

    def test_the_copy_lines_that_carry_the_offer_are_picked_verbatim(self):
        d = recommend.offer_lines("tune_up", self.BODY, "FREE CPS HVAC TUNE-UP \u2014 $900 VALUE!", "FREE CPS HVAC TUNE-UP ($900 VALUE SERVICE)")
        assert d["offer_text"] == "FREE CPS HVAC TUNE-UP ($900 VALUE SERVICE)"
        assert d["offer_headline"] == "FREE CPS HVAC TUNE-UP \u2014 $900 VALUE!"
        assert d["offer_copy"][0] == "\U0001f389 FREE CPS HVAC TUNE-UP \U0001f389 ($900 VALUE SERVICE)", "verbatim, emoji and all"
        assert "Keep your HVAC system efficient and reliable with our professional tune-up service!" in d["offer_copy"]
        assert not any("Book now" in c for c in d["offer_copy"]), "a line without the offer is not the offer"
        assert len(d["offer_copy"]) <= 3

    def test_a_headline_without_offer_language_is_left_out_and_bare_copy_falls_back_to_its_first_line(self):
        d = recommend.offer_lines("financing", "We are the best in town. Call us.", "Trusted since 1990", None)
        assert d["offer_headline"] is None and d["offer_text"] is None
        assert d["offer_copy"] == ["We are the best in town. Call us."]
        assert recommend.offer_lines("rebate", None, None, None) == {"offer_text": None, "offer_headline": None, "offer_copy": []}

    def test_the_tip_carries_the_words_and_says_them(self):
        class L:
            enabled = True

            def ask(self, prompt, images=(), schema_hint="", meta=None, **kw):
                return {"fits": True, "why": "w"}
        v = recommend.try_concept(
            _ad(body="We fix AC"),
            [_ex(offer="rebate", gap=2.0, body="Get rebates up to $2,600 on a new system. Family owned.",
                 title="Rebates up to $2,600", offer_text="REBATES UP TO $2,600")], [_ad(body="We fix AC")], llm=L())
        ev = v.evidence
        assert ev["offer"] == "rebate" and ev["offer_text"] == "REBATES UP TO $2,600"
        assert ev["offer_headline"] == "Rebates up to $2,600" and ev["offer_copy"] == ["Get rebates up to $2,600 on a new system."]
        lines = v.reason.split("\n")
        assert lines[2] == "Their offer: 'REBATES UP TO $2,600'" and lines[-2] == "Worth testing one." and lines[-1].startswith("Referenced ad")


class TestSameIndustryMeansTheSameIndustry:

    def test_the_rule(self):
        assert recommend._same_industry(_ad(), _ex(vertical="hvac")) is True
        assert recommend._same_industry(_ad(), _ex(vertical="HVAC ")) is True, "case and spacing are not industries"
        assert recommend._same_industry(_ad(), _ex(vertical="flooring")) is False
        assert recommend._same_industry(_ad(), _ex(vertical=None)) is False, "an unknown industry cannot support the claim"
        no_vertical = _ad(account=Account(id="a1", client_name="Mine", platform="meta", vertical=None))
        assert recommend._same_industry(no_vertical, _ex(vertical="flooring")) is True, "no claim is made, so nothing is filtered"

    def test_the_creative_tip_refuses_another_trade_and_counts_it(self):
        stats = {}
        v = recommend.creative_approach(
            _ad(body="Call us", creative_hook="brand"),
            [_ex(metric="ctr", value=0.03, subject_value=0.01, gap=2.0, hook="price", body="Other", vertical="flooring"),
             _ex(ad_id="e2", metric="ctr", value=0.025, subject_value=0.01, gap=1.5, hook="the price", body="Other", vertical="hvac")],
            stats=stats)
        assert stats["other_industry"] == 1
        assert v is not None and v.evidence["source_ad_id"] == "e2" and v.evidence["source_vertical"] == "hvac"

    def test_the_offer_tip_refuses_another_trade_and_counts_it(self, monkeypatch):
        import app.llm as llm_mod
        monkeypatch.setattr(llm_mod, "concept_fits_client", lambda *a, **k: True)

        class L:
            enabled = True
        subject = _ad(body="Call us")
        stats = {}
        assert recommend.try_concept(subject, [_ex(offer="financing", vertical="flooring")], [subject], llm=L(), stats=stats) is None
        assert stats["other_industry"] == 1
        v = recommend.try_concept(subject, [_ex(offer="financing", vertical="hvac")], [subject], llm=L(), stats={})
        assert v is not None and v.evidence["source_vertical"] == "hvac"
