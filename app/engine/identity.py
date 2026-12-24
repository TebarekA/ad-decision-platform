from __future__ import annotations


def suggestion_key(kind: str, ev: dict) -> str:
    """What makes two tips the same tip on the client page."""
    src = ev.get("source_client") or ev.get("source_ad_id") or ""
    return f"{kind}|{src}"


def tip_identity(kind: str, key, ev) -> str:
    if isinstance(ev, dict) and (ev.get("source_client") or ev.get("source_ad_id")):
        return suggestion_key(kind, ev)
    return key or kind
