"""The LLM layer. Text and vision, cached, capped, and off by default.

Three properties are load-bearing and none of them is optional:

  * **Off by default.** `ENABLE_LLM_ANALYSIS` is an ENABLE_ flag defaulting to False and
    must be set on BOTH Railway services. With it off every metric-based verdict still
    works and the text-dependent ones are omitted AND COUNTED, never silently absent.
  * **Cached on the exact input.** 1,127 serving ads swept hourly is ~810,000 calls a
    month uncached, against roughly 900 distinct creatives classified once. That is a
    300x difference and it is the whole cost model.
  * **Capped per run.** A cap that trips means the cache has stopped working. It is a
    smoke alarm, not a budget.

The keyword classifiers in `engine/classify.py` run FIRST and this only sees what they
could not place, so the common case never costs anything.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import logging
import re
from typing import Any, Optional, Sequence

import requests

from app import config

log = logging.getLogger("llm")

SKIP_REASONS = ("disabled", "no_key", "capped", "capped_usd", "breaker", "quota",
                "no_input", "error", "cached", "cached_db")
# Conservative pre-call estimate: a 1080px frame is several 258-token tiles.
_EST_TOKENS_PER_IMAGE = 1_500
_EST_CHARS_PER_TOKEN = 4
# Gemini bills audio at about 32 tokens a second; a 32 kbps stream is 4,096 bytes a second.
_AUDIO_BYTES_PER_TOKEN = 128


class LLMUnavailable(RuntimeError):
    """The layer cannot run. Callers degrade; nothing converts this into an answer."""


class DbStore:

    def get(self, input_hash: str) -> Optional[dict]:
        from app import snapshots
        return snapshots.llm_cached(input_hash)

    def put(self, row: dict) -> bool:
        from app import snapshots
        return snapshots.insert_llm_response(row)


class LLM:
    """One sweep's worth of LLM access, with its own cache and budget."""

    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None,
                 max_calls: Optional[int] = None, session=None,
                 day_spent_usd: Optional[float] = 0.0, store=None,
                 run_id: Optional[str] = None, window_days: Optional[int] = None):
        """`day_spent_usd` is what earlier runs in the rolling 24 hours already spent.
        None means the caller could not read it - the layer then refuses every call,
        loudly, rather than spend against a total it cannot see."""
        self.key = api_key if api_key is not None else config.LLM_API_KEY
        self.model = model or config.LLM_MODEL
        self.max_calls = config.LLM_MAX_CALLS_PER_RUN if max_calls is None else max_calls
        self._s = session or requests.Session()
        self._cache: dict[str, Any] = {}
        self.calls = 0
        self.stats = {k: 0 for k in SKIP_REASONS}
        self.stats["ok"] = 0
        self.day_spent_usd = day_spent_usd
        self.usd = 0.0
        self.tokens_in = 0
        self.tokens_out = 0
        self._consecutive_errors = 0
        self._warned: set[str] = set()
        self.store = store
        self.run_id = run_id
        self.window_days = window_days
        self.stats["not_remembered"] = 0
        self._cache_at: dict[str, Optional[str]] = {}
        #: Every answer handed out this run - live or cached - with its attribution.
        #: The post-pass builds each ad's `llm_latest` from this.
        self.served: list[dict] = []

    # ---- spend ----------------------------------------------------------- #
    def _cost(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * config.LLM_PRICE_IN_PER_M
                + tokens_out * config.LLM_PRICE_OUT_PER_M) / 1_000_000

    def _refuse(self, reason: str, message: str) -> None:
        self.stats[reason] += 1
        if reason not in self._warned:          # once per run, not once per ad
            self._warned.add(reason)
            log.warning("llm: %s", message)

    def _over_budget(self, est_usd: float) -> Optional[str]:
        """Why this call must not be made, or None."""
        if self.day_spent_usd is None:
            return ("the rolling 24-hour spend could not be read, so no call is made "
                    "- a spend total we cannot see is not one we can stay under")
        if self.usd + est_usd > config.LLM_MAX_USD_PER_RUN:
            return (f"per-run ceiling ${config.LLM_MAX_USD_PER_RUN:.2f} reached after "
                    f"${self.usd:.4f} on {self.calls} calls - stopping for this run")
        if self.day_spent_usd + self.usd + est_usd > config.LLM_MAX_USD_PER_DAY:
            return (f"daily ceiling ${config.LLM_MAX_USD_PER_DAY:.2f} reached "
                    f"(${self.day_spent_usd:.4f} earlier today + ${self.usd:.4f} this run) "
                    "- stopping until older runs age out of the 24-hour window")
        return None

    # ---- availability ----------------------------------------------------- #
    @property
    def enabled(self) -> bool:
        return bool(config.ENABLE_LLM_ANALYSIS and self.key)

    def why_disabled(self) -> Optional[str]:
        if not config.ENABLE_LLM_ANALYSIS:
            return "ENABLE_LLM_ANALYSIS is off"
        if not self.key:
            return "no LLM_API_KEY set"
        return None

    def _key_for(self, prompt: str, images: Sequence[bytes],
                 audio: Optional[bytes] = None) -> str:
        """Cache key = hash of the EXACT input, prompt, pixels and sound together.

        Not the ad id and not the creative id: the same creative re-classified under a
        changed prompt must miss, and the same copy under an unchanged prompt must hit
        however many ads carry it.
        """
        h = hashlib.sha256()
        h.update(self.model.encode())
        h.update(prompt.encode("utf-8", "replace"))
        for img in images:
            h.update(hashlib.sha256(img).digest())
        if audio:
            h.update(b"|audio=" + hashlib.sha256(audio).digest())
        # A different model is a different question: its answers are not interchangeable.
        h.update(("|model=" + str(self.model)).encode("utf-8"))
        return h.hexdigest()

    def cached(self, cache_key: str, meta: Optional[dict] = None) -> Optional[dict]:
        """An answer already given under an explicit key, or None - WITHOUT asking.

        For questions whose inputs are expensive to assemble (two videos' frames): the
        caller checks here first and only fetches the frames on a miss.
        """
        if cache_key in self._cache:
            self.stats["cached"] += 1
            self._serve(meta, cache_key, self._cache[cache_key], cached=True, at=self._cache_at.get(cache_key))
            return self._cache[cache_key]
        if self.store is not None:
            hit = self.store.get(cache_key)
            if hit and isinstance(hit.get("response"), dict):
                self.stats["cached_db"] += 1
                self._cache[cache_key] = hit["response"]
                self._cache_at[cache_key] = hit.get("created_at")
                self._serve(meta, cache_key, hit["response"], cached=True, at=hit.get("created_at"))
                return hit["response"]
        return None

    def ask(self, prompt: str, images: Sequence[bytes] = (),
            schema_hint: str = "", meta: Optional[dict] = None,
            audio: Optional[bytes] = None, cache_key: Optional[str] = None) -> Optional[dict]:
        """One structured question. Returns a dict, or None with a counted reason."""
        if not self.enabled:
            self.stats["disabled" if not config.ENABLE_LLM_ANALYSIS else "no_key"] += 1
            return None
        if not prompt.strip() and not images:
            self.stats["no_input"] += 1
            return None

        ck = cache_key or self._key_for(prompt, images, audio)
        if ck in self._cache:
            self.stats["cached"] += 1
            self._serve(meta, ck, self._cache[ck], cached=True, at=self._cache_at.get(ck))
            return self._cache[ck]
        if self.store is not None:
            hit = self.store.get(ck)
            if hit and isinstance(hit.get("response"), dict):
                # Asked in an earlier run. Same question, same answer, no call.
                self.stats["cached_db"] += 1
                self._cache[ck] = hit["response"]
                self._cache_at[ck] = hit.get("created_at")
                self._serve(meta, ck, hit["response"], cached=True, at=hit.get("created_at"))
                return hit["response"]
        if self.calls >= self.max_calls:
            # Not a budget - a smoke alarm. Steady state is a few hundred NEW creatives
            # a month, so hitting a per-run cap means the cache is not working.
            self.stats["capped"] += 1
            log.warning("llm: per-run cap of %d reached - the cache is not working, "
                        "or something is classifying per ad instead of per creative",
                        self.max_calls)
            return None
        if self._consecutive_errors >= config.LLM_MAX_CONSECUTIVE_ERRORS:
            self._refuse("breaker", f"{self._consecutive_errors} consecutive failures - "
                         "not paying for more of the same this run")
            return None
        est_in = len(prompt) // _EST_CHARS_PER_TOKEN + _EST_TOKENS_PER_IMAGE * len(images)
        if audio:
            est_in += len(audio) // _AUDIO_BYTES_PER_TOKEN
        est_usd = self._cost(est_in, 1024)
        why = self._over_budget(est_usd)
        if why:
            self._refuse("capped_usd", why)
            return None

        parts: list[dict] = [{"text": prompt + ("\n\n" + schema_hint if schema_hint else "")}]
        for img in images:
            parts.append({"inline_data": {"mime_type": "image/jpeg",
                                          "data": base64.b64encode(img).decode()}})
        if audio:
            parts.append({"inline_data": {"mime_type": "audio/aac",
                                          "data": base64.b64encode(audio).decode()}})
        body = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0, "maxOutputTokens": 1024,
                                 "responseMimeType": "application/json",
                                 "thinkingConfig": {"thinkingBudget": 0}},
        }
        url = f"{config.LLM_ENDPOINT}/{self.model}:generateContent"
        try:
            r = self._s.post(url, params={"key": self.key}, json=body,
                             timeout=config.LLM_TIMEOUT)
            self.calls += 1
            if r.status_code == 429:
                return self._quota_hit(r)
            if not r.ok:
                self._fail("HTTP %s - %s" % (r.status_code, r.text[:200]))
                return None
            payload = r.json()
        except Exception as exc:
            self.calls += 1
            self._fail("call failed (%s)" % exc)
            return None
        tin, tout, cost = self._account(payload, est_in)

        out = _first_json(payload)
        if out is None:
            self._fail("unparseable response %s" % json.dumps(payload)[:200])
            return None
        self._consecutive_errors = 0
        self.stats["ok"] += 1
        at = datetime.now(timezone.utc).isoformat()
        self._cache[ck] = out
        self._cache_at[ck] = at
        self._remember(ck, meta, out, tin, tout, cost)
        self._serve(meta, ck, out, cached=False, at=at)
        return out

    # ---- memory ---------------------------------------------------------- #
    def _remember(self, ck: str, meta: Optional[dict], out: dict,
                  tin: int, tout: int, cost: float) -> None:
        """Write the answer to the persistent store. A failed write is counted, and the
        answer is still used this run - it will simply be asked again next time."""
        if self.store is None:
            return
        m = meta or {}
        row = {
            "input_hash": ck, "job": m.get("job"), "scope": m.get("scope"),
            "scope_key": m.get("scope_key"), "subject_ad_id": m.get("subject_ad_id"),
            "exemplar_ad_id": m.get("exemplar_ad_id"), "client_key": m.get("client_key"),
            "client": m.get("client"), "ad_name": m.get("ad_name"),
            "run_id": self.run_id, "window_days": self.window_days,
            "inputs": (str(m.get("inputs") or ""))[:400],
            "response": out, "model": self.model,
            "tokens_in": tin, "tokens_out": tout, "usd": round(cost, 6),
        }
        try:
            ok = self.store.put(row)
        except Exception as exc:
            log.warning("llm: could not store an answer (%s)", exc)
            ok = False
        if not ok:
            self.stats["not_remembered"] += 1

    def _serve(self, meta: Optional[dict], ck: str, out: dict, cached: bool,
               at: Optional[str]) -> None:
        self.served.append({**(meta or {}), "input_hash": ck, "response": out,
                            "cached": cached, "at": at})

    def _quota_hit(self, r) -> None:
        """A 429 from Google. Name the quota, and stop the run if it is a daily one."""
        quota_id, value = "", ""
        try:
            for d in (r.json().get("error") or {}).get("details") or []:
                for v in d.get("violations") or []:
                    quota_id = str(v.get("quotaId") or "")
                    value = str(v.get("quotaValue") or "")
        except Exception:
            pass
        daily = "PerDay" in quota_id
        self.stats["quota"] += 1
        self.stats["error"] += 1
        self._consecutive_errors = (config.LLM_MAX_CONSECUTIVE_ERRORS if daily
                                    else self._consecutive_errors + 1)
        if "quota" not in self._warned:
            self._warned.add("quota")
            tier = " - this is a FREE-TIER key; enable billing on its Google project" \
                if "FreeTier" in quota_id else ""
            log.error("llm: HTTP 429 quota %s (limit %s)%s%s", quota_id or "unknown",
                      value or "?", " - daily, stopping LLM calls for this run" if daily else "",
                      tier)
        return None

    def _fail(self, message: str) -> None:
        self.stats["error"] += 1
        self._consecutive_errors += 1
        log.warning("llm: %s", message)

    def _account(self, payload: dict, est_in: int) -> tuple[int, int, float]:
        u = payload.get("usageMetadata") or {}
        tin = int(u.get("promptTokenCount") or est_in)
        tout = int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0)
        if not u:
            tout = 1024
        cost = self._cost(tin, tout)
        self.tokens_in += tin
        self.tokens_out += tout
        self.usd += cost
        return tin, tout, cost

    def summary(self) -> dict:
        return {"calls": self.calls, **self.stats, "cache_entries": len(self._cache),
                "usd": round(self.usd, 4), "tokens_in": self.tokens_in,
                "quota_hit": bool(self.stats.get("quota")),
                "tokens_out": self.tokens_out,
                "day_usd_before": (None if self.day_spent_usd is None
                                   else round(self.day_spent_usd, 4))}


def _first_json(payload: dict) -> Optional[dict]:
    """Pull the JSON object out of a Gemini response, tolerantly.

    Walks every part: a thinking model may return a thought part (`thought: true`) or a
    truncated part before the answer, and a fenced block is unwrapped. The first part
    that parses to JSON wins; none parsing is None, never a guess.
    """
    try:
        parts = payload["candidates"][0]["content"]["parts"]
    except Exception:
        return None
    for part in parts:
        if not isinstance(part, dict) or part.get("thought") or "text" not in part:
            continue
        text = (part.get("text") or "").strip()
        if text.startswith("```"):
            text = re.sub(r"^```[a-z]*\n?|\n?```$", "", text).strip()
        try:
            val = json.loads(text)
        except Exception:
            continue
        return val if isinstance(val, dict) else {"value": val}
    return None


# --------------------------------------------------------------------------- #
# The jobs. Each is a prompt plus a strict shape, nothing more.
# --------------------------------------------------------------------------- #
_ALLOWED_VERTICALS = ("hvac", "roofing", "flooring", "plumbing", "electrical",
                      "windows", "solar", "pest", "landscaping", "remodeling", "other")


def _meta(job: str, scope: str, inputs: str, extra: Optional[dict]) -> dict:
    m = {"job": job, "scope": scope, "inputs": inputs}
    m.update(extra or {})
    return m


def classify_vertical(llm: LLM, client_name: str,
                      copy_samples: Sequence[str], meta: Optional[dict] = None) -> Optional[str]:
    """Which trade this client is in, when the keyword pass could not tell.

    Constrained to a closed list and required to answer "other" rather than invent a
    category - an open-ended answer would create a vertical with one member, which is
    a bucket of one and worse than no vertical at all.
    """
    samples = [c for c in copy_samples if c][:5]
    if not client_name and not samples:
        return None
    prompt = (
        "Classify the home-services trade of this advertiser from its account name and "
        "real ad copy. Answer with exactly one value from this list and nothing else:\n"
        f"{', '.join(_ALLOWED_VERTICALS)}\n\n"
        "Use 'other' if it is not clearly one of them. Do not invent a category.\n\n"
        f"Account name: {client_name}\n\n"
        + "\n---\n".join(f"Ad copy: {c[:600]}" for c in samples)
    )
    out = llm.ask(prompt, schema_hint='Reply as {"vertical": "<value>"}',
                  meta=_meta("vertical", "client", f"{client_name}; {len(samples)} copies", meta))
    if not out:
        return None
    v = str(out.get("vertical") or "").strip().lower()
    if v not in _ALLOWED_VERTICALS:
        log.info("llm: vertical %r not in the allowed list - discarding", v)
        return None
    return None if v == "other" else v


def describe_creative(llm: LLM, frames: Sequence[bytes],
                      ad_name: str = "", copy_text: str = "",
                      meta: Optional[dict] = None, audio: Optional[bytes] = None) -> Optional[dict]:
    """What the creative shows AND says - hook, main content, offer, format, concept."""
    if not frames:
        return None
    n = len(frames)
    if n > 1:
        head = (f"These are {n} frames sampled in order from the start to the end of one "
                "video advertisement for a home-services business")
    else:
        head = "This is the single frame of one image advertisement for a home-services business"
    if audio:
        head += ", followed by its soundtrack. Treat the pictures and the sound as ONE creative"
    prompt = (
        head + ". Describe what it shows and what it says, together.\n\n"
        "Answer strictly as JSON with these keys:\n"
        '  hook         - what the first two to three seconds show and say that would stop a '
        'scroll; one sentence\n'
        '  main_content - what the body of the ad shows and says after the hook - the '
        'demonstration, claim, story or proof; one or two sentences\n'
        '  offer        - any offer, price, discount, financing, rebate or guarantee the '
        'creative presents, written on screen or spoken aloud, quoted verbatim; null if none\n'
        '  format       - one of: talking_head, b_roll, before_after, text_card, '
        'product_shot, testimonial, animation, other\n'
        '  concept      - three to six words naming the idea, for grouping\n'
        '  transcript   - the spoken words, verbatim and in order; null when there is no '
        'speech (music only) or no soundtrack was provided\n'
        f"\nAd name (may encode the format): {ad_name[:120]}\n"
        f"Ad copy alongside it: {(copy_text or '')[:500]}"
    )
    kw = {"audio": audio} if audio else {}
    return llm.ask(prompt, images=frames,
                   meta=_meta("describe", "creative",
                              f"{n} frames{' + audio' if audio else ''}; {ad_name[:60]}", meta),
                   **kw)


LIKELY_ELEMENTS = ("hook", "main_content", "format", "offer", "copy", "headline", "button")


def _side_text(side: dict) -> str:
    """One ad's words for the comparison prompt: spoken, copy, headline, button."""
    parts = []
    for label, key in (("spoken", "transcript"), ("copy", "body"), ("headline", "title"), ("button", "cta")):
        v = str(side.get(key) or "").strip()
        parts.append(f"{label}: {v[:700] if v else '(none)'}")
    return " | ".join(parts)


def attribute_difference(llm: LLM, winner: dict, subject: dict, metric_words: str,
                         cache_key: str, meta: Optional[dict] = None) -> Optional[dict]:
    """Both creatives' frames, then each one's spoken words, copy, headline and button.
    The figures are deliberately NOT in the prompt: they change every sweep, and the
    answer is cached on the pair (`cache_key`) so it survives from sweep to sweep. The
    output is a hypothesis and is worded as one; the caller checks any quote is verbatim.
    """
    fa, fb = list(winner.get("frames") or []), list(subject.get("frames") or [])
    if not fa or not fb:
        return None
    prompt = (
        "Two advertisements for the same trade, shown to the same kind of audience "
        f"(homeowners). Ad A is winning on {metric_words}; Ad B is not. The first {len(fa)} "
        f"frames are Ad A in order, the next {len(fb)} frames are Ad B in order. Below are "
        "each ad's spoken words, ad copy, headline and button.\n\n"
        "Name the ONE element of Ad A most likely responsible for its lead on "
        f"{metric_words}, chosen from: hook, main_content, format, offer, copy, headline, "
        "button. Then explain in one sentence that starts with the words 'Likely because'. "
        "Then give the evidence: the exact words from Ad A that show it - spoken or written, "
        "verbatim, at most 160 characters - or, if it is visual, a plain description of the "
        "frame that shows it, starting 'Frame N:'. This is a hypothesis drawn from two ads, "
        "never a certainty, so do not overstate it, and say nothing about the figures.\n\n"
        f"Ad A (winning) - {_side_text(winner)}\n\n"
        f"Ad B - {_side_text(subject)}"
    )
    return llm.ask(
        prompt, images=fa + fb,
        schema_hint='Reply as {"element": "<hook|main_content|format|offer|copy|headline|button>", '
                    '"likely_because": "<one sentence starting Likely because>", '
                    '"evidence": "<verbatim words from Ad A, or Frame N: description>"}',
        cache_key=cache_key,
        meta=_meta("likely_because", "pair", f"{metric_words}: {len(fa)}+{len(fb)} frames", meta))


def exact_edit(llm: LLM, kind: str, subject: dict, ref: dict, ev: dict,
               cache_key: str, meta: Optional[dict] = None, feedback: Optional[str] = None) -> Optional[dict]:
    from app import exact_edit as xe
    return llm.ask(
        xe.prompt_for(kind, subject, ref, ev, feedback=feedback),
        schema_hint='Reply as {"exact_edit": "<one paragraph, 30 to 70 words>"}',
        cache_key=cache_key,
        meta=_meta("exact_edit", "pair", kind, meta))


def concept_fits_client(llm: LLM, concept: str, client_name: str,
                        client_vertical: str, client_copy: Sequence[str],
                        meta: Optional[dict] = None) -> bool:
    """Guardrail: would this concept be nonsense for this client?

    Defaults to **withholding on doubt**, and treats every failure - the flag off, a
    timeout, an unparseable answer - as "do not show it". A wrong TRY_CONCEPT put in
    front of an ads manager is the cheapest possible way to lose their trust in the
    whole board, and the asymmetry is not close: a withheld good suggestion costs one
    missed idea, a shown bad one costs the tool.
    """
    if not concept or not client_name:
        return False
    prompt = (
        "A marketing agency is considering suggesting an ad concept to a client. "
        "Decide only whether the concept would be PLAUSIBLE for that client's "
        "business. Be conservative: answer false if the business may not offer this, "
        "may be commercial-only, or if you are unsure.\n\n"
        f"Concept: {concept[:300]}\n"
        f"Client: {client_name} (trade: {client_vertical or 'unknown'})\n"
        "What this client actually advertises:\n"
        + "\n".join(f"- {c[:300]}" for c in list(client_copy)[:4])
    )
    out = llm.ask(prompt, schema_hint='Reply as {"fits": true|false, "why": "<8 words>"}',
                  meta=_meta("fit_check", "ad", f"{concept[:120]} for {client_name}", meta))
    if not out:
        return False
    return bool(out.get("fits") is True)


def transferable_element(llm: LLM, winner_copy: str, winner_vertical: str,
                         subject_copy: str, subject_vertical: str,
                         meta: Optional[dict] = None) -> Optional[dict]:
    """What a different trade's winning ad does that this one could borrow."""
    if not winner_copy or not subject_copy:
        return None
    prompt = (
        "Two ads target the same audience (homeowners) in DIFFERENT trades. The first "
        "is performing well; the second is not. Each ad is its copy, headline and button, "
        "and, for a video, the words spoken in it. Name ONE structural element of the "
        "first that the second could adopt. Quote the exact words in the first ad that "
        "show that element - copied verbatim, at most 160 characters, nothing added - "
        "and say in one sentence what the second ad should change to adopt it. Never "
        "suggest reusing the creative itself or anything specific to the first trade.\n\n"
        f"Winning ad ({winner_vertical}): {winner_copy[:1400]}\n\n"
        f"Struggling ad ({subject_vertical}): {subject_copy[:1400]}"
    )
    return llm.ask(
        prompt,
        schema_hint='Reply as {"element": "<offer_structure|cta|video_format|'
                    'urgency|proof|pricing>", "quote": "<verbatim words from the winning '
                    'ad, at most 160 characters>", "apply": "<one sentence: what to change '
                    'in the struggling ad>"}',
        meta=_meta("transfer_element", "ad",
                   f"{winner_vertical or 'other'} -> {subject_vertical or 'unknown'}", meta))
