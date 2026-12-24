"""Invented clients, invented numbers. Deliberately NOT real client names with made-up
metrics attached - a page that looks like a real account's performance and is not is
the kind of artifact that gets screenshotted and quoted back at you six weeks later.
The template labels every one of these as sample.
"""
from __future__ import annotations

from app.monday import ClientRow

#: (client, ads manager, region, platform, spend, cpl, ad-level lo/median/hi)
_ROWS = [
    ("Keystone Comfort HVAC",   "Casey",   "Pittsburgh, PA", "Meta",    4820, 162.0, (44, 151, 288)),
    ("Bluegrass Roofing",       "Alex R", "Louisville, KY", "Meta",    3110, 128.5, (61, 119, 240)),
    ("Harborline Plumbing",     "Casey",   "Portland, ME",   "Meta",    2740,  96.0, (38,  92, 175)),
    ("Sunbelt Garage Doors",    "Dana",   "Phoenix, AZ",    "YouTube", 6350,  71.2, (33,  68, 122)),
    ("Northgate Dental",        "Alex R", "Columbus, OH",   "Meta",    1980,  64.8, (29,  61,  98)),
    ("Cedar & Co Landscaping",  "Dana",   "Raleigh, NC",    "Meta",    2260,  52.4, (26,  50,  88)),
    ("Riverbend Auto Glass",    "Casey",   "Nashville, TN",  "TikTok",  1450,  47.9, (21,  46,  79)),
    ("Pioneer Pest Control",    "Jules",  "Denver, CO",     "Meta",    3890,  38.6, (18,  37,  66)),
    ("Lakeshore Windows",       "Jules",  "Milwaukee, WI",  "Meta",    2130,  31.2, (15,  30,  52)),
    ("Copperfield Electric",    "Dana",   "Austin, TX",     "Meta",    5410,  27.4, (12,  26,  47)),
]


def rows() -> list[ClientRow]:
    out = []
    for i, (name, mgr, region, platform, spend, cpl, spread) in enumerate(_ROWS):
        r = ClientRow(id=f"sample-{i}", client=name, ads_manager=mgr, region=region,
                      platform=platform, spend=float(spend), cpl=cpl, status="Active")
        r.unmapped["_spread"] = spread          # ad-level range, sample only
        out.append(r)
    return out
