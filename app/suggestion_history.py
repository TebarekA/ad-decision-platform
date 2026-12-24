"""One row per (ad, window, suggestion identity, referenced ad). The sweep upserts what each
ad carries this run: a new pair is inserted with `first_at` (the day the tip first appeared,
from its evidence, else now); a pair seen before keeps its first date - a database trigger
preserves `first_at` and `run_first` on update - and gets this run's evidence, `last_at`
and `run_last`. The ad page reads the ad's rows newest first, so what was suggested last
month and has since gone is still there to be seen.
"""
from __future__ import annotations

import json
from typing import Iterable

from app.engine.identity import tip_identity


def _tips(row: dict) -> list[dict]:
    s = row.get("suggestions")
    if isinstance(s, str):
        try:
            s = json.loads(s)
        except ValueError:
            s = None
    return [t for t in (s or []) if isinstance(t, dict) and t.get("action")]


def rows_for(ad_rows: Iterable[dict], window_days: int, run_id: str, now: str) -> list[dict]:
    """The history rows this sweep contributes, one per (ad, identity, referenced ad)."""
    out: list[dict] = []
    seen: set = set()
    for r in ad_rows:
        ad_id = str(r.get("ad_id") or "")
        if not ad_id:
            continue
        for t in _tips(r):
            ev = t.get("evidence") or {}
            ident = tip_identity(t["action"], t.get("key"), ev)
            src = str(ev.get("source_ad_id") or "")
            k = (ad_id, ident, src)
            if k in seen:
                continue
            seen.add(k)
            since = ev.get("since")
            out.append({"ad_id": ad_id, "window_days": int(window_days), "identity": ident, "source_ad_id": src,
                        "kind": t["action"], "client_key": r.get("client_key"), "evidence": ev,
                        "first_at": f"{since}T00:00:00+00:00" if since else now, "last_at": now,
                        "run_first": run_id, "run_last": run_id})
    return out
