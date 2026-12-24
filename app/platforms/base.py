"""Ad platform adapters, and the window arithmetic they share."""
from __future__ import annotations

import calendar
import logging
from datetime import datetime, timedelta, timezone
from typing import Iterable, Protocol
from zoneinfo import ZoneInfo

from app.engine.models import Account, Ad

log = logging.getLogger("platform")


class AdPlatform(Protocol):
    """One ad platform. Read-only in Phase 1."""

    name: str

    def list_accounts(self) -> Iterable[Account]:
        ...

    def list_ads(self, account: Account, days: int) -> Iterable[Ad]:
        """Live ads for one account with `days` of trailing metrics attached."""
        ...

    def negative_comment_count(self, ad: Ad, days: int) -> int:
        """Negative comments on an ad's post in the window.

        Load-bearing: a previously-good ad that went bad is often a comments problem,
        not a creative problem, and killing it would be wrong. See decision-engine 4a.
        Return 0 if the platform cannot answer - never raise into the diagnosis path.
        """
        ...


def account_zone(account: Account):
    """The account's timezone, or UTC when it is missing or unknown - said in the log."""
    if not account.timezone_name:
        return timezone.utc
    try:
        return ZoneInfo(account.timezone_name)
    except Exception:
        log.warning("platform: unknown timezone %r on account %s - days cut in UTC",
                    account.timezone_name, account.id)
        return timezone.utc


def window_bounds(account: Account, days: int, now: datetime) -> tuple:
    """(since, until, prev_since, prev_until, window_end) for a `days`-day window."""
    zone = account_zone(account)
    until = now.astimezone(zone).date() - timedelta(days=1)
    since = until - timedelta(days=days - 1)
    prev_until = since - timedelta(days=1)
    prev_since = prev_until - timedelta(days=days - 1)
    window_end = datetime.combine(until + timedelta(days=1), datetime.min.time(), tzinfo=zone).astimezone(timezone.utc)
    return since, until, prev_since, prev_until, window_end


def period_bounds(account: Account, period_days: int, now: datetime) -> dict:
    until = now.astimezone(account_zone(account)).date() - timedelta(days=1)
    if int(period_days) == 30:
        return {"kind": "calendar_month", "since": until.replace(day=1).isoformat(), "until": until.isoformat(),
                "days_elapsed": until.day, "days_in_period": calendar.monthrange(until.year, until.month)[1]}
    since = until - timedelta(days=int(period_days) - 1)
    return {"kind": "rolling", "since": since.isoformat(), "until": until.isoformat(),
            "days_elapsed": int(period_days), "days_in_period": int(period_days)}
