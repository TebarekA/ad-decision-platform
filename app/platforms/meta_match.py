"""Why this is not a one-liner. Three signals exist and they disagree:

  1. the board's ad-account-number column - authoritative when present and valid,
     but blank on 49 of 108 live Facebook rows and provably wrong on at least two
  2. the account name - inference, and the trade words ("Heating", "Air", "Plumbing")
     collide constantly across a 746-account portfolio
  3. hand verification against live spend - recorded in the map file
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

MAP_PATH = Path(__file__).resolve().parents[2] / "data" / "meta_account_map.json"
MAP_PATHS: dict[str, Path] = {
    "meta": MAP_PATH,
    "google_ads": Path(__file__).resolve().parents[2] / "data" / "google_account_map.json",
    "tiktok": Path(__file__).resolve().parents[2] / "data" / "tiktok_account_map.json",
}


def overrides_for(platform: str) -> dict[str, dict]:
    """The hand-verified map for one platform; {} for a platform without one."""
    path = MAP_PATHS.get(platform)
    return load_overrides(str(path)) if path else {}

#: Confidence, strongest first. Used for display and for deciding what a human must check.
BOARD_ID = "board_id"          # the board's own account number matched exactly
OVERRIDE = "override"          # hand-verified in the map file
NAME_EXACT = "name_exact"      # normalised names are identical
NAME_STRICT = "name_strict"    # containment/word rules, exactly one survivor
AMBIGUOUS = "ambiguous"        # several plausible accounts - deliberately NOT matched
UNMATCHED = "unmatched"

_TRADE = frozenset("""
heating air hvac plumbing electric electrical roofing pest control solution pro
conditioning cooling home comfort service llc inc co the and of corp company
group dba mechanical fencing fence repair garage door window deck
exterior contractor season heat cool
""".split())

_AGENCY = re.compile(
    r"\b(sm|example\s*agency|exampleagency|paused|our\s*agency|agency|backup|"
    r"back\s*up|copy|test|new|old|free|\d{4}|\d\.\d)\b", re.I)

_MIN_KEY = 8


def _clean(s: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _AGENCY.sub(" ", (s or "").lower())).strip()


def _stem(w: str) -> str:
    """Fold a trailing plural so 'contractors' and 'contractor' compare equal."""
    if len(w) > 4 and w.endswith("es") and not w.endswith("ses"):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def _tokens(s: Optional[str]) -> set[str]:
    out = set()
    for w in _clean(s).split():
        st = _stem(w)
        if st in _TRADE or w in _TRADE or len(st) <= 2:
            continue
        out.add(st)
    return out


def _key(s: Optional[str]) -> str:
    return "".join(sorted(_tokens(s)))


def digits(s: Optional[str]) -> str:
    return re.sub(r"\D", "", s or "")


def is_valid_account_id(s: Optional[str]) -> bool:
    """Meta ad-account ids are 15-16 digits. The board contains 8- and 17-digit values."""
    return 15 <= len(digits(s)) <= 16


@dataclass(frozen=True)
class Match:
    client: str
    account_ids: tuple[str, ...]
    confidence: str
    reason: str
    account_names: tuple[str, ...] = field(default_factory=tuple)

    @property
    def matched(self) -> bool:
        return bool(self.account_ids)

    @property
    def needs_human(self) -> bool:
        return self.confidence in (AMBIGUOUS, UNMATCHED, NAME_STRICT)


@lru_cache(maxsize=1)
def load_overrides(path: str = "") -> dict[str, dict]:
    """Client name -> {account_id, meta_name, confidence} from the hand-verified map."""
    p = Path(path) if path else MAP_PATH
    if not p.exists():
        return {}
    raw = json.loads(p.read_text(encoding="utf-8"))
    out: dict[str, dict] = {}
    for tier in ("verified_two_signals", "name_match_rivals_dormant", "probable"):
        for client, v in (raw.get(tier) or {}).items():
            if client.startswith("_"):
                continue
            out[client.strip().lower()] = {**v, "tier": tier}
    return out


def resolve(
    client: str,
    board_account_id: Optional[str],
    accounts: Sequence[Mapping],
    *,
    overrides: Optional[Mapping[str, dict]] = None,
) -> Match:
    """Map one board client to Meta account(s).

    ``accounts`` is a sequence of Meta ad-account dicts with at least ``id``/
    ``account_id`` and ``name``.
    """
    ov = overrides if overrides is not None else load_overrides()
    name = (client or "").strip()

    by_num: dict[str, Mapping] = {}
    for a in accounts:
        by_num[digits(a.get("account_id") or a.get("id"))] = a

    def out(ids, conf, reason):
        ids = tuple(ids)
        names = tuple((by_num.get(i, {}) or {}).get("name", "") for i in ids)
        return Match(name, ids, conf, reason, names)

    # 1. hand-verified map wins over everything, including a board number, because
    #    two board numbers are known wrong.
    hit = ov.get(name.lower())
    if hit:
        aid = digits(hit.get("account_id"))
        if aid in by_num:
            return out([aid], OVERRIDE, f"hand-verified ({hit.get('tier')})")
        return Match(name, (), UNMATCHED,
                     f"map names account {aid} but the token cannot see it")

    # 2. the board's own number.
    bid = digits(board_account_id)
    if bid:
        if bid in by_num:
            return out([bid], BOARD_ID, "board account number matched")
        if not is_valid_account_id(bid):
            return Match(name, (), UNMATCHED,
                         f"board account number {bid} is {len(bid)} digits, not a valid Meta id")
        return Match(name, (), UNMATCHED,
                     f"board account number {bid} is not in the portfolio we can see")

    # 3. name inference.
    ck, ct = _key(name), _tokens(name)
    if not ct:
        return Match(name, (), UNMATCHED, "client name has no distinctive words")

    exact, strict = [], []
    for a in accounts:
        ak, at = _key(a.get("name")), _tokens(a.get("name"))
        if not at:
            continue
        aid = digits(a.get("account_id") or a.get("id"))
        if ak == ck:
            exact.append(aid)
            continue
        shorter = min(len(ak), len(ck))
        if (ck in ak or ak in ck) and shorter >= _MIN_KEY:
            strict.append(aid)
        elif len(ct & at) >= 2 and (ct <= at or at <= ct):
            strict.append(aid)
        elif len(ct) == 1 and ct <= at and len(next(iter(ct))) >= 4:
            strict.append(aid)

    if len(exact) == 1:
        return out(exact, NAME_EXACT, "normalised names identical")
    if len(exact) > 1:
        return Match(name, (), AMBIGUOUS,
                     f"{len(exact)} accounts share this exact normalised name")
    if len(strict) == 1:
        return out(strict, NAME_STRICT, "single strict name match - unverified")
    if len(strict) > 1:
        return Match(name, (), AMBIGUOUS, f"{len(strict)} plausible accounts - needs a human")
    return Match(name, (), UNMATCHED, "no account name resembles this client")


def resolve_all(rows: Iterable, accounts: Sequence[Mapping]) -> dict[str, Match]:
    """Resolve every board row, de-duplicated by client name."""
    ov = load_overrides()
    seen: dict[str, Optional[str]] = {}
    for r in rows:
        c = (getattr(r, "client", "") or "").strip()
        if not c:
            continue
        if c not in seen or (seen[c] is None and getattr(r, "account_id", None)):
            seen[c] = getattr(r, "account_id", None)
    return {c: resolve(c, aid, accounts, overrides=ov) for c, aid in seen.items()}
