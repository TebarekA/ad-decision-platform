from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app import config, emailer, snapshots
from app.web import ads_view
from tests.test_ads_view import ad
from tests.test_final_suggestion import OFFER

BASE = "https://example.test"


def book():
    return ads_view.decorate([
        ad(name="Cut me", client="Acme", manager="Casey", action="cut", spend=300.0, cpl=90.0),
        ad(name="Scale me", client="Beta", manager="May", action="scale", spend=200.0, cpl=10.0,
           suggestion_action="try_concept", suggestion_key="k", suggestion_reason="r", suggestion_source="e",
           suggestion_evidence={**OFFER, "since": "2026-09-09", "exact_edit": "Add the price."}),
        ad(name="Quiet", client="Acme", manager="Casey", action="keep", spend=50.0),
    ])


def sub(**over):
    base = {"id": 1, "email": "casey@example.com", "name": "Morning cuts", "send_hour": 7, "active": True,
            "filters": {"window": "7", "bucket": "todo"}, "fields": ["client", "label", "spend"], "last_sent_at": None}
    base.update(over)
    return base


class TestSelecting:
    def test_the_board_s_filters_sort_and_cap_pick_the_ads(self):
        rows = book()
        assert [r["ad_name"] for r in emailer.select(rows, sub())] == ["Cut me", "Scale me"], "todo leaves the kept ad out"
        assert [r["ad_name"] for r in emailer.select(rows, sub(filters={"bucket": "all", "am": "Casey"}))] == ["Cut me", "Quiet"]
        assert [r["ad_name"] for r in emailer.select(rows, sub(filters={"bucket": "all", "sort": "spend", "dir": "asc", "max_ads": "2"}))] == ["Quiet", "Scale me"]
        assert [r["ad_name"] for r in emailer.select(rows, sub(filters={"bucket": "all", "tip": "any"}))] == ["Scale me"]

    def test_a_manager_s_subscription_never_leaves_their_book(self):
        picked = emailer.select(book(), sub(filters={"bucket": "all"}, scope_manager="May"))
        assert [r["client"] for r in picked] == ["Beta"]

    def test_cleaning_keeps_only_what_the_board_understands(self):
        f = emailer.clean_filters({"bucket": "nope", "window": "9", "am": " Casey ", "evil": "x", "sort": "zzz", "max_ads": "900"})
        assert f == {"am": "Casey", "window": str(config.SNAPSHOT_WINDOW_DAYS), "bucket": "todo", "max_ads": str(emailer.MAX_ADS_CAP)}
        assert emailer.clean_fields(["meta", "bogus", "client"]) == ["client", "meta"], "the email's own order"
        assert emailer.clean_fields([]) == list(emailer.DEFAULT_FIELDS)
        assert emailer.valid_email("a@b.co") and not emailer.valid_email("nope") and not emailer.valid_email("a b@c.d")


class TestRendering:
    def test_one_numbered_line_per_ad_with_the_chosen_fields_as_bullets(self):
        rows = emailer.select(book(), sub())
        subject, text, html = emailer.render(sub(fields=["client", "label", "spend", "cpl", "suggestion", "exact_edit", "meta"]), rows, BASE,
                                             datetime(2026, 9, 16, 7, 30, tzinfo=timezone.utc))
        assert subject == "Morning cuts: 2 ads - Wed 16 Sep 2026"
        lines = text.splitlines()
        assert lines[0].startswith("Morning cuts for Wed 16 Sep 2026. 2 ads match: 7-day window; Needs a decision.")
        i = lines.index("1. Cut me")
        assert lines[i + 1].strip() == f"{BASE}/ad/Cut me?window=7"
        # the email's own field order, whatever order the form sent them in
        assert lines[i + 2:i + 9] == ["   - Client: Acme", "   - Verdict: Cut", "   - Final Suggestion: none", "   - Exact Edit: -",
                                      "   - Spend: $300.00", "   - Cost per lead: $90.00", "   - Meta Ads Manager link: -"]
        j = lines.index("2. Scale me")
        assert "   - Exact Edit: Add the price." in lines[j:j + 10]
        assert f'<a href="{BASE}/ad/Cut me?window=7" style="font-weight:600">Cut me</a>' in html
        assert "<li>Spend: $300.00</li>" in html and "Manage this email" in html

    def test_an_empty_day_still_says_so(self):
        subject, text, html = emailer.render(sub(), [], BASE, datetime(2026, 9, 16, 7, 30, tzinfo=timezone.utc))
        assert subject.startswith("Morning cuts: 0 ads") and "No ads match your filters today." in text and "No ads match" in html

    def test_ad_names_are_escaped_in_the_html(self):
        rows = ads_view.decorate([ad(name="<b>x</b>", action="cut")])
        _s, _t, html = emailer.render(sub(), rows, BASE, datetime(2026, 9, 16, tzinfo=timezone.utc))
        assert "&lt;b&gt;x&lt;/b&gt;" in html and "<b>x</b>" not in html

    def test_describe_filters_in_plain_words(self):
        assert emailer.describe_filters({"window": "30", "bucket": "cut", "am": "Casey", "action": "cut", "tip": "any", "min_spend": "100"}) \
            == "30-day window; Cut; verdict Cut; ads manager Casey; suggestion has one; spend at least $100"


class TestTheDailyGuard:
    def test_due_means_past_the_hour_in_eastern_and_not_yet_sent_today(self):
        # 11:30Z on 16 Sep is 07:30 Eastern (EDT)
        now = datetime(2026, 9, 16, 11, 30, tzinfo=timezone.utc)
        assert emailer.due(sub(send_hour=7), now)
        assert not emailer.due(sub(send_hour=8), now), "not yet eight in the morning"
        assert not emailer.due(sub(send_hour=7, last_sent_at="2026-09-16T11:05:00+00:00"), now), "already went today"
        assert emailer.due(sub(send_hour=7, last_sent_at="2026-09-15T11:05:00+00:00"), now), "yesterday's does not count"
        assert not emailer.due(sub(active=False), now)
        # 03:30Z on 17 Sep is still 23:30 Eastern on the 16th: a 16 Sep send blocks it
        assert not emailer.due(sub(send_hour=7, last_sent_at="2026-09-16T11:05:00+00:00"), datetime(2026, 9, 17, 3, 30, tzinfo=timezone.utc))

    def test_run_due_sends_once_records_the_outcome_and_logs_a_failure(self, monkeypatch):
        updates, sent = [], []
        monkeypatch.setattr(snapshots, "update_email_subscription", lambda i, f: updates.append((i, f)) or True)
        now = datetime(2026, 9, 16, 11, 30, tzinfo=timezone.utc)
        subs = [sub(id=1), sub(id=2, email="bad@example.com"), sub(id=3, send_hour=20)]

        def sender(to, subject, text, html):
            sent.append((to, subject))
            return None if to != "bad@example.com" else "SMTPAuthenticationError: 535"
        out = emailer.run_due(subs, lambda w: book(), now, BASE, sender=sender)
        assert out == {"subscriptions": 3, "due": 2, "sent": 1, "failed": 1, "empty": 0}
        assert [t for t, _ in sent] == ["casey@example.com", "bad@example.com"]
        assert updates[0][0] == 1 and updates[0][1]["last_sent_at"] == now.isoformat() and updates[0][1]["last_count"] == 2
        assert updates[1][0] == 2 and "last_sent_at" not in updates[1][1] and "535" in updates[1][1]["last_error"], "a failure is retried next cycle, and says why"

    def test_nothing_is_sent_when_smtp_is_not_configured(self, monkeypatch):
        monkeypatch.setattr(config, "SMTP_HOST", "")
        monkeypatch.setattr(config, "SMTP_USER", "")
        assert emailer.send("x@y.z", "s", "t", "<p>h</p>") == "SMTP not configured"


@pytest.fixture
def client_app():
    from app.web.app import app
    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture
def stub(monkeypatch):
    def _install(rows, subs=None, flag=True):
        monkeypatch.setattr(config, "ENABLE_EMAIL_UPDATES", flag)
        monkeypatch.setattr(config, "SMTP_HOST", "smtp.example")
        monkeypatch.setattr(config, "SMTP_USER", "bot@example.com")
        monkeypatch.setattr(config, "SMTP_PASSWORD", "x")
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: rows)
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r-em-" + str(id(rows)), "finished_at": "2026-09-15T12:00:00+00:00"})
        monkeypatch.setattr(snapshots, "last_finished_any", lambda: {"run_id": "r-em-" + str(id(rows)), "finished_at": "2026-09-15T12:00:00+00:00"})
        monkeypatch.setattr(snapshots, "open_verdict_status", lambda: ({}, True))
        monkeypatch.setattr(snapshots, "email_subscriptions", lambda: list(subs or []))
    return _install


class TestTheTab:
    def test_off_means_no_page_and_no_rail_entry(self, client_app, stub):
        stub([ad(name="A")], flag=False)
        assert client_app.get("/email-updates?platform=Facebook").status_code == 404

    def test_the_preview_is_the_email_that_would_go_out(self, client_app, stub):
        rows = [ad(name="Cut me", action="cut", spend=300.0), ad(name="Quiet", action="keep")]
        stub(rows)
        h = client_app.get("/email-updates?platform=Facebook&preview=1&email=a@b.co&name=Test&bucket=todo&fields=client&fields=spend").data.decode("utf-8")
        assert "Subject: Test: 1 ad -" in h and "<li>Spend: $300.00</li>" in h and "Quiet</a>" not in h
        assert "1 ad would be listed right now." in h
        assert 'name="email" value="a@b.co"' in h and '<input type="checkbox" name="fields" value="spend" checked>' in h
        # the same rows, filters and fields through the sender's path give the same body
        sub_ = {"name": "Test", "email": "a@b.co", "send_hour": 7, "filters": emailer.clean_filters({"bucket": "todo"}), "fields": ["client", "spend"]}
        _s, _t, html = emailer.render(sub_, emailer.select(ads_view.decorate(rows), sub_), config.PUBLIC_BASE_URL, datetime.now(config.EASTERN))
        assert html in h

    def test_saving_stores_the_cleaned_subscription(self, client_app, stub, monkeypatch):
        stub([ad(name="A")])
        stored = []
        monkeypatch.setattr(snapshots, "insert_email_subscription", lambda row: stored.append(row) or 5)
        r = client_app.post("/email-updates", data={"email": "casey@example.com", "name": "Cuts", "send_hour": "6", "bucket": "cut",
                                                    "am": "Casey", "fields": ["client", "bogus", "cpl"], "evil": "1", "max_ads": "20"})
        assert r.status_code == 302 and r.headers["Location"].endswith("/email-updates?platform=Facebook")
        assert stored == [{"email": "casey@example.com", "name": "Cuts", "send_hour": 6, "active": True, "created_by": "board", "scope_manager": None,
                           "filters": {"bucket": "cut", "am": "Casey", "max_ads": "20", "window": str(config.SNAPSHOT_WINDOW_DAYS)},
                           "fields": ["client", "cpl"]}]
        assert client_app.post("/email-updates", data={"email": "not-an-address"}).status_code == 400

    def test_the_list_pauses_resumes_sends_now_and_deletes(self, client_app, stub, monkeypatch):
        stub([ad(name="Cut me", action="cut")], subs=[sub(id=4), sub(id=5, active=False, last_error="2026-09-15T11:00 boom")])
        calls = []
        monkeypatch.setattr(snapshots, "update_email_subscription", lambda i, f: calls.append(("update", i, f)) or True)
        monkeypatch.setattr(snapshots, "delete_email_subscription", lambda i: calls.append(("delete", i)) or True)
        monkeypatch.setattr(emailer, "send", lambda to, s, t, h: calls.append(("send", to, s)) or None)
        h = client_app.get("/email-updates?platform=Facebook").data.decode("utf-8")
        assert "casey@example.com" in h and "Paused" in h and "boom" in h and 'action="/email-updates/4/pause"' in h and 'action="/email-updates/5/resume"' in h
        assert client_app.post("/email-updates/4/pause").status_code == 302 and calls[-1] == ("update", 4, {"active": False})
        assert client_app.post("/email-updates/5/resume").status_code == 302 and calls[-1] == ("update", 5, {"active": True})
        import threading

        class Immediate:
            def __init__(self, target=None, args=(), **kw):
                self._t, self._a = target, args

            def start(self):
                self._t(*self._a)
        monkeypatch.setattr(threading, "Thread", Immediate)
        r = client_app.post("/email-updates/4/send")
        assert r.status_code == 302 and r.headers["Location"].endswith("/email-updates?platform=Facebook&sent=4")
        assert calls[-2][:2] == ("send", "casey@example.com") and calls[-1][0] == "update"
        assert calls[-1][2]["last_count"] == 1 and calls[-1][2]["last_error"] is None and calls[-1][2]["last_test_at"].startswith("20")
        h = client_app.get("/email-updates?platform=Facebook&sent=4").data.decode("utf-8")
        assert "A copy is being sent in the background" in h
        assert client_app.post("/email-updates/4/delete").status_code == 302 and calls[-1] == ("delete", 4)
        assert client_app.post("/email-updates/9/pause").status_code == 404 and client_app.post("/email-updates/4/explode").status_code == 404

    def test_the_rail_offers_the_tab_only_with_the_flag(self, monkeypatch):
        from app.web import nav
        monkeypatch.setattr(config, "ENABLE_EMAIL_UPDATES", True)
        assert ("/email-updates?platform=Facebook", "Email Updates", "email", "Facebook") in nav._platform_items("Facebook")
        monkeypatch.setattr(config, "ENABLE_EMAIL_UPDATES", False)
        assert not any(i[2] == "email" for i in nav._platform_items("Facebook"))


class TestTheSenders:
    def test_a_port_that_never_answers_names_the_railway_block(self, monkeypatch):
        import smtplib
        monkeypatch.setattr(config, "SMTP_HOST", "smtp.example")
        monkeypatch.setattr(config, "SMTP_USER", "bot@example.com")
        monkeypatch.setattr(config, "SMTP_PASSWORD", "x")
        monkeypatch.setattr(config, "RESEND_API_KEY", "")

        class Hangs:
            def __init__(self, host, port, timeout=None):
                assert timeout == emailer.SMTP_TIMEOUT
                raise TimeoutError("timed out")
        monkeypatch.setattr(smtplib, "SMTP", Hangs)
        err = emailer.send("x@y.z", "s", "t", "<p>h</p>")
        assert err == emailer.BLOCKED_HINT == "Requires Railway Pro plan (outbound SMTP is blocked on this plan)"

    def test_resend_over_https_when_its_key_is_set(self, monkeypatch):
        import requests
        monkeypatch.setattr(config, "RESEND_API_KEY", "re_test")
        monkeypatch.setattr(config, "EMAIL_FROM", "updates@example.com")
        posted = []

        class R:
            status_code = 200
            text = '{"id": "1"}'
        monkeypatch.setattr(requests, "post", lambda url, timeout=None, headers=None, json=None: posted.append((url, headers, json)) or R())
        assert emailer.send("x@y.z", "Subj", "text", "<p>h</p>") is None
        url, headers, body = posted[0]
        assert url == "https://api.resend.com/emails" and headers["Authorization"] == "Bearer re_test"
        assert body == {"from": "updates@example.com", "to": ["x@y.z"], "subject": "Subj", "text": "text", "html": "<p>h</p>"}
        R.status_code, R.text = 422, '{"message":"domain not verified"}'
        assert emailer.send("x@y.z", "Subj", "text", "<p>h</p>") == 'Resend 422: {"message":"domain not verified"}'

    def test_send_now_records_a_failure_on_the_row_rather_than_dying(self, monkeypatch):
        from app.web import app as webapp
        updates = []
        monkeypatch.setattr(snapshots, "update_email_subscription", lambda i, f: updates.append((i, f)) or True)
        monkeypatch.setattr(webapp, "_email_rows", lambda w: (_ for _ in ()).throw(RuntimeError("store down")))
        err = webapp._send_one_now(sub(id=9))
        assert err.startswith("RuntimeError: store down") and updates[0][0] == 9 and "store down" in updates[0][1]["last_error"]
        assert "last_test_at" in updates[0][1]
