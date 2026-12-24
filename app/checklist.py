"""Definitions for the shared access checklist."""
from __future__ import annotations

from dataclasses import dataclass

AGENCY = "Example Agency"
BUILDER = "AdPilot"


@dataclass(frozen=True)
class Item:
    key: str
    label: str
    detail: str
    owner: str
    group: str


ITEMS: tuple[Item, ...] = (
    # ---- ad platforms -------------------------------------------------------
    Item("meta_portfolio", "Meta - Example Agency portfolio access",
         "Business Suite \u2192 Settings \u2192 Users \u2192 People \u2192 Invite. "
         "Full control on the portfolio that holds the client ad accounts.",
         AGENCY, "Ad platforms"),
    Item("meta_business_id", "Meta - business portfolio ID",
         "Found under Business Settings \u2192 Business Info. Every API call needs it.",
         AGENCY, "Ad platforms"),
    Item("google_mcc_users", "Google Ads - add users at the manager account",
         "Admin \u2192 Access and security \u2192 Users, on the manager (MCC) account rather than "
         "an individual client account, so access carries to everything beneath it.",
         AGENCY, "Ad platforms"),
    Item("google_mcc_id", "Google Ads - manager account customer ID",
         "The 10-digit xxx-xxx-xxxx shown top right of the manager account.",
         AGENCY, "Ad platforms"),
    Item("tiktok_assets", "TikTok - assign advertiser accounts as assets",
         "After Meta and Google. Business Center \u2192 Assets \u2192 Advertiser Accounts \u2192 "
         "Assign. The admin seat is in place; the ad data sits behind the asset "
         "assignment.",
         AGENCY, "Ad platforms"),
    Item("chatgpt_ads", "ChatGPT Ads - confirm an API exists",
         "Last of the four. Worth confirming an ads API is available at all before "
         "either side spends time here.",
         AGENCY, "Ad platforms"),

    # ---- ops tools ----------------------------------------------------------
    Item("ghl_scopes", "Go High Level - three read scopes",
         "The private integration currently carries locations.readonly. Adding "
         "contacts.readonly, opportunities.readonly and conversations.readonly turns on "
         "lead matching and response-time tracking. Roughly a two-minute edit.",
         AGENCY, "Ops tools"),
    Item("slack", "Slack - workspace invite and channels",
         "Client success \u2194 ads manager channels.",
         AGENCY, "Ops tools"),

    # ---- knowledge ----------------------------------------------------------
    Item("process_doc", "Ads process document",
         "The rules the ads team follows today, in any format.",
         AGENCY, "Process knowledge"),
    Item("weekly_session", "Weekly working session",
         "A review of recent verdicts with the ads lead.",
         AGENCY, "Process knowledge"),
    Item("targets_session", "Targets session",
         "Where each client's target cost per lead is recorded.",
         AGENCY, "Process knowledge"),

    # ---- ours ---------------------------------------------------------------
    Item("monday_token", "Monday API token and board ID", "Generated on our side.",
         BUILDER, "AdPilot"),
    Item("meta_system_token", "Meta system-user token",
         "Lets adapter work start against a live account while the agency portfolio is "
         "in flight.", BUILDER, "AdPilot"),
    Item("google_dev_token", "Google Ads developer token",
         "Applied for on our side; approval takes several days.", BUILDER, "AdPilot"),
    Item("database", "Database and deploy pipeline", "Provisioned and running.",
         BUILDER, "AdPilot"),
    Item("monday_dashboard", "Monday roster on one live dashboard",
         "Replaces the daily manual entry. First build.", BUILDER, "AdPilot"),
    Item("decision_engine", "Decision engine - metric ladder and diagnosis",
         "CPM \u2192 click-through \u2192 opt-in \u2192 cost per lead, with the reasoning behind every "
         "recommendation. Built and tested.", BUILDER, "AdPilot"),
)

BY_KEY = {i.key: i for i in ITEMS}

SEEDED_DONE = frozenset({"database", "decision_engine"})


def groups() -> list[tuple[str, list[Item]]]:
    out: list[tuple[str, list[Item]]] = []
    for name in ("Ad platforms", "Ops tools", "Process knowledge", "AdPilot"):
        rows = [i for i in ITEMS if i.group == name]
        if rows:
            out.append((name, rows))
    return out
