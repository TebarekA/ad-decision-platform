"""Pure shaping of stored rows; the store is read in the route."""
from __future__ import annotations

from typing import Iterable, Optional

from app import snapshots
from app.web.ads_view import label


def streaks(verdicts: Iterable[dict]) -> list[dict]:
    """The verdict history as streaks: consecutive sweeps with the same verdict fold
    into one entry with its first and last time and how many sweeps it held. Newest
    first. This is the line a manager reads: "Cut since 3 Sep, was Working before"."""
    out: list[dict] = []
    for v in verdicts:                       # oldest first
        action = v.get("action") or "?"
        at = v.get("captured_at")
        if out and out[-1]["action"] == action:
            out[-1]["until"] = at
            out[-1]["sweeps"] += 1
            out[-1]["reason"] = v.get("reason") or out[-1]["reason"]
            out[-1]["confidence"] = v.get("confidence") or out[-1]["confidence"]
        else:
            out.append({"action": action, "label": label(action), "since": at, "until": at, "sweeps": 1,
                        "reason": v.get("reason") or "", "confidence": v.get("confidence")})
    out.reverse()
    return out


def hours_between(a: Optional[str], b: Optional[str]) -> Optional[float]:
    x, y = snapshots.parse_ts(a), snapshots.parse_ts(b)
    if x is None or y is None:
        return None
    return round((y - x).total_seconds() / 3600.0, 1)
