"""A subscription is an address, a send hour (Eastern), the board's own filters and the
fields to include per ad. After the first sweep cycle that finishes past the send hour,
the sweep loop renders each due subscription over the SAME decorated rows the board
shows, applies the SAME filters, and sends one email: a numbered line per ad, the name
linked to its page, the chosen fields as bullets under it. At most one send a day per
subscription - `last_sent_at` is the guard.
"""
from __future__ import annotations

import html
import logging
import re
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Callable, Iterable, Optional

from app import config, snapshots
from app.web import ads_view, views

log = logging.getLogger(__name__)

#: What a line under an ad can say. key -> label. The values come from the decorated
#: board row, so the email never disagrees with the page.
FIELDS: list[tuple[str, str]] = [
    ("client", "Client"), ("campaign_name", "Campaign"), ("ads_manager", "Ads manager"),
    ("label", "Verdict"), ("reason", "Why"), ("status_note", "Status"),
    ("suggestion", "Final Suggestion"), ("exact_edit", "Exact Edit"),
    ("spend", "Spend"), ("leads", "Leads"), ("cpl", "Cost per lead"), ("cpm", "CPM"),
    ("ctr", "Click-through"), ("opt_in", "Opt-in"), ("frequency", "Frequency"),
    ("meta", "Meta Ads Manager link"),
]
FIELD_LABEL = dict(FIELDS)
DEFAULT_FIELDS: tuple[str, ...] = ("client", "label", "reason", "suggestion", "spend", "cpl")

#: The board's filter parameters a subscription may carry (ads_view.apply_filters), plus
#: the order and the cap. Anything else on the form is dropped, not stored.
FILTER_KEYS: tuple[str, ...] = ("window", "bucket", "action", "am", "owner", "client", "campaign",
                                "tip", "min_spend", "q", "sort", "dir", "max_ads")
MAX_ADS_DEFAULT = 50
MAX_ADS_CAP = 200

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def valid_email(value: str) -> bool:
    return bool(_EMAIL.match((value or "").strip())) and len(value) <= 254


def clean_filters(raw: dict) -> dict:
    """Only the keys the board understands, only non-empty values, the window one the
    sweep covers, the cap inside its bounds."""
    out: dict = {}
    for k in FILTER_KEYS:
        v = raw.get(k)
        if v is None:
            continue
        v = str(v).strip()
        if v:
            out[k] = v
    w = out.get("window")
    if w is None or not w.isdigit() or int(w) not in config.SNAPSHOT_WINDOWS:
        out["window"] = str(config.SNAPSHOT_WINDOW_DAYS)
    if out.get("bucket") not in ads_view.BUCKET_BY_KEY:
        out["bucket"] = "todo"
    if out.get("sort") not in ads_view.SORTS:
        out.pop("sort", None)
        out.pop("dir", None)
    try:
        n = int(out.get("max_ads") or MAX_ADS_DEFAULT)
    except ValueError:
        n = MAX_ADS_DEFAULT
    out["max_ads"] = str(min(max(n, 1), MAX_ADS_CAP))
    return out


def clean_fields(raw: Iterable[str]) -> list[str]:
    want = {str(v) for v in raw}
    out = [k for k, _ in FIELDS if k in want]
    return out or list(DEFAULT_FIELDS)


def select(rows: list[dict], sub: dict) -> list[dict]:
    """The ads this subscription is about, in its order, capped - the board's own
    filter and sort code, so what the email lists is what the page would show."""
    filters = sub.get("filters") or {}
    scope = sub.get("scope_manager")
    if scope:
        rows = [r for r in rows if views.person_matches(r.get("ads_manager"), scope)]
    out = ads_view.apply_filters(rows, dict(filters))
    out, _k, _d = ads_view.sort_rows(out, filters.get("sort"), filters.get("dir"))
    try:
        cap = int(filters.get("max_ads") or MAX_ADS_DEFAULT)
    except ValueError:
        cap = MAX_ADS_DEFAULT
    return out[:cap]


def _money(v) -> str:
    try:
        return f"${float(v):,.2f}"
    except (TypeError, ValueError):
        return "-"


def _pct(v) -> str:
    try:
        return f"{float(v):.2f}%"
    except (TypeError, ValueError):
        return "-"


def field_value(r: dict, key: str) -> str:
    """One field as text. Rates are the page's percentages already (decorate scaled them)."""
    from app.platforms.meta import ads_manager_url
    if key == "suggestion":
        tips = r.get("tips") or []
        return tips[0].get("final_text") or tips[0].get("label") or "-" if tips else "none"
    if key == "exact_edit":
        tips = ads_view.tips_of(r)
        ev = (tips[0].get("evidence") or {}) if tips else {}
        return ev.get("exact_edit") or "-"
    if key == "meta":
        return ads_manager_url(r.get("account_id"), r.get("ad_id")) or "-"
    if key in ("spend", "cpl", "cpm"):
        return _money(r.get(key))
    if key in ("ctr", "opt_in"):
        return _pct(r.get(key))
    if key == "leads":
        v = r.get("leads")
        return "-" if v is None else str(int(float(v)))
    if key == "frequency":
        v = r.get("frequency")
        return "-" if v is None else f"{float(v):.1f}"
    if key == "status_note":
        return r.get("status_note") or "Pending"
    v = r.get(key)
    return str(v) if v not in (None, "") else "-"


def describe_filters(filters: dict) -> str:
    """The filters in plain words, for the top of the email."""
    parts = [f"{filters.get('window') or config.SNAPSHOT_WINDOW_DAYS}-day window",
             ads_view.BUCKET_BY_KEY.get(filters.get("bucket") or "todo", ("Needs a decision",))[0]]
    names = {"action": "verdict", "am": "ads manager", "owner": "client success", "client": "client",
             "campaign": "campaign", "tip": "suggestion", "min_spend": "spend at least $", "q": "name contains"}
    for k, lbl in names.items():
        v = filters.get(k)
        if v:
            if k == "action":
                v = ads_view.label(v)
            elif k == "tip":
                v = {"any": "has one", "none": "has none"}.get(v) or ads_view.label(v)
            parts.append(f"{lbl}{v}" if lbl.endswith("$") else f"{lbl} {v}")
    if filters.get("sort"):
        parts.append(f"ordered by {filters['sort']}")
    return "; ".join(parts)


def render(sub: dict, rows: list[dict], base_url: str, when: datetime) -> tuple[str, str, str]:
    """(subject, text body, html body). Plain text first: the mail is read on a phone
    between calls; the HTML is the same words with the ad name as a link."""
    fields = clean_fields(sub.get("fields") or DEFAULT_FIELDS)
    filters = sub.get("filters") or {}
    day = when.strftime("%a %d %b %Y")
    name = (sub.get("name") or "Ads update").strip()
    subject = f"{name}: {len(rows)} ad{'s' if len(rows) != 1 else ''} - {day}"
    base = (base_url or "").rstrip("/")
    intro = f"{name} for {day}. {len(rows)} ad{'s' if len(rows) != 1 else ''} match: {describe_filters(filters)}."
    text = [intro, ""]
    htm = [f"<p style=\"margin:0 0 14px\">{html.escape(intro)}</p>"]
    if not rows:
        text.append("No ads match your filters today.")
        htm.append("<p>No ads match your filters today.</p>")
    else:
        htm.append("<ol style=\"padding-left:22px;margin:0\">")
        for i, r in enumerate(rows, 1):
            ad_name = str(r.get("ad_name") or r.get("ad_id") or "(unnamed ad)")
            link = f"{base}/ad/{r.get('ad_id')}?window={filters.get('window') or config.SNAPSHOT_WINDOW_DAYS}"
            text.append(f"{i}. {ad_name}")
            text.append(f"   {link}")
            htm.append(f"<li style=\"margin:0 0 12px\"><a href=\"{html.escape(link, quote=True)}\" style=\"font-weight:600\">{html.escape(ad_name)}</a>"
                       "<ul style=\"margin:4px 0 0;padding-left:18px\">")
            for k in fields:
                v = field_value(r, k)
                text.append(f"   - {FIELD_LABEL[k]}: {v}")
                if k == "meta" and v != "-":
                    htm.append(f"<li>{FIELD_LABEL[k]}: <a href=\"{html.escape(v, quote=True)}\">open in Meta</a></li>")
                else:
                    htm.append(f"<li>{html.escape(FIELD_LABEL[k])}: {html.escape(v)}</li>")
            htm.append("</ul></li>")
            text.append("")
        htm.append("</ol>")
    text.append(f"Manage this email: {base}/email-updates")
    htm.append(f"<p style=\"margin:16px 0 0;color:#666;font-size:12px\">Sent by AdPilot. <a href=\"{html.escape(base + '/email-updates', quote=True)}\">Manage this email</a>.</p>")
    body_html = ("<div style=\"font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;color:#1a1a1a;max-width:640px\">"
                 + "".join(htm) + "</div>")
    return subject, "\n".join(text), body_html


SMTP_TIMEOUT = 20
BLOCKED_HINT = "Requires Railway Pro plan (outbound SMTP is blocked on this plan)"


def smtp_settings() -> Optional[dict]:
    """The sender as configured - SMTP, or Resend over HTTPS when RESEND_API_KEY is set -
    or None with the missing names logged."""
    sender = config.EMAIL_FROM or config.SMTP_USER
    if config.RESEND_API_KEY:
        if not sender:
            log.error("email: RESEND_API_KEY set but EMAIL_FROM missing; nothing sent")
            return None
        return {"provider": "resend", "key": config.RESEND_API_KEY, "sender": sender}
    s = {"provider": "smtp", "host": config.SMTP_HOST, "port": config.SMTP_PORT, "user": config.SMTP_USER,
         "password": config.SMTP_PASSWORD, "sender": sender}
    missing = [k for k in ("host", "user", "password", "sender") if not s[k]]
    if missing:
        log.error("email: SMTP not configured - missing %s; nothing sent", ", ".join(missing))
        return None
    return s


def _send_resend(s: dict, to: str, subject: str, text: str, body_html: str) -> Optional[str]:
    """One HTTPS call. Resend answers 200 with an id, or 4xx with a message worth showing."""
    import requests
    try:
        r = requests.post("https://api.resend.com/emails", timeout=20,
                          headers={"Authorization": f"Bearer {s['key']}", "Content-Type": "application/json"},
                          json={"from": s["sender"], "to": [to], "subject": subject, "text": text, "html": body_html})
        if r.status_code >= 300:
            return f"Resend {r.status_code}: {r.text[:200]}"
        return None
    except Exception as exc:
        return f"Resend {type(exc).__name__}: {str(exc)[:200]}"


def send(to: str, subject: str, text: str, body_html: str) -> Optional[str]:
    """Deliver one email. Returns None on success, else the error as text - with the plain
    reason when the SMTP port simply never answered. Never raises, never logs the password."""
    s = smtp_settings()
    if s is None:
        return "SMTP not configured"
    if s["provider"] == "resend":
        err = _send_resend(s, to, subject, text, body_html)
    else:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = s["sender"]
        msg["To"] = to
        msg.set_content(text)
        msg.add_alternative(body_html, subtype="html")
        try:
            with smtplib.SMTP(s["host"], int(s["port"] or 587), timeout=SMTP_TIMEOUT) as conn:
                conn.starttls()
                conn.login(s["user"], s["password"])
                conn.send_message(msg)
            err = None
        except (TimeoutError, ConnectionRefusedError, OSError) as exc:
            # socket.timeout is TimeoutError; a firewall drop surfaces as exactly that
            log.error("email: SMTP connect to %s:%s failed - %s: %s", s["host"], s["port"], type(exc).__name__, str(exc)[:120])
            err = BLOCKED_HINT
        except Exception as exc:  # smtplib raises a dozen types; the text is what matters
            err = f"{type(exc).__name__}: {str(exc)[:200]}"
    if err:
        log.error("email: send to %s failed - %s", to, err)
    return err


def due(sub: dict, now: datetime) -> bool:
    """Past the send hour today (Eastern) and not yet sent today."""
    if not sub.get("active", True):
        return False
    local = now.astimezone(config.EASTERN)
    try:
        hour = int(sub.get("send_hour") if sub.get("send_hour") is not None else 7)
    except (TypeError, ValueError):
        hour = 7
    if local.hour < hour:
        return False
    last = snapshots.parse_ts(sub.get("last_sent_at"))
    if last is not None and last.astimezone(config.EASTERN).date() == local.date():
        return False
    return True


def run_due(subs: list[dict], rows_by_window: Callable[[int], list[dict]], now: Optional[datetime] = None,
            base_url: Optional[str] = None, sender: Callable = send) -> dict:
    """Send every due subscription. Counts are outcomes: `sent` is what left, `failed`
    is what did not, each failure logged with the address and the error."""
    now = now or datetime.now(timezone.utc)
    base_url = base_url or config.PUBLIC_BASE_URL
    out = {"subscriptions": len(subs), "due": 0, "sent": 0, "failed": 0, "empty": 0}
    for sub in subs:
        if not due(sub, now):
            continue
        out["due"] += 1
        try:
            w = int((sub.get("filters") or {}).get("window") or config.SNAPSHOT_WINDOW_DAYS)
        except ValueError:
            w = config.SNAPSHOT_WINDOW_DAYS
        rows = select(rows_by_window(w), sub)
        if not rows:
            out["empty"] += 1
        subject, text, body_html = render(sub, rows, base_url, now.astimezone(config.EASTERN))
        err = sender(sub["email"], subject, text, body_html)
        if err is None:
            out["sent"] += 1
            snapshots.update_email_subscription(sub["id"], {"last_sent_at": now.isoformat(), "last_count": len(rows),
                                                            "last_error": None})
        else:
            out["failed"] += 1
            snapshots.update_email_subscription(sub["id"], {"last_error": f"{now.isoformat()[:16]} {err}"})
    if out["due"] and not out["sent"]:
        log.error("email: %d due, none sent: %s", out["due"], out)
    elif out["due"]:
        log.info("email: %s", out)
    return out
