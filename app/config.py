"""Environment-driven config.

Rules this file follows, all learned the expensive way:

* Every feature flag is ENABLE_* and defaults to **False**. A flag that defaults on
  cannot be turned off by a config store that omits false values.
* Every flag and every credential is *declared here*. A name read against a module
  that never defines it is permanently absent no matter what the host env says.
* Flags must be set on BOTH Railway services. Set on web, read on worker = silent no-op.
* Credentials are read through `credentials()` / `missing()` so there is exactly one
  read path, and so "we do not have this yet" is a value the system can report rather
  than a crash at first use.
"""
from __future__ import annotations

import os

# Load .env for local dev. override=False so the host env always wins - on Railway
# there is no .env and this is a no-op. Absent dotenv is not an error; the host env
# is the real source in prod.
try:  # pragma: no cover - trivial import guard
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    pass
else:  # pragma: no cover
    load_dotenv(override=False)


def _flag(name: str) -> bool:
    """Read an ENABLE_* flag. Absent or unparseable means OFF."""
    return os.getenv(name, "false").strip().lower() in ("1", "true", "yes", "on")


def _disable_flag(name: str) -> bool:
    """Read a DISABLE_* kill switch. Absent means NOT disabled."""
    return os.getenv(name, "false").strip().lower() in ("1", "true", "yes", "on")


def _num(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# --- runtime -----------------------------------------------------------------
ENV_NAME = os.getenv("ENV_NAME", "dev")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
DATABASE_URL = os.getenv("DATABASE_URL", "")

#: Signs the login cookie. Absent, the dev default below is used - which means every
#: restart logs everyone out, and two Railway workers would disagree about who is
#: signed in. Set it on the service before anyone but us uses the login.
SECRET_KEY = os.getenv("SECRET_KEY", "") or "dev-only-not-a-secret"
PULL_INTERVAL_SECONDS = int(_num("PULL_INTERVAL_SECONDS", 300))

# --- feature flags (default OFF, declared here, set on BOTH services) --------
ENABLE_PLATFORM_PULL = _flag("ENABLE_PLATFORM_PULL")
ENABLE_RECOMMENDATIONS = _flag("ENABLE_RECOMMENDATIONS")
ENABLE_AUTO_ACT = _flag("ENABLE_AUTO_ACT")

ENABLE_LOGIN = _flag("ENABLE_LOGIN")

ENABLE_SNAPSHOT_REFRESH = _flag("ENABLE_SNAPSHOT_REFRESH")

# Run that sweep from inside the WEB process, on a background thread. There is no
# worker service on Railway today, so this is how the sweep runs at all. Safe under
# gunicorn's two workers only because the sweep takes a database lease first.
ENABLE_WEB_REFRESH = _flag("ENABLE_WEB_REFRESH")

DISABLE_LIVE_COLUMNS = _disable_flag("DISABLE_LIVE_COLUMNS")

def _windows(raw: str) -> tuple[int, ...]:
    out = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit() and 1 <= int(part) <= 90:
            out.append(int(part))
    return tuple(dict.fromkeys(out)) or (7, 30)


SNAPSHOT_WINDOWS = _windows(os.getenv("SNAPSHOT_WINDOWS", "7,30"))

SNAPSHOT_WINDOW_DAYS = int(_num("SNAPSHOT_WINDOW_DAYS", SNAPSHOT_WINDOWS[0]))

GOOGLE_ADS_API_VERSION = (os.getenv("GOOGLE_ADS_API_VERSION", "v25").strip() or "v25")
#: How often the sweep pulls Google. The Cloud project is at the Explorer access level
#: (2,880 operations a day) and each account costs about 17 operations a sweep, so
#: twice a day fits; set 1 once Basic (15,000 a day) is granted.
GOOGLE_ADS_PULL_INTERVAL_HOURS = _num("GOOGLE_ADS_PULL_INTERVAL_HOURS", 12.0)
SNAPSHOT_INTERVAL_SECONDS = int(_num("SNAPSHOT_INTERVAL_SECONDS", 3600))
SNAPSHOT_PACE_SECONDS = _num("SNAPSHOT_PACE_SECONDS", 0.35)
#: Shadow history is appended at most this often. The board wants fresh totals every
#: cycle; the record of "what would the engine have said" only needs one sample a day.
SNAPSHOT_HISTORY_HOURS = _num("SNAPSHOT_HISTORY_HOURS", 20.0)

# Sweep lease. Deliberately SHORT and renewed from inside the loop rather than a
# long flat hold: a container killed mid-sweep frees the lease within one TTL
# instead of blocking every other process for the whole window. A live sweep keeps
# extending it, so the TTL never has to cover the full run time.
SNAPSHOT_LEASE_SECONDS = int(_num("SNAPSHOT_LEASE_SECONDS", 300))

# How long to wait before retrying after a cycle that did NOT run - lease held by a
# dying container, a credential briefly absent. Sleeping the full interval there
# turned a killed sweep into ninety minutes of stale data.
SNAPSHOT_RETRY_SECONDS = int(_num("SNAPSHOT_RETRY_SECONDS", 180))

ENABLE_COMMENT_CHECK = _flag("ENABLE_COMMENT_CHECK")
#: Hard ceiling per account, so one enormous account cannot eat a whole sweep.
COMMENT_CHECK_MAX = int(_num("COMMENT_CHECK_MAX", 25))

REQUIRED_CREDENTIALS: dict[str, tuple[str, ...]] = {
    "meta": ("META_ACCESS_TOKEN", "META_BUSINESS_ID"),
    "tiktok": ("TIKTOK_APP_ID", "TIKTOK_APP_SECRET", "TIKTOK_ACCESS_TOKEN"),
    "google_ads": (
        "GOOGLE_ADS_CLIENT_ID",
        "GOOGLE_ADS_CLIENT_SECRET",
        "GOOGLE_ADS_REFRESH_TOKEN",
        "GOOGLE_ADS_LOGIN_CUSTOMER_ID",
    ),
    "chatgpt_ads": ("CHATGPT_ADS_API_KEY",),
    "monday": ("MONDAY_API_TOKEN",),
    "ghl": ("GHL_PRIVATE_INTEGRATION_TOKEN",),
    "slack": ("SLACK_BOT_TOKEN",),
    # What the RUNNING APP needs to reach Postgres over HTTPS. The management PAT is
    # deliberately absent here: it is account-wide god mode, it belongs on a developer
    # machine, and readiness must describe what this deploy can reach - not what a
    # laptop somewhere can.
    "supabase": ("SUPABASE_URL", "SUPABASE_SERVICE_KEY"),
    "database": ("DATABASE_URL",),
}

OPTIONAL_CREDENTIALS: dict[str, tuple[str, ...]] = {
    "meta": ("META_APP_ID", "META_APP_SECRET", "META_API_VERSION"),
    # Advertiser ids restrict the pull to a subset; empty = every authorised advertiser.
    "tiktok": ("TIKTOK_ADVERTISER_IDS", "TIKTOK_REDIRECT_URI"),
    "google_ads": ("GOOGLE_CLOUD_PROJECT_ID", "GOOGLE_ADS_SERVICE_ACCOUNT_EMAIL",
                   "GOOGLE_ADS_SERVICE_ACCOUNT_JSON", "GOOGLE_ADS_DEVELOPER_TOKEN",
                   "GOOGLE_ADS_API_VERSION"),
    "monday": ("MONDAY_CLIENT_BOARD_ID", "MONDAY_BOARDS"),
    "slack": ("SLACK_SIGNING_SECRET",),
    "ghl": ("GHL_COMPANY_ID", "GHL_AGENCY_API_KEY"),
    "supabase": ("SUPABASE_PROJECT_REF", "SUPABASE_DB_PASSWORD",
                 "SUPABASE_ACCESS_TOKEN"),
    # Developer/CI only. Deliberately not in any *_INTEGRATIONS list - the running
    # app must never need these.
    "github": ("GITHUB_TOKEN", "GITHUB_REPO"),
    "railway": ("RAILWAY_TOKEN", "RAILWAY_PROJECT_ID", "RAILWAY_ENVIRONMENT_ID",
                "RAILWAY_WEB_SERVICE_ID", "RAILWAY_WORKER_SERVICE_ID"),
    "drive": ("GOOGLE_DRIVE_SERVICE_ACCOUNT_JSON",),
}

#: Integrations a Phase 1 pull cannot run without.
PHASE_1_INTEGRATIONS = ("meta", "monday", "database")


def credentials(group: str) -> dict[str, str]:
    """Every declared value for one integration, blank string when unset."""
    names = REQUIRED_CREDENTIALS.get(group, ()) + OPTIONAL_CREDENTIALS.get(group, ())
    if not names:
        raise KeyError(f"unknown credential group: {group}")
    return {name: os.getenv(name, "").strip() for name in names}


def missing(group: str) -> list[str]:
    """Required vars for one integration that are absent or blank."""
    return [n for n in REQUIRED_CREDENTIALS.get(group, ()) if not os.getenv(n, "").strip()]


def is_configured(group: str) -> bool:
    return not missing(group)


def credential_status() -> dict[str, list[str]]:
    """What is still missing, per integration. Empty list = ready.

    Reports the OUTCOME (can this integration actually run?) rather than the attempt
    (did config import?). An empty dict here is the only green worth trusting.
    """
    return {g: missing(g) for g in REQUIRED_CREDENTIALS}


def blocked_integrations() -> list[str]:
    """Integration names that cannot run yet, sorted. Empty when everything is in."""
    return sorted(g for g, gaps in credential_status().items() if gaps)


SPEND_HOLD_USD = _num("SPEND_HOLD_USD", 100.0)
SPEND_DECIDE_USD = _num("SPEND_DECIDE_USD", 200.0)

# How far off its account's median a metric must sit before it counts as high or low.
# Anything inside the band is "neutral" and resolves to WATCH, never to a cut.
MARGIN = _num("MARGIN", 0.15)

FATIGUE_FREQUENCY = _num("FATIGUE_FREQUENCY", 2.0)

# An ad edited more recently than this is re-learning; hold.
RECENT_EDIT_HOURS = _num("RECENT_EDIT_HOURS", 48.0)

# Below this much account history we fall back to vertical medians and mark
# every recommendation low-confidence.
BASELINE_MIN_DAYS = int(_num("BASELINE_MIN_DAYS", 14))

# An ad younger than this is not judged on CPL at all - day-one CPL is noise.
MIN_AGE_HOURS = _num("MIN_AGE_HOURS", 24.0)

# Opt-in rate this far below the account median means the landing page is losing
# people the ad already paid for. Not an ad problem.
OPTIN_FLOOR_RATIO = _num("OPTIN_FLOOR_RATIO", 0.5)

# CPL at or below this share of the client's target is a scale candidate.
SCALE_CPL_RATIO = _num("SCALE_CPL_RATIO", 0.7)

ENABLE_NORTH_STAR = _flag("ENABLE_NORTH_STAR")
ENABLE_SANITY_BANDS = _flag("ENABLE_SANITY_BANDS")
ENABLE_LLM_ANALYSIS = _flag("ENABLE_LLM_ANALYSIS")
ENABLE_CREATIVE_ASSETS = _flag("ENABLE_CREATIVE_ASSETS")
ENABLE_ANALYTICS = _flag("ENABLE_ANALYTICS")

# Below this many DELIVERING ads a bucket median is noise, so the ad gets no North
# Star rather than a confident-looking number built from four data points.
NS_MIN_BUCKET = int(_num("NS_MIN_BUCKET", 30))
# Below this many qualifying ads there is no exemplar set - so no cross-account
# recommendation for that ad. Stated on the row, never silently absent.
NS_MIN_EXEMPLARS = int(_num("NS_MIN_EXEMPLARS", 10))
# How many exemplars to keep, ranked by GAP over the subject rather than by raw value.
NS_TOP_N = int(_num("NS_TOP_N", 10))
NS_TOP_SHARE = _num("NS_TOP_SHARE", 0.25)
# How far a bucket may be widened before the ad is declared to have no comparable
# group. Each step drops one dimension - see northstar.RELAXATION_ORDER.
NS_MAX_RELAXATION = int(_num("NS_MAX_RELAXATION", 5))

SANITY_CPM_LOW = _num("SANITY_CPM_LOW", 20.0)
SANITY_CPM_HIGH = _num("SANITY_CPM_HIGH", 50.0)
SANITY_CTR_ALL_MIN = _num("SANITY_CTR_ALL_MIN", 0.02)
SANITY_CTR_LINK_MIN = _num("SANITY_CTR_LINK_MIN", 0.01)
SANITY_LPV_MIN = _num("SANITY_LPV_MIN", 0.90)

SATURATION_FREQUENCY = _num("SATURATION_FREQUENCY", 2.0)

VIDEO_FRAME_POINTS = tuple(
    float(x) for x in os.getenv("VIDEO_FRAME_POINTS", "0.05,0.15,0.25,0.35,0.5,0.65,0.8,0.92").split(",") if x.strip()
)
#: Frames are downscaled to this many pixels on the long side before they go to the
#: model - eight frames then cost about what three full-size ones did. The hash still
#: reads the full-resolution frame.
MODEL_FRAME_PX = int(_num("MODEL_FRAME_PX", 768))
ASSET_FETCH_MAX = int(_num("ASSET_FETCH_MAX", 60))
# Hamming distance under which two perceptual hashes are called the same asset.
PHASH_MATCH_DISTANCE = int(_num("PHASH_MATCH_DISTANCE", 8))

LLM_API_KEY = os.getenv("LLM_API_KEY", "") or os.getenv("GEMINI_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "gemini-3-flash-preview")
LLM_ENDPOINT = os.getenv(
    "LLM_ENDPOINT", "https://generativelanguage.googleapis.com/v1beta/models"
)
LLM_TIMEOUT = _num("LLM_TIMEOUT", 45.0)
# Ceiling per sweep. Classification is cached on a hash of the exact input, so a
# steady state costs almost nothing; this catches a cache that has stopped working.
LLM_MAX_CALLS_PER_RUN = int(_num("LLM_MAX_CALLS_PER_RUN", 400))
LLM_PRICE_IN_PER_M = _num("LLM_PRICE_IN_PER_M", 0.50)
LLM_PRICE_OUT_PER_M = _num("LLM_PRICE_OUT_PER_M", 3.00)
LLM_MAX_USD_PER_RUN = _num("LLM_MAX_USD_PER_RUN", 1.00)
LLM_MAX_USD_PER_DAY = _num("LLM_MAX_USD_PER_DAY", 10.00)
# Consecutive failures before the run stops paying for a broken prompt or endpoint.
LLM_MAX_CONSECUTIVE_ERRORS = int(_num("LLM_MAX_CONSECUTIVE_ERRORS", 5))
# Every LLM answer is stored in llm_response and reused forever for the same exact
# question. Nothing expires; this ISO date makes older answers invisible if a prompt is
# ever rewritten and the old answers no longer fit the new question. Default unset.
LLM_CACHE_IGNORE_BEFORE = os.getenv("LLM_CACHE_IGNORE_BEFORE", "").strip()
ENABLE_COPY_VARIANT = not _flag("DISABLE_COPY_VARIANT")
ENABLE_CREATIVE_APPROACH = not _flag("DISABLE_CREATIVE_APPROACH")
ENABLE_STICKY_SUGGESTIONS = _flag("ENABLE_STICKY_SUGGESTIONS")
SUGGEST_REROLL_HOUR = int(_num("SUGGEST_REROLL_HOUR", 6))
SUGGEST_REPLACE_MARGIN = float(_num("SUGGEST_REPLACE_MARGIN", 1.5))
ENABLE_EXACT_EDITS = _flag("ENABLE_EXACT_EDITS")
DISABLE_SWEEP_SPACING = _flag("DISABLE_SWEEP_SPACING")
ENABLE_SUGGESTION_STATUS = _flag("ENABLE_SUGGESTION_STATUS")
ENABLE_CREATIVE_PREVIEW = _flag("ENABLE_CREATIVE_PREVIEW")
ENABLE_EMAIL_UPDATES = _flag("ENABLE_EMAIL_UPDATES")
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(_num("SMTP_PORT", 587))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
EMAIL_FROM = os.getenv("EMAIL_FROM", "").strip()
#: Railway blocks outbound SMTP ports on Free/Trial/Hobby plans (docs: "SMTP is only available
#: on the Pro plan and above"). With this key set, mail goes over HTTPS through Resend instead;
#: EMAIL_FROM must then be an address on a domain verified there.
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
#: Where the links in an email point. The Railway URL until a domain exists.
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://ads.example.com").strip().rstrip("/")
try:
    from zoneinfo import ZoneInfo
    EASTERN = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - a box without tzdata
    from datetime import timezone as _tz, timedelta as _td
    EASTERN = _tz(_td(hours=-4))
EXACT_EDIT_MAX_PER_RUN = int(_num("EXACT_EDIT_MAX_PER_RUN", 300))
EXACT_EDIT_RETRIES = int(_num("EXACT_EDIT_RETRIES", 2))
ENABLE_AUDIO_TRANSCRIPT = not _flag("DISABLE_AUDIO_TRANSCRIPT")
ENABLE_LIKELY_BECAUSE = not _flag("DISABLE_LIKELY_BECAUSE")
#: New "likely because" questions per sweep. Each one may need two video downloads, so the
#: first fill spreads over a few sweeps rather than one long one.
LIKELY_MAX_PER_RUN = int(_num("LIKELY_MAX_PER_RUN", 150))
DESCRIBE_VERSION = int(_num("DESCRIBE_VERSION", 2))
ENABLE_VERDICT_STATUS = not _flag("DISABLE_VERDICT_STATUS")
MAX_TIPS_PER_AD = int(_num("MAX_TIPS_PER_AD", 3))

V2_MIN_AGE_HOURS = _num("V2_MIN_AGE_HOURS", 24.0)
V2_COOLDOWN_HOURS = _num("V2_COOLDOWN_HOURS", 48.0)
V2_IMPRESSION_FLOOR = int(_num("V2_IMPRESSION_FLOOR", 2000))
V2_CLICK_FLOOR = int(_num("V2_CLICK_FLOOR", 30))
V2_ENTRY_FLOOR = int(_num("V2_ENTRY_FLOOR", 50))
V2_LEAD_FLOOR = int(_num("V2_LEAD_FLOOR", 10))
V2_DETERIORATION = _num("V2_DETERIORATION", 0.25)
V2_LOSS_EXPOSURE_X = _num("V2_LOSS_EXPOSURE_X", 3.0)
V2_CUT_CPL_X = _num("V2_CUT_CPL_X", 1.5)
V2_SCALE_HEADROOM = _num("V2_SCALE_HEADROOM", 0.8)
V2_UTIL_LOW = _num("V2_UTIL_LOW", 0.8)
V2_UTIL_HIGH = _num("V2_UTIL_HIGH", 0.9)
V2_PERSIST_HOURS = _num("V2_PERSIST_HOURS", 24.0)
V2_PEER_MIN = int(_num("V2_PEER_MIN", 5))
V2_PEER_ADSETS = int(_num("V2_PEER_ADSETS", 2))
V2_SEVERE_RATIO = _num("V2_SEVERE_RATIO", 0.5)
#: Wide peer variation (interquartile range over the median) lowers confidence.
V2_DISPERSION_WIDE = _num("V2_DISPERSION_WIDE", 1.0)
V2_TESTING_MAX_DAYS = _num("V2_TESTING_MAX_DAYS", 14.0)
V2_LAG_HOURS_LEAD_FORM = _num("V2_LAG_HOURS_LEAD_FORM", 0.0)
V2_LAG_HOURS_LANDING_PAGE = _num("V2_LAG_HOURS_LANDING_PAGE", 48.0)
V2_LAG_HOURS_MESSAGE = _num("V2_LAG_HOURS_MESSAGE", 24.0)
V2_TEST_BUDGET_X = _num("V2_TEST_BUDGET_X", 10.0)
V2_RULE_VERSION = os.getenv("V2_RULE_VERSION", "v2.2").strip() or "v2.2"
