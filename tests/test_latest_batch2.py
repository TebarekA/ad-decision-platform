from __future__ import annotations

import pytest

from app import config, snapshots, suggestion_status as ss
from app.web import ads_view
from tests.test_ads_view import ad
from tests.test_final_suggestion import OFFER

NOW = "2026-09-15T21:00:00+00:00"


def row(ad_id="1", client="Acme", key="try_concept|Generator Team", kind="try_concept", ev=None, **over):
    ev = {**OFFER, "since": "2026-09-09"} if ev is None else ev
    base = {"ad_id": ad_id, "ad_name": f"Ad {ad_id}", "client_key": client.lower(), "client": client, "ads_manager": "Casey",
            "suggestions": [{"action": kind, "key": key, "reason": "r", "source": "e", "evidence": ev}]}
    base.update(over)
    return base


class TestTheSweepSide:
    def test_one_item_per_client_per_suggestion_whatever_the_ad_count(self):
        items = ss.items_from_rows([row("1"), row("2"), row("3", client="Beta")])
        assert set(items) == {"acme|try_concept|Generator Team", "beta|try_concept|Generator Team"}
        it = items["acme|try_concept|Generator Team"]
        assert it["ad_ids"] == ["1", "2"] and it["kind"] == "try_concept" and it["source_client"] == "Generator Team"
        assert it["source_ad_id"] == "g1" and it["suggested_since"] == "2026-09-09" and it["ads_manager"] == "Casey"

    def test_a_row_whose_suggestions_arrive_as_json_text_still_counts(self):
        import json
        r = row("1")
        r["suggestions"] = json.dumps(r["suggestions"])
        assert len(ss.items_from_rows([r])) == 1

    def test_new_opens_pending_kept_refreshes_and_gone_closes(self):
        open_items = {"acme|try_concept|Generator Team": {"id": 7, "status": "testing", "status_by": "casey"},
                      "acme|copy_variant|x": {"id": 8, "status": "pending"}}
        plan = ss.sync([row("1"), row("2"), row("9", client="Beta")], open_items, NOW, "r2")
        assert [i["client_key"] for i in plan["insert"]] == ["beta"]
        new = plan["insert"][0]
        assert new["status"] == "pending" and new["opened_run"] == "r2" and new["opened_at"] == NOW and new["status_by"] is None
        assert plan["update"][7] == {"last_seen_at": NOW, "ad_ids": ["1", "2"], "source_ad_id": "g1", "source_ad_name": "Gen Sale"}
        assert plan["update"][8] == {"closed_at": NOW, "closed_reason": "gone"}

    def test_the_sweep_never_touches_the_person_s_fields(self):
        open_items = {"acme|try_concept|Generator Team": {"id": 7, "status": "rejected", "reject_reason": "client"}}
        plan = ss.sync([row("1")], open_items, NOW, "r2")
        assert not ({"status", "status_at", "status_by", "reject_reason", "reject_note"} & set(plan["update"][7]))

    def test_a_truncated_read_skips_the_sync_rather_than_closing_everything(self, monkeypatch):
        monkeypatch.setattr(snapshots, "open_suggestion_status", lambda: ({}, False))
        calls = []
        monkeypatch.setattr(snapshots, "insert_suggestion_status", lambda rows: calls.append(rows))
        monkeypatch.setattr(snapshots, "update_suggestion_status", lambda ups: calls.append(ups))
        assert ss.sync_and_write([row("1")], "r1", NOW) == {"skipped": "truncated"} and calls == []

    def test_the_analytics_figures_count_by_kind_and_status(self):
        items = [{"kind": "try_concept", "status": "done"}, {"kind": "try_concept", "status": "pending"},
                 {"kind": "copy_variant", "status": "rejected"}, {"kind": "copy_variant"}]
        f = ss.figures(items)
        assert f["total"] == 4
        assert f["by_kind"][0] == {"kind": "try concept", "n": 2, "pending": 1, "testing": 0, "done": 1, "rejected": 0}
        assert f["by_kind"][1]["pending"] == 1 and f["by_kind"][1]["rejected"] == 1


@pytest.fixture
def client_app():
    from app.web.app import app
    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture
def stub(monkeypatch):
    def _install(rows, items=None, flag=True):
        monkeypatch.setattr(config, "ENABLE_SUGGESTION_STATUS", flag)
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: rows)
        monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r-b2-" + str(id(rows)), "finished_at": "2026-09-15T12:00:00+00:00"})
        monkeypatch.setattr(snapshots, "last_finished_any", lambda: {"run_id": "r-b2-" + str(id(rows)), "finished_at": "2026-09-15T12:00:00+00:00"})
        monkeypatch.setattr(snapshots, "open_verdict_status", lambda: ({}, True))
        monkeypatch.setattr(snapshots, "open_suggestion_status", lambda: (items or {}, True))
        monkeypatch.setattr(snapshots, "offer_details_for", lambda ids, w: {})
        monkeypatch.setattr(snapshots, "campaigns_for", lambda ids, w: {})
    return _install


def sugg_row(**over):
    return ad(name="A", client="Acme", action="cut", suggestion_action="try_concept", suggestion_key="try_concept|Generator Team",
              suggestion_reason="r", suggestion_source="e", suggestion_evidence={**OFFER, "since": "2026-09-09"}, **over)


ITEM = {"id": 3, "client_key": "acme", "identity": "try_concept|Generator Team", "kind": "try_concept",
        "status": "testing", "status_by": "casey", "status_at": "2026-09-15T10:00:00+00:00", "reject_reason": None}


def render_tips(monkeypatch, rows, items, status_flag=True, preview_flag=False) -> str:
    """The Suggested New Ads and Changes table as the client page and the ad page include
    it, over one client's stored rows."""
    from flask import render_template
    from app.web.app import app
    monkeypatch.setattr(config, "ENABLE_SUGGESTION_STATUS", status_flag)
    monkeypatch.setattr(config, "ENABLE_CREATIVE_PREVIEW", preview_flag)
    tips = ads_view.client_tips(rows, window_days=7)
    ads_view.attach_suggestion_status(tips, rows[0].get("client_key"), items if status_flag else {})
    with app.test_request_context("/ad-review?client=Acme&days=7"):
        return render_template("_suggestions.html", tips=tips, collapsed=False)


class TestThePages:
    def test_the_client_page_shows_the_status_control_with_the_saved_state(self, monkeypatch):
        h = render_tips(monkeypatch, [sugg_row()], {"acme|try_concept|Generator Team": ITEM})
        assert '<th scope="col" class="sst">Status</th>' in h
        assert 'class="stf ssf st-testing"' in h and 'data-prev="testing"' in h and 'class="stsel"' in h
        assert '<option value="testing" selected>Testing</option>' in h
        assert '<input type="hidden" name="reason" value=""><input type="hidden" name="note" value="">' in h
        assert '<select name="reason"' not in h and 'class="stact" hidden' in h
        assert 'name="identity" value="try_concept|Generator Team"' in h and 'name="client_key" value="acme"' in h
        assert 'name="next" value="/ad-review?client=Acme&amp;days=7"' in h, "back to the same page"
        assert "casey" in h and "2026-09-15" in h, "who and when"

    def test_a_suggestion_without_an_item_yet_shows_a_dash(self, monkeypatch):
        h = render_tips(monkeypatch, [sugg_row()], {})
        assert '<th scope="col" class="sst">Status</th>' in h and 'class="ssf' not in h

    def test_the_board_hover_names_the_state(self, client_app, stub):
        stub([sugg_row()], {"acme|try_concept|Generator Team": ITEM})
        h = client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")
        assert "&middot; Testing</span>" in h

    def test_off_means_no_column_and_no_control(self, monkeypatch, client_app, stub):
        h = render_tips(monkeypatch, [sugg_row()], {"acme|try_concept|Generator Team": ITEM}, status_flag=False)
        assert 'class="sst"' not in h and 'class="ssf' not in h
        stub([sugg_row()], {"acme|try_concept|Generator Team": ITEM}, flag=False)
        assert "&middot; Testing" not in client_app.get("/?platform=Facebook&bucket=all").data.decode("utf-8")

    def test_cached_rows_are_not_mutated_when_the_status_is_attached(self):
        rows = ads_view.decorate([sugg_row()])
        before = rows[0]["tips"]
        ads_view.with_suggestion_status(rows, {"acme|try_concept|Generator Team": ITEM})
        assert rows[0]["tips"][0]["sstatus"] == ITEM and "sstatus" not in before[0], "new tip dicts, the shared ones untouched"


class TestTheRoute:
    @pytest.fixture
    def recorder(self, monkeypatch):
        calls = []
        monkeypatch.setattr(config, "ENABLE_SUGGESTION_STATUS", True)
        monkeypatch.setattr(snapshots, "is_configured", lambda: True)
        monkeypatch.setattr(snapshots, "set_suggestion_status", lambda ck, ident, fields: calls.append((ck, ident, fields)) or True)
        return calls

    def test_testing_saves_with_who_and_when_and_returns_to_the_page(self, client_app, recorder):
        r = client_app.post("/suggestion-status", data={"client_key": "acme", "identity": "try_concept|Generator Team",
                                                        "status": "testing", "next": "/ad-review?client=Acme"})
        assert r.status_code == 302 and r.headers["Location"].endswith("/ad-review?client=Acme")
        ck, ident, fields = recorder[0]
        assert (ck, ident) == ("acme", "try_concept|Generator Team")
        assert fields["status"] == "testing" and fields["status_by"] == "board" and fields["status_at"].startswith("2026")
        assert fields["reject_reason"] is None

    def test_rejected_needs_a_listed_reason(self, client_app, recorder):
        base = {"client_key": "acme", "identity": "k", "next": "/"}
        assert client_app.post("/suggestion-status", data={**base, "status": "rejected"}).status_code == 400
        assert client_app.post("/suggestion-status", data={**base, "status": "rejected", "reason": "whatever"}).status_code == 400
        r = client_app.post("/suggestion-status", data={**base, "status": "rejected", "reason": "client", "note": "Owner said no"})
        assert r.status_code == 302 and recorder[-1][2]["reject_reason"] == "client" and recorder[-1][2]["reject_note"] == "Owner said no"

    def test_bad_input_is_refused_and_the_return_address_stays_on_site(self, client_app, recorder):
        assert client_app.post("/suggestion-status", data={"client_key": "acme", "identity": "k", "status": "maybe"}).status_code == 400
        assert client_app.post("/suggestion-status", data={"client_key": "", "identity": "k", "status": "done"}).status_code == 400
        r = client_app.post("/suggestion-status", data={"client_key": "acme", "identity": "k", "status": "done", "next": "https://evil.example/x"})
        assert r.status_code == 302 and "evil" not in r.headers["Location"]


class TestTheCreativePreview:
    def test_the_thumbnail_travels_from_meta_to_the_stored_row(self):
        from app.engine.models import Ad
        import inspect
        from app import refresh
        from app.platforms import meta
        assert Ad.__dataclass_fields__["thumbnail_url"].default is None
        assert 'thumbnail_url=cre.get("thumbnail_url")' in inspect.getsource(meta)
        assert '"thumbnail_url": getattr(av.ad, "thumbnail_url", None)' in inspect.getsource(refresh)

    def test_the_reference_cell_carries_the_image_only_with_the_flag(self, monkeypatch):
        assert 'class="thumb"' not in render_tips(monkeypatch, [sugg_row()], {}, preview_flag=False)
        h = render_tips(monkeypatch, [sugg_row()], {}, preview_flag=True)
        assert '<img class="thumb" src="/creative/g1.jpg"' in h and "onerror=" in h, "a dead link hides the image"

    def test_the_thumbnail_sits_under_the_names_and_opens_the_full_creative(self, monkeypatch):
        h = render_tips(monkeypatch, [sugg_row()], {}, preview_flag=True)
        cell = h.split('<td class="tk">', 1)[1].split("</td>", 1)[0]
        assert cell.index('class="pill') < cell.index("Referenced ad") < cell.index('class="rfa"') < cell.index('class="rfc"') < cell.index('class="thumbwrap"'),             "pill, then the reference header, name, campaign, then the image (Sam, 2026-09-16)"
        assert '<a class="thumbwrap" href="/creative/g1/full" data-name="Gen Sale"' in cell
        assert "this.parentNode.style.display='none'" in cell, "a dead link hides the link too, not only the image"

    def test_the_thumbnail_fills_its_column_and_the_page_carries_the_lightbox_once(self, client_app, stub):
        stub([sugg_row(), ad(name="g1", client="Generator Team", action="keep", thumbnail_url="https://cdn.example/t.jpg")])
        h = client_app.get("/ad-review?client=Acme&days=7").data.decode("utf-8")
        assert "table.sug .thumb{display:block;width:100%;max-width:100%" in h
        assert h.count('id="lightbox"') == 1 and 'id="lbvideo"' in h and "a.thumbwrap" in h

    def test_the_full_route_serves_the_real_asset_and_falls_back_to_the_thumbnail(self, client_app, stub, monkeypatch):
        import requests
        from app import creative, meta_live
        from app.web import app as webapp
        rows = [sugg_row(),
                ad(name="g1", client="Generator Team", action="keep", thumbnail_url="https://cdn.example/t.jpg",
                   instagram_media_id="ig1", account_id="123"),
                ad(name="g2", client="Generator Team", action="keep", thumbnail_url="https://cdn.example/t2.jpg",
                   image_hash="h2", account_id="act_123"),
                ad(name="g3", client="Generator Team", action="keep", thumbnail_url="https://cdn.example/t3.jpg")]
        stub(rows)
        webapp._full_cache.clear()
        fetched = []

        class R:
            def __init__(self, ctype):
                self.headers = {"Content-Type": ctype}
                self.content = b"bytes-" + ctype.encode()

            def raise_for_status(self):
                pass
        monkeypatch.setattr(requests, "get", lambda url, timeout=20: fetched.append(url) or R("video/mp4" if url.endswith(".mp4") else "image/jpeg"))
        monkeypatch.setattr(meta_live, "is_configured", lambda: True)
        monkeypatch.setattr(meta_live, "_platform", lambda: object())
        monkeypatch.setattr(creative, "ig_media", lambda platform, mid: {"kind": "video", "url": "https://ig.example/v.mp4"} if mid == "ig1" else None)
        monkeypatch.setattr(creative, "image_urls", lambda platform, acct, hashes: {"h2": {"url": "https://meta.example/full.jpg"}} if acct == "123" else {})
        monkeypatch.setattr(config, "ENABLE_CREATIVE_PREVIEW", False)
        assert client_app.get("/creative/g1/full").status_code == 404, "off"
        monkeypatch.setattr(config, "ENABLE_CREATIVE_PREVIEW", True)
        r = client_app.get("/creative/g1/full")
        assert r.status_code == 200 and r.mimetype == "video/mp4" and fetched[-1] == "https://ig.example/v.mp4", "a video ad serves its MP4"
        r = client_app.get("/creative/g2/full")
        assert r.status_code == 200 and r.mimetype == "image/jpeg" and fetched[-1] == "https://meta.example/full.jpg", "an image ad serves the full-resolution image, act_ stripped"
        r = client_app.get("/creative/g3/full")
        assert r.status_code == 200 and fetched[-1] == "https://cdn.example/t3.jpg", "nothing better known: the thumbnail"
        n = len(fetched)
        assert client_app.get("/creative/g1/full").status_code == 200 and len(fetched) == n, "served from the process cache"
        assert client_app.get("/creative/nope/full").status_code == 404

    def test_the_route_serves_the_stored_link_once_and_hides_the_rest(self, client_app, stub, monkeypatch):
        import requests
        from app.web import app as webapp
        rows = [sugg_row(), ad(name="g1", client="Generator Team", action="keep", thumbnail_url="https://cdn.example/t.jpg")]
        stub(rows)
        webapp._thumb_cache.clear()
        fetched = []

        class R:
            content = b"\xff\xd8jpeg"
            headers = {"Content-Type": "image/jpeg"}

            def raise_for_status(self):
                pass
        monkeypatch.setattr(requests, "get", lambda url, timeout=10: fetched.append(url) or R())
        monkeypatch.setattr(config, "ENABLE_CREATIVE_PREVIEW", False)
        assert client_app.get("/creative/g1.jpg").status_code == 404, "off"
        monkeypatch.setattr(config, "ENABLE_CREATIVE_PREVIEW", True)
        r = client_app.get("/creative/g1.jpg")
        assert r.status_code == 200 and r.mimetype == "image/jpeg" and r.data == b"\xff\xd8jpeg"
        assert client_app.get("/creative/g1.jpg").status_code == 200 and fetched == ["https://cdn.example/t.jpg"], "served from the process cache"
        assert client_app.get("/creative/A.jpg").status_code == 404, "an ad without a stored link"
        assert client_app.get("/creative/nope.jpg").status_code == 404


class TestAlignedSections:
    def test_every_kind_s_table_shares_one_column_plan(self, monkeypatch):
        from tests.test_ads_view import ad as _ad
        from tests.test_final_suggestion import OFFER, CREATIVE
        rows = [sugg_row(), _ad(name="B", client="Acme", action="cut", suggestion_action="creative_approach", suggestion_key="creative_approach|AirWest",
                                suggestion_reason="r", suggestion_source="e", suggestion_evidence={**CREATIVE, "since": "2026-09-09"})]
        h = render_tips(monkeypatch, rows, {}, status_flag=True)
        tables = h.split('<table class="sug">')[1:]
        assert len(tables) == 2
        plans = [t.split("<colgroup>", 1)[1].split("</colgroup>", 1)[0] for t in tables]
        assert plans[0] == plans[1] and plans[0].count("<col ") == 5, "five columns with the Status column, identical on both"
        h2 = render_tips(monkeypatch, rows, {}, status_flag=False)
        assert h2.split("<colgroup>", 1)[1].split("</colgroup>", 1)[0].count("<col ") == 4
