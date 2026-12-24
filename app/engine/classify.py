"""Deriving the bucket dimensions that no API supplies.

Every function here is deterministic and testable. Nothing calls an LLM; the LLM layer
(app/llm.py) sits ON TOP of this and is only consulted for what the keywords miss, so
the common case stays free, auditable, and identical between runs.

Every classifier returns None rather than a guess. A wrong vertical silently pools an
HVAC ad with a roofer; None puts the ad in no bucket and says so on the row.
"""
from __future__ import annotations

import logging
import re
from typing import Iterable, Optional

log = logging.getLogger("engine.classify")


OBJECTIVE_FAMILY: dict[str, str] = {
    "OUTCOME_LEADS": "lead",
    "LEAD_GENERATION": "lead",
    "OUTCOME_SALES": "conversion",
    "CONVERSIONS": "conversion",
    "PRODUCT_CATALOG_SALES": "conversion",
    "OUTCOME_TRAFFIC": "traffic",
    "LINK_CLICKS": "traffic",
    "MESSAGES": "messaging",
    "OUTCOME_ENGAGEMENT": "engagement",
    "POST_ENGAGEMENT": "engagement",
    "PAGE_LIKES": "engagement",
    "VIDEO_VIEWS": "engagement",
    "EVENT_RESPONSES": "engagement",
    "OUTCOME_AWARENESS": "awareness",
    "BRAND_AWARENESS": "awareness",
    "REACH": "awareness",
    "OUTCOME_APP_PROMOTION": "app",
    "APP_INSTALLS": "app",
}

#: The optimization goal is more specific than the objective and wins where they
#: disagree - a MESSAGES campaign optimizing for LEAD_GENERATION is a lead ad.
GOAL_FAMILY: dict[str, str] = {
    "LEAD_GENERATION": "lead",
    "QUALITY_LEAD": "lead",
    "OFFSITE_CONVERSIONS": "conversion",
    "CONVERSATIONS": "messaging",
    "LANDING_PAGE_VIEWS": "traffic",
    "LINK_CLICKS": "traffic",
    "POST_ENGAGEMENT": "engagement",
    "PAGE_LIKES": "engagement",
    "THRUPLAY": "engagement",
    "VIDEO_VIEWS": "engagement",
    "REACH": "awareness",
    "IMPRESSIONS": "awareness",
    "AD_RECALL_LIFT": "awareness",
}


def objective_family(objective: Optional[str],
                     optimization_goal: Optional[str] = None) -> Optional[str]:
    """Normalize Meta's objective vocabulary to one of six families.

    An UNKNOWN objective returns None and is logged. Guessing would put a campaign
    type nobody has seen into a bucket with campaigns it has nothing to do with, and
    the bucket median would move without anyone knowing why.
    """
    goal = (optimization_goal or "").strip().upper()
    if goal in GOAL_FAMILY:
        return GOAL_FAMILY[goal]
    obj = (objective or "").strip().upper()
    if obj in OBJECTIVE_FAMILY:
        return OBJECTIVE_FAMILY[obj]
    if obj or goal:
        log.info("classify: unmapped objective=%r goal=%r - no family assigned",
                 objective, optimization_goal)
    return None


# --------------------------------------------------------------------------- #
# Destination type
# --------------------------------------------------------------------------- #
def destination_type(lead_gen_form_id: Optional[str] = None,
                     action_types: Optional[Iterable[str]] = None,
                     optimization_goal: Optional[str] = None,
                     link_url: Optional[str] = None) -> Optional[str]:
    """Where the ad actually sends people."""
    if lead_gen_form_id:
        return "lead_form"

    acts = {str(a).lower() for a in (action_types or [])}
    goal = (optimization_goal or "").strip().upper()

    if goal == "CONVERSATIONS" or any("messaging" in a for a in acts):
        return "message_thread"
    if "landing_page_view" in acts or goal == "LANDING_PAGE_VIEWS":
        return "landing_page"
    if any(a.startswith("onsite_conversion.lead") or a == "lead" for a in acts):
        return "lead_form"
    if link_url:
        # A link with no landing-page view recorded. Real but unconfirmed - say so
        # rather than calling it a landing page and judging it on page speed.
        return "external_link"
    return None


VERTICAL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "hvac": ("hvac", "heating", "cooling", "air conditioning", "furnace", "heat pump",
             "ac repair", "a/c", "air conditioner", "mini split", "ductless", "boiler",
             "comfort", "climate control", "hvacr", "air service", " air", "mechanical",
             "duct", "heat ", "refrigeration", " ac ", "indoor air"),
    "roofing": ("roof", "roofer", "shingle", "gutter", "siding", "storm damage"),
    "flooring": ("floor", "epoxy", "hardwood", "carpet", "tile", "laminate",
                 "garage floor", "coating"),
    "plumbing": ("plumb", "drain", "sewer", "water heater", "leak", "septic"),
    "electrical": ("electric", "electrician", "panel upgrade", "generator", "wiring"),
    "windows": ("window", "door", "glass replacement"),
    "solar": ("solar", "photovoltaic", "pv panel"),
    "pest": ("pest", "exterminat", "termite", "rodent"),
    "landscaping": ("landscap", "lawn", "irrigation", "tree service", "hardscape"),
    "remodeling": ("remodel", "renovat", "kitchen", "bathroom", "custom home", "bath ",
                   "shower", "construction", "residential"),
    "fencing": ("fenc",),
    "water": ("water treatment", "water softener", "aqua", "filtration"),
}


def _stem_hits(stem: str, blob: str) -> bool:
    """A stem padded with a space means "this word, whole" - a whole-word match on `air`, not a
    substring. Without it " air" matched "Airbnb" and "heat " matched nothing useful.
    Unpadded stems stay substrings on purpose: "plumb" is meant to catch "plumbing"."""
    if stem != stem.strip():
        return re.search(r"\b" + re.escape(stem.strip()) + r"\b", blob) is not None
    return stem in blob


def vertical_from_text(*texts: Optional[str]) -> Optional[str]:
    """First matching vertical across client name and ad copy, or None."""
    blob = " " + " ".join(t.lower() for t in texts if t) + " "
    if not blob.strip():
        return None
    scores: dict[str, int] = {}
    for vert, words in VERTICAL_KEYWORDS.items():
        hits = sum(1 for w in words if _stem_hits(w, blob))
        if hits:
            scores[vert] = hits
    if not scores:
        return None
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        log.info("classify: vertical ambiguous %s - leaving unclassified",
                 [r[0] for r in ranked[:3]])
        return None
    return ranked[0][0]


SEASON_KEYWORDS: dict[str, tuple[str, ...]] = {
    "cooling": ("air conditioning", "a/c", " ac ", "ac unit", "cooling", "cool down",
                "beat the heat", "summer", "air conditioner"),
    "heating": ("furnace", "heating", "heat pump", "boiler", "keep warm", "winter",
                "cold snap", "no heat"),
    "weather_event": ("storm", "hail", "hurricane", "freeze", "emergency", "flood"),
}


def season_from_text(*texts: Optional[str]) -> Optional[str]:
    """cooling / heating / weather_event / year_round, from the ad's own copy.

    Returns "year_round" only when copy exists and names no season - that is a real
    finding. Returns None when there is no copy to read, which is a different state
    and must not be pooled with it.
    """
    blob = " ".join(t.lower() for t in texts if t)
    if not blob.strip():
        return None
    scores = {s: sum(1 for w in words if w in blob)
              for s, words in SEASON_KEYWORDS.items()}
    scores = {k: v for k, v in scores.items() if v}
    if not scores:
        return "year_round"
    return max(scores.items(), key=lambda kv: kv[1])[0]


# --------------------------------------------------------------------------- #
# Offer / intent - a COMPARISON dimension, never a filter
# --------------------------------------------------------------------------- #
OFFER_KEYWORDS: dict[str, tuple[str, ...]] = {
    "financing": ("0%", "no interest", "financing", "per month", "/mo", "monthly payment",
                  "per week", "pwk", "payment plan", "as low as"),
    "free_estimate": ("free estimate", "free quote", "free consultation", "no obligation",
                      "free inspection"),
    "tune_up": ("tune up", "tune-up", "maintenance", "seasonal check", "service plan"),
    "discount": ("% off", "save $", "coupon", "special", "deal", "sale"),
    "replacement": ("replace", "new system", "new unit", "upgrade your"),
    "emergency": ("same day", "24/7", "emergency", "no heat", "no cooling"),
    "rebate": ("rebate", "tax credit", "incentive"),
}


def offer_from_text(*texts: Optional[str]) -> Optional[str]:
    """What the ad is offering. Reported as a DIFFERENCE against exemplars.

    Deliberately not a bucket filter: if two ads had to share an offer to be compared,
    the engine could never say "the winners in your bucket run a financing offer and
    you do not", which is the entire point of TRY_CONCEPT and TRANSFER_ELEMENT.
    """
    blob = " ".join(t.lower() for t in texts if t)
    if not blob.strip():
        return None
    scores = {o: sum(1 for w in words if w in blob)
              for o, words in OFFER_KEYWORDS.items()}
    scores = {k: v for k, v in scores.items() if v}
    if not scores:
        return None
    return max(scores.items(), key=lambda kv: kv[1])[0]


# --------------------------------------------------------------------------- #
# Climate zone
# --------------------------------------------------------------------------- #
# Coarse and stable on purpose. With 84 reachable clients there is not enough data per
# (vertical x region x season) cell to fit a regional coefficient - that would be noise
# with a decimal point. Four bands used as an eligibility FILTER need no fitting.
CLIMATE_BY_STATE: dict[str, str] = {}
for _zone, _states in {
    "hot_humid": ("FL", "LA", "MS", "AL", "GA", "SC", "TX", "AR", "HI"),
    "hot_dry": ("AZ", "NV", "NM", "CA", "UT"),
    "mixed": ("NC", "TN", "VA", "KY", "MD", "DE", "OK", "KS", "MO", "WV", "DC"),
    "cold": ("PA", "NY", "NJ", "CT", "RI", "MA", "VT", "NH", "ME", "OH", "MI", "IN",
             "IL", "WI", "MN", "IA", "NE", "SD", "ND", "MT", "WY", "CO", "ID", "OR",
             "WA", "AK"),
}.items():
    for _s in _states:
        CLIMATE_BY_STATE[_s] = _zone

_STATE_RE = re.compile(r"\b([A-Z]{2})\b")

STATE_NAMES = {
    "florida": "FL", "texas": "TX", "arizona": "AZ", "california": "CA",
    "pennsylvania": "PA", "new york": "NY", "ohio": "OH", "michigan": "MI",
    "georgia": "GA", "north carolina": "NC", "tennessee": "TN", "oregon": "OR",
    "washington": "WA", "colorado": "CO", "illinois": "IL", "indiana": "IN",
    "alabama": "AL", "louisiana": "LA", "nevada": "NV", "utah": "UT",
    "massachusetts": "MA", "new jersey": "NJ", "virginia": "VA", "maryland": "MD",
    "missouri": "MO", "kansas": "KS", "oklahoma": "OK", "kentucky": "KY",
    "wisconsin": "WI", "minnesota": "MN", "iowa": "IA", "south carolina": "SC",
    "mississippi": "MS", "arkansas": "AR", "new mexico": "NM", "idaho": "ID",
    "montana": "MT", "nebraska": "NE", "connecticut": "CT", "maine": "ME",
    "new hampshire": "NH", "vermont": "VT", "rhode island": "RI", "delaware": "DE",
    "west virginia": "WV", "alaska": "AK", "hawaii": "HI",
}


def state_from_region(region: Optional[str]) -> Optional[str]:
    if not region:
        return None
    low = region.strip().lower()
    for name, code in STATE_NAMES.items():
        if name in low:
            return code
    m = _STATE_RE.search(region.upper())
    if m and m.group(1) in CLIMATE_BY_STATE:
        return m.group(1)
    return None


def climate_zone(region: Optional[str]) -> Optional[str]:
    """hot_humid / hot_dry / mixed / cold, or None when the region is unreadable."""
    st = state_from_region(region)
    if not st:
        return None
    return CLIMATE_BY_STATE.get(st)


METRO_MARKETS = (
    "phoenix", "los angeles", "san diego", "san francisco", "seattle", "portland",
    "denver", "dallas", "houston", "austin", "atlanta", "miami", "orlando", "tampa",
    "chicago", "detroit", "boston", "new york", "philadelphia", "washington",
    "charlotte", "nashville", "las vegas", "sacramento", "san antonio", "minneapolis",
)


def market_size(region: Optional[str]) -> Optional[str]:
    """metro / mid / small. A ranking factor, dropped early when a bucket is thin."""
    if not region:
        return None
    low = region.strip().lower()
    if any(m in low for m in METRO_MARKETS):
        return "metro"
    # A bare state with no city named tells us nothing about market size.
    if state_from_region(region) and len(low) <= 3:
        return None
    return "mid"


def spend_band(spend: Optional[float]) -> Optional[str]:
    if spend is None or spend <= 0:
        return None
    if spend < 250:
        return "small"
    if spend < 1000:
        return "mid"
    if spend < 5000:
        return "large"
    return "xlarge"


# --------------------------------------------------------------------------- #
# Audience type
# --------------------------------------------------------------------------- #
def audience_type(targeting: Optional[dict] = None,
                  adset_name: Optional[str] = None) -> Optional[str]:
    """open_demo / interest / lla, from the ad set's real targeting spec."""
    t = targeting or {}
    if t:
        customs = t.get("custom_audiences") or []
        flexible = t.get("flexible_spec") or []
        interests = any(
            (spec or {}).get("interests") or (spec or {}).get("behaviors")
            for spec in flexible
        ) or bool(t.get("interests"))
        if customs:
            return "lla"
        if interests:
            return "interest"
        if t.get("geo_locations") or t.get("age_min") or t.get("genders"):
            return "open_demo"

    name = (adset_name or "").lower()
    if not name:
        return None
    if "lla" in name or "lookalike" in name:
        return "lla"
    if "interest" in name or "behav" in name:
        return "interest"
    if "open" in name or "demo" in name or "broad" in name:
        return "open_demo"
    return None
