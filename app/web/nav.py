"""Sidebar structure.

One list, so adding a destination is one entry rather than a template edit. Sections
are the parts of the business the system covers; ads operations is the only one built.
"""
from __future__ import annotations

from typing import Optional

PLATFORMS: list[tuple[str, Optional[str]]] = [
    ("Consolidated", None),
    ("Meta", "Facebook"),
    ("Google", "YouTube"),
    ("TikTok", "TikTok"),
]



def visible_platforms() -> tuple[str, ...]:
    from app import config
    out = ["Facebook"]
    if config.is_configured("google_ads"):
        out.append("YouTube")
    if config.is_configured("tiktok"):
        out.append("TikTok")
    return tuple(out)


VISIBLE_PLATFORMS: tuple[str, ...] = visible_platforms()

#: Where "home" goes while the rail offers a single platform. A bare / would land on
#: a consolidated view that is not on the rail and cannot be navigated back to.
DEFAULT_PLATFORM: Optional[str] = "Facebook"

DISPLAY_NAME: dict[str, str] = {v: k for k, v in PLATFORMS if v}


def platform_label(monday_label: Optional[str]) -> str:
    """"Facebook" -> "Meta". Unknown labels pass through unchanged rather than being
    dropped: a new service board appearing should show up under its own name, not
    vanish because nobody added it here."""
    if not monday_label:
        return "Consolidated"
    return DISPLAY_NAME.get(monday_label.strip(), monday_label.strip())


def _platform_items(platform: Optional[str]) -> list[tuple[str, str, str, Optional[str]]]:
    """What one platform offers: its ads, its analytics, its LLM answers.

    Everything on the analytics and LLM pages is data from ONE platform, so both live
    under that platform's heading rather than beside it - a top-level "Analytics" entry
    implies a cross-platform view that does not exist. Each is hidden with its flag for
    the same reason the other platform tabs are hidden: a rail entry that opens an empty
    page invites "why is this blank" on every visit.

    No standalone "Ads" heading either. Opening Meta should show Meta's ADS - that is
    what the platform means to the team, and cutting and scaling happens per ad.
    """
    from app import config
    q = "" if platform is None else f"?platform={platform}"
    items: list[tuple[str, str, str, Optional[str]]] = [(f"/{q}", "Ads", "dashboard", platform)]
    if config.ENABLE_ANALYTICS and platform in (None, "Facebook"):
        items.append((f"/analytics{q}", "Analytics", "analytics", platform))
    if config.ENABLE_LLM_ANALYSIS and platform in (None, "Facebook"):
        items.append((f"/llm{q}", "LLM Usage", "llm", platform))
    items.append(("/changes", "Change history", "changes", platform))
    if config.ENABLE_EMAIL_UPDATES and platform in (None, "Facebook"):
        items.append((f"/email-updates{q}", "Email Updates", "email", platform))
    return items


#: (section title, [(group label, group key, items)])
def _sections() -> list[tuple[str, list[tuple[str, str, list]]]]:
    """One group per platform the rail can answer for, each holding its pages."""
    groups = [(label, (platform or "all").lower(), _platform_items(platform))
              for label, platform in PLATFORMS if platform in VISIBLE_PLATFORMS]
    return [("Ads Operations", [g for g in groups if g[2]])]


SECTIONS: list[tuple[str, list[tuple[str, str, list]]]] = _sections()


def sections() -> list[tuple[str, list[tuple[str, str, list]]]]:
    global VISIBLE_PLATFORMS
    VISIBLE_PLATFORMS = visible_platforms()
    return _sections()
