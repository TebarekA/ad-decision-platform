"""Tests for the Meta adapter."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.engine.models import Account, Ad, Metrics
from app.platforms import meta as M


# --------------------------------------------------------------------------- #
# trap 1: Meta labels one conversion several ways
# --------------------------------------------------------------------------- #

SAMPLE_ACTIONS = [
    {"action_type": "offsite_complete_registration_add_meta_leads", "value": "399"},
    {"action_type": "omni_purchase", "value": "1"},
    {"action_type": "link_click", "value": "8933"},
    {"action_type": "offsite_search_add_meta_leads", "value": "399"},
    {"action_type": "post_reaction", "value": "1302"},
    {"action_type": "onsite_conversion.messaging_conversation_replied_7d", "value": "371"},
    {"action_type": "onsite_app_purchase", "value": "1"},
    {"action_type": "onsite_conversion.messaging_block", "value": "52"},
]


def test_duplicate_lead_action_types_are_not_summed():
    """Summing would give 798 and halve CPL. The truth is 399."""
    assert M.leads_from_actions(SAMPLE_ACTIONS) == 399


def test_three_way_duplicate_still_counts_once():
    actions = [
        {"action_type": "offsite_complete_registration_add_meta_leads", "value": "399"},
        {"action_type": "offsite_search_add_meta_leads", "value": "399"},
        {"action_type": "offsite_submit_application_add_meta_leads", "value": "399"},
    ]
    assert M.leads_from_actions(actions) == 399


def test_engagement_actions_are_not_leads():
    """link_click and post_reaction are the largest numbers in the payload."""
    noise = [{"action_type": "link_click", "value": "8933"},
             {"action_type": "post_reaction", "value": "1302"},
             {"action_type": "video_view", "value": "40221"}]
    assert M.leads_from_actions(noise) == 0


def test_messaging_leads_add_to_form_leads_not_max():
    """A click-to-message conversion is a different funnel, not a duplicate label."""
    actions = [
        {"action_type": "lead", "value": "10"},
        {"action_type": "onsite_conversion.messaging_conversation_started_7d", "value": "4"},
    ]
    assert M.leads_from_actions(actions) == 14


@pytest.mark.parametrize("actions", [None, [], [{"action_type": "x"}]])
def test_missing_or_junk_actions_give_zero_not_crash(actions):
    assert M.leads_from_actions(actions) == 0


# --------------------------------------------------------------------------- #
# trap 2: link clicks, not all clicks
# --------------------------------------------------------------------------- #

class FakeSession:
    """Returns canned payloads by URL fragment; records what was asked for."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        for frag, payload in self.routes.items():
            if frag in url:
                # A list of payloads means "return these in order" - that is how a
                # retry is exercised: fail, then succeed.
                if isinstance(payload, list):
                    seen = sum(1 for c in self.calls if frag in c[0])
                    payload = payload[min(seen - 1, len(payload) - 1)]
                if isinstance(payload, tuple):
                    body, code = payload
                    return _Resp(body, code)
                return _Resp(payload)
        return _Resp({"data": []})


class _Resp:
    """Stands in for a requests.Response. Carries status_code because the real one
    does - a double that omits a field the code reads is a test that passes for the
    wrong reason."""

    def __init__(self, payload, status_code=200):
        self._p, self.status_code = payload, status_code

    def json(self): return self._p


ACCOUNT = Account(id="123", client_name="Harbor Air", platform="meta", target_cpl=60.0)

ADS_PAYLOAD = {"data": [{
    "id": "ad_1", "name": "Harbor_FQ_AC_C1", "effective_status": "ACTIVE",
    "created_time": "2026-06-27T13:04:11-0700",
    "updated_time": "2026-08-20T09:00:00-0700"}]}

INSIGHTS_PAYLOAD = {"data": [{
    "ad_id": "ad_1", "spend": "26937.01", "impressions": "1016312",
    "clicks": "13745", "inline_link_clicks": "8933", "frequency": "1.95135",
    "actions": SAMPLE_ACTIONS}]}


def _platform(extra=None):
    routes = {"/ads": ADS_PAYLOAD, "/insights": INSIGHTS_PAYLOAD}
    routes.update(extra or {})
    return M.MetaPlatform("tok", session=FakeSession(routes)), routes


def test_opt_in_denominator_is_link_clicks_not_all_clicks():
    p, _ = _platform()
    ad = p.list_ads(ACCOUNT, days=7)[0]
    assert ad.metrics.clicks == 8933, "must use inline_link_clicks"
    assert ad.metrics.clicks != 13745, "using `clicks` overstates the denominator by 35%"


def test_metrics_map_through_correctly():
    p, _ = _platform()
    ad = p.list_ads(ACCOUNT, days=7)[0]
    m = ad.metrics
    assert m.spend == pytest.approx(26937.01)
    assert m.impressions == 1016312
    assert m.leads == 399
    assert m.cpl == pytest.approx(26937.01 / 399)
    assert m.opt_in_rate == pytest.approx(399 / 8933)


def test_spend_is_read_as_major_units():
    """Insights are dollars; budgets are cents. Confusing them is a 100x error."""
    p, _ = _platform()
    ad = p.list_ads(ACCOUNT, days=7)[0]
    assert 20_000 < ad.metrics.spend < 30_000


def test_frequency_comes_from_meta_not_derived():
    p, _ = _platform()
    ad = p.list_ads(ACCOUNT, days=7)[0]
    assert ad.frequency == pytest.approx(1.95135)


def test_timestamps_parse_with_offset():
    p, _ = _platform()
    ad = p.list_ads(ACCOUNT, days=7)[0]
    assert ad.created_at.year == 2026 and ad.created_at.month == 6
    assert ad.last_edited_at is not None



def test_ad_with_no_delivery_is_returned_not_dropped():
    """An ad missing from insights must still reach the engine, which HOLDs it."""
    p = M.MetaPlatform("tok", session=FakeSession(
        {"/ads": ADS_PAYLOAD, "/insights": {"data": []}}))
    ads = p.list_ads(ACCOUNT, days=7)
    assert len(ads) == 1
    assert ads[0].metrics.impressions == 0


def test_an_api_error_raises_rather_than_reading_as_an_empty_account():
    p = M.MetaPlatform("tok", session=FakeSession(
        {"/ads": {"error": {"code": 17, "message": "User request limit reached"}}}))
    with pytest.raises(M.MetaAPIError) as e:
        p.list_ads(ACCOUNT, days=7)
    assert "17" in str(e.value), "the caller needs the code to tell throttling apart"


def test_an_insights_error_raises_rather_than_zeroing_every_metric():
    p = M.MetaPlatform("tok", session=FakeSession(
        {"/ads": ADS_PAYLOAD,
         "/insights": {"error": {"code": 1, "message": "Unknown"}}}))
    with pytest.raises(M.MetaAPIError):
        p.list_ads(ACCOUNT, days=7)


def test_an_account_listing_error_raises_so_no_empty_portfolio_gets_cached():
    """The worst instance: meta_live caches the portfolio for thirty minutes, so one
    failed listing would mark every client "not in the portfolio we can see" for
    half an hour."""
    p = M.MetaPlatform("tok", session=FakeSession(
        {"/adaccounts": {"error": {"code": 17, "message": "User request limit reached"}}}))
    with pytest.raises(M.MetaAPIError):
        p.list_accounts()


def test_a_genuinely_empty_account_is_still_empty_not_an_error():
    """The other half of the contract. Nothing ACTIVE is a real state and must not
    become an exception, or every paused client turns into a fake incident."""
    p = M.MetaPlatform("tok", session=FakeSession({"/ads": {"data": []}}))
    assert p.list_ads(ACCOUNT, days=7) == []


class TestStatusBreakdown:

    def test_it_counts_by_effective_status(self):
        p = M.MetaPlatform("tok", session=FakeSession({"/ads": {"data": [
            {"id": "1", "effective_status": "PAUSED"},
            {"id": "2", "effective_status": "PAUSED"},
            {"id": "3", "effective_status": "WITH_ISSUES"}]}}))
        assert p.status_breakdown("123") == {"PAUSED": 2, "WITH_ISSUES": 1}

    def test_a_failure_here_returns_empty_rather_than_raising(self):
        """This is explanatory detail. It must not turn a working sweep into a
        failed one."""
        p = M.MetaPlatform("tok", session=FakeSession(
            {"/ads": {"error": {"code": 17, "message": "limit"}}}))
        assert p.status_breakdown("123") == {}

    def test_a_missing_status_is_counted_not_dropped(self):
        p = M.MetaPlatform("tok", session=FakeSession(
            {"/ads": {"data": [{"id": "1"}]}}))
        assert p.status_breakdown("123") == {"UNKNOWN": 1}


def test_one_insights_call_per_account_not_per_ad():
    p, _ = _platform()
    p.list_ads(ACCOUNT, days=7)
    insight_calls = [c for c in p._s.calls if "/insights" in c[0]]
    assert len(insight_calls) == 3, "the current window, the prior window, and the window's daily tail"
    tail = [c for c in insight_calls if c[1].get("time_increment") == 1]
    assert len(tail) == 1, "one daily-rows call for the tail (2026-09-25), never one per ad"


# --------------------------------------------------------------------------- #
# was_performing
# --------------------------------------------------------------------------- #

def test_was_performing_true_when_prior_window_beat_target():
    prev = {"spend": "1000", "actions": [{"action_type": "lead", "value": "25"}]}
    assert M.MetaPlatform._was_performing(prev, ACCOUNT) is True


def test_was_performing_false_when_prior_window_missed_target():
    prev = {"spend": "1000", "actions": [{"action_type": "lead", "value": "10"}]}
    assert M.MetaPlatform._was_performing(prev, ACCOUNT) is False


def test_was_performing_false_without_a_target():
    no_target = Account(id="1", client_name="x", platform="meta", target_cpl=None)
    prev = {"spend": "1000", "actions": [{"action_type": "lead", "value": "25"}]}
    assert M.MetaPlatform._was_performing(prev, no_target) is False


def test_was_performing_handles_zero_leads():
    assert M.MetaPlatform._was_performing({"spend": "500", "actions": []}, ACCOUNT) is False


# --------------------------------------------------------------------------- #
# comments
# --------------------------------------------------------------------------- #

def _ad():
    return Ad(id="ad_1", name="x", account=ACCOUNT,
              metrics=Metrics(100.0, 1000, 10, 1),
              created_at=datetime.now(timezone.utc) - timedelta(days=5))


def test_negative_comments_counted_from_the_post():
    p = M.MetaPlatform("tok", session=FakeSession({
        "/adcreatives": {"data": [{"effective_object_story_id": "post_9"}]},
        "/comments": {"data": [
            {"message": "These guys are a total scam"},
            {"message": "Great service, thank you!"},
            {"message": "AVOID. they overcharged me"},
        ]}}))
    assert p.negative_comment_count(_ad()) == 2


def test_missing_creative_returns_zero_not_an_error():
    """Zero only ever suppresses a cut - it is the conservative direction."""
    p = M.MetaPlatform("tok", session=FakeSession({"/adcreatives": {"data": []}}))
    assert p.negative_comment_count(_ad()) == 0


def test_comment_api_failure_returns_zero():
    p = M.MetaPlatform("tok", session=FakeSession({
        "/adcreatives": {"data": [{"effective_object_story_id": "post_9"}]},
        "/comments": {"error": {"code": 10, "message": "no permission"}}}))
    assert p.negative_comment_count(_ad()) == 0


@pytest.mark.parametrize("msg,neg", [
    ("this is a SCAM", True), ("do not use them", True), ("Worst experience ever", True),
    ("Amazing work, highly recommend", False), ("", False), (None, False),
])
def test_negative_phrase_matching(msg, neg):
    assert M._is_negative(msg) is neg


def test_requires_a_token():
    with pytest.raises(ValueError):
        M.MetaPlatform("")


# --------------------------------------------------------------------------- #
# account-relative benchmark: the protective overrides must work without a
# commercial target, or fatigue and comments checks silently never fire.
# --------------------------------------------------------------------------- #

NO_TARGET = Account(id="123", client_name="x", platform="meta", target_cpl=None)


def test_prior_median_cpl_across_an_accounts_own_ads():
    prev = {
        "a": {"spend": "100", "actions": [{"action_type": "lead", "value": "5"}]},
        "b": {"spend": "300", "actions": [{"action_type": "lead", "value": "5"}]},
        "c": {"spend": "400", "actions": [{"action_type": "lead", "value": "10"}]},
    }
    assert M.MetaPlatform._prior_median_cpl(prev) == pytest.approx(40.0)


def test_prior_median_ignores_ads_with_no_leads():
    prev = {"a": {"spend": "100", "actions": [{"action_type": "lead", "value": "5"}]},
            "b": {"spend": "900", "actions": []}}
    assert M.MetaPlatform._prior_median_cpl(prev) == pytest.approx(20.0)


def test_prior_median_is_none_when_nothing_converted():
    assert M.MetaPlatform._prior_median_cpl({"a": {"spend": "50", "actions": []}}) is None


def test_was_performing_works_without_a_target_using_the_account_benchmark():
    """This is the whole point - no target must not mean 'permanently False'."""
    prev = {"spend": "200", "actions": [{"action_type": "lead", "value": "10"}]}
    assert M.MetaPlatform._was_performing(prev, NO_TARGET, 40.0) is True
    assert M.MetaPlatform._was_performing(prev, NO_TARGET, 10.0) is False


def test_client_target_beats_the_account_benchmark_when_present():
    prev = {"spend": "500", "actions": [{"action_type": "lead", "value": "10"}]}
    strict = Account(id="1", client_name="x", platform="meta", target_cpl=30.0)
    assert M.MetaPlatform._was_performing(prev, strict, 80.0) is False


def test_no_target_and_no_benchmark_is_still_false():
    prev = {"spend": "200", "actions": [{"action_type": "lead", "value": "10"}]}
    assert M.MetaPlatform._was_performing(prev, NO_TARGET, None) is False


def test_absent_metric_is_silent_but_malformed_one_warns(caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="platform.meta"):
        assert M._f(None) == 0.0
        assert M._f("") == 0.0
    assert not caplog.records, "absent values are normal and must not log"
    with caplog.at_level(logging.WARNING, logger="platform.meta"):
        assert M._f("not-a-number") == 0.0
    assert any("unparseable" in r.message for r in caplog.records)


# --------------------------------------------------------------------------- #
# retry on transient failures
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _no_real_sleeping(monkeypatch):
    """Retries are instant in tests. Without this the suite pays the real backoff."""
    monkeypatch.setattr(M.MetaPlatform, "_sleep", staticmethod(lambda s: None))


class TestRetry:

    def test_a_transient_error_is_retried_and_recovers(self):
        p = M.MetaPlatform("tok", session=FakeSession({"/adaccounts": [
            {"error": {"code": 1, "message": "An unknown error occurred"}},
            {"data": [{"account_id": "1", "name": "A"}]}]}))
        assert len(p.list_accounts()) == 1

    def test_it_gives_up_after_the_configured_attempts(self):
        boom = {"error": {"code": 1, "message": "An unknown error occurred"}}
        sess = FakeSession({"/adaccounts": boom})
        p = M.MetaPlatform("tok", session=sess)
        with pytest.raises(M.MetaAPIError):
            p.list_accounts()
        assert len(sess.calls) == M.RETRIES + 1, "one initial attempt plus the retries"

    def test_a_rate_limit_is_NOT_retried(self):
        """Hammering a throttle is how one slow account earns an account-wide block.
        It surfaces as an error instead, which the sweep stores visibly."""
        sess = FakeSession({"/adaccounts": {"error": {"code": 17, "message": "limit"}}})
        p = M.MetaPlatform("tok", session=sess)
        with pytest.raises(M.MetaAPIError):
            p.list_accounts()
        assert len(sess.calls) == 1

    def test_a_permission_error_is_NOT_retried(self):
        """It will never fix itself, and three attempts just delay the real answer."""
        sess = FakeSession({"/adaccounts": {"error": {"code": 190, "message": "bad token"}}})
        p = M.MetaPlatform("tok", session=sess)
        with pytest.raises(M.MetaAPIError):
            p.list_accounts()
        assert len(sess.calls) == 1

    def test_a_server_error_is_retried(self):
        sess = FakeSession({"/adaccounts": [
            ({"error": {"code": 2, "message": "svc"}}, 503),
            ({"data": [{"account_id": "1", "name": "A"}]}, 200)]})
        assert len(M.MetaPlatform("tok", session=sess).list_accounts()) == 1

    def test_a_network_failure_is_retried(self):
        class Flaky:
            def __init__(self): self.n = 0
            def get(self, url, params=None, timeout=None):
                self.n += 1
                if self.n == 1:
                    raise M.requests.RequestException("connection reset")
                return _Resp({"data": [{"account_id": "1", "name": "A"}]})
        assert len(M.MetaPlatform("tok", session=Flaky()).list_accounts()) == 1

    def test_success_first_time_costs_no_extra_calls(self):
        sess = FakeSession({"/adaccounts": {"data": [{"account_id": "1", "name": "A"}]}})
        M.MetaPlatform("tok", session=sess).list_accounts()
        assert len(sess.calls) == 1, "the happy path must not pay for the retry"

class TestTheButtonOnDynamicCreative:

    def test_one_button_type_in_the_feed_is_the_button(self):
        c = M.parse_creative({"id": "1", "asset_feed_spec": {"bodies": [{"text": "a"}, {"text": "b"}],
                                                             "call_to_action_types": ["GET_QUOTE"]}})
        assert c["is_dynamic"] is True and c["cta_type"] == "GET_QUOTE" and c["cta_dynamic"] is False

    def test_several_button_types_are_a_rotating_button(self):
        c = M.parse_creative({"id": "1", "asset_feed_spec": {"bodies": [{"text": "a"}, {"text": "b"}],
                                                             "call_to_action_types": ["GET_QUOTE", "LEARN_MORE"]}})
        assert c["cta_dynamic"] is True and c["cta_type"] is None

    def test_a_plain_creative_is_never_rotating(self):
        c = M.parse_creative({"id": "1", "call_to_action_type": "LEARN_MORE",
                              "object_story_spec": {"link_data": {"link": "https://x", "message": "m"}}})
        assert c["cta_type"] == "LEARN_MORE" and c["cta_dynamic"] is False and c["is_dynamic"] is False
