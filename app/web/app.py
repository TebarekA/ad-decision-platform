"""Dashboard web service. Runs as the Railway `web` service."""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone
from statistics import median
from typing import Optional
from urllib.parse import urlencode

from flask import (Flask, abort, g, jsonify, redirect, render_template, request,
                   session, url_for)
from jinja2 import Undefined

from app import auth, checklist, config, ghl, meta_live, monday, sample, snapshots, store
from app import settings, verdict_engine
from app import status as verdict_status
from app import targets as client_targets
from app.web import ad_view, ads_view, changes_view, nav, trends_view, views

log = logging.getLogger("web")


def configure_logging() -> bool:
    """One root handler per process, at LOG_LEVEL. Returns True if it added one."""
    root = logging.getLogger()
    if root.handlers:
        return False
    logging.basicConfig(level=config.LOG_LEVEL,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return True


configure_logging()

# The team is in Pennsylvania and New Jersey; UTC timestamps on an ops board get
# mentally re-subtracted every time they are read. Falls back to UTC rather than
# failing if the zone database is missing from the image.
try:
    from zoneinfo import ZoneInfo
    EASTERN = ZoneInfo("America/New_York")
except Exception:                                    # pragma: no cover
    log.warning("web: no tz database - timestamps will read in UTC")
    EASTERN = timezone.utc


def _now_local() -> datetime:
    return datetime.now(EASTERN)


def _swept_local(iso: Optional[str]) -> Optional[str]:
    """A stored UTC timestamp as the team reads it: Eastern, with the zone named.

    They are in Pennsylvania and New Jersey. A UTC time on an ops header gets
    mentally re-subtracted every time it is read, and the whole point of the line is
    to answer "how fresh is this" at a glance.
    """
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(EASTERN)
    return f"{local.strftime('%d %b')}, {_clock(local)}"


def _clock(dt: datetime) -> str:
    """3:47 PM ET. Built by hand because %-I is a glibc extension that raises on
    Windows, and this code runs on both."""
    hour = dt.hour % 12 or 12
    suffix = "AM" if dt.hour < 12 else "PM"
    zone = dt.strftime("%Z") or "ET"
    return f"{hour}:{dt.minute:02d} {suffix} {zone}"

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
# The cookie is the whole session store, so it at least should not travel where it
# does not have to. Railway terminates TLS, so Secure is safe here.
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

# Pull the rosters once at process start so the first visitor does not pay for them.
# Fails quietly and logs - a cold cache costs a slow page, never a failed boot.
if monday.is_configured():
    monday.warm()


def _sweeper() -> None:
    """Run the live-data sweep on a schedule from inside the web process.

    There is no worker service on Railway today, so without this the board has no
    live data at all. Safe under gunicorn's two workers because refresh.run_once
    takes a database lease first: the loser logs that it skipped and does nothing.
    """
    import threading
    import time as _time

    from app import refresh

    # Stagger the first pass. Two workers booting together would otherwise race for
    # the lease at the same instant, and a sweep during boot competes with the very
    # first page load.
    _time.sleep(20 + (os.getpid() % 20))
    while True:
        try:
            # Every configured window, in order. 7 first because that is the one the
            # board opens on and the one the team works to; 30 follows for the
            # longer-history signals. Sequential rather than interleaved so a single
            # lease covers the lot and the two never half-update against each other.
            # One lease for the whole cycle. Per-window leases left a gap the other
            # gunicorn worker walked into, so both swept the same book.
            summaries = refresh.run_cycle()
            blocked: set = set()
            for window, summary in zip(config.SNAPSHOT_WINDOWS, summaries):
                log.info("web: sweep %dd %s", window, summary)
                blocked |= {"lease_held", "lease_lost"} & set(summary.get("skipped") or {})
            # A cycle that did NOT run gets a short retry, not the full interval.
            # A deploy kills the sweep mid-run; the next container then finds the
            # lease still held and, sleeping an hour, turned one killed sweep into
            # ninety minutes of stale data on the board.
            wait = config.SNAPSHOT_RETRY_SECONDS if blocked else config.SNAPSHOT_INTERVAL_SECONDS
            if not blocked and config.ENABLE_EMAIL_UPDATES:
                try:
                    log.info("web: email updates %s", _send_due_emails())
                except Exception:
                    log.exception("web: email updates raised")
            if blocked:
                why = "retrying"
                if not config.DISABLE_SWEEP_SPACING:
                    last = snapshots.last_finished_any()
                    at = snapshots.parse_ts((last or {}).get("finished_at")) if last else None
                    wait, why = refresh.wait_after_blocked(datetime.now(timezone.utc), at,
                                                           config.SNAPSHOT_INTERVAL_SECONDS,
                                                           config.SNAPSHOT_RETRY_SECONDS)
                log.info("web: cycle did not run (%s) - %s, next try in %ds",
                         ", ".join(sorted(blocked)), why, wait)
        except Exception:
            log.exception("web: sweep raised")
            wait = config.SNAPSHOT_RETRY_SECONDS
        _time.sleep(wait)


if config.ENABLE_WEB_REFRESH and config.ENABLE_SNAPSHOT_REFRESH:
    import threading

    threading.Thread(target=_sweeper, name="meta-sweeper", daemon=True).start()
    log.info("web: background sweep on, every %ds, %dd window",
             config.SNAPSHOT_INTERVAL_SECONDS, config.SNAPSHOT_WINDOW_DAYS)
elif config.ENABLE_WEB_REFRESH:
    log.warning("web: ENABLE_WEB_REFRESH is on but ENABLE_SNAPSHOT_REFRESH is off - "
                "no sweep will run and the board will show no live data")


@app.context_processor
def _shell():
    """The rail is on every page, so it is injected rather than passed per route."""
    # active_platform decides which nav entry is highlighted. Every entry under Ads
    # Mgmt shares the page key "dashboard", so the key alone cannot tell them apart.
    eng = _engine()
    return {"nav_sections": nav.sections(),
            "active_platform": (request.args.get("platform") or "").strip() or None,
            "platform_label": nav.platform_label,
            "today": _now_local().strftime("%d %b %Y"),
            "engine": eng, "v2_on": eng == "v2", "engine_label": verdict_engine.label(eng),
            "engines": settings.ENGINE_LABEL, "role_prefix": verdict_engine.role_prefix(eng),
            "actionable_actions": sorted(verdict_engine.ACTIONABLE_ALL),
            # one plain-English line per numeric column header, on hover
            "colhelp": ads_view.colhelp,
            "reject_reasons": list(verdict_status.REJECT_REASONS.items()),
            "status_on": config.ENABLE_VERDICT_STATUS,
            # the window a page opens on; links omit it and forms drop it when it is this one
            "default_window": config.SNAPSHOT_WINDOW_DAYS}


# --- template filters --------------------------------------------------------
#: Reachable without signing in. Everything else needs a session, including /sweepz -
#: it names clients and their spend.
# The POST is as open as the form - guarding it would redirect the sign-in attempt
# back to the sign-in page, which looks exactly like a wrong password.
_OPEN = {"login", "login_post", "logout", "static", "healthz"}


#: Where a viewer's engine choice lives. The session cookie, so it is THEIRS and it
#: lasts exactly as long as their browser session - not a stored row that one click
#: pointed every other viewer at.
ENGINE_SESSION_KEY = "engine"


def _engine() -> str:
    """The verdict engine THIS VIEWER sees, decided once per request.

    Their own choice if they made one this session; otherwise the default, which is
    the current verdicts (settings.default_engine). So every page opens on Current -
    a new visit, a new browser, a colleague's screen - and a viewer who picks Phase 2
    keeps Phase 2 for the rest of their session, across every page they navigate to.
    Anything unrecognised in the cookie reads as the default rather than as the other
    engine.
    """
    eng = getattr(g, "_engine", None)
    if eng is None:
        eng = settings.normalize_engine(session.get(ENGINE_SESSION_KEY)) or settings.default_engine()
        g._engine = eng
    return eng


def _role_prefix() -> str:
    return verdict_engine.role_prefix(_engine())


def _engine_items(items: list) -> list:
    """Status items belonging to the engine on show: the v1 pair or the v2 pair."""
    want_v2 = _engine() == "v2"
    return [i for i in items if ((i.get("role") or "primary").startswith("v2_")) == want_v2]


def current_user():
    """Who is looking.

    With the login switched off (config.ENABLE_LOGIN, the state for this phase) this
    is always the ADMIN - so every scope check, every column gate and every view list
    downstream reads exactly as the admin's own view did before the login existed.
    One place decides it, rather than an `if ENABLE_LOGIN` beside each of them.
    """
    if not config.ENABLE_LOGIN:
        return auth.USERS["admin"]
    return auth.USERS.get(session.get("u", ""))


def _session_user():
    """The signed-in user, or None. Distinct from current_user(): this one answers
    "is there a session to sign out of", which is false when the login is off."""
    if not config.ENABLE_LOGIN:
        return None
    return auth.USERS.get(session.get("u", ""))


@app.before_request
def _require_login():
    if not config.ENABLE_LOGIN:
        return None
    if request.endpoint in _OPEN or request.endpoint is None:
        return None
    if current_user() is None:
        # The 500-odd existing tests predate the login and assert on page CONTENT, not
        # on the guard. Making every one of them sign in first would be a large diff
        # that tests the login once and the fixtures 500 times. So the guard steps
        # aside under TESTING when no session is set, and tests/test_auth.py exercises
        # it directly with TESTING off - the guard, the scope and the redirect.
        if app.config.get("TESTING"):
            return None
        return redirect(url_for("login", next=request.full_path))
    return None


@app.context_processor
def _user_ctx():
    u = current_user()
    # Two different questions, and templates must not conflate them: is_admin gates
    # what only the admin gets (the ads-manager filter, the by-manager view), while
    # is_manager gates what a SCOPED account loses (the Ads manager columns - every
    # row would carry their own name). With no user at all - TESTING - neither fires,
    # so the anonymous board keeps its full column set.
    # `show_signout` is the only thing that asks whether a SESSION exists. Kept apart
    # from `user` on purpose: `user` is the effective viewer, which templates use for
    # things every viewer gets (the Change history link), while the rail's "signed in
    # as / Sign out" block must vanish entirely when there is nothing to sign out of.
    return {"user": u, "is_admin": bool(u and u.is_admin),
            "is_manager": bool(u and u.role == "manager"),
            "show_signout": _session_user() is not None}


@app.get("/login")
def login():
    # Switched off: the route stays reachable so an old bookmark lands on the board
    # rather than on a form that cannot do anything.
    if not config.ENABLE_LOGIN or current_user() is not None:
        return redirect(url_for("index"))
    return render_template("login.html", page="login", error=None,
                           next=request.args.get("next", ""))


@app.post("/login")
def login_post():
    if not config.ENABLE_LOGIN:
        return redirect(url_for("index"))
    u = auth.authenticate(request.form.get("username", ""), request.form.get("password", ""))
    if u is None:
        # One message for both halves. See auth.authenticate.
        return render_template("login.html", page="login", next=request.form.get("next", ""),
                               error="That username and password do not match."), 401
    session["u"] = u.username
    nxt = request.form.get("next") or ""
    # Only ever a path on this host. An open redirect on a login form is the one
    # mistake a prototype login should still not make.
    if nxt.startswith("/") and not nxt.startswith("//"):
        return redirect(nxt)
    return redirect(url_for("index"))


@app.post("/logout")
def logout():
    session.clear()
    # Nowhere to sign out TO when the login is off, so it lands on the board.
    return redirect(url_for("login" if config.ENABLE_LOGIN else "index"))


def _scope_rows(rows):
    """Board rows this user may see. Admin sees everything."""
    u = current_user()
    if u is None or u.is_admin or not u.manager:
        return rows
    return [r for r in rows if views.person_matches(getattr(r, "ads_manager", None), u.manager)]


def _scope_ads(rows):
    """Stored ad rows this user may see. Same rule, applied to ad_current."""
    u = current_user()
    if u is None or u.is_admin or not u.manager:
        return rows
    return [r for r in rows if views.person_matches(r.get("ads_manager"), u.manager)]


def _views_for_user():
    """The breakdowns this user is offered.

    A manager loses "By ads manager": grouped by the only manager they can see it is
    one group with a header, and offering the others would be a permissions hole
    wearing a dropdown.
    """
    u = current_user()
    if u is None or u.is_admin:
        return views.VIEWS
    return {k: v for k, v in views.VIEWS.items() if k != "manager"}


@app.template_filter("age")
def _age(iso):
    """How long an ad has been running, in the coarsest unit that is still true.

    The engine's 24h gate turns on this, so "6h" and "9d" have to be tellable apart
    at a glance - "0.25 days" reads as a rounding artefact.
    """
    if not iso:
        return "&mdash;"
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return "&mdash;"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
    if hours < 1:
        return "new"
    if hours < 48:
        return f"{hours:.0f}h"
    return f"{hours / 24:.0f}d"


@app.template_filter("dtlocal")
def _dtlocal(iso):
    """A stored timestamp with date AND time, in the team's own zone.

    The change history's date column: "when was this detected" is the sweep's own
    clock, and two changes on the same day are different events, so the date alone
    is not an answer."""
    return _swept_local(iso) or "&mdash;"


@app.template_filter("shortdate")
def _shortdate(iso):
    """A stored timestamp as a date the team reads, in their own zone."""
    if not iso:
        return "&mdash;"
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return "&mdash;"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(EASTERN).strftime("%d %b")


def _number(v) -> Optional[float]:
    """A value these filters can format, or None.

    None AND Jinja's Undefined both become None. A row that is missing a key is a
    dash, never a 500: the templates read stored rows whose columns arrive over time
    - `last_edited_at` did not exist yesterday - and a board that white-screens
    because one field has not been swept yet is worse than a board with a gap in it.
    """
    if v is None or isinstance(v, Undefined):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


@app.template_filter("money")
def _money(v) -> str:
    v = _number(v)
    return "—" if v is None else f"${v:,.2f}"


@app.template_filter("money0")
def _money0(v) -> str:
    v = _number(v)
    return "—" if v is None else f"${v:,.0f}"


@app.template_filter("pct")
def _pct(v) -> str:
    """Already-scaled percentage (2.9 renders as 2.9%). Two decimals because a
    click-through rate rounded to whole numbers is 0% or 1% for most of this book."""
    v = _number(v)
    return "—" if v is None else f"{v:,.2f}%"


@app.template_filter("num")
def _num(v) -> str:
    v = _number(v)
    return "—" if v is None else f"{v:,.0f}"


@app.template_filter("priority_class")
def _priority_class(value) -> str:
    """Board priority -> a safe, known CSS class. Never interpolate the raw value."""
    return views.priority_class(value)


@app.template_filter("verdict")
def _verdict(action: str) -> str:
    """Raw action token -> the label an ads manager reads."""
    return ads_view.label(action)


@app.template_filter("format_as")
def _format_as(v, fmt: str) -> str:
    """Format by name, so one template macro can render money and percentages both.

    An unknown name renders the raw value rather than raising - a typo in a template
    must not take the whole board down.
    """
    fn = {"money": _money, "money0": _money0, "pct": _pct, "num": _num}.get(fmt)
    if fn is None:
        log.warning("web: unknown format %r in a template", fmt)
        return "—" if v is None else str(v)
    return fn(v)


@app.template_global("row_totals")
def _row_totals(rows):
    """Footer totals for whatever list a template is about to render.

    Exposed as a template global rather than passed per view because every grouped
    view renders one table per group, and each of those needs its own footer. Passing
    them in would mean the route computing a list of totals whose order had to stay
    in step with the group list - a second thing to keep in sync for no gain.
    """
    return views.row_totals(rows)


@app.template_global("ad_url")
def _ad_url(account_id, ad_id, platform=None, campaign_id=None, adset_id=None):
    """Deep link into the platform's own manager for one ad: Meta Ads Manager, or the
    Google Ads UI at the ad's ad group (Google has no stable per-ad URL). None when
    it cannot be built."""
    if (platform or "meta") == "google_ads":
        from app.platforms.google_ads import ads_url
        return ads_url(account_id, campaign_id, adset_id)
    if platform == "tiktok":
        from app.platforms.tiktok import ads_url as tiktok_url
        return tiktok_url(account_id)
    from app.platforms.meta import ads_manager_url
    return ads_manager_url(account_id, ad_id)


PLATFORM_DISPLAY = {"meta": "Meta Ads Manager", "google_ads": "Google Ads", "tiktok": "TikTok Ads Manager"}
PLATFORM_SHORT = {"meta": "Meta", "google_ads": "Google", "tiktok": "TikTok"}


@app.template_global("platform_short")
def _platform_short(platform):
    return PLATFORM_SHORT.get(platform or "meta", PLATFORM_SHORT["meta"])


def _live_name(label: Optional[str]) -> str:
    """The short name of the platform the board's live columns belong to: the tab's
    platform, Meta on the consolidated view (whose live columns are Meta's)."""
    return _platform_short(_platform_key(label) if label else "meta")


@app.template_global("platform_display")
def _platform_display(platform):
    """"meta" -> "Meta Ads Manager", "google_ads" -> "Google Ads", "tiktok" -> "TikTok Ads
    Manager", for link titles. Named so it never collides with the pages'
    `platform_name` label variable."""
    return PLATFORM_DISPLAY.get(platform or "meta", PLATFORM_DISPLAY["meta"])


def _connected_platforms() -> set:
    """The platform keys with a credential behind them - what the rail can answer for."""
    out = {"meta"} if meta_live.is_configured() else set()
    for pkey in ("google_ads", "tiktok"):
        if config.is_configured(pkey):
            out.add(pkey)
    return out


def _platform_key(label: Optional[str]) -> str:
    """The stored platform key for a board label, Meta when the label names nothing."""
    return snapshots.platform_key(label) or "meta"


@app.template_global("qs")
def _qs(**overrides) -> str:
    """The current query string with fields replaced.

    Empty values are dropped, so a cleared filter leaves no trace in the URL - and
    every caller that changes the result set also passes page=None, because page 4
    of a list that just shrank to 12 rows is a blank screen.
    """
    args = {k: v for k, v in request.args.items() if v}
    for k, v in overrides.items():
        if v in (None, "", False):
            args.pop(k, None)
        else:
            args[k] = v
    return ("?" + urlencode(args)) if args else "?"


# --- data --------------------------------------------------------------------
def _load_rows() -> tuple[list, str, str]:
    if request.args.get("preview") == "1":
        return sample.rows(), "sample", ""

    if monday.is_configured():
        rows = monday.fetch_all()
        if rows:
            return rows, "monday", ", ".join(l for _, l in monday.configured_boards())
        log.warning("web: Monday returned nothing - falling through to GHL")

    if ghl.is_configured():
        rows = ghl.fetch_locations()
        if rows:
            return rows, "ghl", "Go High Level"
        log.warning("web: GHL fetch failed - falling through to sample rows")

    return sample.rows(), "sample", ""


def _live_stats(shown: list, live_baseline: Optional[float],
                window: int) -> dict:
    """What the live columns actually cover, stated rather than implied.

    `covered` is the outcome. A board showing live headers with covered=0 is the
    green-but-broken state - the feature looks shipped and every cell is an em dash -
    so the number is on the page, not only in a log.
    """
    # Coverage is reported against the rows a Meta snapshot could ever belong to.
    # Counting against every row shown would read "5 of 183" while 73 of those are
    # TikTok and YouTube clients - a complete sweep looking like a broken one.
    reachable = [r for r in shown if snapshots.platform_key(r.get("platform")) in _connected_platforms()]
    covered = [r for r in reachable if r.get("live_status") == "ok"]
    stale = [r for r in covered if r.get("live_stale")]
    caps = [r["live_captured_at"] for r in covered if r.get("live_captured_at")]
    unmatched = sum(1 for r in reachable if r.get("live_status") == "unmatched")
    no_ads = sum(1 for r in reachable if r.get("live_status") == "no_ads")
    spend = sum(r["live_spend"] for r in covered if r.get("live_spend") is not None)
    # The board's own figures for EXACTLY the clients that have live data. Comparing
    # a live median over 83 Facebook clients against a board median over all 183 rows
    # would put two different populations side by side and call the difference a gap.
    board_cpls = sorted(r["cpl"] for r in covered if r.get("cpl") is not None)
    board_spend = sum(r["spend"] for r in covered if r.get("spend") is not None)
    # Which ad platforms simply have no API connected. Read from config rather than
    # hard-coded, so the message corrects itself the day a credential arrives instead
    # of telling someone a platform is unavailable after we have connected it.
    blocked = []
    if not config.is_configured("tiktok"):
        blocked.append("TikTok")
    if not config.is_configured("google_ads"):
        blocked.append("Google")
    # And which ARE connected, as (board label, shown name) pairs so the no-API
    # banner can point at each of them. The rail's own list, so the two agree.
    connected = [(label, nav.platform_label(label)) for label in nav.visible_platforms()]
    return {
        "blocked_platforms": blocked,
        "connected_platforms": connected,
        "board_cpl_here": median(board_cpls) if board_cpls else None,
        "board_spend_here": board_spend or None,
        "board_cpl_count": len(board_cpls),
        # `configured` = we read the snapshot store at all.
        # `on`         = this view actually HAS live data, so the live columns and
        #                medians are worth rendering. On the Google and TikTok tabs
        #                every one of those cells can only ever be an em dash, and
        #                four columns of nothing is noise rather than honesty - the
        #                reason gets said once, in a sentence.
        "configured": True,
        "on": len(covered) > 0,
        "covered": len(covered),
        "of": len(reachable),
        "other_service": len(shown) - len(reachable),
        "stale": len(stale),
        "unmatched": unmatched,
        "no_ads": no_ads,
        "none": sum(1 for r in reachable if r.get("live_status") == "none"),
        # The median of the SHOWN set, like the three beside it. live_baseline is the
        # whole book pre-filter - correct for judging severity, wrong to display
        # under a label that says "median of N", because filtering moved the other
        # three and left this one still.
        "median_cpl": views.live_median(shown, "live_cpl"),
        "book_median_cpl": live_baseline,
        "median_cpm": views.live_median(shown, "live_cpm"),
        "median_ctr": views.live_median(shown, "live_ctr"),
        "median_opt_in": views.live_median(shown, "live_opt_in"),
        "spend": spend or None,
        "needs_action": sum(r["live_needs_action"] for r in covered
                            if r.get("live_needs_action")) or 0,
        "captured_at": max(caps) if caps else None,
        "window": window,
    }


def _stats(all_active: list, shown: list, baseline: Optional[float], rows_all: list) -> dict:
    """Counts describe what is on screen; the baseline describes the whole book."""
    excluded: dict[str, int] = {}
    for r in rows_all:
        reason = getattr(r, "inactive_reason", None)
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
    spend_total = sum(r["spend"] for r in shown if r["spend"] is not None)
    return {
        "total": len(rows_all),
        "active": len(all_active),
        "shown": len(shown),
        "median_cpl": baseline,
        "attention": sum(1 for r in shown if r["priority_class"] == "bad"),
        "spend": spend_total or None,
        "clients": len({(r["client"] or "").lower() for r in shown}),
        "has": {
            "cpl": any(r["cpl"] is not None for r in shown),
            "spend": any(r["spend"] is not None for r in shown),
            "csm": any(r["csm"] for r in shown),
            "platform": len({r["platform"] for r in shown if r["platform"]}) > 1,
            "spread": any(r["spread"] for r in shown),
            "board_priority": any(r["board_priority"] for r in shown),
        },
        "excluded": sorted(excluded.items(), key=lambda kv: -kv[1]),
    }


# --- routes ------------------------------------------------------------------
#: Rows per page. 50 is the default because it is a screen and a bit - long enough to
#: see a pile, short enough that the column header is still near the top of it.
PAGE_SIZES = (25, 50, 100, 200)


def _per() -> int:
    """Rows per page from the query string, clamped to the offered set."""
    try:
        want = int(request.args.get("per", 50))
    except ValueError:
        return 50
    return want if want in PAGE_SIZES else 50


@app.get("/healthz")
def healthz():
    """Liveness only."""
    return jsonify(status="ok", env=config.ENV_NAME), 200


@app.get("/readyz")
def readyz():
    """What this deploy can actually reach. Names of missing env vars only - never
    values. Separate from /healthz so a missing credential is visible without
    failing the liveness probe and rolling the deploy back."""
    blocked = config.blocked_integrations()
    return jsonify(ready=not blocked, blocked=blocked,
                   missing=config.credential_status()), 200


def refresh_lease_name() -> str:
    """The sweep's lease name, read from the sweep itself rather than retyped here.
    A second literal would silently diverge and /sweepz would report on a lease
    nothing takes."""
    from app.refresh import LEASE
    return LEASE


@app.get("/sweepz")
def sweepz():
    """What the live-data sweep last actually DID."""
    if not snapshots.is_configured():
        return jsonify(configured=False,
                       reason="SUPABASE_URL / SUPABASE_SERVICE_KEY not set"), 200
    window = config.SNAPSHOT_WINDOW_DAYS
    run = snapshots.last_run(window)
    stored = snapshots.latest_by_client(window)
    by_status: dict[str, int] = {}
    for row in stored.values():
        k = row.get("status") or "unknown"
        by_status[k] = by_status.get(k, 0) + 1
    # "Running", "finished" and "died halfway" are three different states that all
    # leave accounts_written null. Saying which one it is here is the whole point of
    # a run log - otherwise a container killed mid-sweep reads exactly like a sweep
    # that visited every client and stored nothing.
    lease = snapshots.lease_state(refresh_lease_name())
    lease_live = snapshots.lease_is_live(lease)
    if run and run.get("finished_at"):
        run_state = "finished"
    elif snapshots.abandoned_run(run, lease_live):
        run_state = "abandoned"
    elif run:
        run_state = "running"
    else:
        run_state = "never_run"

    return jsonify(
        configured=True,
        window_days=window,
        sweep_enabled=config.ENABLE_SNAPSHOT_REFRESH,
        sweep_in_web=config.ENABLE_WEB_REFRESH,
        columns_disabled=config.DISABLE_LIVE_COLUMNS,
        stored_clients=len(stored),
        by_status=by_status,
        stale=sum(1 for r in stored.values() if snapshots.is_stale(r.get("captured_at"))),
        run_state=run_state,
        lease_live=lease_live,
        lease=lease,
        last_run=run,
    ), 200


def _client_board() -> dict:
    source = None
    window = _window()
    rows_all, source, label = _load_rows()
    rows_all = _scope_rows(rows_all)
    active = [r for r in rows_all if r.is_active]

    # The threshold comes from the WHOLE book, before filtering. Re-baselining on the
    # filtered set would make roughly half of any one manager's clients look bad by
    # construction, however well they are doing.
    baseline = views.book_median(rows_all)

    # Stored live data, read in one call. The sweep in app/refresh.py is the only
    # writer; nothing on the request path talks to Meta.
    snaps: dict = {}
    live_baseline = None
    # Never on the sample board. Those clients are invented; joining them to real
    # stored figures would both mean nothing and put a real client's spend on a page
    # whose whole banner says the numbers are placeholders.
    store_on = (source != "sample" and not config.DISABLE_LIVE_COLUMNS
                and snapshots.is_configured())
    if store_on:
        snaps = verdict_engine.resolve_snaps(
            snapshots.latest_by_client(window, platform=_platform_key(request.args.get("platform"))), _engine())
        # Same rule as the board baseline: computed over the WHOLE book, before any
        # filter, and only ever from Meta's own numbers.
        live_baseline = views.live_book_median(rows_all, snaps)

    params = dict(request.args)
    if source != "monday":
        params.pop("platform", None)
    params["_baseline"] = baseline
    # The status filter must classify exactly as the pill does, or "Needs work"
    # returns a different set from the rows showing red.
    params["_snaps"] = snaps
    params["_live_baseline"] = live_baseline
    filtered = views.apply_filters(active, params)
    shown = views.to_view(filtered, baseline, snaps=snaps,
                          live_baseline=live_baseline,
                          stale_fn=snapshots.is_stale)
    default_sort = "live_cpl" if snaps else "cpl"
    shown, sort_key, sort_dir = views.sort_view(
        shown, request.args.get("sort") or default_sort,
        request.args.get("dir") or "desc")
    return {"rows_all": rows_all, "source": source, "label": label, "active": active, "baseline": baseline,
            "snaps": snaps, "live_baseline": live_baseline, "shown": shown, "sort_key": sort_key,
            "sort_dir": sort_dir, "window": window, "store_on": store_on}


@app.get("/export/clients.csv")
def export_clients():
    """The client board as shown - the same filters and order - as a file."""
    from flask import Response
    b = _client_board()
    body = ads_view.clients_csv(b["shown"], bool(b["snaps"]), platform_name=_live_name(request.args.get("platform")))
    name = f"clients-{b['window']}d-{_now_local().strftime('%Y%m%d-%H%M')}.csv"
    return Response(body, mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/")
def index():
    # A platform page IS its ad list. Opening Meta should show Meta's ads, because
    # that is the level the work happens at - cutting and scaling is per ad. The
    # client roll-up is a view tab on the same page, not a different destination.
    platform = (request.args.get("platform") or "").strip() or None
    # Home goes to the one platform the rail offers. Without this a bare / renders the
    # consolidated board, which is no longer reachable from the rail - a page you can
    # land on and cannot navigate back to. `preview` and any explicit view are left
    # alone so the sample board and direct links still work.
    if (platform is None and nav.DEFAULT_PLATFORM
            and not request.args.get("preview") and not request.args.get("view")):
        # Carry the rest of the query string across. Redirecting to a bare
        # ?platform=Facebook would silently drop a filter, a sort or a page number
        # off any link into the board that did not name a platform.
        return redirect(url_for("index", platform=nav.DEFAULT_PLATFORM,
                                **{k: v for k, v in request.args.items()
                                   if k != "platform"}))
    window = _window()
    offers_ads = (platform is not None
                  and snapshots.platform_key(platform) in _connected_platforms()
                  and _ad_data_available()
                  and request.args.get("preview") != "1")
    requested = request.args.get("view")
    if offers_ads and (requested or "ads") in views.AD_VIEWS:
        return _render_ads(platform, nav.platform_label(platform), window,
                           view=(requested or "ads"))

    b = _client_board()
    rows_all, source, label, active, baseline = b["rows_all"], b["source"], b["label"], b["active"], b["baseline"]
    snaps, live_baseline, shown, sort_key, sort_dir = b["snaps"], b["live_baseline"], b["shown"], b["sort_key"], b["sort_dir"]

    view_key = request.args.get("view", "queue")
    if view_key not in views.CLIENT_VIEWS:
        view_key = "queue"
    group_attr = views.VIEWS[view_key][1]
    group_param = views.VIEWS[view_key][2]

    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1                                     # junk page param shows page 1

    groups, pg, groups_held = None, None, 0
    if group_attr:
        groups = views.group(shown, group_attr)
        groups_held = max(0, len(groups) - views.MAX_GROUPS)
        groups = groups[:views.MAX_GROUPS]
    else:
        pg = views.paginate(shown, page, _per())

    # Every ad under its client, for the expandable client view. Deliberately built
    # from the whole stored set: a client's totals describe the client, not whichever
    # slice of their ads a filter happens to leave.
    client_ads, ad_sort, ad_dir, ad_facets = None, None, None, None
    if (view_key == "queue" and snaps and not config.DISABLE_LIVE_COLUMNS
            and snapshots.is_configured()
            and (platform is None or snapshots.platform_key(platform) in _connected_platforms())):
        all_ads = _scope_ads([dict(r) for r in _decorated_ads(window, _platform_key(platform))])
        ads_view.attach_status(all_ads, _status_items(), datetime.now(timezone.utc), current_user(),
                               role_prefix=_role_prefix())
        # Totals come from the WHOLE set; only the list you see is filtered. A client's
        # spend is the client's, not the spend of whichever four ads a bucket left.
        client_ads = ads_view.by_client(all_ads)
        ad_params = {**request.args,
                     "bucket": (request.args.get("bucket") or "all"),
                     "q": request.args.get("adq") or ""}
        kept = {id(r) for r in ads_view.apply_filters(all_ads, ad_params)}
        ad_sort = request.args.get("adsort") or "urgency"
        if ad_sort not in ads_view.SORTS:
            ad_sort = "urgency"
        ad_dir = "asc" if request.args.get("addir") == "asc" else None
        for g in client_ads.values():
            g["shown"], g["ad_sort"], g["ad_dir"] = ads_view.sort_rows(
                [a for a in g["ads"] if id(a) in kept], ad_sort, ad_dir)
        _attach_explanations([a for g in client_ads.values() for a in g["shown"]], window)
        ad_dir = next(iter(client_ads.values()))["ad_dir"] if client_ads else "desc"
        ad_facets = ads_view.facets(all_ads)

    stats = _stats(active, shown, baseline, rows_all)
    no_api_tab = (platform is not None
                  and _platform_key(platform) not in _connected_platforms()
                  and b["store_on"])
    stats["live"] = (_live_stats(shown, live_baseline, window) if (snaps or no_api_tab)
                     else {"configured": False, "on": False, "covered": 0,
                           "of": 0, "window": window})
    stats["live"]["last_run"] = snapshots.last_run(window) if snaps else None
    if snaps:
        # The typical-client card shows the WHOLE-book medians - the values the
        # engine's severity was judged against - never the filtered set's.
        stats["live"].update(views.live_book_stats(rows_all, snaps))
    note = ""
    if source == "monday":
        missing = [k for k in ("ads_manager", "region", "spend", "cpl")
                   if not any(getattr(r, k, None) for r in active)]
        if missing:
            note = ("No board column matched: " + ", ".join(missing).replace("_", " ")
                    + ". Those read as unknown rather than zero.")

    return render_template(
        "dashboard.html", page="dashboard", source=source, label=label, live_name=_live_name(platform),
        rows=(pg["rows"] if pg else []), pg=pg, groups=groups,
        view_key=view_key, all_views=_views_for_user(), group_preview=_per(),
        sort_key=sort_key, sort_dir=sort_dir, sorts=views.SORTS,
        group_param=group_param, groups_held=groups_held,
        facets=views.facets(rows_all), filter_fields=views.FILTERS,
        # Every active client, for the search box's dropdown. Built from the ACTIVE
        # rows so the list offers names that can actually appear in the table.
        clients=sorted({(r.client or "").strip() for r in active if (r.client or "").strip()}),
        stats=stats, unmapped_note=note, preview=(source == "sample"),
        client_ads=client_ads, ad_sort=ad_sort, ad_dir=ad_dir,
        ad_sorts=ads_view.SORTS, ad_facets=ad_facets, ad_buckets=ads_view.BUCKETS,
        per=_per(), page_sizes=PAGE_SIZES,
        live_metrics=views.LIVE_METRICS, has_ads=offers_ads,
        window=window, windows=config.SNAPSHOT_WINDOWS,
        retired=sum(1 for r in rows_all if not r.is_active),
        provenance=True,
        last_swept=_swept_local((stats["live"].get("last_run") or {}).get("finished_at")),
        fetched_at=_clock(_now_local()),
        today=_now_local().strftime("%d %b %Y"))


@app.get("/ad-review")
def ad_review():
    """Deliberately on demand. Two Meta calls for one account is ~2s; pre-loading the
    whole book would be ~300 calls and would throttle.
    """
    client = (request.args.get("client") or "").strip()
    if not client:
        return redirect(url_for("index"))

    # The window follows you from the board: every link here now carries days=<window>,
    # and `window` is accepted as an alias so a hand-edited board URL works too.
    # Opening 7-day triage and landing on a 30-day page silently changed the number
    # under every verdict.
    try:
        days = int(request.args.get("days") or request.args.get("window") or 30)
    except ValueError:
        days = 30
    days = 7 if days == 7 else 30

    # Where "Back" goes: the page that linked here. Same-origin paths only - a `back`
    # param or Referer naming another host is dropped, not followed.
    back = (request.args.get("back") or "").strip()
    if not (back.startswith("/") and not back.startswith("//")):
        back = ""
    if not back:
        ref = request.referrer or ""
        root = request.host_url.rstrip("/")
        if ref.startswith(root + "/") and "/ad-review" not in ref:
            back = ref[len(root):]
    if not back:
        back = url_for("index", platform="Facebook")

    rows_all, source, _ = _load_rows()
    rows_all = _scope_rows(rows_all)
    wanted = (request.args.get("platform") or "").strip()
    candidates = [r for r in rows_all if (r.client or "").strip().lower() == client.lower()]
    row = next((r for r in candidates if wanted and _platform_key(getattr(r, "platform", None)) == _platform_key(wanted)),
               None) or next((r for r in candidates if _platform_key(getattr(r, "platform", None)) == "meta"), None) \
        or (candidates[0] if candidates else None)
    pkey = _platform_key(getattr(row, "platform", None)) if row is not None else _platform_key(wanted)
    pname = meta_live.PLATFORM_NAME.get(pkey, "Meta")

    live, note = None, ""
    tips: list = []
    status_rows: list = []
    configured = meta_live.is_configured() if pkey == "meta" else meta_live.is_configured(pkey)
    if not configured:
        note = f"No {pname} token configured, so no live ad data."
    elif row is None:
        note = f"No board row named {client!r}."
    else:
        stored = verdict_engine.resolve_rows(snapshots.ads_for_client((row.client or "").strip(), days, pkey), _engine())
        if stored:
            live = meta_live.from_stored((row.client or "").strip(), stored, days)
            note = ""
            # Every distinct tip across this client's ads, merged by kind and reference
            # client, for the Suggested New Ads and Changes table. Read from the same
            # stored rows as the list; the referenced ads' campaigns looked up when the
            # evidence predates them.
            tips = ads_view.client_tips(stored, window_days=days, offer_details=_offer_details(stored, days))
            ads_view.attach_suggestion_status(tips, stored[0].get("client_key"), _suggestion_items())
            status_rows = [r for r in ads_view.attach_status(ads_view.decorate(stored), _status_items(),
                                                              datetime.now(timezone.utc), current_user(),
                                                              role_prefix=_role_prefix())
                           if r.get("status_key")]
            status_rows.sort(key=lambda r: (r.get("rank") if r.get("rank") is not None else 99, r.get("ad_name") or ""))
            missing = ads_view.referenced_ids(tips)
            if missing:
                try:
                    ads_view.fill_campaigns(tips, snapshots.campaigns_for(missing, days))
                except Exception:
                    log.warning("ad_review: campaign lookup for referenced ads failed", exc_info=True)
        else:
            live = meta_live.fetch(
                client=(row.client or "").strip(),
                board_account_id=row.account_id,
                accounts=meta_live.portfolio(platform=pkey),
                days=days,
                # The board's 7-day CPL is the closest thing to a target we have.
                # It is the account's own average, so it is a BENCHMARK, not an
                # agreed target - see decision-engine 6b. Labelled in the template.
                target_cpl=row.cpl,
                region=getattr(row, "region", None),
                platform=pkey,
            )
            if live is not None and live.ok and _engine() == "v2" and pkey == "meta":
                ckey = snapshots.client_key(row.client)
                cfg = client_targets.load_all().get(ckey) if snapshots.is_configured() else None
                evals = verdict_engine.evaluate_live(
                    live, client_targets.resolve(ckey, row.cpl, cfg), days)
                live = verdict_engine.substitute(live, evals)

    prior: dict = {}
    changed = 0
    if live is not None and live.ok and snapshots.is_configured():
        prior = snapshots.prior_verdicts(verdict_engine.resolve_history(
            snapshots.history(client, days, limit=1500, platform=pkey), _engine()))
        for av in live.ads:
            was = prior.get(str(av.ad.id))
            if was and was["action"] != av.verdict.action.value:
                changed += 1

    snap = None
    if snapshots.is_configured() and row is not None:
        try:
            snap = verdict_engine.resolve_snaps(snapshots.latest_by_client(days, platform=pkey), _engine()).get(
                snapshots.client_key(row.client))
        except Exception:
            log.warning("ad_review: account snapshot read failed", exc_info=True)

    return render_template(
        "ad_review.html", page="dashboard", client=client, row=row, live=live, snap=snap,
        days=days, back=back, note=note, source=source, prior=prior, changed=changed,
        tips=tips, status_rows=status_rows, platform_key=pkey,
        action_label=meta_live.ACTION_LABEL,
        fetched_at=_clock(_now_local()),
        today=_now_local().strftime("%d %b %Y"))


def _window() -> int:
    """The trailing window the page is showing."""
    raw = (request.args.get("window") or "").strip()
    try:
        n = int(raw)
    except ValueError:
        return config.SNAPSHOT_WINDOW_DAYS
    return n if n in config.SNAPSHOT_WINDOWS else config.SNAPSHOT_WINDOW_DAYS


def _ad_data_available() -> bool:
    """Whether we have stored ads at all. Decides if a platform even offers the
    Ads view, so Google and TikTok do not show an empty tab."""
    return (not config.DISABLE_LIVE_COLUMNS) and snapshots.is_configured()


def _render_ads(platform: Optional[str], label: str, window: int,
                view: str = "ads"):
    """Every live ad for one platform, worst first - the level the work happens at.

    Reads the stored sweep, so it makes no platform calls and renders in about the
    same time as the client board.
    """
    rows = []
    note = ""
    pkey = _platform_key(platform)
    if config.DISABLE_LIVE_COLUMNS:
        note = "Live ad data is switched off."
    elif not snapshots.is_configured():
        note = "No database configured, so there is no stored ad data."
    else:
        rows = _scope_ads([dict(r) for r in _decorated_ads(window, pkey)])
        ads_view.attach_status(rows, _status_items(), datetime.now(timezone.utc), current_user(),
                               role_prefix=_role_prefix())
        ads_view.with_suggestion_status(rows, _suggestion_items())
        medians = ads_view.account_medians(rows)
        for r in rows:
            m = medians.get(r.get("account_id")) or {}
            r["acct_cpm"] = m.get("cpm")
            r["acct_ctr"] = m.get("ctr")
            r["acct_optin"] = m.get("opt_in")
        if not rows:
            other = [w for w in config.SNAPSHOT_WINDOWS if w != window]
            note = (f"No {window}-day {label} data stored yet. The sweep covers each window in "
                    "turn and a full pass takes about seven minutes"
                    + (f"; the {other[0]}-day view may already have data." if other else ".")
                    + (" Google Ads is pulled every %g hours while the Cloud project sits at the Explorer "
                       "access level." % config.GOOGLE_ADS_PULL_INTERVAL_HOURS if pkey == "google_ads" else ""))

    ad_sort, ad_dir = "urgency", "asc"
    bucket = (request.args.get("bucket") or "todo").strip().lower()
    if bucket not in ads_view.BUCKET_BY_KEY:
        bucket = "todo"

    params = dict(request.args)
    params["bucket"] = bucket
    shown = ads_view.apply_filters(rows, params)

    # Bucket counts are computed over the rows the OTHER filters leave, so the tabs
    # agree with the table beside them. Counting the unfiltered set meant filtering
    # to one ads manager showed "16 rows" under a tab still reading "228" - the
    # number that tells you how much work you have, contradicting the work itself.
    scoped = ads_view.apply_filters(rows, {**params, "bucket": "all"})
    shown, sort_key, sort_dir = ads_view.sort_rows(
        shown, request.args.get("sort"), request.args.get("dir"))

    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1
    # Grouped by campaign, the middle rung of the team's own triage path. NOT a
    # replacement for the flat list: 228 of 397 campaigns hold a single ad, so
    # grouping everything would mostly produce headers wrapping one row. It earns
    # its place by ranking on money at stake, which neither the client board (which
    # averages it away) nor the ad list (which ranks individual ads) can show.
    groups = None
    if view == "campaign":
        keep = {r.get("campaign_id") or "__none__" for r in shown}
        groups = [g for g in ads_view.by_campaign(scoped)
                  if (g["id"] or "__none__") in keep]
        # The ads inside a campaign sort on their own control, exactly as they do
        # inside a client - the "Order by" in the filters ranks the campaigns.
        ad_sort = request.args.get("adsort") or "urgency"
        if ad_sort not in ads_view.SORTS:
            ad_sort = "urgency"
        ad_dir = "asc" if request.args.get("addir") == "asc" else None
        keep_ads = {id(r) for r in shown}
        for g in groups:
            g["shown"], _k, ad_dir_used = ads_view.sort_rows(
                [r for r in g["ads"] if id(r) in keep_ads], ad_sort, ad_dir)
        ad_dir = ad_dir_used if groups else "asc"
        groups, sort_key, sort_dir = ads_view.sort_campaigns(
            groups, request.args.get("sort"), request.args.get("dir"))
        pg = views.paginate(groups, page, _per())
        _attach_explanations([r for g in pg["rows"] for r in g.get("shown", [])], window)
    else:
        pg = views.paginate(shown, page, _per())
        _attach_explanations(pg["rows"], window)

    run = snapshots.book_run(window, pkey) if rows else None
    return render_template(
        "ads.html", page="dashboard",
        north_star=config.ENABLE_NORTH_STAR,
        rows=([] if groups is not None else pg["rows"]),
        groups=(pg["rows"] if groups is not None else None), pg=pg,
        campaign_sorts=ads_view.CAMPAIGN_SORTS,
        campaign_sort_labels=ads_view.CAMPAIGN_SORT_LABELS,
        buckets=ads_view.BUCKETS, bucket=bucket,
        ad_sort=ad_sort, ad_dir=ad_dir, ad_sorts=ads_view.SORTS,
        bucket_label=ads_view.BUCKET_BY_KEY[bucket][0],
        counts=ads_view.counts(scoped), facets=ads_view.facets(rows),
        per=_per(), page_sizes=PAGE_SIZES,
        totals=ads_view.totals(shown), all_totals=ads_view.totals(scoped),
        sort_key=sort_key, sort_dir=sort_dir, sorts=ads_view.SORTS,
        note=note, run=run, window=window, windows=config.SNAPSHOT_WINDOWS,
        last_swept=_swept_local(run.get("finished_at") if run else None),
        platform_name=label, platform_key=pkey, view_key=view, all_views=_views_for_user(),
        has_ads=True,
        provenance=True,
        fetched_at=_clock(_now_local()),
        today=_now_local().strftime("%d %b %Y"))


@app.get("/ads")
def ads():
    """Kept so older links still land somewhere sensible. The ad list now lives
    inside the platform it belongs to."""
    return redirect(url_for("index", platform="Facebook"))


@app.get("/changes")
def changes():
    """Every action taken on an ad, and what the engine was saying at the time.

    Read-only over ad_change and ad_state. Meta only, which is the whole of the live
    data - the hidden platforms have no sweep, so they have no history.
    """
    if (request.args.get("view") or "trends").strip().lower() != "all":
        return _changes_trends()
    rows, note = [], ""
    if not snapshots.is_configured():
        note = "No database configured, so there is no change history."
    else:
        state = _ad_state_slim()
        rows = changes_view.decorate(_scope_ads(_changes_rows()), state)
        if not rows:
            note = ("Nothing recorded yet. The history starts at the first sweep after "
                    "this went live, and a change needs two sweeps to be visible.")

    shown = changes_view.apply_filters(rows, request.args)
    shown, sort_key, sort_dir = changes_view.sort_rows(
        shown, request.args.get("sort"), request.args.get("dir"))

    gkey = request.args.get("group") or ""
    if gkey not in changes_view.GROUPS:
        gkey = ""
    groups = changes_view.group(shown, changes_view.GROUPS[gkey][1]) if gkey else None

    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1
    pg = views.paginate(shown, page, _per()) if groups is None else None

    return render_template(
        "changes.html", page="changes", rows=(pg["rows"] if pg else []), pg=pg,
        groups=groups, group_key=gkey, groups_offered=changes_view.GROUPS,
        facets=changes_view.facets(rows), type_label=changes_view.TYPE_LABEL,
        sorts=changes_view.SORTS, sort_key=sort_key, sort_dir=sort_dir,
        total=len(rows), note=note, per=_per(), page_sizes=PAGE_SIZES,
        today=_now_local().strftime("%d %b %Y"))


@app.get("/export/ads.csv")
def export_ads():
    from flask import Response
    window = _window()
    rows: list = []
    if snapshots.is_configured() and not config.DISABLE_LIVE_COLUMNS:
        rows = _scope_ads([dict(r) for r in _decorated_ads(window)])
        ads_view.attach_status(rows, _status_items(), datetime.now(timezone.utc), current_user())
        medians = ads_view.account_medians(rows)
        for r in rows:
            m = medians.get(r.get("account_id")) or {}
            r["acct_cpm"], r["acct_ctr"], r["acct_optin"] = m.get("cpm"), m.get("ctr"), m.get("opt_in")
    bucket = (request.args.get("bucket") or "todo").strip().lower()
    if bucket not in ads_view.BUCKET_BY_KEY:
        bucket = "todo"
    params = dict(request.args)
    params["bucket"] = bucket
    shown = ads_view.apply_filters(rows, params)
    shown, _sk, _sd = ads_view.sort_rows(shown, request.args.get("sort"), request.args.get("dir"))
    name = f"ads-{window}d-{bucket}-{_now_local():%Y%m%d-%H%M}.csv"
    return Response(ads_view.ads_csv(shown), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/export/suggestions.csv")
def export_suggestions():
    from flask import Response
    client = (request.args.get("client") or "").strip()
    ad_id = (request.args.get("ad_id") or "").strip()
    window = _window()
    rows: list = []
    if ad_id and snapshots.is_configured():
        rows = [r for r in _scope_ads(snapshots.ad_rows(ad_id)) if int(r.get("window_days") or 0) == window]
    elif client and snapshots.is_configured():
        rows = [r for r in _scope_ads(_decorated_ads(window))
                if (r.get("client") or "").strip().lower() == client.lower()]
    tips = ads_view.client_tips(rows, window_days=window, offer_details=_offer_details(rows, window)) if rows else []
    if tips:
        ads_view.fill_campaigns(tips, ads_view.book_index(_decorated_ads(window)))
    who = f"ad-{ad_id}" if ad_id else (snapshots.client_key(client) or "client")
    name = f"suggestions-{who}-{window}d-{_now_local():%Y%m%d-%H%M}.csv"
    return Response(ads_view.suggestions_csv(tips), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/ad/<ad_id>")
def ad_page(ad_id: str):
    rows = verdict_engine.resolve_rows(snapshots.ad_rows(ad_id), _engine()) if snapshots.is_configured() else []
    rows = _scope_ads(rows)
    if not rows:
        return render_template("ad.html", page="dashboard", ad=None, ad_id=ad_id,
                               note="No stored ad with that id. It may have stopped before the history "
                                    "began, or belong to a client outside your scope."), 404
    by_win = {int(r.get("window_days") or 0): r for r in rows}
    lead_w = config.SNAPSHOT_WINDOW_DAYS if by_win.get(config.SNAPSHOT_WINDOW_DAYS) else next(iter(by_win))
    raw_lead = by_win[lead_w]
    other_w = next((w for w in config.SNAPSHOT_WINDOWS if w != lead_w and by_win.get(w)), None)
    raw_other = by_win.get(other_w) if other_w else None
    now = datetime.now(timezone.utc)
    ad_lead = ads_view.attach_status(ads_view.decorate([raw_lead]), _status_items(), now, current_user(),
                                     role_prefix=_role_prefix())[0]
    ad_other = ads_view.decorate([raw_other])[0] if raw_other else None
    verdicts = verdict_engine.resolve_history(snapshots.ad_verdicts(ad_id, lead_w), _engine())
    try:
        shistory = ads_view.suggestion_history(snapshots.ad_suggestions(ad_id, lead_w),
                                               [t.get("key") or "" for t in ads_view.tips_of(raw_lead)])
    except Exception:
        log.warning("ad page: suggestion history read failed for %s", ad_id, exc_info=True)
        shistory = []
    changes = snapshots.ad_changes(ad_id)
    items = _engine_items(snapshots.verdict_status_for_ad(ad_id)) if config.ENABLE_VERDICT_STATUS else []
    tips = ads_view.client_tips([raw_lead], window_days=lead_w, offer_details=_offer_details([raw_lead], lead_w))
    ads_view.attach_suggestion_status(tips, raw_lead.get("client_key"), _suggestion_items())
    missing = ads_view.referenced_ids(tips)
    if missing:
        try:
            ads_view.fill_campaigns(tips, snapshots.campaigns_for(missing, lead_w))
        except Exception:
            log.warning("ad page: campaign lookup failed", exc_info=True)
    today = _now_local().date()
    since, until = trends_view.clean_range(request.args.get("from"), request.args.get("to"), today)
    ckey = raw_lead.get("client_key") or snapshots.client_key(raw_lead.get("client"))
    series_rows = [r for r in snapshots.daily_series(ckey, since, until, platform=raw_lead.get("platform") or "meta")
                   if str(r.get("ad_id")) == str(ad_id)]
    points = trends_view.series(series_rows, [str(ad_id)], "daily")
    marks = trends_view.changes_by_bucket(changes, ckey, since, until, "daily", EASTERN, changes_view.TYPE_LABEL)
    return render_template(
        "ad.html", page="dashboard", ad=ad_lead, other=ad_other, other_window=other_w, ad_id=ad_id, note="",
        streaks=ad_view.streaks(verdicts), changes=changes, items=items, tips=tips, shistory=shistory,
        llm=ads_view.llm_sections(raw_lead.get("llm_latest")), type_label=changes_view.TYPE_LABEL,
        trend={"points": points, "marks": marks, "since": since, "until": until,
               "metrics": trends_view.METRICS},
        window=lead_w)


def _offer_details(rows: list, window_days: int) -> dict:
    ids = ads_view.offer_sources_missing(rows)
    if not ids:
        return {}
    try:
        return snapshots.offer_details_for(ids, window_days)
    except Exception:
        log.warning("offer detail lookup failed for %d ads", len(ids), exc_info=True)
        return {}


_per_run_cache: dict[tuple, tuple[str, object]] = {}
_per_run_lock = threading.Lock()


def _per_run(key: tuple, run_id: str, load):
    """`load()`'s result, kept until `run_id` - the sweep the data came from - changes.

    The value is shared across requests and must never be mutated. A caller that adds
    per-request or per-user fields on top of it - status, medians - copies first; the
    ads pages do, and every other reader only reads.
    """
    hit = _per_run_cache.get(key)
    if hit and hit[0] == run_id:
        return hit[1]
    with _per_run_lock:
        hit = _per_run_cache.get(key)
        if hit and hit[0] == run_id:
            return hit[1]
        value = load()
        _per_run_cache[key] = (run_id, value)
        return value


def _decorated_ads(window: int, platform: str = "meta") -> list[dict]:
    if not snapshots.is_configured():
        return []
    # A paced platform's book is its last pull, not the hourly run (snapshots.book_run).
    run_id = (snapshots.book_run(window, platform) or {}).get("run_id")
    if not run_id:
        return []
    eng = _engine()
    # The Meta v1 key is unchanged so nothing about the current verdicts moves; Phase 2
    # and the other platforms get their own entry per window.
    key = ("book", window) if (eng == "v1" and platform == "meta") else ("book", window, eng, platform)
    try:
        return _per_run(key, run_id,
                        lambda: ads_view.decorate(verdict_engine.resolve_rows(
                            snapshots.current_ads(window, run_id=run_id, strict=True, platform=platform), eng)))
    except Exception:
        log.exception("web: the %dd ad book could not be read - showing no ads for this request, "
                      "not caching the failure", window)
        return []


def _attach_explanations(rows: list, window: int) -> None:
    if _engine() != "v2" or not rows:
        return
    run_id = (snapshots.last_finished_run(window) or {}).get("run_id")
    if not run_id:
        return
    cache: dict = _per_run(("explanations", window), run_id, dict)
    need = sorted({str(r["ad_id"]) for r in rows
                   if not r.get("explanation") and r.get("ad_id") and str(r["ad_id"]) not in cache})
    if need:
        fetched = snapshots.explanations_for(need, window, run_id)
        with _per_run_lock:
            cache.update(fetched)
            for i in need:
                cache.setdefault(i, None)          # a miss is remembered too, not re-asked
    for r in rows:
        if not r.get("explanation"):
            x = cache.get(str(r.get("ad_id")))
            if x:
                r["explanation"] = x


def _sweep_run_id() -> Optional[str]:
    """The id of the most recently finished sweep of ANY window - the last moment the
    sweep-written tables could have changed. None when the store is off or empty."""
    if not snapshots.is_configured():
        return None
    return (snapshots.last_finished_any() or {}).get("run_id")


def _sweep_written(name: str, load):
    """`load()` once per finished sweep; a plain live read when no finished run exists."""
    run_id = _sweep_run_id()
    return _per_run((name,), run_id, load) if run_id else load()


def _changes_rows() -> list[dict]:
    """The recorded changes, newest first, once per sweep - the verdict-before column
    read from the engine on show."""
    eng = _engine()
    if eng == "v1":
        return _sweep_written("changes", snapshots.changes)
    return _sweep_written(f"changes:{eng}", lambda: verdict_engine.resolve_changes(snapshots.changes(), eng))


def _ad_state_slim() -> dict[str, dict]:
    """ad_id -> active / adset_name, once per sweep."""
    return _sweep_written("ad_state_slim", lambda: snapshots.ad_state_slim()[0])


def _verdict_first_seen() -> list[dict]:
    """The first time each verdict was said about each ad, last 30 days, once per sweep,
    for the engine on show."""
    eng = _engine()
    pkey = _platform_key(request.args.get("platform"))
    if eng == "v1" and pkey == "meta":
        return _sweep_written("verdict_first_seen", lambda: snapshots.verdict_first_seen(30))
    return _sweep_written(f"verdict_first_seen:{eng}:{pkey}",
                          lambda: snapshots.verdict_first_seen(30, eng, platform=pkey))


def _llm_cost_rows() -> list[dict]:
    """The LLM cost rows of the last 30 days, once per sweep."""
    return _sweep_written("llm_cost_rows", lambda: snapshots.llm_cost_rows(30))


def _email_rows(window: int) -> list[dict]:
    """The board's rows for an email: the shared decorated book with the verdict status
    attached, unscoped - the subscription carries its own manager scope."""
    rows = [dict(r) for r in _decorated_ads(window)]
    if rows:
        try:
            items, _complete = snapshots.open_verdict_status()
        except Exception:
            log.warning("email: verdict status read failed", exc_info=True)
            items = {}
        ads_view.attach_status(rows, items, datetime.now(timezone.utc), None, role_prefix=_role_prefix())
    return rows


def _send_due_emails() -> dict:
    from app import emailer
    return emailer.run_due(snapshots.email_subscriptions(), _email_rows)


def _send_one_now(sub: dict) -> Optional[str]:
    """Render and send one subscription this minute, recording how it went on the row
    (`last_test_at`, `last_count`, `last_error`). Never raises: a failure here is a row
    the page shows, not a thread that died silently."""
    from app import emailer
    when = datetime.now(timezone.utc)
    try:
        try:
            w = int((sub.get("filters") or {}).get("window") or config.SNAPSHOT_WINDOW_DAYS)
        except ValueError:
            w = config.SNAPSHOT_WINDOW_DAYS
        picked = emailer.select(_email_rows(w), sub)
        subject, text, body_html = emailer.render(sub, picked, config.PUBLIC_BASE_URL, when.astimezone(config.EASTERN))
        err = emailer.send(sub["email"], subject, text, body_html)
        fields = {"last_test_at": when.isoformat(), "last_count": len(picked),
                  "last_error": None if err is None else f"{when.isoformat()[:16]} {err}"}
    except Exception as exc:
        log.exception("email: send now failed for subscription %s", sub.get("id"))
        err = f"{type(exc).__name__}: {str(exc)[:160]}"
        fields = {"last_test_at": when.isoformat(), "last_error": f"{when.isoformat()[:16]} {err}"}
    if not snapshots.update_email_subscription(sub.get("id"), fields):
        log.error("email: send-now outcome for subscription %s could not be stored: %s", sub.get("id"), fields)
    return err


def _email_scope(u) -> Optional[str]:
    """The manager a non-admin's subscription is pinned to, so the daily email can never
    list an ad its creator could not see on the board."""
    return None if (u is None or u.is_admin or not u.manager) else u.manager


def _my_subscriptions(u) -> list[dict]:
    subs = snapshots.email_subscriptions()
    if u is None or u.is_admin:
        return subs
    return [s for s in subs if s.get("created_by") == u.username]


def _form_values(src) -> dict:
    from app import emailer
    raw = {k: src.get(k) for k in emailer.FILTER_KEYS}
    try:
        hour = int(src.get("send_hour") or 7)
    except ValueError:
        hour = 7
    return {"name": (src.get("name") or "").strip()[:80], "email": (src.get("email") or "").strip(),
            "send_hour": min(max(hour, 0), 23), "filters": emailer.clean_filters(raw),
            "fields": emailer.clean_fields(src.getlist("fields") if hasattr(src, "getlist") else (src.get("fields") or []))}


@app.get("/email-updates")
def email_updates():
    from app import emailer
    if not config.ENABLE_EMAIL_UPDATES:
        abort(404)
    u = current_user()
    f = _form_values(request.args)
    if not request.args.get("fields"):
        f["fields"] = list(emailer.DEFAULT_FIELDS)
    window = int(f["filters"]["window"])
    note, facets, preview, subs = "", {"action": [], "am": [], "owner": [], "client": [], "tip": []}, None, []
    if not snapshots.is_configured():
        note = "No database configured, so there is nothing to email and nowhere to keep a subscription."
    else:
        rows = _scope_ads(_email_rows(window))
        facets = ads_view.facets(rows)
        if request.args.get("preview"):
            sub = {**f, "scope_manager": _email_scope(u)}
            picked = emailer.select(rows, sub)
            subject, _text, body_html = emailer.render(sub, picked, config.PUBLIC_BASE_URL, _now_local())
            preview = {"subject": subject, "html": body_html, "count": len(picked)}
        try:
            subs = _my_subscriptions(u)
        except Exception:
            log.warning("email: subscription list failed", exc_info=True)
            note = "The subscription list could not be read just now."
        if not emailer.smtp_settings():
            note = (note + " " if note else "") + "Sending is not set up yet (SMTP settings missing), so saved emails will not go out until it is."
        if request.args.get("sent"):
            note = (note + " " if note else "") + ("A copy is being sent in the background. The result appears in the list below "
                                                   "within about half a minute - refresh to see it.")
    return render_template("email_updates.html", page="email", f=f, facets=facets, preview=preview, subs=subs,
                           note=note, windows=config.SNAPSHOT_WINDOWS, buckets=ads_view.BUCKETS,
                           sorts=list(ads_view.SORTS), fields=emailer.FIELDS, field_label=emailer.FIELD_LABEL,
                           max_cap=emailer.MAX_ADS_CAP, describe=emailer.describe_filters, vlabel=ads_view.label)


@app.post("/email-updates")
def email_updates_create():
    from app import emailer
    if not config.ENABLE_EMAIL_UPDATES:
        abort(404)
    u = current_user()
    if config.ENABLE_LOGIN and u is None:
        abort(403)
    f = _form_values(request.form)
    if not emailer.valid_email(f["email"]):
        abort(400, "A valid email address is needed")
    row = {"email": f["email"], "name": f["name"] or None, "send_hour": f["send_hour"], "filters": f["filters"],
           "fields": f["fields"], "scope_manager": _email_scope(u), "active": True,
           "created_by": (u.username if (config.ENABLE_LOGIN and u) else "board")}
    if snapshots.insert_email_subscription(row) is None:
        abort(503, "The subscription could not be stored")
    return redirect(url_for("email_updates", platform="Facebook"))


@app.post("/email-updates/<int:sub_id>/<act>")
def email_updates_act(sub_id: int, act: str):
    """Pause, resume, delete, or send a copy now. A manager acts only on their own."""
    from app import emailer
    if not config.ENABLE_EMAIL_UPDATES or act not in ("pause", "resume", "delete", "send"):
        abort(404)
    u = current_user()
    if config.ENABLE_LOGIN and u is None:
        abort(403)
    sub = next((s for s in _my_subscriptions(u) if int(s.get("id") or 0) == sub_id), None)
    if sub is None:
        abort(404)
    if act == "delete":
        ok = snapshots.delete_email_subscription(sub_id)
    elif act == "send":
        import threading
        threading.Thread(target=_send_one_now, args=(sub,), name="email-send-now", daemon=True).start()
        return redirect(url_for("email_updates", platform="Facebook", sent=sub_id))
    else:
        ok = snapshots.update_email_subscription(sub_id, {"active": act == "resume"})
    if not ok:
        log.warning("email: %s on subscription %s changed nothing", act, sub_id)
    return redirect(url_for("email_updates", platform="Facebook"))


def _suggestion_items() -> dict:
    if not config.ENABLE_SUGGESTION_STATUS or not snapshots.is_configured():
        return {}
    cached = getattr(g, "_suggestion_items", None)
    if cached is None:
        try:
            cached, _complete = snapshots.open_suggestion_status()
        except Exception:
            log.warning("suggestion status: open items read failed", exc_info=True)
            cached = {}
        g._suggestion_items = cached
    return cached


_thumb_cache: dict[str, tuple[bytes, str, float]] = {}


@app.get("/creative/<ad_id>.jpg")
def creative_thumb(ad_id: str):
    import time as _time
    from flask import Response
    if not config.ENABLE_CREATIVE_PREVIEW:
        abort(404)
    hit = _thumb_cache.get(ad_id)
    if hit and _time.time() - hit[2] < 6 * 3600:
        return Response(hit[0], mimetype=hit[1], headers={"Cache-Control": "public, max-age=3600"})
    url = None
    for w in config.SNAPSHOT_WINDOWS:
        row = next((r for r in _decorated_ads(w) if str(r.get("ad_id")) == str(ad_id)), None)
        if row and row.get("thumbnail_url"):
            url = row["thumbnail_url"]
            break
    if not url:
        abort(404)
    try:
        import requests as _rq
        r = _rq.get(url, timeout=10)
        r.raise_for_status()
    except Exception:
        log.info("creative thumb: fetch failed for ad %s", ad_id)
        abort(404)
    ctype = r.headers.get("Content-Type", "image/jpeg").split(";")[0] or "image/jpeg"
    _thumb_cache[ad_id] = (r.content, ctype, _time.time())
    return Response(r.content, mimetype=ctype, headers={"Cache-Control": "public, max-age=3600"})


_full_cache: dict[str, tuple[bytes, str, float]] = {}


@app.get("/creative/<ad_id>/full")
def creative_full(ad_id: str):
    import time as _time
    from flask import Response
    if not config.ENABLE_CREATIVE_PREVIEW:
        abort(404)
    hit = _full_cache.get(ad_id)
    if hit and _time.time() - hit[2] < 6 * 3600:
        return Response(hit[0], mimetype=hit[1], headers={"Cache-Control": "public, max-age=3600"})
    row = None
    for w in config.SNAPSHOT_WINDOWS:
        row = next((r for r in _decorated_ads(w) if str(r.get("ad_id")) == str(ad_id)), None)
        if row:
            break
    if not row:
        abort(404)
    url, ctype = None, None
    if meta_live.is_configured():
        from app import creative as _cr
        try:
            platform = meta_live._platform()
            if row.get("instagram_media_id"):
                media = _cr.ig_media(platform, row["instagram_media_id"])
                if media:
                    url = media["url"]
                    ctype = "video/mp4" if media["kind"] == "video" else None
            if not url and row.get("image_hash") and row.get("account_id"):
                info = _cr.image_urls(platform, str(row["account_id"]).replace("act_", ""), [row["image_hash"]])
                url = (info.get(row["image_hash"]) or {}).get("url")
        except Exception:
            log.info("creative full: asset lookup failed for ad %s", ad_id, exc_info=True)
    if not url:
        url = row.get("thumbnail_url")
    if not url:
        abort(404)
    try:
        import requests as _rq
        r = _rq.get(url, timeout=20)
        r.raise_for_status()
    except Exception:
        log.info("creative full: fetch failed for ad %s", ad_id)
        abort(404)
    ctype = ctype or (r.headers.get("Content-Type", "image/jpeg").split(";")[0] or "image/jpeg")
    _full_cache[ad_id] = (r.content, ctype, _time.time())
    return Response(r.content, mimetype=ctype, headers={"Cache-Control": "public, max-age=3600"})


@app.post("/suggestion-status")
def set_suggestion_status():
    from app import suggestion_status as sstat
    client_key = (request.form.get("client_key") or "").strip()
    identity = (request.form.get("identity") or "").strip()
    new = (request.form.get("status") or "").strip().lower()
    nxt = request.form.get("next") or url_for("index", platform="Facebook")
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = url_for("index", platform="Facebook")
    if not client_key or not identity or new not in sstat.STATUSES:
        abort(400)
    fields = {"status": new, "status_at": datetime.now(timezone.utc).isoformat(),
              "status_by": (current_user().username if (config.ENABLE_LOGIN and current_user()) else "board"),
              "reject_reason": None, "reject_note": None}
    if new == "rejected":
        reason = (request.form.get("reason") or "").strip()
        if reason not in sstat.REJECT_REASONS:
            abort(400, "Rejected needs a reason")
        fields["reject_reason"] = reason
        fields["reject_note"] = (request.form.get("note") or "").strip()[:300] or None
    if config.ENABLE_LOGIN:
        u = current_user()
        if u is None:
            abort(403)
        if not u.is_admin:
            item = _suggestion_items().get(f"{client_key}|{identity}")
            if item is None or not views.person_matches(item.get("ads_manager"), u.manager):
                abort(403)
    if not snapshots.set_suggestion_status(client_key, identity, fields):
        log.warning("suggestion status: no open item for %s|%s - nothing changed", client_key, identity)
    return redirect(nxt)


@app.template_global("flag")
def _flag_global(name: str) -> bool:
    return bool(getattr(config, name, False))


@app.template_global("sstatuses")
def _sstatuses() -> list:
    from app import suggestion_status as sstat
    return [(k, sstat.LABELS[k]) for k in sstat.STATUSES]


@app.template_global("sreasons")
def _sreasons() -> list:
    return list(verdict_status.REJECT_REASONS.items())


def _status_items() -> dict:

    """The open status items, once per request; empty when the store is off or unreachable."""
    if not config.ENABLE_VERDICT_STATUS or not snapshots.is_configured():
        return {}
    cached = getattr(g, "_status_items", None)
    if cached is None:
        try:
            cached, _complete = snapshots.open_verdict_status()
        except Exception:
            log.warning("status: open items read failed", exc_info=True)
            cached = {}
        g._status_items = cached
    return cached


@app.post("/status")
def set_status():
    """Rejected needs a reason from the list and takes a free-text note. With the login on,
    only the client's assigned ads manager or an admin may set it. Recorded with who and
    when; the sweep never touches these fields.
    """
    ad_id = (request.form.get("ad_id") or "").strip()
    new = (request.form.get("status") or "").strip().lower()
    role = (request.form.get("role") or "primary").strip().lower()
    nxt = request.form.get("next") or url_for("index", platform="Facebook")
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = url_for("index", platform="Facebook")
    if not ad_id or new not in verdict_status.STATUSES or role not in verdict_status.ROLES:
        abort(400)
    fields = {"status": new, "status_at": datetime.now(timezone.utc).isoformat(),
              "status_by": (current_user().username if (config.ENABLE_LOGIN and current_user()) else "board"),
              "reject_reason": None, "reject_note": None}
    if new == "rejected":
        reason = (request.form.get("reason") or "").strip()
        if reason not in verdict_status.REJECT_REASONS:
            abort(400, "Rejected needs a reason")
        fields["reject_reason"] = reason
        fields["reject_note"] = (request.form.get("note") or "").strip()[:300] or None
    if config.ENABLE_LOGIN:
        u = current_user()
        if u is None:
            abort(403)
        if not u.is_admin:
            item = _status_items().get(verdict_status.item_key(ad_id, role))
            if item is None or not views.person_matches(item.get("ads_manager"), u.manager):
                abort(403)
    if not snapshots.set_verdict_status(ad_id, fields, role=role):
        log.warning("status: no open %s item for ad %s - nothing changed", role, ad_id)
    return redirect(nxt)


def _changes_trends():
    """Read-only over the ad_daily view and ad_change. The client list is the scoped board
    (a manager sees their own clients), the ads are whatever the history holds for that
    client in range, all ticked until the form says otherwise.
    """
    today = _now_local().date()
    since, until = trends_view.clean_range(request.args.get("from"), request.args.get("to"), today)
    grain = (request.args.get("grain") or "daily").strip().lower()
    if grain not in trends_view.GRAINS:
        grain = "daily"
    note, clients, ads, selected, points, marks = "", [], [], [], [], {}
    client = (request.args.get("client") or "").strip()
    if not snapshots.is_configured():
        note = "No database configured, so there is no history to chart."
    else:
        try:
            clients = sorted({(r.get("client") or "").strip()
                              for r in _scope_ads(_decorated_ads(7)) if r.get("client")}, key=str.lower)
        except Exception:
            log.warning("trends: client list failed", exc_info=True)
        if client and clients and client not in clients:
            # a typed name that matches no client: say so rather than chart nothing silently
            note = f"No client called '{client}' on this board."
            client = ""
        if client:
            ckey = snapshots.client_key(client)
            rows = snapshots.daily_series(ckey, since, until)
            ads = trends_view.ads_of(rows)
            all_ids = [a["id"] for a in ads]
            same_client = (request.args.get("adsel_client") or "").strip() == client
            if same_client and request.args.get("skipsel"):
                skip = set(request.args.getlist("skip"))
                selected = [i for i in all_ids if i not in skip]
            elif same_client and request.args.get("adsel"):
                selected = trends_view.selected_ads(request.args.getlist("ad"), all_ids)
            else:
                selected = list(all_ids)
            points = trends_view.series(rows, selected, grain)
            marks = trends_view.changes_by_bucket(_changes_rows(), ckey, since, until, grain,
                                                 EASTERN, changes_view.TYPE_LABEL)
            if not rows:
                note = (f"No history for {client} between {since} and {until}. The history "
                        "starts at the first sweep after 2 September.")
    return render_template(
        "changes.html", page="changes", view="trends", note=note,
        trends={"clients": clients, "client": client, "since": since, "until": until, "grain": grain,
                "grains": trends_view.GRAINS, "metrics": trends_view.METRICS, "ads": ads,
                "selected": set(selected), "points": points, "marks": marks},
        # the flat-list context, empty, so the shared template parts render
        rows=[], pg=None, groups=None, group_key="", groups_offered=changes_view.GROUPS,
        facets={}, type_label=changes_view.TYPE_LABEL, sorts=changes_view.SORTS,
        sort_key="when", sort_dir="desc", total=0, per=_per(), page_sizes=PAGE_SIZES,
        today=_now_local().strftime("%d %b %Y"))


@app.get("/analytics")
def analytics():
    figures = {"by_verdict": [], "reasons": [], "total": 0}
    sfigures = {"by_kind": [], "total": 0}
    """Regional performance, and whether the team acts on what the engine says.

    Both panels come from data already in the store - no new access, no new credential.
    Gated on ENABLE_ANALYTICS so the rail entry and the route appear together; reaching
    the URL with the flag off returns the page with a note rather than a 404, so a
    stale bookmark explains itself.
    """
    from app.web import analytics_view

    note = ""
    regional = {"bars": [], "metric": "cpm", "caveat": ""}
    lag = {"by_verdict": [], "limit": "", "actor_policy": ""}
    disagree: list = []

    if not config.ENABLE_ANALYTICS:
        note = "Analytics is switched off (ENABLE_ANALYTICS)."
    elif not snapshots.is_configured():
        note = "No database configured, so there is nothing to chart."
    else:
        window = _window()
        rows = _scope_ads(_decorated_ads(window))
        metric = request.args.get("metric") or "cpm"
        if metric not in ("cpm", "ctr", "cpl"):
            metric = "cpm"
        regional = analytics_view.regional_performance(rows, metric)
        figures = {"by_verdict": [], "reasons": [], "total": 0}
        try:
            history = _verdict_first_seen()
            u = current_user()
            if u is not None and not u.is_admin and u.manager:
                mine = {str(r.get("client_key")) for r in rows}
                history = [h for h in history if str(h.get("client_key")) in mine]
            lag = analytics_view.cut_lag(history, _changes_rows())
            disagree = analytics_view.disagreements(rows)
            if config.ENABLE_VERDICT_STATUS:
                items = _engine_items(snapshots.all_verdict_status(30))
                if u is not None and not u.is_admin and u.manager:
                    items = [i for i in items if str(i.get("client_key")) in mine]
                figures = analytics_view.status_figures(items)
            if config.ENABLE_SUGGESTION_STATUS:
                from app import suggestion_status as sstat
                sitems = snapshots.all_suggestion_status(30)
                if u is not None and not u.is_admin and u.manager:
                    sitems = [i for i in sitems if str(i.get("client_key")) in mine]
                sfigures = sstat.figures(sitems)
        except Exception:
            app.logger.exception("analytics: cut-lag panel failed")
            note = "The agreement panel could not be built - see the logs."
        if not rows:
            note = "No swept ads in this window yet."

    return render_template(
        "analytics.html", page="analytics", regional=regional, lag=lag,
        disagreements=disagree[:25], note=note, figures=figures, sfigures=sfigures,
        today=_now_local().strftime("%d %b %Y"))


@app.get("/llm")
def llm_analysis():
    """Gated on ENABLE_LLM_ANALYSIS so the rail entry and the route appear together;
    reaching the URL with the flag off returns the page with a note rather than a 404.
    A manager sees only answers about their own clients - the same scope as the board.
    """
    from app.web import llm_view

    note = ""
    try:
        page_no = max(1, int(request.args.get("page") or 1))
    except ValueError:
        page_no = 1
    filters = {k: (request.args.get(k) or "").strip() for k in ("client", "ad", "job", "run")}
    groups: list = []
    total = 0
    clients: list = []
    cost = None

    if not config.ENABLE_LLM_ANALYSIS:
        note = "LLM analysis is switched off (ENABLE_LLM_ANALYSIS)."
    elif not snapshots.is_configured():
        note = "No database configured, so there is nothing to show."
    else:
        ads = _scope_ads(_decorated_ads(_window()))
        clients = sorted({(str(r.get("client_key")), r.get("client") or "")
                          for r in ads if r.get("client_key")}, key=lambda t: t[1].lower())
        u = current_user()
        allowed = ({str(r.get("client_key")) for r in ads}
                   if (u is not None and not u.is_admin and u.manager) else None)
        rows, total = snapshots.llm_responses(
            client_key=filters["client"] or None, ad_id=filters["ad"] or None,
            job=filters["job"] or None, run_id=filters["run"] or None,
            limit=llm_view.PAGE, offset=(page_no - 1) * llm_view.PAGE)
        if allowed is not None:
            rows = [r for r in rows if str(r.get("client_key")) in allowed]
        groups = llm_view.group_by_ad(rows, ads)
        if not rows:
            note = ("No LLM answers match those filters." if any(filters.values())
                    else "No LLM answers stored yet.")
        # The spend panel: the same rows the guard reads, so the two cannot disagree.
        try:
            cost = llm_view.cost_summary(_llm_cost_rows(),
                                         spent_24h=snapshots.llm_usd_last_24h())
        except Exception:
            app.logger.exception("llm: cost panel failed")
            cost = None

    return render_template(
        "llm.html", page="llm", groups=groups, total=total, page_no=page_no,
        per_page=llm_view.PAGE, filters=filters, clients=clients, jobs=llm_view.JOBS,
        cost=cost, note=note, today=_now_local().strftime("%d %b %Y"))


@app.post("/engine")
def set_engine():
    """The choice is kept in this viewer's session, so it holds while they navigate and
    is gone when the browser session is - the next visit opens on the current
    verdicts, and nobody else's board moved. Choosing Current again restores it
    untouched, because the sweep stores both engines on every pass. With the login on,
    admins only.
    """
    value = settings.normalize_engine(request.form.get("engine"))
    nxt = request.form.get("next") or url_for("index", platform="Facebook")
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = url_for("index", platform="Facebook")
    if value is None:
        abort(400)
    if config.ENABLE_LOGIN:
        u = current_user()
        if u is None or not u.is_admin:
            abort(403)
    if value == settings.default_engine():
        # Back to the default: carry nothing, so the session cannot pin a viewer to
        # an engine they have since stepped away from.
        session.pop(ENGINE_SESSION_KEY, None)
    else:
        session[ENGINE_SESSION_KEY] = value
    # Not permanent: the choice ends with the browser session, which is what makes
    # "every page load starts on Current" true rather than nearly true.
    session.permanent = False
    g._engine = value
    log.info("engine: this viewer now sees %s", value)
    return redirect(nxt)


@app.get("/targets")
def targets_page():
    """The business targets the Phase 2 verdicts judge against, one row per Meta
    client: the agreed cost per lead, the leads expected per period. Reachable while
    the Phase 2 switch is on; otherwise it sends you back to the board."""
    if _engine() != "v2":
        return redirect(url_for("index", platform="Facebook"))
    platform_label = (request.args.get("platform") or "Facebook").strip()
    pkey = _platform_key(platform_label)
    rows_all, _source, _label = _load_rows()
    rows_all = _scope_rows(rows_all)
    configured = client_targets.load_all(platform=pkey) if snapshots.is_configured() else {}
    clients, seen = [], set()
    for r in rows_all:
        if not r.is_active or _platform_key(getattr(r, "platform", None)) != pkey:
            continue
        key = snapshots.client_key(r.client)
        if not key or key in seen:
            continue
        seen.add(key)
        row = configured.get(key) or {}
        clients.append({"client": (r.client or "").strip(), "client_key": key, "board_cpl": r.cpl,
                        "target_cpl": row.get("target_cpl"), "lead_target": row.get("lead_target"),
                        "lead_period_days": row.get("lead_period_days") or 30, "note": row.get("note"),
                        "set_by": row.get("set_by"), "set_at": row.get("set_at")})
    clients.sort(key=lambda c: c["client"].lower())
    platforms = [(nav.platform_label(lbl), lbl, _platform_key(lbl) == pkey)
                 for lbl in nav.VISIBLE_PLATFORMS]
    return render_template(
        "targets.html", page="dashboard", clients=clients, platform_label=platform_label, platform_key=pkey,
        platform_name=nav.platform_label(platform_label), platforms=platforms,
        configured=sum(1 for c in clients if c["target_cpl"] is not None),
        saved=request.args.get("saved"), persisted=snapshots.is_configured(),
        can_edit=(not config.ENABLE_LOGIN) or bool(current_user() and current_user().is_admin),
        today=_now_local().strftime("%d %b %Y"))


@app.post("/targets")
def save_targets():
    """One client's targets. Empty fields clear. Admins only with the login on."""
    if config.ENABLE_LOGIN:
        u = current_user()
        if u is None or not u.is_admin:
            abort(403)
    key = (request.form.get("client_key") or "").strip()
    client = (request.form.get("client") or "").strip()
    if not key:
        abort(400)
    by = current_user().username if (config.ENABLE_LOGIN and current_user()) else "board"
    pkey = _platform_key(request.form.get("platform"))
    ok = client_targets.save(key, client, request.form.get("target_cpl"), request.form.get("lead_target"),
                             request.form.get("lead_period_days") or 30, request.form.get("note") or "", by,
                             platform=pkey)
    if not ok:
        log.error("targets: save for %s was NOT persisted", key)
    return redirect(url_for("targets_page", saved=("1" if ok else "0"),
                            platform=(request.form.get("platform") or "Facebook")))


@app.get("/setup")
def setup():
    persisted = store.is_configured()
    state = store.get_status()
    done = {k for k, v in state.items() if v}
    if not state:
        # Nothing stored yet (or the store is unreachable): open on what is already
        # true rather than an all-red board that misrepresents where we are.
        done = set(checklist.SEEDED_DONE)
    total = len(checklist.ITEMS)
    return render_template(
        "setup.html", page="setup", groups=checklist.groups(), done_keys=done,
        done_count=len(done), total=total,
        pct=round(len(done) / total * 100) if total else 0,
        persisted=persisted,
        today=_now_local().strftime("%d %b %Y"))


@app.post("/setup/toggle")
def setup_toggle():
    body = request.get_json(silent=True) or {}
    key = str(body.get("key", ""))
    if key not in checklist.BY_KEY:
        return jsonify(ok=False, error="unknown item"), 400
    ok = store.set_status(key, bool(body.get("done")), str(body.get("by", ""))[:80])
    return jsonify(ok=ok, error=None if ok else "not persisted"), (200 if ok else 503)
