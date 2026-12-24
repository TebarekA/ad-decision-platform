"""Three verdicts, all drawn from the subject's own North Star bucket, all naming a
specific source ad. None of them is ever the primary verdict: an ad already carrying
REWRITE or CUT keeps that verdict and gets one of these as a second line of guidance.
None of them is destructive, and none can produce a CUT.

  * COPY_VARIANT     - the same creative runs elsewhere with better copy
  * TRY_CONCEPT      - a concept winning in the bucket is absent from this account
  * TRANSFER_ELEMENT - a different trade's structural element, same audience

The ordering is deliberate. COPY_VARIANT is pure code - a matched creative and a string
comparison - and needs no LLM at all. The other two do, and are withheld entirely when
the LLM layer is off, counted rather than silently absent.
"""
from __future__ import annotations

import logging
import re
from typing import Optional, Sequence

from dataclasses import replace

from app import config
from app.creative import same_asset
from app.engine.models import Action, Ad, Exemplar, Verdict
from app.engine.northstar import _gap

log = logging.getLogger("engine.recommend")

#: Copy fields compared between two ads running the same creative. Structured text, so
#: the differing field is found by string comparison and named in the recommendation -
#: no model is needed to notice that two strings differ.
COPY_FIELDS = (("body", "the ad copy"), ("title", "the headline"),
               ("cta_type", "the call-to-action button"))

#: A difference smaller than this is not worth an ads manager's attention.
MATERIAL_GAP = 0.15


def _words(token) -> str:
    """snake_case -> readable. Kept out of the f-strings deliberately: a nested quote
    inside an f-string is how this file broke once already."""
    return str(token or "").replace("_", " ")


def _count(stats, key: str) -> None:
    if stats is not None:
        stats[key] = stats.get(key, 0) + 1


def _meta_for(subject: Ad, ex: Exemplar, **extra) -> dict:
    """Attribution for a stored LLM answer: which ad asked, about which exemplar."""
    from app.snapshots import client_key
    m = {"subject_ad_id": subject.id, "ad_name": subject.name,
         "exemplar_ad_id": ex.ad_id, "exemplar_client": ex.client_name,
         "exemplar_vertical": ex.vertical,
         "client_key": client_key(subject.account.client_name),
         "client": subject.account.client_name}
    m.update(extra)
    return m


def _norm(s) -> str:
    return " ".join(str(s or "").lower().split())


def _verbatim(quote, source) -> Optional[str]:
    """The quote as given if it is literally in the source, else None."""
    q = str(quote or "").strip().strip("\"'\u201c\u201d\u2018\u2019\u2026").strip()
    if not q or len(q) > 160:
        return None
    return q if _norm(q) in _norm(source) else None


_METRIC_WORDS = {"opt_in": "opt-in", "ctr": "click-through", "ctr_all": "click-through",
                 "cpm": "CPM", "cpl": "cost per lead"}


def _fmt(metric: str, value: float, unit: bool = True) -> str:
    if metric == "cpm":
        return f"${value:,.2f} CPM" if unit else f"${value:,.2f}"
    if metric == "cpl":
        return f"${value:,.0f} per lead" if unit else f"${value:,.0f}"
    return f"{value * 100:.2f}%"


_RATE_NAMES = {"opt_in": "opt-in rate", "ctr": "click-through rate (link clicks)",
               "ctr_all": "click-through rate (all clicks)"}


def _join_words(parts: Sequence[str]) -> str:
    """'a', 'a and b', 'a, b and c'."""
    parts = list(parts)
    if len(parts) <= 1:
        return parts[0] if parts else ""
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def _compare(metric: str, theirs: float, ours: float) -> str:
    if metric in ("cpm", "cpl"):
        return f"{_fmt(metric, theirs)} against this ad's {_fmt(metric, ours, unit=False)}"
    name = _RATE_NAMES.get(metric, metric.replace("_", " "))
    return f"{_fmt(metric, theirs)} {name} against this ad's {_fmt(metric, ours)}"


#: Everything two ads running one creative can differ on that the stored row can see.
#: (label, field, is_copy). Copy first; then the settings. Targeting itself is not
#: fetched, so a twin that differs on nothing here differs on targeting or timing.
TWIN_FIELDS = (
    ("the ad copy", "body", True), ("the headline", "title", True),
    ("the call-to-action button", "cta_type", True),
    ("the destination", "destination", False), ("the lead form", "lead_gen_form_id", False),
    ("the campaign objective", "objective", False), ("the audience type", "audience_type", False),
    ("the spend level", "spend_band", False),
)


def _show(label: str, value) -> str:
    """A value as the reader should see it. A lead form is an id nobody recognises."""
    if label == "the lead form":
        return "a different form"
    return f"'{value}'"


def _reference(ex: Exemplar, same_account: bool = False) -> str:
    who = "" if same_account else f" ({ex.client_name})"
    return f"Referenced ad: {ex.ad_name}{who}"


def _ad_words(body, title, cta, transcript) -> str:
    parts = [str(body or "").strip()]
    if title:
        parts.append(f"Headline: {title}")
    if cta:
        parts.append(f"Button: {_words(cta).lower()}")
    if transcript:
        parts.append(f"Spoken in the video: {transcript}")
    return chr(10).join(p for p in parts if p)


def copy_variant(subject: Ad, twins: Sequence[Exemplar], prefer: Optional[str] = None) -> Optional[Verdict]:
    """The same creative, running better somewhere - this account included - and every
    visible difference between the two ads named.

    Advantage+ creative carries several bodies at once, so the copy fields are skipped
    when either side is dynamic and the sentence says so; the settings still compare.
    """
    for ex in _prefer_first(twins, prefer):
        if ex.gap < MATERIAL_GAP:
            continue
        dynamic = bool(subject.is_dynamic or getattr(ex, "is_dynamic", False))
        diffs: list[dict] = []
        for label, field, is_copy in TWIN_FIELDS:
            if _skip_field(label, is_copy, dynamic, subject, ex):
                continue
            mine = str(getattr(subject, field, None) or "").strip()
            theirs = str(getattr(ex, field, None) or "").strip()
            if theirs and mine != theirs:
                diffs.append({"label": label, "theirs": theirs[:120], "ours": mine[:120]})
        where = "in this account" if getattr(ex, "same_account", False) else f"for {ex.client_name}"
        lines = [f"The same creative runs {where} with better results: "
                 f"{_compare(ex.metric, ex.value, ex.subject_value)}."]
        if diffs:
            lines.append(f"What differs: {_join_words([d['label'] for d in diffs])}.")
            for d in diffs[:5]:
                if d["label"] == "the lead form":
                    lines.append("• the lead form: theirs is a different form")
                else:
                    lines.append(f"• {d['label']}: theirs {_show(d['label'], d['theirs'])} vs yours "
                                 f"{_show(d['label'], d['ours']) if d['ours'] else '(none)'}")
            if len(diffs) > 5:
                lines.append(f"and {len(diffs) - 5} more.")
            if dynamic:
                lines.append("The copy and headline vary automatically (Advantage+), so only the button and the settings were compared.")
        else:
            lines.append("Nothing we can see differs - copy, destination, objective, audience "
                         "type, lead form - so the gap is in the targeting or the timing.")
        lines.append(_reference(ex, same_account=bool(getattr(ex, "same_account", False))))
        reason = "\n".join(lines)
        return Verdict(
            Action.COPY_VARIANT, reason,
            evidence={"source_ad_id": ex.ad_id, "source_ad_name": ex.ad_name, "source_client": ex.client_name,
                      "source_campaign": getattr(ex, "campaign_name", None),
                      "source_account_id": getattr(ex, "account_id", None),
                      "same_account": bool(getattr(ex, "same_account", False)),
                      "diffs": diffs, "dynamic": dynamic, "metric": ex.metric,
                      "their_value": ex.value, "our_value": ex.subject_value,
                      "gap": round(ex.gap, 3)},
        )
    return None


#: What a different creative can differ on, (label, subject field, exemplar field, is_copy).
#: The description job's labels first; copy from Meta after.
APPROACH_FIELDS = (
    ("the format", "creative_format", "format", False),
    ("the hook", "creative_hook", "hook", False),
    ("the main content", "creative_main", "main_content", False),
    ("the ad copy", "body", "body", True),
    ("the headline", "title", "title", True),
    ("the call-to-action button", "cta_type", "cta_type", True),
)
APPROACH_LEVER = {
    "cpm": ("the format", "the hook", "the main content", "the ad copy", "the headline",
            "the call-to-action button"),
    "ctr": ("the hook", "the main content", "the ad copy", "the headline",
            "the call-to-action button", "the format"),
}
LIKELY_ELEMENT_LABELS = {"hook": "the hook", "main_content": "the main content", "format": "the format",
                         "offer": "the offer", "copy": "the ad copy", "headline": "the headline",
                         "button": "the call-to-action button"}
BUTTON = "the call-to-action button"

VARIANT_LEVER = {
    "cpm": ("the audience type", "the campaign objective", "the spend level", "the destination"),
    "ctr": ("the headline", "the ad copy", "the call-to-action button", "the destination"),
    "ctr_all": ("the headline", "the ad copy", "the call-to-action button", "the destination"),
    "opt_in": ("the lead form", "the destination", "the campaign objective", "the ad copy"),
    "cpl": ("the lead form", "the audience type", "the campaign objective", "the destination"),
}


def best_of(metric: str, values: Sequence[float]) -> float:
    return min(values) if metric in ("cpm", "cpl") else max(values)


def metric_gains(evs: Sequence[dict]) -> list[tuple[str, float]]:
    """Each metric the evidence compares on, with how much the reference ads gain over
    these ads: the best reference figure against these ads' mean, a cost inverted so that
    bigger is always better. Most improved first."""
    by: dict[str, dict] = {}
    for ev in evs:
        m = ev.get("metric")
        if m and ev.get("their_value") is not None and ev.get("our_value") is not None:
            d = by.setdefault(m, {"theirs": [], "ours": []})
            d["theirs"].append(float(ev["their_value"]))
            d["ours"].append(float(ev["our_value"]))
    out = []
    for m, d in by.items():
        best = best_of(m, d["theirs"])
        ours = sum(d["ours"]) / len(d["ours"])
        if m in ("cpm", "cpl"):
            gain = (ours / best) if best > 0 else (float("inf") if ours > 0 else 1.0)
        else:
            gain = (best / ours) if ours > 0 else (float("inf") if best > 0 else 1.0)
        out.append((m, gain))
    out.sort(key=lambda t: -t[1])
    return out


def variables_to_test(labels: Sequence[str], evs: Sequence[dict]) -> list[str]:
    """At most two of the differing variables: those most related to the metric the
    reference ad improves most, then the next metric's. Only when no metric points at any
    of the differences are the first two taken as they come."""
    picked: list[str] = []
    for m, _gain in metric_gains(evs):
        for l in VARIANT_LEVER.get(m, ()):
            if l in labels and l not in picked:
                picked.append(l)
                if len(picked) == 2:
                    return picked
    return picked or list(labels)[:2]


def _prefer_first(cands: Sequence[Exemplar], prefer: Optional[str]) -> list[Exemplar]:
    """The candidates with the incumbent reference ad first, the rest in their order."""
    cands = list(cands)
    if not prefer:
        return cands
    inc = [e for e in cands if str(e.ad_id) == str(prefer)]
    return inc + [e for e in cands if str(e.ad_id) != str(prefer)] if inc else cands


def choose_prefer(cands: Sequence[Exemplar], incumbent: Optional[dict], reroll: bool,
                  margin: Optional[float] = None) -> Optional[str]:
    """The incumbent - last sweep's reference for this kind - is preferred while it is still
    among the qualifying candidates. It is let go when it no longer qualifies (not in the
    list), or at the daily re-roll when some other candidate's gap is at least `margin`
    times its own. Between re-rolls the figures refresh and the reference stays.
    """
    if not incumbent:
        return None
    inc_id = str(incumbent.get("source_ad_id") or "")
    match = [e for e in cands if str(e.ad_id) == inc_id and e.gap >= MATERIAL_GAP]
    if not match:
        return None
    if reroll:
        margin = config.SUGGEST_REPLACE_MARGIN if margin is None else margin
        inc_gap = max(e.gap for e in match)
        if any(e.gap >= margin * inc_gap for e in cands if str(e.ad_id) != inc_id):
            return None
    return inc_id


def _skip_field(label: str, is_copy: bool, dynamic: bool, subject: Ad, ex) -> bool:
    if label == BUTTON:
        return bool(getattr(subject, "cta_dynamic", False) or getattr(ex, "cta_dynamic", False))
    return is_copy and dynamic
_LEVER_WORDS = {"cpm": "CPM", "ctr": "click-through"}


def creative_approach(subject: Ad, exemplars: Sequence[Exemplar], stats=None,
                      prefer: Optional[str] = None) -> Optional[Verdict]:
    """A comparable winner on CPM or CTR with a DIFFERENT creative: what differs, named.

    Code only. The concept tip says what offer is missing; this says what the winning
    creative does differently when the offer is not the difference - the format, the hook,
    the concept from the description job, then the copy, headline and button from Meta.
    The metric picks the order. Dynamic creative on either side skips the copy fields.
    A winner whose creative we cannot see (no description) and whose copy matches has
    nothing to show and is skipped, counted; so is one that matches on everything visible.
    """
    cands = sorted((e for e in exemplars if e.metric in APPROACH_LEVER and e.gap >= MATERIAL_GAP),
                   key=lambda e: -e.gap)
    for ex in _prefer_first(cands, prefer):
        if not _same_industry(subject, ex):
            _count(stats, "other_industry")
            continue
        dynamic = bool(subject.is_dynamic or getattr(ex, "is_dynamic", False))
        by_label = {}
        for label, sf, ef, is_copy in APPROACH_FIELDS:
            if _skip_field(label, is_copy, dynamic, subject, ex):
                continue
            mine = str(getattr(subject, sf, None) or "").strip()
            theirs = str(getattr(ex, ef, None) or "").strip()
            if theirs and _norm(mine) != _norm(theirs):
                by_label[label] = {"label": label, "theirs": theirs[:120], "ours": mine[:120]}
        described = any(getattr(ex, f, None) for f in ("format", "hook", "concept"))
        if not by_label:
            _count(stats, "approach_undescribed" if not described else "approach_same")
            continue
        diffs = [by_label[l] for l in APPROACH_LEVER[ex.metric] if l in by_label]
        lines = [f"{ex.client_name} wins on {_LEVER_WORDS[ex.metric]} with a different creative "
                 f"approach: {_compare(ex.metric, ex.value, ex.subject_value)}.",
                 f"What differs: {_join_words([d['label'] for d in diffs])}."]
        lines += [f"• {d['label']}: theirs '{d['theirs']}' vs yours '{d['ours'] or '(none)'}'"
                  for d in diffs[:3]]
        if len(diffs) > 3:
            lines.append(f"and {len(diffs) - 3} more.")
        # The concept is prose, not a label - two different creatives always differ on it,
        # so it is context for the reader, never a named difference.
        if ex.concept:
            lines.append(f"Their creative: '{str(ex.concept)[:140]}'.")
        if dynamic:
            lines.append("The copy and headline vary automatically (Advantage+), so they were not compared.")
        lines.append(_reference(ex))
        reason = "\n".join(lines)
        return Verdict(
            Action.CREATIVE_APPROACH, reason, confidence="low",
            evidence={"source_ad_id": ex.ad_id, "source_ad_name": ex.ad_name, "source_client": ex.client_name,
                      "source_campaign": getattr(ex, "campaign_name", None),
                      "source_account_id": getattr(ex, "account_id", None),
                      "source_vertical": ex.vertical,
                      "metric": ex.metric, "their_value": ex.value, "our_value": ex.subject_value,
                      "gap": round(ex.gap, 3), "diffs": diffs, "concept": ex.concept,
                      "dynamic": dynamic},
        )
    return None


#: Offer language beyond a category's own keywords: a price, a percentage, free, off, a
#: payment term, a guarantee. What marks a line of copy as carrying the offer.
_OFFER_MARKS = re.compile(r"(\$\s?\d|\d\s?%|\bfree\b|\boff\b|no payments?|no interest|\bsave\b|"
                          r"\brebates?\b|\bwarranty\b|\bvalue\b|\bfinanc|\bdown\b)", re.I)
_OFFER_SPLIT = re.compile(r"(?<=[.!?])\s+|[\r\n]+|\s*[\u2022\u2705\u2714\u2713\u25aa\u27a1]\ufe0f?\s*|\s{2,}")


def offer_lines(offer: Optional[str], body: Optional[str], title: Optional[str] = None,
                creative_text: Optional[str] = None) -> dict:
    """The winner's offer in its OWN words, beside the category the engine compares on."""
    from app.engine.classify import OFFER_KEYWORDS
    words = tuple(w.lower() for w in OFFER_KEYWORDS.get(offer or "", ()))

    def carries(s: str) -> bool:
        low = s.lower()
        return any(w in low for w in words) or bool(_OFFER_MARKS.search(s))

    copy: list[str] = []
    for piece in _OFFER_SPLIT.split(body or ""):
        piece = (piece or "").strip(" -*\u00b7:;,")
        if len(piece) < 4:
            continue
        if carries(piece) and piece[:200] not in copy:
            copy.append(piece[:200])
        if len(copy) == 3:
            break
    if not copy and (body or "").strip():
        copy = [" ".join((body or "").split())[:240]]
    head = " ".join((title or "").split())
    text = " ".join((creative_text or "").split())
    return {"offer_text": text[:240] or None,
            "offer_headline": head[:200] if head and carries(head) else None,
            "offer_copy": copy}


def _same_industry(subject: Ad, ex: Exemplar) -> bool:
    """Whether a reference ad may be called "a client in the same industry"."""
    mine = (subject.account.vertical or "").strip().lower()
    if not mine:
        return True
    theirs = (getattr(ex, "vertical", None) or "").strip().lower()
    return theirs == mine


def try_concept(subject: Ad, exemplars: Sequence[Exemplar],
                account_ads: Sequence[Ad], llm=None,
                describe=None, stats=None, prefer: Optional[str] = None) -> Optional[Verdict]:
    """A concept winning in the bucket that this account is not running.

    Gated on a fit check that **withholds on doubt**. Two ads can share objective,
    vertical, climate and season and still be nonsense for each other - a commercial
    only contractor, a client whose owner has banned financing offers. The bucket
    proves comparability, not suitability.

    With no LLM the concept cannot be fit-checked, so nothing is emitted. That is the
    correct failure: an unchecked suggestion is the one that costs trust.
    """
    if llm is None or not getattr(llm, "enabled", False):
        return None
    ours = {o for a in account_ads
            for o in (a.offer, getattr(a, "screen_offer", None)) if o}
    best: dict[str, tuple[Exemplar, str]] = {}
    for ex in exemplars:
        if ex.gap < MATERIAL_GAP:
            continue
        if not _same_industry(subject, ex):
            _count(stats, "other_industry")
            continue
        for offer, source in ((ex.offer, "text"), (getattr(ex, "screen_offer", None), "screen")):
            if not offer or offer in ours:
                continue
            cur = best.get(offer)
            # the incumbent reference keeps its offer's slot even against a wider gap (17.29)
            if cur is None or str(ex.ad_id) == str(prefer) or (ex.gap > cur[0].gap and str(cur[0].ad_id) != str(prefer)):
                best[offer] = (ex, source)
    ranked = sorted(best.items(), key=lambda kv: (str(kv[1][0].ad_id) != str(prefer), -kv[1][0].gap))
    for offer, (ex, source) in ranked:
        concept = f"{offer} offer, as used in: {(ex.body or ex.title or '')[:240]}"
        try:
            from app.llm import concept_fits_client
            fits = concept_fits_client(
                llm, concept, subject.account.client_name,
                subject.account.vertical or "",
                [a.body for a in account_ads if a.body][:4],
                meta=_meta_for(subject, ex, offer=offer, source=source))
        except Exception:
            log.warning("recommend: fit check failed for ad %s - withholding",
                        subject.id, exc_info=True)
            fits = False
        if not fits:
            _count(stats, "fit_withheld")
            continue
        detail = offer_lines(offer, ex.body, ex.title, getattr(ex, "offer_text", None))
        theirs = detail["offer_text"] or (detail["offer_copy"][0] if detail["offer_copy"] else None) or detail["offer_headline"]
        lines = [f"This account is missing an ad that runs a '{_words(offer)}' offer.",
                 f"It is working for {ex.client_name}: {_compare(ex.metric, ex.value, ex.subject_value)}."]
        if theirs:
            lines.append(f"Their offer: '{theirs}'")
        lines += ["Worth testing one.", _reference(ex)]
        return Verdict(
            Action.TRY_CONCEPT,
            "\n".join(lines),
            confidence="low",
            evidence={"source_ad_id": ex.ad_id, "source_ad_name": ex.ad_name, "source_client": ex.client_name,
                      "source_campaign": getattr(ex, "campaign_name", None),
                      "source_account_id": getattr(ex, "account_id", None),
                      "source_vertical": ex.vertical,
                      "offer": offer, "offer_source": source, "metric": ex.metric,
                      "their_value": ex.value, "our_value": ex.subject_value,
                      "seen": source == "screen", **detail},
        )
    return None


def transfer_element(subject: Ad, transfer_exemplars: Sequence[Exemplar],
                     llm=None, stats=None, prefer: Optional[str] = None) -> Optional[Verdict]:
    """A structural element from a different trade, same homeowner audience.

    Draws ONLY from the transfer bucket - different vertical, everything else matched.
    Those ads never contribute to any North Star number; a flooring CPM inside an HVAC
    benchmark would corrupt it. They contribute an idea and nothing else, and the
    recommendation never suggests running the asset.
    """
    if llm is None or not getattr(llm, "enabled", False):
        return None
    for ex in _prefer_first(transfer_exemplars, prefer):
        ex_words = _ad_words(ex.body, ex.title, ex.cta_type, getattr(ex, "transcript", None))
        our_words = _ad_words(subject.body, subject.title, subject.cta_type, subject.transcript)
        if ex.gap < MATERIAL_GAP or not ex_words or not our_words:
            continue
        if ex.vertical and subject.account.vertical and ex.vertical == subject.account.vertical:
            continue                      # same trade belongs in the North Star bucket
        try:
            from app.llm import transferable_element
            out = transferable_element(llm, ex_words, ex.vertical or "another trade",
                                       our_words, subject.account.vertical or "",
                                       meta=_meta_for(subject, ex))
        except Exception:
            log.warning("recommend: element extraction failed for ad %s",
                        subject.id, exc_info=True)
            out = None
        if not out or not out.get("element"):
            continue
        quote = _verbatim(out.get("quote"), ex_words)
        if quote is None:
            _count(stats, "quote_not_verbatim")
            log.info("recommend: transfer element for ad %s withheld - the quote is not "
                     "in the source ad's copy", subject.id)
            continue
        apply = str(out.get("apply") or out.get("detail") or "").strip()
        return Verdict(
            Action.TRANSFER_ELEMENT,
            f"{ex.client_name} ({ex.vertical or 'another trade'}) is winning with a "
            f"different {_words(out['element'])}: "
            f"{_compare(ex.metric, ex.value, ex.subject_value)}.\n"
            f"Their words: '{quote}'\n"
            f"{apply[:200]}\n"
            "Borrow the structure, not the ad.\n" + _reference(ex),
            confidence="low",
            evidence={"source_ad_id": ex.ad_id, "source_ad_name": ex.ad_name, "source_client": ex.client_name,
                      "source_campaign": getattr(ex, "campaign_name", None),
                      "source_account_id": getattr(ex, "account_id", None),
                      "source_vertical": ex.vertical, "element": out.get("element"),
                      "quote": quote, "apply": apply, "metric": ex.metric,
                      "their_value": ex.value, "our_value": ex.subject_value,
                      "gap": round(ex.gap, 3)},
        )
    return None


def suggestions_for(subject: Ad, exemplars_by_metric: dict,
                    account_ads: Sequence[Ad],
                    transfer_exemplars: Sequence[Exemplar] = (),
                    llm=None, stats=None, twins: Sequence[Exemplar] = (),
                    incumbents: Optional[dict] = None, reroll: bool = True) -> list[Verdict]:
    """Every cross-account tip that applies to one ad, ranked, at most MAX_TIPS_PER_AD.

    Returns a LIST beside the primary verdict, never in place of it. A caller that
    substitutes one of these for the engine's own diagnosis has broken the rule the
    whole tier depends on.
    """
    flat: list[Exemplar] = []
    for metric in ("opt_in", "ctr", "cpm"):
        flat.extend(exemplars_by_metric.get(metric) or [])
    inc = incumbents or {}
    approach_cands = [e for e in flat if e.metric in APPROACH_LEVER]
    prefer = {
        "copy_variant": choose_prefer(twins, inc.get("copy_variant"), reroll),
        "try_concept": choose_prefer(flat, inc.get("try_concept"), reroll),
        "creative_approach": choose_prefer(approach_cands, inc.get("creative_approach"), reroll),
        "transfer_element": choose_prefer(transfer_exemplars, inc.get("transfer_element"), reroll),
    }
    makers = []
    if config.ENABLE_COPY_VARIANT:
        makers.append(lambda: copy_variant(subject, twins, prefer=prefer["copy_variant"]))
    else:
        _count(stats, "copy_variant_off")
    makers.append(lambda: try_concept(subject, flat, account_ads, llm=llm, stats=stats, prefer=prefer["try_concept"]))
    if config.ENABLE_CREATIVE_APPROACH:
        makers.append(lambda: creative_approach(subject, flat, stats=stats, prefer=prefer["creative_approach"]))
    else:
        _count(stats, "creative_approach_off")
    makers.append(lambda: transfer_element(subject, transfer_exemplars, llm=llm, stats=stats,
                                           prefer=prefer["transfer_element"]))
    out: list[Verdict] = []
    for maker in makers:
        try:
            v = maker()
        except Exception:
            log.exception("recommend: suggestion failed for ad %s", subject.id)
            continue
        if v is not None:
            out.append(v)
    return rank_tips(subject, out)


CREATIVE_KINDS = frozenset({Action.COPY_VARIANT, Action.CREATIVE_APPROACH})
LEVER_POINTED, LEVER_OTHER, LEVER_TRANSFER = 1.0, 0.9, 0.6
LOCALITY_SAME_ACCOUNT, LOCALITY_OTHER_ACCOUNT = 1.25, 1.0
#: Ties (equal score) fall back to this order.
KIND_ORDER = (Action.COPY_VARIANT, Action.TRY_CONCEPT, Action.CREATIVE_APPROACH,
              Action.TRANSFER_ELEMENT)


#: A subject at 0% gives an infinite gap. For ranking it is "ten times or more" - finite,
#: so the score and the stored evidence stay JSON (Infinity is not JSON and cost 600 ad
#: rows on run 20260907T180714Z).
GAP_CAP = 10.0


def _tip_gap(v: Verdict) -> float:
    """The winner's lead over the subject on the tip's own metric, as a fraction, capped."""
    ev = v.evidence or {}
    gap = None
    if ev.get("gap") is not None:
        gap = float(ev["gap"])
    else:
        m, theirs, ours = ev.get("metric"), ev.get("their_value"), ev.get("our_value")
        if m and theirs is not None and ours is not None:
            try:
                gap = _gap(float(theirs), float(ours), m)
            except (TypeError, ValueError, ZeroDivisionError):
                gap = 0.0
    if gap is None or gap != gap:
        return 0.0
    return min(max(gap, 0.0), GAP_CAP)


def _lever(v: Verdict) -> float:
    if v.action == Action.TRANSFER_ELEMENT:
        return LEVER_TRANSFER
    metric = (v.evidence or {}).get("metric")
    creative_metric = metric in ("cpm", "ctr", "ctr_all")
    if v.action in CREATIVE_KINDS:
        return LEVER_POINTED if creative_metric else LEVER_OTHER
    return LEVER_OTHER if creative_metric else LEVER_POINTED


def rank_tips(subject: Ad, tips: Sequence[Verdict],
              limit: Optional[int] = None) -> list[Verdict]:
    """Order the tips by the difference each would make, keep the top `limit`.

        score = gap x lever x locality
    """
    limit = config.MAX_TIPS_PER_AD if limit is None else limit
    scored = []
    for v in tips:
        gap, lever = _tip_gap(v), _lever(v)
        locality = (LOCALITY_SAME_ACCOUNT if (v.evidence or {}).get("same_account")
                    else LOCALITY_OTHER_ACCOUNT)
        score = round(gap * lever * locality, 4)
        order = KIND_ORDER.index(v.action) if v.action in KIND_ORDER else len(KIND_ORDER)
        scored.append((-score, order, v, {"score": score, "gap": round(gap, 4),
                                          "lever": lever, "locality": locality}))
    scored.sort(key=lambda t: (t[0], t[1]))
    out = []
    for i, (_, _, v, rk) in enumerate(scored[:max(limit, 0)], start=1):
        rk["position"] = i
        ev = {**(v.evidence or {}), "rank": rk}
        if isinstance(ev.get("gap"), float) and (ev["gap"] != ev["gap"] or ev["gap"] > GAP_CAP):
            ev["gap"] = GAP_CAP          # the stored gap is capped like the ranked one
        out.append(replace(v, evidence=ev))
    return out
