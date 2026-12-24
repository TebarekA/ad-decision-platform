from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

# Placeholder settings, so the suite needs no .env. The address is a closed local port:
# a test that tried to reach a real service would fail.
for _k, _v in {"META_ACCESS_TOKEN": "test", "META_BUSINESS_ID": "1", "MONDAY_API_TOKEN": "test",
               "MONDAY_CLIENT_BOARD_ID": "1", "SUPABASE_URL": "http://127.0.0.1:9",
               "SUPABASE_SERVICE_KEY": "test"}.items():
    os.environ[_k] = _v

from app.engine.models import Account, Ad, Baseline, Metrics

NOW = datetime(2026, 8, 23, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _settings_offline(monkeypatch):
    from app import settings
    monkeypatch.setattr(settings, "_base", lambda: None)
    monkeypatch.delenv("VERDICT_ENGINE", raising=False)
    settings.clear_cache()
    yield
    settings.clear_cache()


@pytest.fixture(autouse=True)
def _sample_roster(request, monkeypatch):
    """Page tests read the invented clients as if they were the connected roster."""
    if request.module.__name__.rsplit(".", 1)[-1] in ("test_monday", "test_web"):
        return
    from app import monday, sample
    rows = sample.rows()
    for r in rows:
        r.platform = {"Meta": "Facebook"}.get(r.platform, r.platform)
    monkeypatch.setattr(monday, "fetch_all", lambda *a, **k: rows)


def sample_snapshots() -> dict[str, dict]:
    """One stored sweep row per invented client, for tests of the live columns."""
    from app import sample, snapshots
    out = {}
    for i, r in enumerate(sample.rows()):
        leads, impressions, clicks = 20 + i, 90_000 + 4_000 * i, 1_800 + 90 * i
        key = snapshots.client_key(r.client)
        out[key] = {"client_key": key, "client": r.client, "window_days": 30, "status": "ok", "confidence": "name_exact",
                    "account_id": f"{i + 1:03d}", "account_name": r.client, "captured_at": datetime.now(timezone.utc).isoformat(),
                    "spend": r.spend, "leads": leads, "impressions": impressions, "clicks": clicks, "cpl": r.spend / leads,
                    "cpm": r.spend / impressions * 1000, "ctr": clicks / impressions, "opt_in": leads / clicks,
                    "ads": 6, "delivering": 4, "needs_action": 1, "verdicts": {"cut": 1, "keep": 3}}
    return out


@pytest.fixture
def sample_sweep(monkeypatch):
    from app import snapshots
    monkeypatch.setattr(snapshots, "latest_by_client", lambda *a, **k: sample_snapshots())
    from tests.test_ads_view import ad
    monkeypatch.setattr(snapshots, "current_ads", lambda *a, **k: [ad(name="A", client="Keystone Comfort HVAC")])
    monkeypatch.setattr(snapshots, "is_configured", lambda: True)
    monkeypatch.setattr(snapshots, "last_finished_run", lambda *a, **k: {"run_id": "r1", "finished_at": "2026-08-30T12:00:00+00:00"})
    monkeypatch.setattr(snapshots, "open_verdict_status", lambda: ({}, True))


@pytest.fixture(autouse=True)
def _fresh_per_run_cache():
    def _clear():
        mod = sys.modules.get("app.web.app")
        if mod is not None:
            mod._per_run_cache.clear()
        snaps = sys.modules.get("app.snapshots")
        if snaps is not None:
            snaps._columns_cache.clear()
    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _tiktok_not_connected(monkeypatch):
    from app import config
    real = config.is_configured
    monkeypatch.setattr(config, "is_configured", lambda group: False if group == "tiktok" else real(group))


@pytest.fixture
def now() -> datetime:
    return NOW


@pytest.fixture
def account() -> Account:
    return Account(
        id="act_1",
        client_name="Keystone Comfort HVAC",
        platform="meta",
        target_cpl=60.0,
        ads_manager="Casey",
        region="Pittsburgh, PA",
    )


@pytest.fixture
def baseline() -> Baseline:
    return Baseline(
        account_id="act_1",
        cpm_median=10.0,
        ctr_median=0.04,
        opt_in_median=0.02,
        days_history=30,
        is_fallback=False,
    )


def make_ad(
    account: Account,
    *,
    spend: float = 500.0,
    impressions: int = 50_000,
    clicks: int = 2_000,
    leads: int = 40,
    age_hours: float = 240.0,
    edited_hours_ago: float | None = None,
    frequency: float | None = 1.2,
    negative_comments: int = 0,
    was_performing: bool = False,
    ad_id: str = "ad_1",
    clicks_all: int | None = None,
    reach: int | None = None,
    landing_page_views: int | None = None,
    destination: str | None = None,
    objective_family: str | None = None,
    season: str | None = None,
    spend_band: str | None = None,
    audience_type: str | None = None,
) -> Ad:
    return Ad(
        id=ad_id,
        name="test ad",
        account=account,
        metrics=Metrics(spend=spend, impressions=impressions, clicks=clicks, leads=leads,
                        clicks_all=clicks_all, reach=reach,
                        landing_page_views=landing_page_views),
        created_at=NOW - timedelta(hours=age_hours),
        last_edited_at=None if edited_hours_ago is None else NOW - timedelta(hours=edited_hours_ago),
        frequency=frequency,
        negative_comments=negative_comments,
        was_performing=was_performing,
        destination=destination,
        objective_family=objective_family,
        season=season,
        spend_band=spend_band,
        audience_type=audience_type,
    )
