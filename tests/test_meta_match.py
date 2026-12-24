from __future__ import annotations

import pytest

from app.platforms import meta_match as mm


def acct(num, name):
    return {"id": f"act_{num}", "account_id": num, "name": name}


PORTFOLIO = [
    acct("111111111111111", "Air Rescue Pros - Example Agency"),
    acct("222222222222222", "Air Rescue HVAC"),
    acct("333333333333333", "S & S Heating and Cooling"),
    acct("444444444444444", "ha.inc"),
    acct("555555555555555", "HVAC U"),
    acct("666666666666666", "Jonas Electric Inc."),
    acct("777777777777777", "Nova Contractors - Dana"),
    acct("888888888888888", "Nova Contractor-Oscar"),
]


# ---- the substring bugs that shipped in an earlier pass -----------------------

@pytest.mark.parametrize("client", ["Moss Bros", "Bluejay", "Hale Point Plumbing & Electrical"])
def test_short_keys_do_not_substring_match(client):
    m = mm.resolve(client, None, PORTFOLIO, overrides={})
    assert not m.matched, f"{client} wrongly matched {m.account_names}"
    assert m.confidence == mm.UNMATCHED


def test_generic_account_name_matches_nothing():
    """'HVAC U' reduces to a single short token and once matched half the board."""
    for client in ("Dalton Air Heating & Cooling", "Marco Delgado", "Fox Cooling"):
        m = mm.resolve(client, None, PORTFOLIO, overrides={})
        assert "HVAC U" not in m.account_names


# ---- ambiguity must be refused, not guessed ----------------------------------

def test_two_plausible_accounts_are_ambiguous_not_guessed():
    m = mm.resolve("Nova Contractor", None, PORTFOLIO, overrides={})
    assert m.confidence == mm.AMBIGUOUS
    assert not m.matched
    assert "needs a human" in m.reason


def test_ambiguous_still_explains_itself():
    m = mm.resolve("Nova Contractor", None, PORTFOLIO, overrides={})
    assert m.reason


# ---- the board's own number --------------------------------------------------

def test_board_account_number_wins():
    m = mm.resolve("Anything At All", "111111111111111", PORTFOLIO, overrides={})
    assert m.confidence == mm.BOARD_ID
    assert m.account_ids == ("111111111111111",)


def test_malformed_board_number_is_named_as_such():
    m = mm.resolve("Garage Team OH", "12345678", PORTFOLIO, overrides={})
    assert not m.matched
    assert "not a valid Meta id" in m.reason


def test_board_number_absent_from_portfolio_says_so():
    m = mm.resolve("Bluejay", "100000000000003", PORTFOLIO, overrides={})
    assert not m.matched
    assert "not in the portfolio" in m.reason


@pytest.mark.parametrize("value,ok", [
    ("100000000000003", True), ("1000000000000004", True),
    ("12345678", False), ("10000000000000005", False), ("", False), (None, False),
])
def test_account_id_validity(value, ok):
    assert mm.is_valid_account_id(value) is ok


# ---- the override file owns its clients --------------------------------------

def test_override_beats_a_wrong_board_number():
    ov = {"qtv heating and cooling": {"account_id": "666666666666666", "tier": "verified_two_signals"}}
    m = mm.resolve("QTV Heating and Cooling", "1000000000000006", PORTFOLIO, overrides=ov)
    assert m.confidence == mm.OVERRIDE
    assert m.account_ids == ("666666666666666",)


def test_override_naming_an_invisible_account_is_reported_not_silent():
    ov = {"x": {"account_id": "999999999999999", "tier": "probable"}}
    m = mm.resolve("X", None, PORTFOLIO, overrides=ov)
    assert not m.matched
    assert "cannot see it" in m.reason


def test_shipped_map_file_is_loadable_and_sane():
    ov = mm.load_overrides()
    assert ov, "data/meta_account_map.json failed to load"
    for client, v in ov.items():
        assert mm.is_valid_account_id(v["account_id"]), f"{client} has a malformed id"
        assert not client.startswith("_")


# ---- exact match -------------------------------------------------------------

def test_exact_normalised_name():
    m = mm.resolve("Jonas Electric", None, PORTFOLIO, overrides={})
    assert m.confidence == mm.NAME_EXACT
    assert m.account_ids == ("666666666666666",)


def test_name_strict_is_flagged_for_human_review():
    m = mm.resolve("Jonas Electric", None, PORTFOLIO, overrides={})
    assert not m.needs_human
    amb = mm.resolve("Nova Contractor", None, PORTFOLIO, overrides={})
    assert amb.needs_human
