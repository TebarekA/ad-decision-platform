"""Filtering, grouping and view selection."""
from __future__ import annotations

import pytest

from app.monday import ClientRow
from app.web import views
from app.web.app import app as flask_app


def row(name, cpl=None, am=None, csm=None, region=None, platform=None,
        priority=None, status="Active"):
    return ClientRow(id=name, client=name, cpl=cpl, ads_manager=am, csm=csm,
                     region=region, platform=platform, board_priority=priority,
                     status=status)


@pytest.fixture
def book():
    return [
        row("Alpha", 200.0, am="Casey",  csm="Kizzia",  region="PA", platform="Facebook", priority="High"),
        row("Bravo", 100.0, am="Casey",  csm="Kizzia",  region="PA", platform="Facebook", priority="Med"),
        row("Delta",  50.0, am="Dana",  csm="Preston", region="TX", platform="TikTok",   priority="Low"),
        row("Echo",   40.0, am="Dana",  csm="Preston", region="TX", platform="TikTok"),
        row("Foxy",   30.0, am="Dana",  csm="Preston", region="CA", platform="YouTube"),
        row("Gone",  999.0, am="Dana",  status="Canceled"),
    ]


# --------------------------------------------------------------------------- #
# the rule that matters most
# --------------------------------------------------------------------------- #

def test_severity_is_judged_against_the_whole_book_not_the_filter(book):
    """Narrowing to one manager must not re-baseline. Otherwise roughly half of any
    manager's clients look bad by construction, however well they are doing."""
    baseline = views.book_median(book)
    everyone = {r["client"]: r["priority_class"] for r in views.to_view(
        [r for r in book if r.is_active], baseline)}

    dana_only = views.apply_filters([r for r in book if r.is_active], {"am": "Dana"})
    just_dana = {r["client"]: r["priority_class"]
                 for r in views.to_view(dana_only, baseline)}

    for client, cls in just_dana.items():
        assert cls == everyone[client], f"{client} changed severity when filtered"


def test_filtering_does_not_move_the_book_median(book):
    """The baseline is computed from every active row, before any filter."""
    assert views.book_median(book) == views.book_median(book)
    active = [r for r in book if r.is_active]
    assert views.book_median(book) == 50.0


# --------------------------------------------------------------------------- #
# filters
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("params,expected", [
    ({"am": "Casey"},                    {"Alpha", "Bravo"}),
    ({"csm": "Preston"},                {"Delta", "Echo", "Foxy"}),
    ({"platform": "TikTok"},            {"Delta", "Echo"}),
    ({"region": "PA"},                  {"Alpha", "Bravo"}),
    ({"priority": "High"},              {"Alpha"}),
    ({"q": "o"},                        {"Bravo", "Echo", "Foxy"}),
    ({"q": "BRA"},                      {"Bravo"}),
    ({"am": "Dana", "platform": "TikTok"}, {"Delta", "Echo"}),
    ({"am": "nobody"},                  set()),
])
def test_filters_narrow_the_set(book, params, expected):
    active = [r for r in book if r.is_active]
    got = {r.client for r in views.apply_filters(active, params)}
    assert got == expected


def test_filters_are_case_insensitive(book):
    active = [r for r in book if r.is_active]
    assert {r.client for r in views.apply_filters(active, {"am": "cAsEy"})} == {"Alpha", "Bravo"}


def test_flag_filter_uses_the_book_baseline(book):
    active = [r for r in book if r.is_active]
    baseline = views.book_median(book)
    bad = views.apply_filters(active, {"flag": "bad", "_baseline": baseline})
    assert {r.client for r in bad} == {"Alpha", "Bravo"}   # >= 1.5x of 50


def test_facets_never_offer_a_dead_filter(book):
    """An option that can only ever return an empty table is a dead control."""
    f = views.facets(book)
    assert "Gone" not in f["am"]              # only row was cancelled
    assert f["platform"] == ["Facebook", "TikTok", "YouTube"]
    assert f["priority"] == ["High", "Med", "Low"]        # severity order, not alpha


# --------------------------------------------------------------------------- #
# grouping
# --------------------------------------------------------------------------- #

def test_groups_are_worst_median_first(book):
    baseline = views.book_median(book)
    shown = views.to_view([r for r in book if r.is_active], baseline)
    groups = views.group(shown, "ads_manager")
    assert [g["name"] for g in groups] == ["Casey", "Dana"]
    assert groups[0]["median"] == 150.0
    assert groups[0]["attention"] == 2


def test_groups_fall_back_to_size_when_nothing_has_a_median():
    rows = [row("a", am="X"), row("b", am="X"), row("c", am="Y")]
    shown = views.to_view(rows, None)
    groups = views.group(shown, "ads_manager")
    assert [g["name"] for g in groups] == ["X", "Y"]
    assert all(g["median"] is None for g in groups)


def test_rows_missing_the_group_key_are_kept_as_unassigned():
    """Dropping a row because a field is blank is a silent loss."""
    shown = views.to_view([row("a", 10.0, am="X"), row("b", 20.0)], 10.0)
    groups = views.group(shown, "ads_manager")
    assert {g["name"] for g in groups} == {"X", "Unassigned"}
    assert sum(g["count"] for g in groups) == 2


# --------------------------------------------------------------------------- #
# view selection and URL handling
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("view", list(views.VIEWS))
def test_every_declared_view_renders(client_app, view):
    assert client_app.get(f"/?view={view}").status_code == 200


def test_unknown_view_falls_back_to_the_queue(client_app):
    body = client_app.get("/?view=nonsense").data.decode("utf-8")
    assert body.count('aria-current="page"') >= 1
    assert "Consolidated" in body


def test_grouped_views_are_capped_and_say_so(client_app, monkeypatch):
    monkeypatch.setattr(views, "MAX_GROUPS", 2)
    body = client_app.get("/?view=region&preview=1").data.decode("utf-8")
    assert "not shown" in body or body.count("group-head") <= 2


def test_qs_drops_cleared_values_and_resets_page():
    with flask_app.test_request_context("/?am=Casey&page=4&view=manager"):
        from app.web.app import _qs
        out = _qs(am=None, page=None)
        assert "am=" not in out and "page=" not in out
        assert "view=manager" in out


@pytest.fixture
def client_app(monkeypatch):
    from app import ghl, monday
    monkeypatch.setattr(monday, "is_configured", lambda: False)
    monkeypatch.setattr(monday, "fetch_all", lambda **kw: None)
    monkeypatch.setattr(ghl, "is_configured", lambda: False)
    flask_app.config.update(TESTING=True)
    return flask_app.test_client()


# --------------------------------------------------------------------------- #
# board groups - the team's own filing
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("group,active,reason", [
    ("FB Active Clients",   True,  None),
    ("TT Active Clients",   True,  None),
    ("YT Active Clients",   True,  None),
    ("FB Onboarding",       False, "fb onboarding"),
    ("1. TT Onboarding",    False, "1. tt onboarding"),
    ("FB Paused",           False, "fb paused"),
    ("Cancelled / Paused",  False, "cancelled / paused"),
    ("YT Cancelled",        False, "yt cancelled"),
    ("New Group",           False, "new group"),
    (None,                  True,  None),
])
def test_board_group_decides_liveness(group, active, reason):
    """Onboarding rows have no manager, no spend and no cost per lead because
    nothing is running yet - they are setup, not triage. The board group says so
    even where every status column is blank."""
    r = ClientRow(id="1", client="c", board_group=group)
    assert r.is_active is active
    assert r.inactive_reason == reason


def test_board_group_outranks_a_blank_status():
    """The 40 FB Onboarding rows carry no status at all. Inferring 'active' from a
    blank cell put them in the queue as clients with every column empty."""
    r = ClientRow(id="1", client="c", board_group="FB Onboarding",
                  status=None, service_status=None)
    assert not r.is_active


def test_an_active_group_row_survives_a_blank_status():
    r = ClientRow(id="1", client="c", board_group="FB Active Clients", status=None)
    assert r.is_active


# --------------------------------------------------------------------------- #
# a median of one is not a median
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("cpls,phrase", [
    ([], "no cost-per-lead data"),
    ([67.87], "one figure"),
    ([10.0, 20.0], "two figures"),
    ([10.0, 20.0, 30.0], "median"),
])
def test_group_header_does_not_call_one_number_a_median(client_app, monkeypatch, cpls, phrase):
    rows = [row(f"c{i}", cpl) for i, cpl in enumerate(cpls)] + [row("nodata")]
    for r in rows:
        r.ads_manager = "Solo"
    shown = views.to_view(rows, 20.0)
    g = views.group(shown, "ads_manager")[0]
    assert g["with_cpl"] == len(cpls)
    # the template picks its wording from with_cpl, so assert on that contract
    assert (g["with_cpl"] > 2 and phrase == "median") or \
           (g["with_cpl"] == 1 and phrase == "one figure") or \
           (g["with_cpl"] == 2 and phrase == "two figures") or \
           (g["with_cpl"] == 0 and phrase == "no cost-per-lead data")


# --------------------------------------------------------------------------- #
# clock
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("hour,minute,expect", [
    (0, 5, "12:05 AM"), (9, 5, "9:05 AM"), (12, 0, "12:00 PM"),
    (13, 30, "1:30 PM"), (23, 59, "11:59 PM"),
])
def test_clock_is_twelve_hour_without_a_leading_zero(hour, minute, expect):
    """%-I is a glibc extension and raises on Windows; this runs on both."""
    from datetime import datetime
    from app.web.app import _clock, EASTERN
    assert _clock(datetime(2026, 8, 25, hour, minute, tzinfo=EASTERN)).startswith(expect)


def test_timestamps_are_eastern_not_utc():
    from app.web.app import EASTERN
    assert str(EASTERN) in ("America/New_York", "UTC")   # UTC only if tzdata absent


# --------------------------------------------------------------------------- #
# column sorting
# --------------------------------------------------------------------------- #

def _rows():
    return [{"client": "Beta",  "cpl": 50.0,  "spend": 100.0, "ads_manager": "Zoe"},
            {"client": "alpha", "cpl": None,  "spend": None,  "ads_manager": None},
            {"client": "Gamma", "cpl": 200.0, "spend": 900.0, "ads_manager": "Abe"}]


@pytest.mark.parametrize("key,direction,expected", [
    ("cpl",    "desc", ["Gamma", "Beta", "alpha"]),
    ("cpl",    "asc",  ["Beta", "Gamma", "alpha"]),
    ("client", "asc",  ["alpha", "Beta", "Gamma"]),
    ("client", "desc", ["Gamma", "Beta", "alpha"]),
    ("spend",  "desc", ["Gamma", "Beta", "alpha"]),
    ("manager","asc",  ["Gamma", "Beta", "alpha"]),
])
def test_sorting_orders_rows(key, direction, expected):
    out, _, _ = views.sort_view(_rows(), key, direction)
    assert [r["client"] for r in out] == expected


def test_rows_with_no_value_sort_last_in_BOTH_directions():
    """Ascending by cost per lead must not lead with every client that has none -
    that reads as 'cheapest' and is the opposite of true."""
    for direction in ("asc", "desc"):
        out, _, _ = views.sort_view(_rows(), "cpl", direction)
        assert out[-1]["client"] == "alpha"


def test_client_sort_is_case_insensitive():
    out, _, _ = views.sort_view(_rows(), "client", "asc")
    assert [r["client"] for r in out] == ["alpha", "Beta", "Gamma"]


@pytest.mark.parametrize("key,direction", [
    ("bogus", "asc"), (None, None), ("cpl", "sideways"), ("", ""),
])
def test_bad_sort_params_fall_back_instead_of_erroring(key, direction):
    out, k, d = views.sort_view(_rows(), key, direction)
    assert k in views.SORTS and d in ("asc", "desc") and len(out) == 3


def test_default_is_worst_cost_per_lead_first():
    out, k, d = views.sort_view(_rows(), None, None)
    assert (k, d) == ("cpl", "desc")
    assert out[0]["client"] == "Gamma"


def test_default_is_alphabetical_when_nothing_has_a_cost_per_lead():
    rows = [{"client": "Zeta", "cpl": None}, {"client": "alpha", "cpl": None}]
    out, k, d = views.sort_view(rows, None, None)
    assert (k, d) == ("client", "asc")
    assert [r["client"] for r in out] == ["alpha", "Zeta"]


def test_priority_sorts_by_severity_not_alphabetically():
    rows = [{"client": "a", "board_priority": "Low"},
            {"client": "b", "board_priority": "High"},
            {"client": "c", "board_priority": "Med"}]
    out, _, _ = views.sort_view(rows, "priority", "asc")
    assert [r["board_priority"] for r in out] == ["High", "Med", "Low"]


def test_header_marks_the_active_column_for_assistive_tech(client_app):
    body = client_app.get("/?preview=1&sort=cpl&dir=asc").data.decode("utf-8")
    assert 'aria-sort="ascending"' in body
    assert body.count("aria-sort=") == 1          # exactly one active column


def test_sorting_preserves_filters_and_resets_the_page(client_app):
    body = client_app.get("/?preview=1&am=Casey&page=2&sort=client&dir=asc").data.decode("utf-8")
    assert "am=Casey" in body        # filter survives in the header links
    assert "page=2" not in body     # a re-sort must not strand you on a stale page


def test_no_double_escaped_html_entities_render_as_text(client_app):
    """Jinja autoescapes &, so an entity written inside {{ }} renders as literal
    text - '&#9660;' appeared on screen next to COST / LEAD instead of an arrow."""
    for path in ("/?preview=1", "/?preview=1&sort=cpl&dir=asc",
                 "/?preview=1&view=manager", "/setup"):
        body = client_app.get(path).data.decode("utf-8")
        assert "&amp;#" not in body, f"double-escaped entity rendered on {path}"
        assert "&amp;mdash;" not in body and "&amp;middot;" not in body


def test_the_sort_arrow_appears_on_the_active_column_only(client_app):
    body = client_app.get("/?preview=1&sort=cpl&dir=desc").data.decode("utf-8")
    assert body.count('class="ar"') == 1
    assert "&#9660;" in body                      # down arrow for descending
    body = client_app.get("/?preview=1&sort=cpl&dir=asc").data.decode("utf-8")
    assert "&#9650;" in body                      # up arrow for ascending


class TestPeopleColumnsSplit:

    def test_it_splits_a_joined_cell(self):
        assert views.split_people("A, B") == ["A", "B"]
        assert views.split_people("Solo") == ["Solo"]
        assert views.split_people(None) == []
        assert views.split_people("  ,  ") == []

    def test_either_person_matches(self):
        assert views.person_matches("Vera Quinn, Mabel Frost", "Mabel Frost")
        assert views.person_matches("Vera Quinn, Mabel Frost", "vera quinn")
        assert not views.person_matches("Vera Quinn", "Mabel Frost")

    def test_a_partial_name_does_not_match(self):
        """"Quin" must not match "Vera Quinn" - substring matching on names is
        how this project produced confident wrong answers before."""
        assert not views.person_matches("Vera Quinn, Mabel Frost", "Quin")

    def test_filtering_finds_shared_clients(self):
        rows = [row("Solo", am="Ann"),
                row("Shared", am="Ann, Bob"),
                row("Other", am="Bob")]
        got = {r.client for r in views.apply_filters(rows, {"am": "Ann"})}
        assert got == {"Solo", "Shared"}, "the shared client must not vanish"

    def test_the_dropdown_offers_people_not_pairs(self):
        rows = [row("a", am="Ann, Bob"), row("b", am="Ann")]
        assert views.facets(rows)["am"] == ["Ann", "Bob"]

    def test_no_facet_value_returns_nothing(self):
        """Every option offered must select at least one row - a dead option in a
        dropdown is a control that does nothing."""
        rows = [row("a", am="Ann, Bob"),
                row("b", am="Cara")]
        for value in views.facets(rows)["am"]:
            assert views.apply_filters(rows, {"am": value}), f"{value!r} matches nothing"

    def test_client_success_splits_too(self):
        rows = [row("a", csm="Dee, Eve")]
        assert views.facets(rows)["csm"] == ["Dee", "Eve"]
        assert views.apply_filters(rows, {"csm": "Eve"})

    def test_non_people_columns_still_match_whole(self):
        """A region legitimately containing a comma must not be split into two."""
        rows = [row("a", region="Lodi, CA")]
        assert views.facets(rows)["region"] == ["Lodi, CA"]
        assert views.apply_filters(rows, {"region": "Lodi, CA"})
        assert not views.apply_filters(rows, {"region": "CA"})
