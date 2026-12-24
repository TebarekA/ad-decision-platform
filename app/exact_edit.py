"""One paragraph, in plain imperative English, that tells the ads manager exactly what to
change in THIS ad to act on the suggestion: which existing feature, quoted as it runs
today, whether it is an edit or an addition, and the new content - borrowing the
reference ad's words verbatim where words are borrowed.

The paragraph is cached on the pair (this ad's content, the reference's content, the
kind), so with the references holding still (17.29) it holds still too.
"""
from __future__ import annotations

import hashlib
import re
from typing import Optional

from app.engine.recommend import variables_to_test

#: Part of the cache key: a new prompt is a new question, never served an old answer.
EXACT_EDIT_V = 4

#: The content fields of an ad the paragraph may quote from, and the label the prompt
#: gives each. Settings (audience, objective, destination, lead form, spend) are shown
#: to the model for context but are never sections it may change - a creative or offer
#: suggestion is about the ad's words and pictures.
FIELDS = (
    ("title", "Headline"), ("body", "Ad copy"), ("cta_type", "Button"),
    ("creative_format", "Creative format"), ("creative_hook", "Creative hook"),
    ("creative_main", "Creative main content"), ("creative_offer", "Offer shown or spoken in the creative"),
    ("creative_concept", "Creative concept"), ("creative_transcript", "Spoken words"),
)
SETTINGS = (("destination", "Destination"), ("objective", "Objective"), ("audience_type", "Audience type"),
            ("spend_band", "Spend level"))

#: What each kind may tell the manager to touch.
ALLOWED = {
    "try_concept": "the headline, the ad copy, and the offer shown or spoken in the creative",
    "creative_approach": "the creative's hook, main content, format and on-screen text, and the button",
    "transfer_element": "the wording of the offer in the headline, the ad copy and the creative",
}
FORBIDDEN = re.compile(r"\b(audiences?|budgets?|bids?|bidding|objectives?|lead forms?|landing pages?|destinations?|"
                       r"spend(?:ing)?|targeting|placements?|schedules?)\b", re.I)
MIN_WORDS, MAX_WORDS = 8, 80

#: Words of a business name that name the trade, not the business.
TRADE_WORDS = frozenset({
    "heating", "cooling", "plumbing", "roofing", "flooring", "pest", "control", "electric", "electrical",
    "services", "service", "company", "group", "solutions", "home", "comfort", "quality", "mechanical",
    "garage", "door", "doors", "repair", "repairs", "design", "designs", "contractors", "contractor", "exteriors",
    "exterior", "interiors", "coatings", "painting", "painters", "windows", "siding", "roof", "solar", "cleaning",
    "landscaping", "landscape", "lawn", "tree", "trees", "remodeling", "construction", "restoration", "insulation",
    "concrete", "fence", "fencing", "pools", "pool", "septic", "drain", "water", "conditioning", "systems",
})

_QUOTE = re.compile(
    r'"([^"]{3,}?)"|“([^”]{3,}?)”|'
    r"(?<![A-Za-z0-9])[\'‘]((?:[^\'‘’]|(?<=[A-Za-z])[\'’](?=[A-Za-z])){3,}?)[\'’](?![A-Za-z0-9])")
_NUMBER = re.compile(r"\$?\d[\d,]*(?:\.\d+)?%?")


def quoted_spans(text: str) -> list[tuple[str, bool]]:
    """Every quoted phrase in the paragraph, in order, with whether it claims to be
    existing ad text (single quotes) rather than new text (double quotes)."""
    out = []
    for m in _QUOTE.finditer(text):
        existing = m.group(3) is not None
        out.append((next(g for g in m.groups() if g), existing))
    return out


def _norm(s) -> str:
    return " ".join(str(s or "").lower().replace("’", "'").replace("‘", "'")
                    .replace("“", '"').replace("”", '"').split())


def _blob(row: dict, ev: Optional[dict] = None) -> str:
    """Everything of an ad's own text a paragraph may quote, plus the evidence's words."""
    parts = [str(row.get(k) or "") for k, _ in FIELDS]
    if ev:
        parts += [str(ev.get(k) or "") for k in ("offer_text", "offer_headline", "quote", "likely_evidence", "apply")]
        parts += [str(x) for x in (ev.get("offer_copy") or [])]
        for d in ev.get("diffs") or []:
            if isinstance(d, dict):
                parts += [str(d.get("theirs") or ""), str(d.get("ours") or "")]
    return _norm(" \n ".join(parts))


def side_text(row: dict) -> str:
    """One ad's sections as the prompt shows them, every field named, empty ones said."""
    lines = []
    for k, label in FIELDS:
        v = str(row.get(k) or "").strip()
        if k == "creative_transcript" and len(v) > 400:
            v = v[:400] + " ..."
        lines.append(f"{label}: {v if v else '(none)'}")
    for k, label in SETTINGS:
        lines.append(f"{label}: {str(row.get(k) or '').strip() or '(unknown)'}")
    lines.append(f"Lead form: {'yes' if row.get('lead_gen_form_id') else 'no'}")
    lines.append(f"Advantage+ (copy and headline rotate automatically): {'yes' if row.get('is_dynamic') else 'no'}")
    return "\n".join(lines)


def suggestion_line(kind: str, ev: dict) -> str:
    """The Final Suggestion the paragraph must act on, said the way the page says it."""
    if kind == "try_concept":
        offer = str(ev.get("offer") or "").replace("_", " ")
        return f"Create an ad with a {offer} offer for this client" if offer else "Create an ad with the winning offer for this client"
    if kind == "creative_approach":
        lk = str(ev.get("likely_because") or "").strip()
        if lk:
            return ("Copy the most likely reason why the reference ad's creative approach is working, which is "
                    + lk[:1].lower() + lk[1:])
        return "Copy the creative approach of the reference ad"
    if kind == "transfer_element":
        apply = str(ev.get("apply") or "").strip()
        quote = str(ev.get("quote") or "").strip()
        return apply or (f"Take the structure of their idea: '{quote}'" if quote else "Take the structure of their idea")
    return ""


def edit_key(model: str, kind: str, subject: dict, ref: dict, ev: dict) -> str:
    """The cache key: the two ads' content and the suggestion's words - never the figures,
    which move every sweep while the paragraph must not."""
    sig = "|".join([kind, str(model)] + [str(subject.get(k) or "") for k, _ in FIELDS + SETTINGS]
                   + [str(bool(subject.get("is_dynamic"))), str(bool(subject.get("lead_gen_form_id")))]
                   + [str(ref.get(k) or "") for k, _ in FIELDS]
                   + [str(ev.get(k) or "") for k in ("offer", "likely_because", "quote", "apply", "element")])
    return hashlib.sha256(f"exact-edit-v{EXACT_EDIT_V}|{sig}".encode("utf-8", "replace")).hexdigest()


def prompt_for(kind: str, subject: dict, ref: dict, ev: dict, feedback: Optional[str] = None) -> str:
    return _prompt_body(kind, subject, ref, ev) + (
        f"\n\nYour previous answer was refused by the checks for this reason: {feedback}. "
        "Write a new paragraph that fixes exactly that while keeping every other rule." if feedback else "")


def _prompt_body(kind: str, subject: dict, ref: dict, ev: dict) -> str:
    return (
        "You are helping a Meta ads manager act on one suggestion for one ad. Below is the ad as it "
        "runs today (Ad B), a reference ad that performs better (Ad A), and the suggestion already "
        "made. Write ONE paragraph of 30 to 70 words, in plain imperative English, telling the "
        "manager exactly what to change in Ad B to act on the suggestion.\n\n"
        "Rules:\n"
        "- Make at most two changes, the ones the suggestion is about.\n"
        "- Name each existing feature you change by its section and quote its current text exactly as "
        "given, in single quotes, e.g. the headline 'Tune-up special'. Say whether it is an edit (replace, "
        "rewrite, shorten) or an addition.\n"
        "- State the new content in curly double quotes, e.g. a new headline “Free tune-up at [your price]”. "
        "Text you borrow from Ad A word for word may be in single quotes; anything adapted or new must "
        "be in curly double quotes “”, never straight double quotes. Never present new text as a quote "
        "of an ad. Adapt a borrowed structure to Ad B's own product and trade rather than forcing Ad A's "
        "words onto it.\n"
        f"- Touch only {ALLOWED.get(kind, 'the ad’s words and pictures')}. Never mention the audience, "
        "budget, objective, destination, lead form or targeting.\n"
        "- Never carry Ad A's company or people's names, phone numbers, prices or amounts into Ad B: "
        "borrow its words and its structure, not its business. Use a number only if it is already in "
        "Ad B's own text; where the new offer needs a figure this client has not published, write "
        "[your price].\n"
        "- Do not restate the suggestion or explain why; just say what to do.\n"
        "- Ad B's Advantage+ flag means its headline and copy rotate automatically: leave them alone unless "
        "the suggestion is about them, and then phrase the change as adding a variant.\n\n"
        f"Suggestion: {suggestion_line(kind, ev)}\n"
        + (f"Reference ad's offer words: {ev.get('offer_text') or ''} | headline: {ev.get('offer_headline') or ''} | "
           f"copy: {' / '.join(ev.get('offer_copy') or [])}\n" if kind == "try_concept" else "")
        + (f"Evidence for the reason: {ev.get('likely_evidence')}\n" if kind == "creative_approach" and ev.get("likely_evidence") else "")
        + (f"The idea in Ad A's own words: '{ev.get('quote')}' ({str(ev.get('element') or '').replace('_', ' ')})\n" if kind == "transfer_element" else "")
        + f"\nAd A (reference, performs better) -\n{side_text(ref)}\n\nAd B (this ad) -\n{side_text(subject)}"
    )


def validate(text, subject: dict, ref: dict, ev: dict) -> tuple[Optional[str], str]:
    """(paragraph, "") when every check passes, else (None, reason). The checks are the
    whole safety of the feature: verbatim quotes, no foreign numbers, no settings, bounded."""
    t = " ".join(str(text or "").split())
    if not t:
        return None, "empty"
    words = t.split()
    if len(words) < MIN_WORDS or len(words) > MAX_WORDS:
        return None, f"length {len(words)}"
    quotes = quoted_spans(t)
    outside = _QUOTE.sub(" ", t)          # the paragraph's own words, the ads' quoted words removed
    m = FORBIDDEN.search(outside)
    if m:
        return None, f"names a setting: {m.group(0).lower()}"
    low = t.lower()
    if "final suggestion" in low or "exact edit" in low:
        return None, "restates the frame"
    blob = _blob(subject, ev) + " \n " + _blob(ref, ev)
    for q, existing in quotes:
        if existing and _norm(q) not in blob:
            return None, f"quote not verbatim: {q[:40]}"
    own = _blob(subject).replace(",", "")
    for n in _NUMBER.findall(t):
        core = n.strip("$%").rstrip(".,")
        if core and core not in own:
            return None, f"foreign number: {n}"
    mine = {w.lower() for w in re.findall(r"[A-Za-z]{4,}", str(subject.get("client") or "") + " " + _blob(subject))}
    for tok in re.findall(r"[A-Za-z]{4,}", str(ref.get("client") or "")):
        if tok.lower() in mine or tok.lower() in TRADE_WORDS:
            continue
        if re.search(rf"\b{re.escape(tok)}\b", t, re.I):
            return None, f"names the reference client: {tok}"
    return t, ""


def same_creative_edit(ev: dict, metric_words: str) -> Optional[str]:
    """The same-creative kind, composed in code: duplicate, change one variable, and only
    then the second - the two the sentence names, with the reference's values."""
    diffs = [d for d in (ev.get("diffs") or []) if isinstance(d, dict) and d.get("label")]
    by = {d["label"]: d for d in diffs}
    chosen = ([l for l in (ev.get("test_vars") or []) if l in by] or variables_to_test(list(by), [ev])) if diffs else []
    if not chosen:
        return ("Duplicate this ad and keep the creative exactly as it is; change one thing only: the "
                f"audience, to the reference ad's. If that does not lift {metric_words} within a week, "
                "duplicate again with the original audience and change the schedule instead.")

    def step(label: str) -> str:
        d = by[label]
        if label == "the lead form":
            return "switch the lead form to the one the reference ad uses"
        ours, theirs = str(d.get("ours") or "").strip(), str(d.get("theirs") or "").strip()
        if ours:
            return f"change {label} from '{ours[:80]}' to '{theirs[:80]}'"
        return f"set {label} to '{theirs[:80]}'"

    untouched = [l for l in by if l not in chosen]
    first = step(chosen[0])
    out = f"Duplicate this ad and change one thing: {first}."
    if len(chosen) > 1:
        out += f" If that lifts {metric_words}, duplicate again and {step(chosen[1])}."
    out += " Keep the creative" + (f" and {', '.join(untouched)}" if untouched else "") + " as they are."
    return out
