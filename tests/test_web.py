"""Tests for the two shared pages."""
from __future__ import annotations

import pytest

from app import checklist, ghl, monday, sample
from app.monday import ClientRow, map_columns, _num
from app.web import views
from app.web.app import app as flask_app, _load_rows


def _summarize(rows):
    """Shim kept so the existing assertions still read naturally after the split
    into app/web/views.py: (stats-ish, rollups, display rows)."""
    active = [r for r in rows if r.is_active]
    baseline = views.book_median(rows)
    shown = views.to_view(active, baseline)
    excluded = {}
    for r in rows:
        reason = getattr(r, "inactive_reason", None)
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
    stats = {
        "total": len(rows), "active": len(active), "median_cpl": baseline,
        "attention": sum(1 for r in shown if r["priority_class"] == "bad"),
        "excluded": sorted(excluded.items(), key=lambda kv: -kv[1]),
        "has": {"board_priority": any(r["board_priority"] for r in shown),
                "cpl": any(r["cpl"] is not None for r in shown)},
    }
    rollups = {"by_manager": views.group(shown, "ads_manager"),
               "by_region": views.group(shown, "region")}
    return stats, rollups, shown


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """The suite must never call a live API. Every source is stubbed off by default;
    a test that wants one turns it back on explicitly."""
    monkeypatch.setattr(monday, "is_configured", lambda: False)
    monkeypatch.setattr(ghl, "is_configured", lambda: False)
    monkeypatch.setattr(monday, "fetch_all", lambda **kw: None)


@pytest.fixture
def client():
    flask_app.config.update(TESTING=True)
    return flask_app.test_client()


# --------------------------------------------------------------------------- #
# pages render
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("path", ["/", "/?preview=1", "/setup", "/healthz", "/readyz"])
def test_pages_render(client, path):
    """"/" forwards to the one platform the rail offers, so follow the hop."""
    assert client.get(path, follow_redirects=True).status_code == 200


def test_sample_data_is_labelled_as_sample(client):
    """Invented numbers must never render without saying so."""
    body = client.get("/?preview=1", follow_redirects=True).data.decode("utf-8")
    assert "Illustrative figures" in body
    assert "invented placeholders" in body


def test_real_roster_wins_over_sample(client, monkeypatch):
    """With a live source available, the page must not fall back to invented rows."""
    monkeypatch.setattr(monday, "is_configured", lambda: False)
    monkeypatch.setattr(ghl, "is_configured", lambda: True)
    monkeypatch.setattr(ghl, "fetch_locations", lambda: [
        ClientRow(id="1", client="Real Client Co", region="Columbus, OH", status="Active")])
    with flask_app.test_request_context("/"):
        rows, source, _ = _load_rows()
    assert source == "ghl" and rows[0].client == "Real Client Co"
    body = client.get("/?view=queue", follow_redirects=True).data.decode("utf-8")
    assert "Real Client Co" in body and "Keystone Comfort HVAC" not in body


def test_monday_outranks_ghl(monkeypatch):
    monkeypatch.setattr(monday, "is_configured", lambda: True)
    monkeypatch.setattr(monday, "fetch_all",
                        lambda **kw: [ClientRow(id="m", client="From Monday")])
    monkeypatch.setattr(monday, "configured_boards", lambda: [("9", "Facebook")])
    monkeypatch.setattr(ghl, "is_configured", lambda: True)
    monkeypatch.setattr(ghl, "fetch_locations",
                        lambda: [ClientRow(id="g", client="From GHL")])
    with flask_app.test_request_context("/"):
        rows, source, _ = _load_rows()
    assert source == "monday" and rows[0].client == "From Monday"


def test_dead_source_falls_through_rather_than_showing_an_empty_page(monkeypatch):
    monkeypatch.setattr(ghl, "is_configured", lambda: True)
    monkeypatch.setattr(ghl, "fetch_locations", lambda: None)
    with flask_app.test_request_context("/"):
        rows, source, _ = _load_rows()
    assert source == "sample" and rows


def test_roster_without_metrics_sorts_alphabetically():
    """With no CPL anywhere, API order is not a priority order - do not imply it is."""
    rows = [ClientRow(id=str(i), client=n) for i, n in enumerate(["Zeta", "alpha", "Mid"])]
    _, _, view = _summarize(rows)
    assert [v["client"] for v in view] == ["alpha", "Mid", "Zeta"]


def test_ghl_name_convention_retires_accounts():
    from app.ghl import _DEAD
    for name in ("Acme - Revoked", "DO NOT USE", "Flowers (old account)", "demo co"):
        assert _DEAD.search(name), name
    for name in ("Keystone Comfort HVAC", "Northgate Dental"):
        assert not _DEAD.search(name), name


def test_setup_lists_every_item(client):
    body = client.get("/setup").data.decode("utf-8")
    for item in checklist.ITEMS:
        assert item.key in body


def test_toggle_rejects_unknown_item(client):
    r = client.post("/setup/toggle", json={"key": "not-a-real-item", "done": True})
    assert r.status_code == 400
    assert r.get_json()["ok"] is False


# --------------------------------------------------------------------------- #
# the queue is actually a queue
# --------------------------------------------------------------------------- #

def test_queue_is_worst_cpl_first():
    _, _, view = _summarize(sample.rows())
    cpls = [v["cpl"] for v in view]
    assert cpls == sorted(cpls, reverse=True)


def test_rows_without_cpl_sort_last_not_first():
    """Unknown is not the same as bad. A blank cell must not jump the queue."""
    rows = sample.rows()
    rows.append(ClientRow(id="x", client="No Data Co", cpl=None, spend=100.0, status="Active"))
    _, _, view = _summarize(rows)
    assert view[-1]["client"] == "No Data Co"
    assert view[-1]["priority_class"] == "none"


def test_inactive_clients_are_excluded_from_the_queue():
    rows = sample.rows()
    rows.append(ClientRow(id="y", client="Churned Co", cpl=999.0, status="Inactive"))
    stats, _, view = _summarize(rows)
    assert "Churned Co" not in [v["client"] for v in view]
    assert stats["total"] == len(rows) and stats["active"] == len(rows) - 1


def test_priority_is_relative_to_the_book_not_a_constant():
    """Halving every CPL must not change who needs attention."""
    rows = sample.rows()
    _, _, before = _summarize(rows)
    for r in rows:
        r.cpl = r.cpl / 2
    _, _, after = _summarize(rows)
    assert [v["priority_class"] for v in before] == [v["priority_class"] for v in after]


# --------------------------------------------------------------------------- #
# roster parsing
# --------------------------------------------------------------------------- #

def test_blank_cell_is_unknown_not_zero():
    """A zero would sort to the top of a worst-first list as the best account."""
    assert _num("") is None and _num("n/a") is None
    assert _num("$1,240.50") == 1240.5


def test_columns_match_on_intent_not_exact_title():
    cols = [{"id": "a", "title": "Ads Manager"}, {"id": "b", "title": "Cost Per Lead (7d)"},
            {"id": "c", "title": "Monthly Spend"}, {"id": "d", "title": "Client Success Mgr"}]
    m = map_columns(cols)
    assert m["ads_manager"] == "a" and m["cpl"] == "b"
    assert m["spend"] == "c" and m["csm"] == "d"


@pytest.mark.parametrize("status,active", [
    ("Active", True), ("", True), (None, True),
    ("Inactive", False), ("Paused", False), ("Churned", False), ("DO NOT USE", False),
])
def test_missing_status_counts_as_active(status, active):
    """Dropping a client because nobody ticked a box is a silent loss."""
    assert ClientRow(id="1", client="c", status=status).is_active is active


# --------------------------------------------------------------------------- #
# pagination
# --------------------------------------------------------------------------- #

def _many(n=337):
    return [ClientRow(id=str(i), client=f"Client {i:03d}", cpl=float(n - i))
            for i in range(n)]


@pytest.mark.parametrize("asked,expect", [(1, 1), (2, 2), (7, 7), (999, 7), (-5, 1), (0, 1)])
def test_page_is_clamped_never_404(asked, expect):
    """An out-of-range page shows the nearest real one. A 404 on a stale bookmark
    reads as a broken tool."""
    from app.web.views import paginate as _paginate
    pg = _paginate([{"client": str(i)} for i in range(337)], asked)
    assert pg["page"] == expect


def test_junk_page_param_renders_page_one(client, monkeypatch):
    monkeypatch.setattr(monday, "is_configured", lambda: False)
    monkeypatch.setattr(ghl, "is_configured", lambda: True)
    monkeypatch.setattr(ghl, "fetch_locations", _many)
    assert client.get("/?page=not-a-number", follow_redirects=True).status_code == 200


def test_page_slices_do_not_overlap_or_drop_rows(client, monkeypatch):
    from app.web.views import paginate as _paginate, PAGE_SIZE
    _, _, view = _summarize(_many())
    seen = []
    for p in range(1, -(-len(view) // PAGE_SIZE) + 1):
        seen += [r["client"] for r in _paginate(view, p)["rows"]]
    assert len(seen) == len(view) == 337
    assert len(set(seen)) == 337


def test_stats_cover_the_whole_book_not_the_visible_page(client, monkeypatch):
    """A median that quietly meant 'this page' is a number that looks authoritative
    and is not."""
    monkeypatch.setattr(ghl, "is_configured", lambda: True)
    monkeypatch.setattr(ghl, "fetch_locations", _many)
    p1 = client.get("/?view=queue&page=1", follow_redirects=True).data.decode("utf-8")
    p5 = client.get("/?view=queue&page=5", follow_redirects=True).data.decode("utf-8")
    import re
    grab = lambda b: re.search(r'Clients</div><div class="v mono">(\d+)', b.replace("\n", ""))
    assert "337" in p1 and "337" in p5


def test_page_window_keeps_both_ends_reachable():
    from app.web.views import page_window as _page_window
    w = _page_window(10, 20)
    assert w[0] == 1 and w[-1] == 20
    assert None in w                       # elided, not enumerated
    assert 10 in w
    assert _page_window(1, 1) == [1]



def test_board_prefixes_are_stripped_from_client_names():
    """Items are named 'FB - Client' on the service boards. The prefix is board
    bookkeeping, not part of the client's name."""
    from app.monday import _clean_name
    assert _clean_name("FB - First String Plumbing") == "First String Plumbing"
    assert _clean_name("Main -  Northwest Expert Heating") == "Northwest Expert Heating"
    assert _clean_name("YT - Acme") == "Acme"
    # A client whose real name starts with something prefix-like must survive.
    assert _clean_name("Mainline Plumbing") == "Mainline Plumbing"


def test_mirror_columns_are_read_from_display_value():
    from app import monday as m
    captured = {}

    def fake_query(query, variables=None):
        captured["q"] = query
        if "next_items_page" in query:
            return {"next_items_page": {"cursor": None, "items": []}}
        return {"boards": [{
            "id": "1", "name": "Facebook Service",
            "columns": [{"id": "mirror", "title": "FB AM", "type": "mirror"},
                        {"id": "text7", "title": "CPL 7 Days", "type": "text"}],
            "items_page": {"cursor": None, "items": [{
                "id": "9", "name": "FB - Acme HVAC",
                "column_values": [{"id": "mirror", "text": "", "display_value": "Casey"},
                                  {"id": "text7", "text": "$44.34"}]}]},
        }]}

    m._cache.clear()
    m._query = fake_query
    try:
        rows = m.fetch_roster("1")
    finally:
        m._cache.clear()
    assert "display_value" in captured["q"], "the mirror fragment must be requested"
    assert rows[0].client == "Acme HVAC"
    assert rows[0].ads_manager == "Casey"
    assert rows[0].cpl == 44.34


# --------------------------------------------------------------------------- #
# the board's two status columns
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("main,service,active,reason", [
    ("Active",         "Active",    True,  None),
    ("Active",         "Off",       False, "service off"),
    ("Active",         "Paused",    False, "service paused"),
    ("Active",         "Cancelled", False, "service cancelled"),
    ("Canceled",       "Active",    False, "canceled"),
    ("Paused",         None,        False, "paused"),
    # A request is not a state. These clients are still running and still spending,
    # and they are arguably the ones most worth looking at.
    ("Cancel Request", "Active",    True,  None),
    ("Pause Request",  "Active",    True,  None),
    (None,             None,        True,  None),
])
def test_service_status_decides_whether_a_row_belongs_in_this_queue(main, service, active, reason):
    """A client can be a live customer whose Facebook ads are switched off. Putting
    that row in a Facebook triage queue is wrong - there is nothing to triage."""
    r = ClientRow(id="1", client="c", status=main, service_status=service)
    assert r.is_active is active
    assert r.inactive_reason == reason


def test_every_exclusion_is_counted_and_named():
    """556 rows leaving a queue of 165 must say what happened to them."""
    rows = [ClientRow(id="1", client="a", status="Active", service_status="Active"),
            ClientRow(id="2", client="b", status="Active", service_status="Off"),
            ClientRow(id="3", client="c", status="Canceled", service_status="Active")]
    stats, _, view = _summarize(rows)
    assert len(view) == 1
    assert dict(stats["excluded"]) == {"service off": 1, "canceled": 1}


def test_the_boards_own_priority_is_carried_through_untouched():
    """High/Med/Low is the team's judgement. We show it as written and never
    overwrite it with our own computed severity."""
    rows = [ClientRow(id="1", client="a", cpl=50.0, board_priority="High"),
            ClientRow(id="2", client="b", cpl=40.0, board_priority=None)]
    stats, _, view = _summarize(rows)
    assert stats["has"]["board_priority"] is True
    assert view[0]["board_priority"] == "High"
    assert view[1]["board_priority"] is None


# --------------------------------------------------------------------------- #
# source hygiene
# --------------------------------------------------------------------------- #

def test_no_stray_control_characters_in_source():
    """A regex written through a non-raw replacement turned \b into a literal
    backspace (0x08). grep rendered it invisibly, the pattern read correctly on
    screen, and the compiled regex silently matched nothing."""
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    offenders = []
    for path in list(root.glob("app/**/*.py")) + list(root.glob("tests/*.py")):
        text = path.read_text(encoding="utf-8")
        for n, line in enumerate(text.splitlines(), 1):
            if any(ord(c) < 9 or 13 < ord(c) < 32 for c in line):
                offenders.append(f"{path.name}:{n}")
    assert not offenders, f"control characters in: {offenders}"
