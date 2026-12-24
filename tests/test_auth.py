"""The login, and the scope it enforces.

Also runs with TESTING off, because app.py's guard deliberately steps aside under
TESTING so the 500 older tests do not each have to sign in. That makes this file the
ONLY place the guard is exercised - if it is deleted, nothing protects the board.
"""
from __future__ import annotations

import pytest

from app import auth, config
from app.web.app import app as flask_app


@pytest.fixture
def live(monkeypatch):
    """A client with the login ON and the guard armed."""
    monkeypatch.setattr(config, "ENABLE_LOGIN", True)
    flask_app.config.update(TESTING=False)
    yield flask_app.test_client()
    flask_app.config.update(TESTING=True)


class TestTheGuard:
    def test_the_board_is_not_public(self, live):
        r = live.get("/?platform=Facebook")
        assert r.status_code == 302 and "/login" in r.headers["Location"]

    def test_the_change_history_is_not_public(self, live):
        assert live.get("/changes").status_code == 302

    def test_sweepz_is_not_public(self, live):
        """It names clients and their spend."""
        assert live.get("/sweepz").status_code == 302

    def test_healthz_stays_open(self, live):
        """A health check behind a login is a health check that always fails."""
        assert live.get("/healthz").status_code == 200

    def test_a_wrong_password_does_not_sign_you_in(self, live):
        assert live.post("/login", data={"username": "admin", "password": "nope"}).status_code == 401

    def test_admin_signs_in(self, live):
        r = live.post("/login", data={"username": "admin", "password": "admin.demo"})
        assert r.status_code == 302
        assert live.get("/healthz").status_code == 200

    def test_the_next_parameter_cannot_leave_the_site(self, live):
        """An open redirect on a login form is the one mistake a prototype should
        still not make."""
        r = live.post("/login", data={"username": "admin", "password": "admin.demo",
                                      "next": "//evil.example/"})
        assert not r.headers["Location"].startswith("//evil.example")


class TestCredentials:
    def test_there_is_an_admin_and_one_login_per_manager(self):
        assert auth.USERS["admin"].is_admin
        assert len(auth.USERS) == len(auth.MANAGERS) + 1

    def test_a_manager_is_scoped_to_their_own_name(self):
        u = auth.USERS["maya.grant"]
        assert not u.is_admin and u.manager == "Maya Grant"

    def test_accented_names_get_a_typeable_username(self):
        """Two managers carry an n-tilde. A username nobody can enter is no login."""
        assert "ana.nunez" in auth.USERS
        assert auth.USERS["ana.nunez"].manager == "Ana Núñez"

    def test_authenticate_rejects_a_blank_password(self):
        assert auth.authenticate("admin", "") is None
        assert auth.authenticate("", "") is None


class TestScope:
    """A manager sees their own book, and no control that would show anybody else's."""

    def test_a_manager_loses_the_by_ads_manager_breakdown(self, live):
        live.post("/login", data={"username": "maya.grant",
                                  "password": "maya.grant.demo"})
        h = live.get("/?platform=Facebook&view=queue").data.decode("utf-8")
        assert ">By ads manager<" not in h

    def test_an_admin_keeps_it(self, live):
        live.post("/login", data={"username": "admin", "password": "admin.demo"})
        h = live.get("/?platform=Facebook&view=queue").data.decode("utf-8")
        assert ">By ads manager<" in h


class TestTheLoginSwitchedOff:
    """The shipped state for this phase: no login, one shared admin view.

    Off is the DEFAULT, so these run on the plain fixture with no monkeypatching -
    if someone flips the default to on, these fail and say so.
    """

    @pytest.fixture
    def openboard(self):
        assert not config.ENABLE_LOGIN, "the login ships OFF for this phase"
        flask_app.config.update(TESTING=False)
        yield flask_app.test_client()
        flask_app.config.update(TESTING=True)

    def test_the_board_needs_no_sign_in(self, openboard):
        assert openboard.get("/?platform=Facebook&view=queue").status_code == 200

    def test_the_change_history_needs_no_sign_in(self, openboard):
        assert openboard.get("/changes").status_code == 200

    def test_the_viewer_is_the_admin(self, openboard):
        """Everything the admin saw before the login existed: the by-manager
        breakdown, the ads-manager filter, and the Ads manager columns."""
        h = openboard.get("/?platform=Facebook&view=queue").data.decode("utf-8")
        assert ">By ads manager<" in h

    def test_no_sign_out_control_is_offered(self, openboard):
        """There is no session to end, and a control that leads nowhere is worse
        than no control."""
        h = openboard.get("/?platform=Facebook&view=queue").data.decode("utf-8")
        # The markup, not the words: "Sign out" also appears in a CSS comment.
        assert 'action="/logout"' not in h
        assert 'class="sidefoot whoami"' not in h

    def test_the_change_history_link_survives(self, openboard):
        """It hangs off `user`, which is still the admin - the link must not have
        disappeared with the sign-out block."""
        h = openboard.get("/?platform=Facebook&view=queue").data.decode("utf-8")
        assert "Change history" in h

    def test_an_old_login_bookmark_lands_on_the_board(self, openboard):
        r = openboard.get("/login")
        assert r.status_code == 302 and "/login" not in r.headers["Location"]

    def test_posting_to_login_cannot_start_a_session(self, openboard):
        """The form is gone, but the route is not - and with the login off it must
        not be a way back in."""
        r = openboard.post("/login", data={"username": "admin", "password": "admin.demo"})
        assert r.status_code == 302
        assert "/login" not in r.headers["Location"]
