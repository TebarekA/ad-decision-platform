from __future__ import annotations

import pytest

from app import config, postpass


def _row(ad_id, **kw):
    base = {"ad_id": ad_id, "account_id": "acct1", "client_key": "c1", "client": "Client One",
            "impressions": 10_000, "spend": 300.0, "clicks": 120, "leads": 4,
            "instagram_media_id": None, "image_hash": None, "vertical": "hvac", "body": "copy"}
    base.update(kw)
    return base


class FakeCache:
    def __init__(self):
        self.calls = []

    def phash_for_video(self, platform, media_id):
        self.calls.append(("video", media_id)); return "abcd" * 4

    def phash_for_image(self, platform, account_id, image_hash):
        self.calls.append(("image", image_hash)); return "beef" * 4

    def phash_first_for_video(self, platform, media_id):
        self.calls.append(("video_first", media_id)); return "f00d" * 4

    def frames_for_video(self, platform, media_id):
        self.calls.append(("frames", media_id)); return [b"f1", b"f2", b"f3"]

    def audio_for_video(self, platform, media_id):
        self.calls.append(("audio", media_id)); return b"aac-bytes"

    def summary(self):
        return {"calls": len(self.calls)}


class FakeLLM:
    enabled = True
    model = "fake-model"

    def __init__(self, vertical="roofing", desc=None, likely=None):
        self.asked = []
        self.kw = []                 # what each ask carried beside the prompt
        self._cached = {}            # explicit-key answers, as the store would hold them
        self._v, self._d = vertical, desc or {"hook": "roof close-up", "format": "b_roll",
                                              "concept": "storm damage urgency",
                                              "on_screen_offer": "free inspection"}
        self._likely = likely or {"element": "hook",
                                  "likely_because": "Likely because the price is said in the first second",
                                  "evidence": "only $39.99 a month"}
        self.served = []

    def cached(self, key, meta=None):
        return self._cached.get(key)

    def ask(self, prompt, images=(), schema_hint="", meta=None, audio=None, cache_key=None):
        self.asked.append(prompt[:40])
        self.kw.append({"audio": audio, "cache_key": cache_key, "images": len(images)})
        if "trade of this advertiser" in prompt:
            out = {"vertical": self._v}
        elif "Likely because" in prompt:
            out = self._likely
        elif "frame" in prompt and "sampled" in prompt:
            out = self._d
        else:
            out = None
        if out is not None:
            self.served.append({**(meta or {}), "response": out, "cached": False,
                                "at": "2026-09-04T10:00:00+00:00"})
        return out

    def summary(self):
        return {"calls": len(self.asked)}


class TestCreativeKey:
    def test_video_keys_on_instagram_media_and_image_on_hash_per_account(self):
        assert postpass.creative_key(_row("1", instagram_media_id="ig9")) == "ig:ig9"
        assert postpass.creative_key(_row("1", image_hash="h1")) == "img:acct1:h1"
        assert postpass.creative_key(_row("1")) is None


class TestPhashSeedsBeforeFetching:
    def test_a_creative_the_last_sweep_hashed_is_not_fetched_again(self, monkeypatch):
        """The stored row is the cache. Without this, 871 assets re-download hourly."""
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        cache = FakeCache()
        rows = [_row("1", instagram_media_id="ig9"), _row("2", instagram_media_id="ig9")]
        prior = {"old": {"instagram_media_id": "ig9", "phash": "cafe" * 4}}
        st = postpass.step_phash(rows, prior, platform=None, cache=cache)
        assert cache.calls == [], "seeded from prior - no fetch"
        assert st["seeded"] == 1 and st["fetched"] == 0
        assert all(r["phash"] == "cafe" * 4 for r in rows)

    def test_a_new_creative_is_fetched_once_for_every_ad_that_shares_it(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        cache = FakeCache()
        rows = [_row("1", instagram_media_id="ig9"), _row("2", instagram_media_id="ig9"),
                _row("3", image_hash="h1")]
        st = postpass.step_phash(rows, {}, platform=None, cache=cache)
        fetches = [c for c in cache.calls if c[0] in ("video", "image")]
        assert fetches == [("video", "ig9"), ("image", "h1")], "one fetch per creative, not per ad"
        assert st["fetched"] == 2 and rows[0]["phash"] == rows[1]["phash"]
        assert rows[0]["phash2"] == "f00d" * 4, "the opening frame too, from the same frames"
        assert rows[2]["phash2"] is None, "an image has one frame"

    def test_off_means_off(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", False)
        st = postpass.step_phash([_row("1", instagram_media_id="ig9")], {}, None, FakeCache())
        assert "skipped" in st


class TestVerticalResidue:
    def test_only_unclassified_clients_are_asked_and_the_source_is_recorded(self):
        llm = FakeLLM(vertical="roofing")
        rows = [_row("1", vertical=None, client_key="c2", client="Mystery Co"),
                _row("2", vertical="hvac")]
        st = postpass.step_vertical(rows, {}, llm)
        assert st["asked"] == 1 and st["resolved"] == 1
        assert rows[0]["vertical"] == "roofing" and rows[0]["vertical_source"] == "llm"
        assert rows[1]["vertical"] == "hvac" and "vertical_source" not in rows[1]

    def test_a_client_the_model_placed_last_sweep_is_not_asked_again(self):
        llm = FakeLLM()
        rows = [_row("1", vertical=None, client_key="c2", client="Mystery Co")]
        prior = {"old": {"client_key": "c2", "vertical_llm": "windows"}}
        st = postpass.step_vertical(rows, prior, llm)
        assert llm.asked == [] and st["seeded"] == 1
        assert rows[0]["vertical"] == "windows"

    def test_no_llm_means_the_step_reports_itself_skipped(self):
        st = postpass.step_vertical([_row("1", vertical=None)], {}, llm=None)
        assert "skipped" in st


class TestDescribe:
    def test_a_video_is_described_once_and_written_to_every_ad_sharing_it(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        llm, cache = FakeLLM(), FakeCache()
        rows = [_row("1", instagram_media_id="ig9"), _row("2", instagram_media_id="ig9")]
        st = postpass.step_describe(rows, {}, None, cache, llm)
        assert st["described"] == 1
        assert rows[0]["creative_concept"] == "storm damage urgency" == rows[1]["creative_concept"]
        assert rows[0]["creative_format"] == "b_roll"

    def test_a_described_creative_is_seeded_not_re_described(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        llm, cache = FakeLLM(), FakeCache()
        rows = [_row("1", instagram_media_id="ig9")]
        prior = {"old": {"instagram_media_id": "ig9", "creative_concept": "old idea",
                         "creative_hook": "h", "creative_format": "talking_head",
                         "creative_offer": None, "creative_desc_v": config.DESCRIBE_VERSION}}
        st = postpass.step_describe(rows, prior, None, cache, llm)
        assert llm.asked == [] and st["seeded"] == 1
        assert rows[0]["creative_concept"] == "old idea"


class TestRunIsolatesFailures:
    def test_one_broken_step_does_not_take_the_others_down(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", False)
        monkeypatch.setattr(postpass, "step_vertical", lambda *a, **k: 1 / 0)
        out = postpass.run([_row("1", instagram_media_id="ig9")], {}, 7,
                           platform=None, llm=FakeLLM(), cache=FakeCache())
        assert out["vertical"] == {"failed": True}
        assert out["phash"]["fetched"] == 1, "the step before it still ran"
        assert "skipped" in out["suggest"], "the step after it still ran"


class TestTheLeaseIsKeptAliveThroughThePostPass:

    def test_every_step_renews_before_it_starts(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", False)
        beats = []
        out = postpass.run([_row("1", instagram_media_id="ig9")], {}, 7,
                           platform=None, llm=FakeLLM(), cache=FakeCache(),
                           heartbeat=lambda: beats.append(1) or True)
        assert len(beats) >= 4, "one renewal per step at minimum"
        assert "stopped" not in out

    def test_a_lost_lease_stops_the_pass_and_says_so(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        calls = {"n": 0}

        def dying():
            calls["n"] += 1
            return calls["n"] < 3          # step start + its first item, then gone

        cache = FakeCache()
        out = postpass.run([_row("1", instagram_media_id="ig9")], {}, 7,
                           platform=None, llm=FakeLLM(), cache=cache, heartbeat=dying)
        assert out["stopped"].startswith("lease lost")
        assert "vertical" not in out, "steps after the loss must not run"
        assert out["phash"]["fetched"] == 1, "the step before the loss did run"

    def test_a_long_fetch_loop_renews_every_few_creatives(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        rows = [_row(str(i), instagram_media_id=f"ig{i}") for i in range(25)]
        beats = []
        postpass.step_phash(rows, {}, None, FakeCache(),
                            heartbeat=lambda: beats.append(1) or True)
        assert len(beats) >= 3, "25 creatives at one renewal per 10 is at least 3"

    def test_no_heartbeat_means_the_old_behaviour(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        st = postpass.step_phash([_row("1", instagram_media_id="ig9")], {}, None, FakeCache())
        assert st["fetched"] == 1 and "stopped" not in st


class TestLatestPerAd:

    def test_answers_land_under_every_ad_they_apply_to(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", False)
        llm = FakeLLM(vertical="roofing")
        rows = [_row("1", instagram_media_id="ig9", vertical=None, client_key="c2", client="Mystery"),
                _row("2", instagram_media_id="ig9", vertical=None, client_key="c2", client="Mystery")]
        postpass.run(rows, {}, 7, platform=None, llm=llm, cache=FakeCache())
        for r in rows:
            lat = r["llm_latest"]
            assert lat["vertical"] == {"value": "roofing", "source": "llm",
                                       "at": "2026-09-04T10:00:00+00:00"}
            assert lat["description"]["concept"] == "storm damage urgency"
            assert lat["description"]["shared_key"] == "ig:ig9"

    def test_fit_checks_are_kept_per_offer_and_the_newest_wins(self):
        llm = FakeLLM()
        llm.served = [
            {"job": "fit_check", "subject_ad_id": "1", "offer": "financing",
             "exemplar_client": "Rival", "response": {"fits": False, "why": "no"},
             "at": "2026-09-04T09:00:00+00:00"},
            {"job": "fit_check", "subject_ad_id": "1", "offer": "financing",
             "exemplar_client": "Other", "response": {"fits": True, "why": "yes"},
             "at": "2026-09-04T11:00:00+00:00"},
            {"job": "fit_check", "subject_ad_id": "1", "offer": "rebate",
             "exemplar_client": "Third", "response": {"fits": False, "why": "n"},
             "at": "2026-09-04T10:00:00+00:00"},
        ]
        rows = [_row("1", suggestion_action="try_concept", suggestion_reason="r", suggestion_source="e")]
        postpass.step_latest(rows, {}, llm)
        lat = rows[0]["llm_latest"]
        assert set(lat["fit_checks"]) == {"financing", "rebate"}
        assert lat["fit_checks"]["financing"]["fits"] is True
        assert lat["fit_checks"]["financing"]["exemplar_client"] == "Other"
        assert lat["suggestion"] == {"action": "try_concept", "reason": "r", "source_ad_id": "e"}

    def test_the_previous_sweep_is_carried_forward_and_the_suggestion_is_not(self):
        prior = {"1": {"ad_id": "1", "llm_latest": {
            "description": {"concept": "old idea", "at": "2026-09-03T00:00:00+00:00"},
            "fit_checks": {"financing": {"fits": False, "at": "2026-09-03T00:00:00+00:00"}},
            "suggestion": {"action": "try_concept", "reason": "stale"}}}}
        rows = [_row("1")]        # no suggestion this sweep, nothing served
        postpass.step_latest(rows, prior, llm=None)
        lat = rows[0]["llm_latest"]
        assert lat["description"]["concept"] == "old idea"
        assert lat["fit_checks"]["financing"]["fits"] is False
        assert "suggestion" not in lat, "a suggestion is recomputed every sweep"
        assert prior["1"]["llm_latest"]["suggestion"]["reason"] == "stale", "prior untouched"

    def test_an_ad_with_nothing_carries_none_not_an_empty_object(self):
        rows = [_row("1", vertical=None)]
        postpass.step_latest(rows, {}, llm=None)
        assert rows[0]["llm_latest"] is None


class TestRowsBecomeAds:
    def test_the_on_screen_offer_and_second_hash_travel_with_the_ad(self):
        rows = [_row("1", creative_offer="GET REBATES UP TO $2,600", phash2="ab" * 8,
                     creative_concept="Upgrade old AC")]
        ads, _ = postpass.ads_from_rows(rows, 7)
        assert ads[0].screen_offer == "rebate"
        assert ads[0].phash2 == "ab" * 8 and ads[0].creative_concept == "Upgrade old AC"

    def test_the_second_hash_is_seeded_from_the_last_sweep(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        rows = [_row("1", instagram_media_id="ig9")]
        prior = {"old": {"instagram_media_id": "ig9", "phash": "cafe" * 4, "phash2": "d00d" * 4}}
        postpass.step_phash(rows, prior, platform=None, cache=FakeCache())
        assert rows[0]["phash2"] == "d00d" * 4


class TestThePassSaysWhetherAssetsCanRun:
    def test_availability_lands_in_the_counters(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", False)
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", False)
        out = postpass.run([_row("1")], {}, 7, platform=None, llm=None, cache=FakeCache())
        assert "assets_available" in out and "assets_note" in out


class TestWhyThereIsNoTipOrDescription:
    """The reasons are code, never a call: the verdict, the comparable group, the
    exemplars, the counters the makers left behind, the model's state this sweep."""

    def test_a_watch_ad_and_a_bucketless_ad_are_explained(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", True)
        rows = [_row("1", action="watch"), _row("2", action="cut", ns_cpm=None)]
        postpass.step_suggest(rows, 7, llm=None)
        assert "nothing to suggest" in rows[0]["suggestion_note"]
        assert "No comparable group" in rows[1]["suggestion_note"]

    def test_the_reason_reads_the_makers_counters(self):
        assert "poor match" in postpass._why_no_tip({"fit_withheld": 0}, {"fit_withheld": 1}, False, None)
        assert "word for word" in postpass._why_no_tip({}, {"quote_not_verbatim": 1}, False, None)
        assert "switched off" in postpass._why_no_tip({}, {}, True, None)
        assert "matches this one on everything we can see" in postpass._why_no_tip({}, {"approach_same": 1}, False, None)
        assert "have not been described yet" in postpass._why_no_tip({}, {"approach_undescribed": 1}, False, None)
        assert postpass.suggestion_key("creative_approach", {"source_ad_id": "w1", "source_client": "Harbor Air", "metric": "cpm"}) == "creative_approach|Harbor Air"

        class L:
            stats = {"breaker": 3}
        assert "stopped answering" in postpass._why_no_tip({}, {}, False, L())
        assert "already runs" in postpass._why_no_tip({}, {}, False, FakeLLM())

    def test_no_description_reasons_follow_the_pipeline_order(self):
        assert "no media id" in postpass._why_no_description(_row("1", instagram_media_id=None, image_hash=None), "no_frames")
        assert "Under $100" in postpass._why_no_description(_row("1", instagram_media_id="ig", spend=40.0), "no_frames")
        assert "could not be fetched" in postpass._why_no_description(_row("1", instagram_media_id="ig"), "no_frames")
        assert "no ffmpeg" in postpass._why_no_description(_row("1", instagram_media_id="ig"), "no_ffmpeg")
        assert postpass._why_no_description(_row("1", creative_concept="x"), "no_frames") is None

    def test_describe_writes_the_note_when_the_model_is_off(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        rows = [_row("1", instagram_media_id="ig9")]
        postpass.step_describe(rows, {}, None, FakeCache(), llm=None)
        assert "switched off" in rows[0]["creative_note"]

    def test_a_described_creative_has_no_note(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        rows = [_row("1", instagram_media_id="ig9")]
        postpass.step_describe(rows, {}, None, FakeCache(), FakeLLM())
        assert rows[0]["creative_concept"] and rows[0]["creative_note"] is None


class TestOneAccountTwoClientRows:

    def test_annotations_are_mirrored_onto_every_copy(self):
        a = _row("1", client="ACME COATINGS", client_key="acme2")
        b = _row("1", client="Acme Coatings (Columbus, OH)", client_key="acmeoh")
        b.update({"ns_cpm": 12.5, "ns_note": "30 comparable ads", "suggestion_note": "why",
                  "llm_latest": {"vertical": {"value": "hvac"}}, "phash": "abcd" * 4,
                  "suggestion_key": "copy_variant|t1", "suggestion_evidence": {"same_account": True},
                  "suggestions": [{"action": "copy_variant"}]})
        assert postpass.mirror_duplicates([a, b]) == 1
        for f in ("ns_cpm", "ns_note", "suggestion_note", "llm_latest", "phash",
                  "suggestion_key", "suggestion_evidence", "suggestions"):
            assert a[f] == b[f], f
        assert a["client"] == "ACME COATINGS", "only the annotations move, not the client"

    def test_a_single_copy_is_left_alone(self):
        r = _row("1", ns_cpm=3.0)
        assert postpass.mirror_duplicates([r]) == 0 and r["ns_cpm"] == 3.0

    def test_run_mirrors_at_the_end(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", False)
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", True)
        a = _row("1", action="watch", client="ACME COATINGS", client_key="acme2")
        b = _row("1", action="watch", client="Acme Coatings (Columbus, OH)", client_key="acmeoh")
        out = postpass.run([a, b], {}, 7, platform=None, llm=None, cache=FakeCache())
        assert out["mirrored"] == 1
        assert a["suggestion_note"] == b["suggestion_note"] and "nothing to suggest" in a["suggestion_note"]


class TestSameCreativeInTheSameAccount:

    def _pair(self, **twin):
        common = dict(action="cut", ns_cpm=20.0, phash="abcd" * 4, spend=500.0, impressions=50_000,
                      created_at="2026-08-20T00:00:00Z", body="Same words", title="T",
                      cta_type="LEARN_MORE")
        subject = _row("s", ad_name="Subject", clicks=400, adset_name="AS1 Open", audience_type="open_demo", **common)
        t = _row("t", ad_name="Twin LLA", clicks=900, leads=12, adset_name="AS2 LLA", audience_type="lla", **{**common, **twin})
        return subject, t

    def test_a_better_twin_in_the_same_account_is_a_stored_tip_with_evidence(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", True)
        monkeypatch.setattr(config, "ENABLE_COPY_VARIANT", True)
        subject, twin = self._pair()
        stats = postpass.step_suggest([subject, twin], 7, llm=None)
        assert subject["suggestion_action"] == "copy_variant", subject.get("suggestion_note")
        assert subject["suggestion_reason"].startswith("The same creative runs in this account with better results")
        assert "• the audience type: theirs 'lla' vs yours 'open_demo'" in subject["suggestion_reason"]
        assert "the ad set" not in subject["suggestion_reason"], "names are not settings"
        assert subject["suggestion_reason"].split("\n")[-1] == "Referenced ad: Twin LLA"
        ev = subject["suggestion_evidence"]
        assert ev["same_account"] is True and ev["source_ad_id"] == "t"
        assert {d["label"] for d in ev["diffs"]} == {"the audience type"}
        assert subject["suggestion_key"] == "copy_variant|Client One"
        assert stats["with_twins"] == 1 and stats["by_kind"] == {"copy_variant": 1}
        # the ranked list, with the same tip on top and its rank factors
        assert [t["action"] for t in subject["suggestions"]] == ["copy_variant"]
        assert subject["suggestions"][0]["evidence"]["rank"]["position"] == 1
        assert subject["suggestions"][0]["key"] == "copy_variant|Client One"
        assert stats["tips_per_ad"] == {"1": 1}

    def test_the_key_never_carries_the_metric(self):
        assert postpass.suggestion_key("try_concept", {"source_client": "Zero", "offer": "tune_up", "metric": "cpm"}) == "try_concept|Zero"
        assert postpass.suggestion_key("try_concept", {"source_client": "Zero", "offer": "rebate", "metric": "opt_in"}) == "try_concept|Zero"
        assert postpass.suggestion_key("transfer_element", {"source_client": "Foxy", "element": "offer_structure", "quote": "Enjoy $600 OFF", "metric": "ctr"}) == "transfer_element|Foxy"
        assert postpass.suggestion_key("copy_variant", {"source_ad_id": "t9", "source_client": "Mine", "metric": "ctr"}) == "copy_variant|Mine"
        assert postpass.suggestion_key("creative_approach", {"source_ad_id": "w1", "source_client": "Harbor Air"}) == postpass.suggestion_key("creative_approach", {"source_ad_id": "w2", "source_client": "Harbor Air"})

    def test_the_kill_switch_still_holds(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", True)
        monkeypatch.setattr(config, "ENABLE_COPY_VARIANT", False)
        subject, twin = self._pair()
        postpass.step_suggest([subject, twin], 7, llm=None)
        assert not subject.get("suggestion_action") and subject["suggestions"] == []
        assert "no other ad runs this creative" in subject["suggestion_note"]

    def test_a_twice_listed_ad_is_judged_and_counted_once(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_NORTH_STAR", True)
        monkeypatch.setattr(config, "ENABLE_COPY_VARIANT", True)
        subject, twin = self._pair()
        copy = dict(subject, client="Acme Coatings (Columbus, OH)", client_key="acmeoh")
        stats = postpass.step_suggest([subject, copy, twin], 7, llm=None)
        assert stats["suggested"] == 1 and stats["duplicates_skipped"] == 1

class TestTheAudioAwareDescription:

    DESC = {"hook": "A tech says the price over a shot of the unit", "main_content": "He walks the yard and lists the rebates",
            "format": "talking_head", "concept": "Price-first AC replacement", "offer": "$39.99 a month, zero down",
            "transcript": "Only $39.99 a month and zero down, this week only."}

    def test_the_sound_travels_with_the_frames_and_every_new_field_is_written(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        llm, cache = FakeLLM(desc=self.DESC), FakeCache()
        rows = [_row("1", instagram_media_id="ig9"), _row("2", instagram_media_id="ig9")]
        st = postpass.step_describe(rows, {}, None, cache, llm)
        assert st["described"] == 1 and st["with_audio"] == 1
        assert llm.kw[0]["audio"] == b"aac-bytes" and llm.kw[0]["images"] == 3
        assert ("audio", "ig9") in cache.calls
        for r in rows:
            assert r["creative_main"] == self.DESC["main_content"]
            assert r["creative_offer"] == "$39.99 a month, zero down", "one offer field, spoken or shown"
            assert r["creative_transcript"] == self.DESC["transcript"]
            assert r["creative_desc_v"] == config.DESCRIBE_VERSION

    def test_audio_off_sends_the_frames_alone(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        monkeypatch.setattr(config, "ENABLE_AUDIO_TRANSCRIPT", False)
        llm, cache = FakeLLM(desc=self.DESC), FakeCache()
        st = postpass.step_describe([_row("1", instagram_media_id="ig9")], {}, None, cache, llm)
        assert st["described"] == 1 and "with_audio" not in st
        assert llm.kw[0]["audio"] is None and ("audio", "ig9") not in cache.calls

    def test_an_older_description_is_asked_again_and_counted(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)
        llm, cache = FakeLLM(desc=self.DESC), FakeCache()
        rows = [_row("1", instagram_media_id="ig9")]
        prior = {"old": {"instagram_media_id": "ig9", "creative_concept": "old idea", "creative_hook": "h",
                         "creative_format": "talking_head", "creative_offer": None, "creative_desc_v": 1}}
        st = postpass.step_describe(rows, prior, None, cache, llm)
        assert len(llm.asked) == 1 and st["stale"] == 1 and st["seeded"] == 0
        assert rows[0]["creative_concept"] == "Price-first AC replacement"
        assert rows[0]["creative_desc_v"] == config.DESCRIBE_VERSION

    def test_a_cache_without_audio_support_still_describes(self, monkeypatch):
        """The soundtrack is optional plumbing: an older cache object has no audio method."""
        monkeypatch.setattr(config, "ENABLE_CREATIVE_ASSETS", True)

        class OldCache(FakeCache):
            audio_for_video = None
        llm = FakeLLM(desc=self.DESC)
        st = postpass.step_describe([_row("1", instagram_media_id="ig9")], {}, None, OldCache(), llm)
        assert st["described"] == 1 and llm.kw[0]["audio"] is None

    def test_the_new_fields_are_mirrored_and_travel_into_the_ad(self):
        for f in ("creative_main", "creative_transcript", "creative_desc_v"):
            assert f in postpass.ANNOTATIONS and f in postpass.DESCRIPTION_FIELDS
        rows = [_row("1", creative_main="Walks the yard", creative_transcript="Zero down", cta_dynamic=True)]
        ads, _ = postpass.ads_from_rows(rows, 7)
        assert ads[0].creative_main == "Walks the yard" and ads[0].transcript == "Zero down"
        assert ads[0].cta_dynamic is True


class TestLikelyBecause:

    def _pair(self):
        win = _row("w1", ad_name="winner", instagram_media_id="igw", body="Call today", title="AC sale",
                   cta_type="GET_QUOTE", creative_transcript="Only $39.99 a month, no money down.",
                   creative_hook="price first", creative_main="walks the yard", creative_desc_v=2)
        row = _row("s1", ad_name="mine", instagram_media_id="igs", body="We do AC", title="T", cta_type="LEARN_MORE",
                   creative_hook="logo", creative_desc_v=2)
        row["suggestions"] = [
            {"action": "creative_approach", "reason": "Rival wins on click-through." + chr(10) +
                       "What differs: the hook." + chr(10) + "Referenced ad: winner (Rival)",
             "evidence": {"source_ad_id": "w1", "source_client": "Rival", "metric": "ctr",
                          "diffs": [{"label": "the hook", "theirs": "price first", "ours": "logo"}]}},
            {"action": "try_concept", "reason": "offer", "evidence": {"source_ad_id": "w1", "offer": "financing"}},
        ]
        return win, row

    def test_the_hypothesis_and_a_verbatim_quote_land_on_the_creative_tip(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LIKELY_BECAUSE", True)
        win, row = self._pair()
        llm, cache, stats = FakeLLM(), FakeCache(), {}
        postpass._attribute_creative_tips(row, {"w1": win, "s1": row}, None, cache, llm, stats, {"new": 0})
        rec = row["suggestions"][0]
        ev = rec["evidence"]
        assert ev["likely_because"] == "Likely because the price is said in the first second."
        assert ev["likely_evidence"] == "'only $39.99 a month'", "verbatim in the winner's spoken words"
        assert ev["likely_element"] == "hook"
        lines = rec["reason"].split(chr(10))
        assert lines[-1] == "Referenced ad: winner (Rival)", "the referenced ad stays last"
        assert lines[-3:-1] == ["Likely because the price is said in the first second.", "Evidence: 'only $39.99 a month'"]
        assert stats == {"likely_attached": 1}
        assert "likely_because" not in row["suggestions"][1]["evidence"], "only the creative tip"
        assert llm.kw[-1]["images"] == 6 and len(llm.kw[-1]["cache_key"]) == 64

    def test_an_invented_quote_is_dropped_and_counted_the_sentence_kept(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LIKELY_BECAUSE", True)
        win, row = self._pair()
        llm = FakeLLM(likely={"element": "offer", "likely_because": "the guarantee does the work",
                              "evidence": "lifetime guarantee on every install"})
        stats = {}
        postpass._attribute_creative_tips(row, {"w1": win}, None, FakeCache(), llm, stats, {"new": 0})
        ev = row["suggestions"][0]["evidence"]
        assert ev["likely_because"] == "Likely because the guarantee does the work."
        assert ev["likely_evidence"] is None and stats["likely_evidence_dropped"] == 1
        assert "Evidence:" not in row["suggestions"][0]["reason"]

    def test_a_frame_description_is_accepted_as_evidence(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LIKELY_BECAUSE", True)
        win, row = self._pair()
        llm = FakeLLM(likely={"element": "format", "likely_because": "Likely because a person speaks to camera",
                              "evidence": "Frame 1: a technician facing the camera in a driveway"})
        postpass._attribute_creative_tips(row, {"w1": win}, None, FakeCache(), llm, {}, {"new": 0})
        assert row["suggestions"][0]["evidence"]["likely_evidence"].startswith("Frame 1:")

    def test_a_cached_answer_needs_no_frames_and_no_call(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LIKELY_BECAUSE", True)
        win, row = self._pair()
        llm, cache = FakeLLM(), FakeCache()
        llm._cached[postpass.likely_key("fake-model", win, row, "ctr")] = {
            "element": "hook", "likely_because": "Likely because it opens on the price", "evidence": "no money down"}
        stats = {}
        postpass._attribute_creative_tips(row, {"w1": win}, None, cache, llm, stats, {"new": 0})
        assert llm.asked == [] and cache.calls == [], "the pair is known: no download, no call"
        assert row["suggestions"][0]["evidence"]["likely_because"] == "Likely because it opens on the price."
        assert row["suggestions"][0]["evidence"]["likely_evidence"] == "'no money down'"
        assert stats == {"likely_attached": 1}

    def test_new_questions_are_capped_per_sweep_and_the_rest_counted(self, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_LIKELY_BECAUSE", True)
        monkeypatch.setattr(config, "LIKELY_MAX_PER_RUN", 0)
        win, row = self._pair()
        llm, stats = FakeLLM(), {}
        postpass._attribute_creative_tips(row, {"w1": win}, None, FakeCache(), llm, stats, {"new": 0})
        assert llm.asked == [] and stats == {"likely_not_reached": 1}
        assert "likely_because" not in row["suggestions"][0]["evidence"]

    def test_the_key_names_the_pair_and_the_words_never_the_figures(self):
        win, row = self._pair()
        k1 = postpass.likely_key("m", win, row, "ctr")
        assert k1 == postpass.likely_key("m", win, row, "ctr") and len(k1) == 64
        assert k1 != postpass.likely_key("m", win, row, "cpm"), "the metric is part of the question"
        assert k1 != postpass.likely_key("m", {**win, "creative_transcript": "different words"}, row, "ctr")
        assert k1 != postpass.likely_key("other-model", win, row, "ctr")
        assert k1 == postpass.likely_key("m", {**win, "spend": 9999.0, "ctr": 0.5}, row, "ctr"), "figures move every sweep"

    def test_validate_makes_one_sentence_that_starts_likely_because(self):
        s, e, el = postpass.validate_likely({"element": "Main Content", "likely_because": "The demo shows the rebate.",
                                             "evidence": "Only $39.99 a month"},
                                            {"creative_transcript": "only $39.99 a month"})
        assert s == "Likely because the demo shows the rebate." and el == "main_content"
        assert e == "'Only $39.99 a month'", "case and whitespace aside, the words are there"
        assert postpass.validate_likely({"element": "hook"}, {}) == (None, None, None)
        assert postpass.validate_likely("garbage", {}) == (None, None, None)

    def test_with_likely_keeps_the_referenced_ad_last(self):
        out = postpass.with_likely("a" + chr(10) + "Referenced ad: x", "Likely because b.", "'c'")
        assert out.split(chr(10)) == ["a", "Likely because b.", "Evidence: 'c'", "Referenced ad: x"]
        assert postpass.with_likely("a", "Likely because b.", None) == "a" + chr(10) + "Likely because b."

    def test_the_pass_reaches_the_suggest_step_with_the_platform_and_the_cache(self, monkeypatch):
        seen = {}

        def fake_suggest(rows, window_days, llm, heartbeat=None, platform=None, cache=None, prior=None):
            seen.update(platform=platform, cache=cache)
            return {}
        monkeypatch.setattr(postpass, "step_suggest", fake_suggest)
        for step in ("step_phash", "step_vertical", "step_describe", "step_latest"):
            monkeypatch.setattr(postpass, step, lambda *a, **k: {})
        cache = FakeCache()
        postpass.run([_row("1")], {}, 7, platform="P", llm=None, cache=cache)
        assert seen == {"platform": "P", "cache": cache}
