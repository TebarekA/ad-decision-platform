"""The post-pass: what runs once per sweep AFTER every client is in.

Four steps, each behind its own flag, each counted, each reading the previous sweep's
stored rows as its cache before touching Meta or the model:

  A. creative identity  - pHash per distinct creative           (ENABLE_CREATIVE_ASSETS)
  B. vertical residue   - LLM on clients the keywords missed    (ENABLE_LLM_ANALYSIS)
  C. creative analysis  - hook / format / concept per creative  (both)
  D. suggestions        - exemplars -> COPY_VARIANT et al.       (ENABLE_NORTH_STAR)
"""
from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Optional

from app import config
from app.engine import classify, northstar, recommend
from app.engine.identity import suggestion_key  # noqa: F401  (stored with each tip)
from app.engine.models import Account, Ad, Metrics, stored_reason, utcnow

try:
    from zoneinfo import ZoneInfo
    EASTERN = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - a container without tz data keeps working
    from datetime import timezone as _tz
    EASTERN = _tz.utc

log = logging.getLogger("postpass")

#: How many ads per client to feed the LLM as vertical evidence.
_COPY_SAMPLES = 5


def creative_key(row: dict) -> Optional[str]:
    """Meta's own ids are account-scoped, so the same video in two accounts gets two keys
    here too; the perceptual hash is what matches them afterwards. This key only stops
    us fetching the same account's asset twice.
    """
    if row.get("instagram_media_id"):
        return f"ig:{row['instagram_media_id']}"
    if row.get("image_hash"):
        return f"img:{row['account_id']}:{row['image_hash']}"
    return None


# --------------------------------------------------------------------------- #
# A. creative identity
# --------------------------------------------------------------------------- #
#: How many creatives between lease renewals inside a fetch loop. Each asset fetch is a
#: network round-trip, so ten of them is well under the 300s lease.
_BEAT_EVERY = 10


def _alive(heartbeat, i: int, stats: dict, step: str) -> bool:
    """Renew the sweep lease every few iterations. False means the lease is gone."""
    if heartbeat is None or i % _BEAT_EVERY:
        return True
    if heartbeat():
        return True
    stats["stopped"] = "lease lost"
    log.error("postpass %s: lease lost after %d items - stopping so two processes "
              "do not write the same rows", step, i)
    return False


def step_phash(rows: list[dict], prior: dict[str, dict], platform, cache,
               heartbeat=None) -> dict:
    stats = {"creatives": 0, "seeded": 0, "fetched": 0, "failed": 0, "capped": 0}
    if not config.ENABLE_CREATIVE_ASSETS:
        stats["skipped"] = "ENABLE_CREATIVE_ASSETS off"
        return stats

    # Seed from what the last sweep already knew, keyed on the creative.
    known: dict[str, str] = {}
    known2: dict[str, Optional[str]] = {}
    for old in prior.values():
        k = creative_key(old)
        if k and old.get("phash"):
            known[k] = old["phash"]
            known2[k] = old.get("phash2")

    by_key: dict[str, list[dict]] = {}
    for r in rows:
        k = creative_key(r)
        if k and (r.get("impressions") or 0) > 0:
            by_key.setdefault(k, []).append(r)
    stats["creatives"] = len(by_key)

    fetched = 0
    for i, (k, group) in enumerate(by_key.items()):
        if not _alive(heartbeat, i, stats, "phash"):
            break
        h = known.get(k)
        h2 = known2.get(k)
        if h:
            stats["seeded"] += 1
        else:
            if fetched >= config.ASSET_FETCH_MAX:
                stats["capped"] += 1
                continue
            fetched += 1
            r0 = group[0]
            if k.startswith("ig:"):
                h = cache.phash_for_video(platform, r0["instagram_media_id"])
                # The opening frame too, from the frames already in hand - no second fetch.
                h2 = cache.phash_first_for_video(platform, r0["instagram_media_id"]) if h else None
            else:
                h = cache.phash_for_image(platform, r0["account_id"], r0["image_hash"])
            if h:
                stats["fetched"] += 1
            else:
                stats["failed"] += 1
                continue
        for r in group:
            r["phash"] = h
            r["phash2"] = h2
    log.info("postpass A phash: %s", stats)
    return stats


# --------------------------------------------------------------------------- #
# B. vertical residue
# --------------------------------------------------------------------------- #
def step_vertical(rows: list[dict], prior: dict[str, dict], llm) -> dict:
    stats = {"clients_unclassified": 0, "seeded": 0, "asked": 0, "resolved": 0}
    if not (llm and llm.enabled):
        stats["skipped"] = "LLM off"
        return stats
    from app.llm import classify_vertical

    # What the model said last time, per client - the keyword pass already ran.
    remembered: dict[str, str] = {}
    for old in prior.values():
        if old.get("vertical_llm") and old.get("client_key"):
            remembered[old["client_key"]] = old["vertical_llm"]

    by_client: dict[str, list[dict]] = {}
    for r in rows:
        if not r.get("vertical") and r.get("client_key"):
            by_client.setdefault(r["client_key"], []).append(r)
    stats["clients_unclassified"] = len(by_client)

    for ck, group in by_client.items():
        v = remembered.get(ck)
        if v:
            stats["seeded"] += 1
        else:
            stats["asked"] += 1
            bodies = [r.get("body") for r in group if r.get("body")][:_COPY_SAMPLES]
            v = classify_vertical(llm, group[0].get("client") or ck, bodies,
                                  meta={"scope_key": ck, "client_key": ck,
                                        "client": group[0].get("client")})
            if not v:
                continue
        stats["resolved"] += 1
        for r in group:
            r["vertical"] = v
            r["vertical_source"] = "llm"
            r["vertical_llm"] = v
    log.info("postpass B vertical: %s", stats)
    return stats


# --------------------------------------------------------------------------- #
# C. creative analysis
# --------------------------------------------------------------------------- #
def _why_no_description(r: dict, state: str) -> Optional[str]:
    """Why an ad has no creative description. Code only; never an LLM call.

    In the order the pipeline itself decides: no asset to fetch, under the spend floor,
    then whatever stopped this sweep's attempt.
    """
    if r.get("creative_concept"):
        return None
    if not creative_key(r):
        return "Meta exposes no image or video asset for this ad - no media id and no image hash."
    if (r.get("spend") or 0) < config.SPEND_HOLD_USD:
        return (f"Under ${config.SPEND_HOLD_USD:,.0f} spent in this window. Creatives are "
                f"described once an ad passes ${config.SPEND_HOLD_USD:,.0f}.")
    return {
        "model_off": "The model is switched off this sweep, so nothing could be described.",
        "no_ffmpeg": "Video frames cannot be extracted on this server (no ffmpeg), so the video was not described.",
        "no_frames": "The asset could not be fetched from Meta, or no frame could be read from it, on this sweep. It is retried next sweep.",
        "model_failed": "The model did not return a description this sweep. It is retried next sweep.",
        "capped": "This sweep's description budget was used up before this creative. It is next in line.",
        "not_reached": "Not described yet - in the queue behind this sweep's fetch cap. It is picked up on a later sweep.",
    }.get(state, "Not described yet.")


#: What the description job writes on a row, in one place so the seeding, the state row
#: and the mirror list cannot disagree about it.
DESCRIPTION_FIELDS = ("creative_hook", "creative_main", "creative_format", "creative_concept",
                      "creative_offer", "creative_transcript", "creative_desc_v")
#: How much of each description field is kept. The transcript is the raw material for the
#: evidence quotes and needs room; the rest are sentences.
_FIELD_CAP = {"creative_transcript": 4000, "creative_main": 600}


def _model_frames(platform, cache, r: dict) -> list[bytes]:
    """The model-sized frames of one row's creative: from the run's asset cache for a video
    or Instagram image, from the account's image store for a plain image."""
    from app.creative import image_urls, _get_bytes, model_frame
    if r.get("instagram_media_id") and cache is not None:
        return list(cache.frames_for_video(platform, r["instagram_media_id"]) or [])
    if r.get("image_hash") and platform is not None:
        info = image_urls(platform, r["account_id"], [r["image_hash"]]).get(r["image_hash"])
        data = _get_bytes(info["url"]) if info else None
        return [model_frame(data)] if data else []
    return []


def step_describe(rows: list[dict], prior: dict[str, dict], platform, cache, llm,
                  heartbeat=None) -> dict:
    stats = {"creatives": 0, "seeded": 0, "described": 0, "no_frames": 0, "capped": 0}
    # Every undescribed row starts with the queue reason; the steps below refine it.
    for r in rows:
        r["creative_note"] = _why_no_description(r, "not_reached")
    if not (config.ENABLE_CREATIVE_ASSETS and llm and llm.enabled):
        stats["skipped"] = "needs ENABLE_CREATIVE_ASSETS and the LLM"
        for r in rows:
            if not r.get("creative_concept"):
                r["creative_note"] = _why_no_description(r, "model_off")
        return stats
    from app.llm import describe_creative
    from app.creative import available
    if not available()[0]:
        for r in rows:
            if not r.get("creative_concept"):
                r["creative_note"] = _why_no_description(r, "no_ffmpeg")

    fields = DESCRIPTION_FIELDS
    known: dict[str, dict] = {}
    stale: set[str] = set()
    for old in prior.values():
        k = creative_key(old)
        if k and old.get("creative_concept"):
            if int(old.get("creative_desc_v") or 1) >= config.DESCRIBE_VERSION:
                known[k] = {f: old.get(f) for f in fields}
            else:
                stale.add(k)

    by_key: dict[str, list[dict]] = {}
    for r in rows:
        k = creative_key(r)
        if k and (r.get("spend") or 0) >= config.SPEND_HOLD_USD:
            by_key.setdefault(k, []).append(r)
    stats["creatives"] = len(by_key)

    asked = 0
    for i, (k, group) in enumerate(by_key.items()):
        if not _alive(heartbeat, i, stats, "describe"):
            break
        desc = known.get(k)
        if desc:
            stats["seeded"] += 1
        else:
            if asked >= config.LLM_MAX_CALLS_PER_RUN:
                stats["capped"] += 1
                for r in group:
                    r["creative_note"] = _why_no_description(r, "capped")
                continue
            r0 = group[0]
            if k in stale:
                stats["stale"] = stats.get("stale", 0) + 1
            frames, audio = _model_frames(platform, cache, r0), None
            if k.startswith("ig:") and config.ENABLE_AUDIO_TRANSCRIPT:
                get_audio = getattr(cache, "audio_for_video", None)
                audio = get_audio(platform, r0["instagram_media_id"]) if get_audio else None
            if not frames:
                stats["no_frames"] += 1
                for r in group:
                    r["creative_note"] = _why_no_description(r, "no_frames")
                continue
            if audio:
                stats["with_audio"] = stats.get("with_audio", 0) + 1
            asked += 1
            out = describe_creative(llm, frames, r0.get("ad_name") or "", r0.get("body") or "",
                                    audio=audio,
                                    meta={"scope_key": k, "client_key": r0.get("client_key"),
                                          "client": r0.get("client"),
                                          "subject_ad_id": str(r0.get("ad_id")),
                                          "ad_name": r0.get("ad_name")})
            if not out:
                for r in group:
                    r["creative_note"] = _why_no_description(r, "model_failed")
                continue
            desc = {"creative_hook": out.get("hook"), "creative_main": out.get("main_content"),
                    "creative_format": out.get("format"), "creative_concept": out.get("concept"),
                    # the one offer field: written on screen or spoken, the model merged them
                    "creative_offer": out.get("offer") if "offer" in out else out.get("on_screen_offer"),
                    "creative_transcript": out.get("transcript"),
                    "creative_desc_v": config.DESCRIBE_VERSION}
            stats["described"] += 1
        for r in group:
            for f in fields:
                v = desc.get(f)
                if f == "creative_desc_v":
                    r[f] = int(v) if v else None
                else:
                    r[f] = (str(v)[:_FIELD_CAP.get(f, 300)] if v else None)
            r["creative_note"] = None
    log.info("postpass C describe: %s", stats)
    return stats


# --------------------------------------------------------------------------- #
# D. suggestions
# --------------------------------------------------------------------------- #
def ads_from_rows(rows: list[dict], window_days: int) -> tuple[list[Ad], dict[str, dict]]:
    """Lightweight Ad objects rebuilt from stored rows - the population the tier
    reasons over. Shared with annotate_north_star so the two cannot diverge."""
    from app import snapshots
    from app.engine.models import utcnow

    def _f(v, d=0.0):
        try:
            return float(v)
        except (TypeError, ValueError):
            return d

    pop: list[Ad] = []
    by_id: dict[str, dict] = {}
    for r in rows:
        acct = Account(id=str(r.get("account_id") or ""), client_name=r.get("client") or "",
                       platform="meta", region=r.get("region"), vertical=r.get("vertical"),
                       climate=r.get("climate"), market_size=r.get("market_size"))
        ad = Ad(
            id=str(r.get("ad_id")), name=r.get("ad_name") or "", account=acct,
            metrics=Metrics(
                spend=_f(r.get("spend")), impressions=int(_f(r.get("impressions"))),
                clicks=int(_f(r.get("clicks"))), leads=int(_f(r.get("leads"))),
                clicks_all=int(_f(r["clicks_all"])) if r.get("clicks_all") is not None else None,
                reach=int(_f(r["reach"])) if r.get("reach") is not None else None,
                landing_page_views=(int(_f(r["landing_page_views"]))
                                    if r.get("landing_page_views") is not None else None)),
            created_at=snapshots.parse_ts(r.get("created_at")) or utcnow(),
            objective_family=r.get("objective_family"), destination=r.get("destination"),
            season=r.get("season"), offer=r.get("offer"), spend_band=r.get("spend_band"),
            audience_type=r.get("audience_type"),
            creative_id=r.get("creative_id"), phash=r.get("phash"),
            body=r.get("body"), title=r.get("title"), cta_type=r.get("cta_type"),
            lead_gen_form_id=r.get("lead_gen_form_id"), is_dynamic=bool(r.get("is_dynamic")),
            phash2=r.get("phash2"),
            objective=r.get("objective"), adset_name=r.get("adset_name"),
            campaign_name=r.get("campaign_name"),
            # The on-screen offer through the same keyword classifier as the copy, so the
            # two sources are comparable and the account "runs" an offer if either shows it.
            screen_offer=classify.offer_from_text(r.get("creative_offer")),
            creative_concept=r.get("creative_concept"),
            creative_hook=r.get("creative_hook"), creative_format=r.get("creative_format"),
            creative_main=r.get("creative_main"), transcript=r.get("creative_transcript"),
            creative_offer_text=r.get("creative_offer"),
            cta_dynamic=bool(r.get("cta_dynamic")),
        )
        pop.append(ad)
        by_id[ad.id] = r
    return pop, by_id


#: Everything the post-pass and the North Star pass write onto a row. Mirrored across
#: duplicate copies of one ad, so the copy that wins the upsert carries them.
ANNOTATIONS = (
    "ns_cpm", "ns_ctr", "ns_ctr_all", "ns_opt_in", "ns_cpl", "ns_n", "ns_relaxation", "ns_note",
    "phash", "phash2", "vertical", "vertical_source", "vertical_llm",
    "creative_hook", "creative_format", "creative_concept", "creative_offer", "creative_note",
    "creative_main", "creative_transcript", "creative_desc_v",
    "suggestion_action", "suggestion_reason", "suggestion_source", "suggestion_note",
    "suggestion_key", "suggestion_evidence", "suggestions",
    "llm_latest",
)


def mirror_duplicates(rows: list[dict], fields=ANNOTATIONS) -> int:
    """Copy the annotations from the copy the passes wrote to every other copy of the ad."""
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(str(r.get("ad_id")), []).append(r)
    filled = 0
    for copies in groups.values():
        if len(copies) < 2:
            continue
        source = copies[-1]                     # the dict ads_from_rows keyed on
        for other in copies[:-1]:
            for f in fields:
                if f in source:
                    other[f] = source[f]
            filled += 1
    if filled:
        log.info("postpass: %d duplicate ad rows (one account, several client rows) mirrored", filled)
    return filled


_SUGGEST_FOR = {"cut", "rewrite", "soften", "new_creative", "landing_page",
                "fix_targeting", "broaden_audience", "fix_page_speed",
                "improve_image_headline", "improve_copy_offer",
                "improve_page_speed", "improve_landing_page"}


def _words(v) -> str:
    return str(v or "").replace("_", " ")


def _jsonable(ev: dict) -> dict:
    """The evidence as plain JSON for the jsonb column."""
    return json.loads(json.dumps(ev, default=str))


def _prior_tips(old) -> dict[str, dict]:
    """kind -> last sweep's stored tip for this ad, read from its ad_state row."""
    if not old:
        return {}
    s = old.get("suggestions")
    if isinstance(s, str):
        try:
            s = json.loads(s)
        except ValueError:
            s = None
    out: dict[str, dict] = {}
    for t in s or []:
        if isinstance(t, dict) and t.get("action") and t["action"] not in out:
            out[t["action"]] = t
    return out


def _identity(action: str, ev: dict) -> tuple:
    """What makes this sweep's tip the same tip as last sweep's: the kind, the reference
    ad and (for the offer tip) the offer. Never the figures."""
    return (action, str(ev.get("source_ad_id") or ""), str(ev.get("offer") or ""))


def _reroll_due(prev: dict, now_et, today: str) -> bool:
    """Whether this sweep re-evaluates the ad's references: the first sweep at or after
    the re-roll hour (Eastern) on a day none of its tips has been re-rolled yet. An ad with
    no tips from last sweep is always evaluated fresh."""
    if not prev:
        return True
    if now_et.hour < config.SUGGEST_REROLL_HOUR:
        return False
    return all((t.get("evidence") or {}).get("rerolled_on") != today for t in prev.values())


def _hold_still(out: list, prev: dict, reroll: bool, today: str, counters: dict) -> list:
    prev_ids = {_identity(k, t.get("evidence") or {}): t for k, t in prev.items()}
    prev_stamp = next(((t.get("evidence") or {}).get("rerolled_on") for t in prev.values()), None)
    kept: list = []
    for v in out:
        ev = dict(v.evidence or {})
        old = prev_ids.get(_identity(v.action.value, ev))
        if old is not None:
            oev = old.get("evidence") or {}
            ev["since"] = oev.get("since") or today
            if oev.get("test_vars"):
                ev["test_vars"] = oev["test_vars"]
            # last sweep's Exact Edit rides along; a fresh cached one may replace it below
            for k in ("exact_edit", "exact_edit_v"):
                if oev.get(k) and not ev.get(k):
                    ev[k] = oev[k]
            counters["kept"] += 1
        else:
            ev["since"] = today
            counters["replaced" if v.action.value in prev else "new"] += 1
        if v.action.value == "copy_variant" and not ev.get("test_vars") and ev.get("diffs"):
            labels = [d.get("label") for d in ev["diffs"] if isinstance(d, dict) and d.get("label")]
            ev["test_vars"] = recommend.variables_to_test(labels, [ev])
        ev["rerolled_on"] = today if reroll else prev_stamp
        kept.append(replace(v, evidence=ev))
    new_kinds = {v.action.value for v in out}
    counters["dropped"] += sum(1 for k in prev if k not in new_kinds)
    if reroll:
        counters["rerolled"] += 1
    top_prev = next((t for t in prev.values()
                     if (((t.get("evidence") or {}).get("rank") or {}).get("position")) == 1), None)
    if top_prev is not None and len(kept) > 1:
        ident = _identity(top_prev["action"], top_prev.get("evidence") or {})
        idx = next((i for i, v in enumerate(kept) if _identity(v.action.value, v.evidence or {}) == ident), None)
        if idx is not None and idx > 0:
            inc_score = float((((kept[idx].evidence or {}).get("rank") or {}).get("score")) or 0)
            new_score = float((((kept[0].evidence or {}).get("rank") or {}).get("score")) or 0)
            if not reroll or new_score < config.SUGGEST_REPLACE_MARGIN * inc_score:
                kept.insert(0, kept.pop(idx))
                renumbered = []
                for i, v in enumerate(kept, start=1):
                    rk = dict(((v.evidence or {}).get("rank") or {}))
                    rk["position"] = i
                    renumbered.append(replace(v, evidence={**(v.evidence or {}), "rank": rk}))
                kept = renumbered
    return kept


def tip_record(v) -> dict:
    """One stored tip: what the board and the client page read (`suggestions` jsonb)."""
    ev = v.evidence or {}
    return {"action": v.action.value, "reason": stored_reason(v.reason),
            "source": str(ev.get("source_ad_id") or ""),
            "key": suggestion_key(v.action.value, ev), "evidence": _jsonable(ev)}


def _why_no_tip(before: dict, after: dict, model_off: bool, llm) -> str:
    """Why an ad with winners to learn from still got no tip. Code only - it reads the
    counters the makers incremented and the model's state this sweep."""
    if model_off:
        return ("Comparable winners exist, but the model is switched off this sweep, so "
                "no concept or transfer tip could be checked.")
    st = getattr(llm, "stats", None) or {}
    if st.get("breaker") or st.get("quota") or st.get("capped_usd"):
        return ("Comparable winners exist, but the model stopped answering this sweep "
                "(quota, breaker or spend cap). Tips resume on the next sweep.")
    if after.get("fit_withheld", 0) > before.get("fit_withheld", 0):
        return ("Other clients are winning with offers this account does not run, but the "
                "AI judged them a poor match for this business, so nothing was suggested.")
    if after.get("quote_not_verbatim", 0) > before.get("quote_not_verbatim", 0):
        return ("A different trade had something to borrow, but the model could not quote "
                "it from the winning ad word for word, so it was withheld.")
    if after.get("approach_same", 0) > before.get("approach_same", 0):
        return ("Every comparable winning ad uses an offer this account already runs, and "
                "its creative matches this one on everything we can see (format, hook, copy, "
                "headline, button), so the gap is in targeting or placement - and no client "
                "in a different industry had an idea that carries over this sweep.")
    if after.get("approach_undescribed", 0) > before.get("approach_undescribed", 0):
        return ("Every comparable winning ad uses an offer this account already runs, and "
                "the winners' creatives have not been described yet, so their approach cannot "
                "be compared this sweep - and no client in a different industry had an idea "
                "that carries over.")
    return ("Every comparable winning ad uses an offer this account already runs, so there "
            "is no new concept to suggest - and no client in a different industry had an "
            "idea that carries over this sweep.")


def step_suggest(rows: list[dict], window_days: int, llm, heartbeat=None,
                 platform=None, cache=None, prior: Optional[dict] = None) -> dict:
    stats = {"candidates": 0, "with_exemplars": 0, "suggested": 0,
             "by_kind": {}, "transfer_pool": 0}
    likely_budget = {"new": 0}
    exact_budget = {"new": 0}
    if not config.ENABLE_NORTH_STAR:
        stats["skipped"] = "ENABLE_NORTH_STAR off"
        return stats

    pop, by_id = ads_from_rows(rows, window_days)
    by_account: dict[str, list[Ad]] = {}
    for a in pop:
        by_account.setdefault(a.account.id, []).append(a)
    verdicts = {a.id: by_id[a.id].get("action") for a in pop}
    # The model's state this sweep, for the "why no tip" note - code, never a call.
    model_off = llm is None or not getattr(llm, "enabled", False)
    sticky = bool(config.ENABLE_STICKY_SUGGESTIONS and prior)
    now_et = utcnow().astimezone(EASTERN)
    today = now_et.date().isoformat()
    stats["hold"] = {"on": sticky, "kept": 0, "replaced": 0, "new": 0, "dropped": 0, "rerolled": 0}

    seen: set = set()
    for i, subject in enumerate(pop):
        if not _alive(heartbeat, i, stats, "suggest"):
            break
        if subject.id in seen:
            stats["duplicates_skipped"] = stats.get("duplicates_skipped", 0) + 1
            continue
        seen.add(subject.id)
        row = by_id[subject.id]
        row["suggestion_note"] = None
        row["suggestions"] = []
        action = row.get("action") or "hold"
        if action not in _SUGGEST_FOR and (row.get("secondary_action") or "") not in _SUGGEST_FOR:
            row["suggestion_note"] = (f"The verdict is '{_words(action)}'. Tips are only made for "
                                      "ads whose verdict calls for a change, so there is nothing "
                                      "to suggest here.")
            continue
        if not row.get("ns_cpm"):
            row["suggestion_note"] = ("No comparable group of ads across the book to learn from "
                                      "- see the North Star column.")
            continue
        stats["candidates"] += 1
        ex_by_metric = northstar.exemplars_by_metric(subject, pop, window_days,
                                                    verdicts=verdicts)
        twins = (northstar.find_twins(subject, pop, window_days, verdicts=verdicts)
                 if config.ENABLE_COPY_VARIANT else [])
        if twins:
            stats["with_twins"] = stats.get("with_twins", 0) + 1
        if not any(ex_by_metric.values()) and not twins:
            row["suggestion_note"] = ("No comparable ad beats this one by 15% or more on cost "
                                      "per view, click-through or opt-in, and no other ad runs "
                                      "this creative with better results, so there is no winner "
                                      "to learn from.")
            continue
        if any(ex_by_metric.values()):
            stats["with_exemplars"] += 1

        # The transfer bucket: same situation, DIFFERENT trade. Built by hiding the
        # subject's own vertical so matches() stops enforcing it, then restricting the
        # population to other trades. Those ads never touch a North Star number.
        transfer: list = []
        if subject.account.vertical and llm and llm.enabled:
            hidden = replace(subject, account=replace(subject.account, vertical=None))
            other_trades = [a for a in pop
                            if a.account.vertical and a.account.vertical != subject.account.vertical]
            stats["transfer_pool"] = len(other_trades)
            transfer = northstar.find_exemplars(hidden, other_trades, "opt_in", window_days,
                                                verdicts=verdicts)

        before = dict(stats)
        prev = _prior_tips(prior.get(subject.id)) if sticky else {}
        reroll = _reroll_due(prev, now_et, today) if sticky else True
        out = recommend.suggestions_for(subject, ex_by_metric,
                                        by_account.get(subject.account.id, []),
                                        transfer_exemplars=transfer, llm=llm, stats=stats,
                                        twins=twins,
                                        incumbents={k: (t.get("evidence") or {}) for k, t in prev.items()} or None,
                                        reroll=reroll)
        if not out:
            row["suggestion_note"] = _why_no_tip(before, stats, model_off, llm)
            row["suggestions"] = []
            stats["hold"]["dropped"] += len(prev)
            continue
        if sticky:
            out = _hold_still(out, prev, reroll, today, stats["hold"])
        row["suggestions"] = [tip_record(v) for v in out]
        if config.ENABLE_LIKELY_BECAUSE and llm is not None and getattr(llm, "enabled", False):
            _attribute_creative_tips(row, by_id, platform, cache, llm, stats, likely_budget)
        if config.ENABLE_EXACT_EDITS:
            _exact_edits(row, by_id, llm, stats, exact_budget)
        best = row["suggestions"][0]
        row["suggestion_action"] = best["action"]
        row["suggestion_reason"] = best["reason"]
        row["suggestion_source"] = best["source"]
        row["suggestion_key"] = best["key"]
        row["suggestion_evidence"] = best["evidence"]
        stats["suggested"] += 1
        hist = stats.setdefault("tips_per_ad", {})
        hist[str(len(out))] = hist.get(str(len(out)), 0) + 1
        for v in out:
            stats["by_kind"][v.action.value] = stats["by_kind"].get(v.action.value, 0) + 1
    log.info("postpass D suggest: %s", stats)
    return stats



def _count(stats, key: str) -> None:
    if stats is not None:
        stats[key] = stats.get(key, 0) + 1


_LIKELY_METRIC_WORDS = {"cpm": "CPM (cost per thousand views)", "ctr": "click-through rate",
                        "ctr_all": "click-through rate", "opt_in": "opt-in rate"}


def _side(r: dict) -> dict:
    """One ad's words and description, as the comparison prompt wants them."""
    return {"transcript": r.get("creative_transcript"), "body": r.get("body"), "title": r.get("title"),
            "cta": (r.get("cta_type") or "").replace("_", " ").lower() or None,
            "hook": r.get("creative_hook"), "main_content": r.get("creative_main"),
            "format": r.get("creative_format")}


def likely_key(model: str, winner: dict, subject: dict, metric: str) -> str:
    """The cache key for one winner-and-loser question: the two creatives, the metric,
    the description version and the words. Never the figures - they move every sweep and
    the answer must not. Frames are identified by the creative key, so a cached answer is
    found WITHOUT downloading either video."""
    import hashlib
    sig = "|".join(str(x or "") for x in (
        creative_key(winner), creative_key(subject), metric,
        winner.get("creative_desc_v"), subject.get("creative_desc_v"),
        winner.get("creative_transcript"), subject.get("creative_transcript"),
        winner.get("body"), subject.get("body"), winner.get("title"), subject.get("title"),
        winner.get("cta_type"), subject.get("cta_type")))
    return hashlib.sha256(("likely-v1|" + str(model) + "|" + sig).encode("utf-8", "replace")).hexdigest()


def validate_likely(out: dict, winner: dict):
    """(sentence, evidence, element) from the model's answer, or (None, None, None)."""
    import re
    from app.engine.recommend import _verbatim, LIKELY_ELEMENT_LABELS
    if not isinstance(out, dict):
        return None, None, None
    sentence = " ".join(str(out.get("likely_because") or "").split()).strip().rstrip(".")
    if not sentence:
        return None, None, None
    if not sentence.lower().startswith("likely because"):
        sentence = "Likely because " + sentence[:1].lower() + sentence[1:]
    sentence = sentence[:240].rstrip(",;: ") + "."
    element = str(out.get("element") or "").strip().lower().replace(" ", "_")
    if element not in LIKELY_ELEMENT_LABELS:
        element = None
    evidence = " ".join(str(out.get("evidence") or "").split()).strip()
    if evidence:
        if re.match(r"(?i)^frame\s*\d", evidence):
            evidence = evidence[:200]
        else:
            source = " ".join(str(winner.get(k) or "") for k in
                              ("creative_transcript", "body", "title", "cta_type"))
            q = _verbatim(evidence, source)
            evidence = f"'{q}'" if q else ""
    return sentence, (evidence or None), element


def with_likely(reason: str, sentence: str, evidence) -> str:
    lines = [l for l in (reason or "").split(chr(10))]
    add = [sentence] + ([f"Evidence: {evidence}"] if evidence else [])
    if lines and lines[-1].startswith("Referenced ad"):
        return chr(10).join(lines[:-1] + add + lines[-1:])
    return chr(10).join([l for l in lines if l] + add)


def _attribute_creative_tips(row: dict, by_id: dict, platform, cache, llm, stats: dict,
                             budget: dict) -> None:
    """One "likely because" per creative tip on this ad. Cached answers cost nothing and
    need no frames; new questions are capped per sweep (LIKELY_MAX_PER_RUN) because each
    may need two video downloads. Every skip is counted."""
    from app.llm import attribute_difference
    for rec in row.get("suggestions") or []:
        if rec.get("action") != "creative_approach":
            continue
        ev = dict(rec.get("evidence") or {})
        win = by_id.get(str(ev.get("source_ad_id") or ""))
        if not win:
            _count(stats, "likely_no_winner_row")
            continue
        metric = str(ev.get("metric") or "cpm")
        key = likely_key(getattr(llm, "model", ""), win, row, metric)
        meta = {"subject_ad_id": str(row.get("ad_id")), "ad_name": row.get("ad_name"),
                "exemplar_ad_id": str(win.get("ad_id")), "exemplar_client": win.get("client"),
                "client_key": row.get("client_key"), "client": row.get("client")}
        out = llm.cached(key, meta=meta) if hasattr(llm, "cached") else None
        if out is None:
            if budget["new"] >= config.LIKELY_MAX_PER_RUN:
                _count(stats, "likely_not_reached")
                continue
            fa, fb = _model_frames(platform, cache, win), _model_frames(platform, cache, row)
            if not fa or not fb:
                _count(stats, "likely_no_frames")
                continue
            budget["new"] += 1
            out = attribute_difference(llm, {**_side(win), "frames": fa}, {**_side(row), "frames": fb},
                                       _LIKELY_METRIC_WORDS.get(metric, metric.replace("_", " ")),
                                       cache_key=key, meta=meta)
            if not out:
                _count(stats, "likely_model_failed")
                continue
        sentence, evidence, element = validate_likely(out, win)
        if not sentence:
            _count(stats, "likely_unusable")
            continue
        if out.get("evidence") and not evidence:
            _count(stats, "likely_evidence_dropped")
        ev["likely_because"] = sentence
        ev["likely_element"] = element
        ev["likely_evidence"] = evidence
        rec["evidence"] = ev
        rec["reason"] = with_likely(rec.get("reason") or "", sentence, evidence)
        _count(stats, "likely_attached")


def _exact_edits(row: dict, by_id: dict, llm, stats: dict, budget: dict) -> None:
    from app import exact_edit as xe
    from app.llm import exact_edit as ask_edit
    for rec in row.get("suggestions") or []:
        kind = rec.get("action")
        ev = dict(rec.get("evidence") or {})
        if kind == "copy_variant":
            words = _LIKELY_METRIC_WORDS.get(str(ev.get("metric") or ""), str(ev.get("metric") or "results").replace("_", " "))
            text = xe.same_creative_edit(ev, words)
            if text:
                ev["exact_edit"], ev["exact_edit_v"] = text, xe.EXACT_EDIT_V
                rec["evidence"] = ev
                _count(stats, "exact_attached")
            else:
                _count(stats, "exact_unusable")
            continue
        if kind not in xe.ALLOWED:
            continue
        if llm is None or not getattr(llm, "enabled", False):
            _count(stats, "exact_model_off")
            continue
        win = by_id.get(str(ev.get("source_ad_id") or ""))
        if not win:
            _count(stats, "exact_no_winner_row")
            ev["exact_note"] = "reference ad not in this window's book"
            rec["evidence"] = ev
            continue
        key = xe.edit_key(getattr(llm, "model", ""), kind, row, win, ev)
        meta = {"subject_ad_id": str(row.get("ad_id")), "ad_name": row.get("ad_name"),
                "exemplar_ad_id": str(win.get("ad_id")), "exemplar_client": win.get("client"),
                "client_key": row.get("client_key"), "client": row.get("client")}
        out = llm.cached(key, meta=meta) if hasattr(llm, "cached") else None
        if out is None:
            if budget["new"] >= config.EXACT_EDIT_MAX_PER_RUN:
                _count(stats, "exact_not_reached")
                continue
            budget["new"] += 1
            out = ask_edit(llm, kind, row, win, ev, cache_key=key, meta=meta)
            if not out:
                _count(stats, "exact_model_failed")
                continue
        text, why = xe.validate(out.get("exact_edit"), row, win, ev)
        attempt = 0
        while not text and attempt < config.EXACT_EDIT_RETRIES:
            attempt += 1
            rkey = f"{key}|retry{attempt}"
            again = llm.cached(rkey, meta=meta) if hasattr(llm, "cached") else None
            if again is None:
                if budget["new"] >= config.EXACT_EDIT_MAX_PER_RUN:
                    _count(stats, "exact_not_reached")
                    break
                budget["new"] += 1
                again = ask_edit(llm, kind, row, win, ev, cache_key=rkey, meta=meta, feedback=why)
                if not again:
                    _count(stats, "exact_model_failed")
                    break
            _count(stats, "exact_retried")
            text, why = xe.validate(again.get("exact_edit"), row, win, ev)
        if not text:
            _count(stats, "exact_unusable")
            ev["exact_note"] = why
            rec["evidence"] = ev
            log.info("postpass: exact edit withheld for ad %s (%s): %s", row.get("ad_id"), kind, why)
            continue
        ev["exact_edit"], ev["exact_edit_v"] = text, xe.EXACT_EDIT_V
        ev.pop("exact_note", None)
        rec["evidence"] = ev
        _count(stats, "exact_attached")


# --------------------------------------------------------------------------- #
# E. what each ad's row carries for the board hover
# --------------------------------------------------------------------------- #
def _newest(items: list[dict]) -> Optional[dict]:
    items = [i for i in items if i]
    return max(items, key=lambda i: i.get("at") or "") if items else None


def step_latest(rows: list[dict], prior: dict[str, dict], llm) -> dict:
    """`llm_latest` per ad: the newest answer per category that applies to it.

    Built from what the previous sweep stored (carried forward) and what the LLM layer
    served this run - live or cached - by subject ad, by creative, and by client. The
    board hover renders this and nothing else, so the page makes no per-row query.
    """
    stats = {"rows": 0, "with_answers": 0, "carried": 0}
    prior_latest = {str(old.get("ad_id")): old.get("llm_latest")
                    for old in prior.values() if old.get("llm_latest")}
    served = list(getattr(llm, "served", None) or [])
    by_client: dict[str, list[dict]] = {}
    by_creative: dict[str, list[dict]] = {}
    by_subject: dict[str, list[dict]] = {}
    for s in served:
        job = s.get("job")
        if job == "vertical" and s.get("scope_key"):
            by_client.setdefault(str(s["scope_key"]), []).append(s)
        elif job == "describe" and s.get("scope_key"):
            by_creative.setdefault(str(s["scope_key"]), []).append(s)
        elif s.get("subject_ad_id"):
            by_subject.setdefault(str(s["subject_ad_id"]), []).append(s)

    for r in rows:
        stats["rows"] += 1
        ad_id = str(r.get("ad_id"))
        latest: dict = {}
        old = prior_latest.get(ad_id)
        if isinstance(old, dict):
            latest = json.loads(json.dumps(old))       # a copy, never the prior's object
            stats["carried"] += 1

        # Vertical: the row is the truth for the value; the answer supplies the time.
        if r.get("vertical"):
            v = _newest(by_client.get(str(r.get("client_key")), []))
            latest["vertical"] = {"value": r["vertical"],
                                  "source": r.get("vertical_source") or "keyword",
                                  "at": (v or {}).get("at") or (latest.get("vertical") or {}).get("at")}
        else:
            latest.pop("vertical", None)

        # Description: served this run for the creative, else carried, else the seeded
        # row fields (a creative described in an earlier run, before this column existed).
        d = _newest(by_creative.get(creative_key(r) or "", []))
        if d:
            resp = d.get("response") or {}
            latest["description"] = {"hook": resp.get("hook"), "format": resp.get("format"),
                                     "concept": resp.get("concept"),
                                     "main_content": resp.get("main_content"),
                                     "offer": resp.get("offer") if "offer" in resp else resp.get("on_screen_offer"),
                                     "at": d.get("at"), "shared_key": creative_key(r)}
        elif r.get("creative_concept") and "description" not in latest:
            latest["description"] = {"hook": r.get("creative_hook"), "format": r.get("creative_format"),
                                     "concept": r.get("creative_concept"),
                                     "main_content": r.get("creative_main"),
                                     "offer": r.get("creative_offer"),
                                     "at": None, "shared_key": creative_key(r)}

        # Fit checks: one entry per offer type asked, newest wins over the carried one.
        checks = dict(latest.get("fit_checks") or {})
        transfer = latest.get("transfer")
        for s in sorted(by_subject.get(ad_id, []), key=lambda x: x.get("at") or ""):
            resp = s.get("response") or {}
            if s.get("job") == "fit_check":
                offer = str(s.get("offer") or resp.get("offer") or "?")
                checks[offer] = {"offer": offer, "source": s.get("source"),
                                 "exemplar_client": s.get("exemplar_client"),
                                 "fits": bool(resp.get("fits") is True),
                                 "why": str(resp.get("why") or "")[:160], "at": s.get("at")}
            elif s.get("job") == "transfer_element":
                transfer = {"element": resp.get("element"), "detail": resp.get("detail"),
                            "quote": resp.get("quote"), "apply": resp.get("apply"),
                            "exemplar_client": s.get("exemplar_client"),
                            "exemplar_vertical": s.get("exemplar_vertical"), "at": s.get("at")}
        if checks:
            latest["fit_checks"] = checks
        if transfer:
            latest["transfer"] = transfer

        # The tips are recomputed every sweep; none this sweep means none.
        if r.get("suggestion_action"):
            latest["suggestion"] = {"action": r["suggestion_action"],
                                    "reason": stored_reason(r.get("suggestion_reason")),
                                    "source_ad_id": r.get("suggestion_source")}
            latest["suggestions"] = [{"action": t["action"], "reason": t["reason"],
                                      "source_ad_id": t.get("source")}
                                     for t in (r.get("suggestions") or [])]
        else:
            latest.pop("suggestion", None)
            latest.pop("suggestions", None)

        r["llm_latest"] = latest or None
        if latest:
            stats["with_answers"] += 1
    log.info("postpass E latest: %s", stats)
    return stats


# --------------------------------------------------------------------------- #
def run(rows: list[dict], prior: dict[str, dict], window_days: int,
        platform=None, llm=None, cache=None, heartbeat=None) -> dict:
    """All four steps, in order, each failing alone. Returns the counters."""
    from app.creative import AssetCache, available
    cache = cache or AssetCache()
    out: dict = {}
    ok, why = available()
    out["assets_available"] = ok
    out["assets_note"] = why
    if config.ENABLE_CREATIVE_ASSETS and not ok:
        log.warning("postpass: assets unavailable - %s", why)
    else:
        log.info("postpass: assets %s", why or "ok")
    for name, fn in (
        ("phash", lambda: step_phash(rows, prior, platform, cache, heartbeat)),
        ("vertical", lambda: step_vertical(rows, prior, llm)),
        ("describe", lambda: step_describe(rows, prior, platform, cache, llm, heartbeat)),
        ("suggest", lambda: step_suggest(rows, window_days, llm, heartbeat,
                                         platform=platform, cache=cache, prior=prior)),
        ("latest", lambda: step_latest(rows, prior, llm)),
    ):
        if heartbeat is not None and not heartbeat():
            log.error("postpass: lease lost before step %s - stopping", name)
            out["stopped"] = f"lease lost before {name}"
            break
        try:
            out[name] = fn()
        except Exception:
            log.exception("postpass: step %s failed", name)
            out[name] = {"failed": True}
    if llm is not None:
        out["llm"] = llm.summary()
    out["assets"] = cache.summary()
    out["mirrored"] = mirror_duplicates(rows)
    return out
