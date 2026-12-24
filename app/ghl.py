"""Scope note: the private integration currently carries `locations.readonly` only.
Contacts, opportunities and conversations all return 401, so lead counts and
response times are not available from here yet.
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Optional

import requests

from app import config  # noqa: F401  - loads .env
from app.monday import ClientRow

log = logging.getLogger("ghl")

BASE = "https://services.leadconnectorhq.com"
VERSION = "2021-07-28"          # required on every v2 call; omitting it 4xxs
_TIMEOUT = 30
_PAGE = 100
_MAX_PAGES = 30                 # 3,000 locations. Far above the real book.

_DEAD = re.compile(r"revoked|do\s*not\s*use|\bold\s*account\b|\btest\b|\bdemo\b", re.I)

_cache: dict[str, tuple[float, list[ClientRow]]] = {}
_TTL = 300


def is_configured() -> bool:
    return bool(os.getenv("GHL_PRIVATE_INTEGRATION_TOKEN", "").strip())


def _headers() -> dict:
    tok = os.getenv("GHL_PRIVATE_INTEGRATION_TOKEN", "").strip()
    return {"Authorization": f"Bearer {tok}", "Version": VERSION,
            "Accept": "application/json"}


def _region(loc: dict) -> Optional[str]:
    city, state = (loc.get("city") or "").strip(), (loc.get("state") or "").strip()
    if city and state:
        return f"{city}, {state}"
    return city or state or None


def fetch_locations(force: bool = False) -> Optional[list[ClientRow]]:
    """Cached for 5 minutes: this is ~8 sequential API calls and it sits on the request
    path for a page a dozen people may open at once.
    """
    if not is_configured():
        log.warning("ghl: no GHL_PRIVATE_INTEGRATION_TOKEN - skipping")
        return None
    hit = _cache.get("locations")
    if hit and not force and (time.time() - hit[0]) < _TTL:
        return hit[1]

    rows: list[ClientRow] = []
    skip = 0
    for page in range(_MAX_PAGES):
        try:
            r = requests.get(f"{BASE}/locations/search", headers=_headers(),
                             params={"limit": _PAGE, "skip": skip}, timeout=_TIMEOUT)
            r.raise_for_status()
            batch = r.json().get("locations") or []
        except Exception as exc:
            # Partial results are still worth showing, but never silently - the count
            # on screen would otherwise read as the whole book.
            log.warning("ghl: page at skip=%d failed (%s); returning %d rows so far",
                        skip, exc, len(rows))
            break
        for loc in batch:
            name = (loc.get("name") or "").strip()
            rows.append(ClientRow(
                id=loc.get("id", ""),
                client=name or "(unnamed sub-account)",
                region=_region(loc),
                status="Inactive" if _DEAD.search(name) else "Active",
                unmapped={k: v for k, v in (
                    ("Website", loc.get("website")),
                    ("Contact", " ".join(filter(None, [loc.get("firstName"),
                                                       loc.get("lastName")])).strip()),
                    ("Email", loc.get("email")),
                    ("Timezone", loc.get("timezone")),
                ) if v},
            ))
        if len(batch) < _PAGE:
            break
        skip += _PAGE
    else:
        log.warning("ghl: hit the %d-page ceiling - the list may be truncated", _MAX_PAGES)

    active = sum(1 for r in rows if r.is_active)
    log.info("ghl: %d sub-accounts (%d active, %d retired by name convention)",
             len(rows), active, len(rows) - active)
    _cache["locations"] = (time.time(), rows)
    return rows
