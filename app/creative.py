"""Getting the actual creative - full-resolution images, video files, and frames.

`creative.thumbnail_url` caps at 64x64 and ignores every sizing parameter, which is
useless for vision and marginal for hashing. It is not, however, a ceiling on the asset.
Two routes reach the real thing with the read-only ads token we already hold:

Everything here is cached per creative and never per sweep. Re-fetching 871 assets every
hour would be 21,000 downloads a day to learn nothing new; the asset behind an image_hash
does not change, because a changed asset gets a new hash.

Pillow and imageio-ffmpeg are optional at import time. Without them the module reports
itself unavailable and the caller skips asset work with a counter, rather than the whole
sweep failing on a missing wheel.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import subprocess
import tempfile
from typing import Iterable, Optional, Sequence

import requests

from app import config

log = logging.getLogger("creative")

try:                                                    # pragma: no cover - env dependent
    from PIL import Image
    _PIL = True
except Exception:                                       # pragma: no cover
    Image = None                                        # type: ignore
    _PIL = False

try:                                                    # pragma: no cover
    import imageio_ffmpeg
    _FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
    _FFMPEG_SOURCE = "imageio-ffmpeg"
except Exception as _exc:                       # pragma: no cover - depends on the host
    _FFMPEG = None
    _FFMPEG_SOURCE = f"imageio-ffmpeg: {_exc}"


def _find_ffmpeg() -> tuple[Optional[str], str]:
    """The ffmpeg binary and where it came from, or None and why not."""
    import shutil
    env = os.getenv("FFMPEG_BINARY", "").strip()
    if env and os.path.exists(env):
        return env, "FFMPEG_BINARY"
    if _FFMPEG:
        return _FFMPEG, _FFMPEG_SOURCE
    found = shutil.which("ffmpeg")
    if found:
        return found, "PATH"
    return None, f"no ffmpeg - FFMPEG_BINARY unset, none on PATH, {_FFMPEG_SOURCE}"


_FFMPEG, _FFMPEG_SOURCE = _find_ffmpeg()
_warned_no_ffmpeg = False

_TIMEOUT = 45
_MAX_BYTES = 25 * 1024 * 1024      # a 25MB ad video is already pathological


def available() -> tuple[bool, str]:
    """Whether asset work can run at all, and why not when it cannot."""
    if not _PIL:
        return False, "Pillow is not installed - no image decoding, no perceptual hash"
    if not _FFMPEG:
        return False, f"video frames cannot be extracted ({_FFMPEG_SOURCE})"
    return True, f"ffmpeg via {_FFMPEG_SOURCE}"


# --------------------------------------------------------------------------- #
# Perceptual hashing
# --------------------------------------------------------------------------- #
def dhash(data: bytes, size: int = 8) -> Optional[str]:
    """Difference hash of an image, as hex.

    Compares each pixel to its right-hand neighbour on a downscaled grayscale grid, so
    the hash tracks structure rather than exact bytes. Two uploads of the same asset
    into different accounts get different `image_hash` values from Meta and different
    `video_id`s entirely - this is what actually matches them.

    Run it on the FULL-RESOLUTION asset. On a 64x64 thumbnail the grid is most of the
    image and unrelated creatives start colliding.
    """
    if not _PIL:
        return None
    try:
        img = Image.open(io.BytesIO(data)).convert("L").resize(
            (size + 1, size), Image.Resampling.LANCZOS)
    except Exception as exc:
        log.info("creative: undecodable image (%s)", exc)
        return None
    # getdata() is deprecated from Pillow 14. tobytes() is stable across both and,
    # on an "L" image, gives one byte per pixel in the same order.
    px = list(img.tobytes())
    bits = []
    for row in range(size):
        base = row * (size + 1)
        for col in range(size):
            bits.append(px[base + col] > px[base + col + 1])
    return f"{int(''.join('1' if b else '0' for b in bits), 2):0{size * size // 4}x}"


def hamming(a: Optional[str], b: Optional[str]) -> Optional[int]:
    """Bit distance between two hex hashes, or None if either is missing."""
    if not a or not b or len(a) != len(b):
        return None
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def same_asset(a: Optional[str], b: Optional[str],
               threshold: Optional[int] = None) -> bool:
    """Are these two perceptual hashes the same creative?"""
    d = hamming(a, b)
    if d is None:
        return False
    return d <= (config.PHASH_MATCH_DISTANCE if threshold is None else threshold)


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
def _get_bytes(url: str) -> Optional[bytes]:
    try:
        r = requests.get(url, timeout=_TIMEOUT, stream=True)
        if not r.ok:
            log.info("creative: fetch %s -> HTTP %s", url[:80], r.status_code)
            return None
        return r.raw.read(_MAX_BYTES, decode_content=True)
    except Exception as exc:
        log.info("creative: fetch failed (%s)", exc)
        return None


def image_urls(platform, account_id: str, hashes: Sequence[str]) -> dict[str, dict]:
    """Full-resolution image URLs for a batch of image_hashes.

    One call per batch, not per ad - the whole point of the `hashes` parameter. Returns
    {hash: {url, width, height}} and simply omits anything Meta did not return, which
    the caller counts.
    """
    if not hashes:
        return {}
    rows, err = platform._get(
        f"act_{account_id}/adimages",
        hashes=json.dumps(list(dict.fromkeys(hashes))),
        fields="hash,url,permalink_url,width,height,original_width,original_height")
    if err:
        log.info("creative: adimages failed for account %s: %s", account_id, err)
        return {}
    out = {}
    for r in rows:
        h = r.get("hash")
        if h and r.get("url"):
            out[h] = {"url": r["url"],
                      "width": r.get("original_width") or r.get("width"),
                      "height": r.get("original_height") or r.get("height")}
    missing = len(set(hashes)) - len(out)
    if missing:
        log.info("creative: %d of %d image hashes returned no URL for account %s",
                 missing, len(set(hashes)), account_id)
    return out


def ig_media(platform, instagram_media_id: str) -> Optional[dict]:
    """The asset behind an Instagram media id: {"kind": "video"|"image", "url"}."""
    if not instagram_media_id:
        return None
    row, err = platform._get_object(instagram_media_id,
                                    fields="id,media_type,media_url,permalink")
    if err or not row:
        log.info("creative: instagram media %s unreachable (%s)", instagram_media_id, err)
        return None
    kind = (row.get("media_type") or "").upper()
    url = row.get("media_url")
    if not url:
        log.info("creative: instagram media %s has no media_url (%s)", instagram_media_id, kind)
        return None
    if kind in ("VIDEO", "REELS", ""):
        return {"kind": "video", "url": url}
    if kind == "IMAGE":
        return {"kind": "image", "url": url}
    log.info("creative: instagram media %s is %s - not handled", instagram_media_id, kind)
    return None


def video_url(platform, instagram_media_id: str) -> Optional[str]:
    """The MP4 behind an ad, via the Instagram media object.

    NOT `GET /{video_id}` - that returns "#10 Application does not have permission",
    and so does its /thumbnails edge. The Instagram id is on the creative and this
    route works with the ads token.
    """
    if not instagram_media_id:
        return None
    row, err = platform._get_object(instagram_media_id,
                                    fields="id,media_type,media_url,permalink")
    if err or not row:
        log.info("creative: instagram media %s unreachable (%s)",
                 instagram_media_id, err)
        return None
    if (row.get("media_type") or "").upper() not in ("VIDEO", "REELS", ""):
        return None
    return row.get("media_url")


# --------------------------------------------------------------------------- #
# Frames
# --------------------------------------------------------------------------- #
def video_frames(mp4: bytes,
                 points: Optional[Sequence[float]] = None) -> list[bytes]:
    """Sample JPEG frames from a video at fractional positions through it.

    Three frames rather than the whole file: Gemini bills video roughly per second, so
    a 30-second ad costs about twice what three stills cost, and the cost of three
    stills does not move with ad length.

    The points deliberately do not start at 0.0. The hook is what plays in the first
    one to three seconds, and frame zero is routinely a black frame or a title card -
    sampling it would send a vision model a picture of nothing and call it the hook.
    """
    points = points or config.VIDEO_FRAME_POINTS
    if not mp4:
        return []
    if not _FFMPEG:
        global _warned_no_ffmpeg
        if not _warned_no_ffmpeg:
            _warned_no_ffmpeg = True
            log.warning("creative: no ffmpeg - video frames cannot be extracted (%s)", _FFMPEG_SOURCE)
        return []
    out: list[bytes] = []
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "in.mp4")
        with open(src, "wb") as fh:
            fh.write(mp4)
        duration = _duration(src)
        if not duration:
            return []
        for frac in points:
            at = max(0.0, min(duration - 0.05, duration * float(frac)))
            dst = os.path.join(tmp, f"f{frac}.jpg")
            try:
                subprocess.run(
                    [_FFMPEG, "-nostdin", "-loglevel", "error", "-ss", f"{at:.2f}",
                     "-i", src, "-frames:v", "1", "-q:v", "3", "-y", dst],
                    check=True, timeout=60, capture_output=True,
                    encoding="utf-8", errors="replace")
            except Exception as exc:
                log.info("creative: frame at %.0f%% failed (%s)", frac * 100, exc)
                continue
            if os.path.exists(dst):
                with open(dst, "rb") as fh:
                    out.append(fh.read())
    if len(out) < len(points):
        log.info("creative: extracted %d of %d requested frames", len(out), len(points))
    return out


def _duration(path: str) -> Optional[float]:
    """Video length in seconds, via ffmpeg's own probe output."""
    try:
        r = subprocess.run([_FFMPEG, "-nostdin", "-i", path],
                           capture_output=True, timeout=30,
                           encoding="utf-8", errors="replace")
    except Exception as exc:
        log.info("creative: probe failed (%s)", exc)
        return None
    text = (r.stderr or "") + (r.stdout or "")
    for line in text.splitlines():
        if "Duration:" not in line:
            continue
        try:
            stamp = line.split("Duration:")[1].split(",")[0].strip()
            h, m, sec = stamp.split(":")
            return int(h) * 3600 + int(m) * 60 + float(sec)
        except Exception:
            return None
    return None


def model_frame(data: Optional[bytes], px: Optional[int] = None) -> Optional[bytes]:
    """The frame as the MODEL sees it: downscaled to `px` on the long side, JPEG.

    Only the copy that travels to the model shrinks; the fingerprint keeps reading the
    full-resolution frame, so every stored hash stays comparable. Eight frames at 768px
    cost about what three full-size ones did. Without Pillow the frame goes as it is.
    """
    if not data or not _PIL:
        return data
    px = px or config.MODEL_FRAME_PX
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        if max(im.size) <= px:
            return data
        im = im.convert("RGB")
        im.thumbnail((px, px))
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=82, optimize=True)
        return out.getvalue()
    except Exception as exc:
        log.info("creative: downscale failed (%s) - full frame sent", exc)
        return data


def audio_track(mp4: Optional[bytes]) -> Optional[bytes]:
    """The soundtrack as a small mono AAC stream (16 kHz, 32 kbps - about 4 KB a second)."""
    if not mp4:
        return None
    if not _FFMPEG:
        return None                      # video_frames has already said so, once
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "in.mp4")
        dst = os.path.join(tmp, "audio.aac")
        with open(src, "wb") as fh:
            fh.write(mp4)
        try:
            r = subprocess.run(
                [_FFMPEG, "-nostdin", "-loglevel", "error", "-i", src, "-vn", "-ac", "1",
                 "-ar", "16000", "-c:a", "aac", "-b:a", "32k", "-f", "adts", "-y", dst],
                timeout=120, capture_output=True, encoding="utf-8", errors="replace")
        except Exception as exc:
            log.info("creative: audio extraction failed (%s)", exc)
            return None
        if r.returncode != 0 or not os.path.exists(dst):
            # "does not contain any stream" is a video with no soundtrack at all.
            log.info("creative: no audio track (%s)",
                     (r.stderr or "").strip().splitlines()[-1][:120] if (r.stderr or "").strip() else "ffmpeg failed")
            return None
        with open(dst, "rb") as fh:
            data = fh.read()
    if len(data) < 1024:
        log.info("creative: audio track is empty (%d bytes)", len(data))
        return None
    return data


# --------------------------------------------------------------------------- #
# The cache
# --------------------------------------------------------------------------- #
class AssetCache:
    """Per-creative asset state, keyed on Meta's own content ids.

    In-process and deliberately simple. It is a cost control, not a system of record;
    losing it on restart costs one slower sweep.
    """

    def __init__(self, max_entries: int = 5000):
        self._h: dict[str, Optional[str]] = {}
        self._h2: dict[str, Optional[str]] = {}
        #: model-sized frames per media id - never the full-resolution ones, which at eight
        #: a video would hold several hundred megabytes for one sweep
        self._frames: dict[str, list[bytes]] = {}
        self._audio: dict[str, Optional[bytes]] = {}
        self._fetched: set[str] = set()
        self._max = max_entries
        self.stats = {"hits": 0, "misses": 0, "fetched": 0, "failed": 0, "skipped": 0}

    def phash_for_image(self, platform, account_id: str, image_hash: str) -> Optional[str]:
        if not image_hash:
            return None
        if image_hash in self._h:
            self.stats["hits"] += 1
            return self._h[image_hash]
        self.stats["misses"] += 1
        urls = image_urls(platform, account_id, [image_hash])
        info = urls.get(image_hash)
        if not info:
            self.stats["failed"] += 1
            self._store(image_hash, None)
            return None
        data = _get_bytes(info["url"])
        if not data:
            self.stats["failed"] += 1
            self._store(image_hash, None)
            return None
        self.stats["fetched"] += 1
        h = dhash(data)
        self._store(image_hash, h)
        return h

    def _fetch(self, platform, media_id: str) -> None:
        """ONE download per media id, and everything read from it at once: the two
        fingerprints from the full-resolution frames, the model-sized frames, and the
        soundtrack. The full frames are dropped as soon as the hashes are taken.

        The middle fingerprint reads the frame at the 0.5 point and the opening one the
        frame at 0.05 - by position in the sampled list, which is why those two points
        must stay in VIDEO_FRAME_POINTS whatever else is added around them.
        """
        if media_id in self._fetched:
            return
        self._fetched.add(media_id)
        media = ig_media(platform, media_id)
        if not media:
            self.stats["failed"] += 1
            self._frames[media_id] = []
            self._store(media_id, None)
            return
        data = _get_bytes(media["url"])
        if not data:
            self.stats["failed"] += 1
            self._frames[media_id] = []
            self._store(media_id, None)
            return
        self.stats["fetched"] += 1
        if media["kind"] == "image":
            full, audio = [data], None
        else:
            full = video_frames(data)
            audio = audio_track(data) if config.ENABLE_AUDIO_TRANSCRIPT else None
        if not full:
            self.stats["no_frames"] = self.stats.get("no_frames", 0) + 1
        if audio:
            self.stats["audio"] = self.stats.get("audio", 0) + 1
        self._store(media_id, dhash(full[len(full) // 2]) if full else None)
        if len(self._h2) < self._max:
            self._h2[media_id] = dhash(full[0]) if full else None
        if len(self._frames) < self._max:
            self._frames[media_id] = [model_frame(f) for f in full]
            self._audio[media_id] = audio

    def phash_for_video(self, platform, media_id: str) -> Optional[str]:
        """Hash of the MIDDLE frame - the most representative single still.

        Not the first frame, for the same reason frames do not start at 0.0.
        """
        if not media_id:
            return None
        if media_id in self._h:
            self.stats["hits"] += 1
            return self._h[media_id]
        self.stats["misses"] += 1
        self._fetch(platform, media_id)
        return self._h.get(media_id)

    def phash_first_for_video(self, platform, media_id: str) -> Optional[str]:
        """Hash of the FIRST sampled frame (5% in) - the hook.

        A second anchor beside the middle frame. A different trim or length moves the
        middle frame, and two copies of one video then match on the opening instead.
        Uses the frames already fetched for the middle hash; never a second download.
        Whether it helps or adds false matches is what scripts/phash_audit.py measures.
        """
        if not media_id:
            return None
        if media_id in self._h2:
            return self._h2[media_id]
        self._fetch(platform, media_id)
        return self._h2.get(media_id)

    def frames_for_video(self, platform, media_id: str) -> list[bytes]:
        """The MODEL-SIZED frames behind an Instagram media id - eight from a video, one
        for an image. The hashes never read these; see _fetch."""
        if media_id in self._frames:
            self.stats["hits"] += 1
            return self._frames[media_id]
        self._fetch(platform, media_id)
        return self._frames.get(media_id, [])

    def audio_for_video(self, platform, media_id: str) -> Optional[bytes]:
        """The soundtrack behind an Instagram media id, from the same download as the
        frames. None for an image, a silent video, or when audio is switched off."""
        if media_id not in self._fetched:
            self._fetch(platform, media_id)
        return self._audio.get(media_id)

    def _store(self, key: str, value: Optional[str]) -> None:
        if len(self._h) < self._max:
            self._h[key] = value

    def summary(self) -> dict:
        return dict(self.stats)



def near_pairs(rows: Sequence[dict], threshold: Optional[int] = None) -> dict:
    """Pairs of DIFFERENT creatives whose fingerprints sit within the match distance.

    Pure function over stored ad rows. One entry per creative id (the ad id when a row
    has none), so thirty ads on one creative are not 435 pairs. Returns the pairs, how
    many matched on which hash, and the distance histogram for the middle frame - the
    input to deciding whether `copy_variant` may be shown to anyone.
    """
    t = config.PHASH_MATCH_DISTANCE if threshold is None else threshold
    seen: dict[str, dict] = {}
    for r in rows:
        cid = str(r.get("creative_id") or r.get("ad_id"))
        if cid not in seen and (r.get("phash") or r.get("phash2")):
            seen[cid] = r
    items = list(seen.values())
    pairs: list[dict] = []
    counts = {"phash": 0, "phash2": 0, "both": 0}
    hist: dict[int, int] = {}
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i], items[j]
            d1 = hamming(a.get("phash"), b.get("phash"))
            d2 = hamming(a.get("phash2"), b.get("phash2"))
            if d1 is not None:
                hist[d1] = hist.get(d1, 0) + 1
            m1 = d1 is not None and d1 <= t
            m2 = d2 is not None and d2 <= t
            if m1 or m2:
                counts["both" if (m1 and m2) else ("phash" if m1 else "phash2")] += 1
                pairs.append({"a": a, "b": b, "d1": d1, "d2": d2,
                              "same_account": a.get("account_id") == b.get("account_id")})
    return {"creatives": len(items), "pairs": pairs, "counts": counts,
            "distance_histogram": dict(sorted(hist.items()))}
