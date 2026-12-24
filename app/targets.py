"""Per-client business targets for the Phase 2 engine.

Resolution, in this order, and the SOURCE travels with the number on every result:
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Optional

import requests

from app import config  # noqa: F401  - loads .env

log = logging.getLogger("targets")

_TIMEOUT = 10


@dataclass(frozen=True)
class Targets:
    """What the engine judges against, and where each number came from."""

    target_cpl: Optional[float] = None
    #: "configured" | "board" | "none"
    target_source: str = "none"
    #: Leads the client expects per `lead_period_days`, at `lead_scope` ("client" today).
    lead_target: Optional[int] = None
    lead_period_days: int = 30
    lead_scope: str = "client"
    #: Free text a person left with the numbers.
    note: Optional[str] = None

    @property
    def configured(self) -> bool:
        return self.target_source == "configured" and self.target_cpl is not None

    @property
    def has_cpl(self) -> bool:
        return self.target_cpl is not None and self.target_cpl > 0

    @property
    def has_volume(self) -> bool:
        return self.lead_target is not None and self.lead_target > 0

    def describe(self) -> str:
        """One clause for a reason sentence: what the CPL figure is."""
        if not self.has_cpl:
            return "no cost-per-lead target"
        if self.target_source == "configured":
            return f"the ${self.target_cpl:,.0f} target"
        return f"the board's 7-day CPL of ${self.target_cpl:,.0f} (provisional, not an agreed target)"


def _base() -> Optional[tuple[str, str]]:
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
    if not url or not key:
        return None
    return url, key


def _headers(key: str, extra: Optional[dict] = None) -> dict:
    h = {"apikey": key, "Authorization": f"Bearer {key}",
         "Content-Type": "application/json"}
    if extra:
        h.update(extra)
    return h


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def load_all(platform: str = "meta") -> dict[str, dict]:
    b = _base()
    if b is None:
        return {}
    url, key = b
    try:
        r = requests.get(f"{url}/rest/v1/client_target", headers=_headers(key),
                         params={"select": "*", "platform": f"eq.{platform}", "order": "client_key.asc"},
                         timeout=_TIMEOUT)
        r.raise_for_status()
        out = {}
        for row in r.json():
            k = row.get("client_key")
            if k:
                out[str(k)] = row
        return out
    except Exception as exc:
        log.warning("targets: read failed (%s) - every client reads as unconfigured", exc)
        return {}


def save(client_key: str, client: str, target_cpl, lead_target, lead_period_days,
         note: str = "", by: str = "", platform: str = "meta") -> bool:
    """Upsert one client's targets on one platform. Empty values clear the field.
    Returns persisted."""
    b = _base()
    if b is None:
        log.warning("targets: cannot persist %s - no Supabase credentials", client_key)
        return False
    url, key = b
    row = {
        "client_key": client_key, "platform": platform or "meta", "client": (client or "")[:200] or None,
        "target_cpl": _num(target_cpl),
        "lead_target": int(_num(lead_target)) if _num(lead_target) is not None else None,
        "lead_period_days": int(_num(lead_period_days) or 30),
        "lead_scope": "client",
        "note": (note or "")[:300] or None,
        "set_by": by or None, "set_at": "now()",
    }
    try:
        r = requests.post(f"{url}/rest/v1/client_target",
                          headers=_headers(key, {"Prefer": "resolution=merge-duplicates,return=minimal"}),
                          json=[row], timeout=_TIMEOUT)
        r.raise_for_status()
        log.info("targets: %s/%s -> cpl=%s leads=%s/%sd by %s", platform, client_key, row["target_cpl"],
                 row["lead_target"], row["lead_period_days"], by or "anonymous")
        return True
    except Exception as exc:
        log.warning("targets: write failed for %s (%s)", client_key, exc)
        return False


def resolve(client_key: str, board_cpl: Optional[float], configured: Optional[dict] = None) -> Targets:
    """The targets for one client: the configured row when it has a CPL, else the
    board's figure as a provisional reference, else none. `configured` is the row
    from load_all(), passed in so a sweep resolves a hundred clients on one read."""
    row = configured or {}
    cpl = _num(row.get("target_cpl"))
    leads = _num(row.get("lead_target"))
    period = int(_num(row.get("lead_period_days")) or 30)
    if cpl is not None:
        return Targets(target_cpl=cpl, target_source="configured",
                       lead_target=int(leads) if leads else None, lead_period_days=period,
                       lead_scope=row.get("lead_scope") or "client", note=row.get("note"))
    board = _num(board_cpl)
    if board is not None:
        return Targets(target_cpl=board, target_source="board",
                       lead_target=int(leads) if leads else None, lead_period_days=period,
                       lead_scope=row.get("lead_scope") or "client", note=row.get("note"))
    return Targets(target_cpl=None, target_source="none",
                   lead_target=int(leads) if leads else None, lead_period_days=period,
                   lead_scope=row.get("lead_scope") or "client", note=row.get("note"))
