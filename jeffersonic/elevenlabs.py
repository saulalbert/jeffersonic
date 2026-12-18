"""ElevenLabs engine: one event in, one clip with character times out.

Uses the single-voice endpoint ``/v1/text-to-speech/{voice}/with-timestamps``,
never the multi-speaker dialogue endpoint, because the app decides all timing
itself. Each stretch of talk is sent on its own; the response carries raw
16-bit PCM and the start and end time of every character.

Choices (all editable in the ``[elevenlabs]`` table of ``settings.toml``):

* ``model``: ``eleven_v4`` by default.
* ``voices``: one voice id per speaker, given in the order speakers first talk.
  A ``[elevenlabs.speakers]`` table can name a voice for a particular speaker.
* ``tags``: what is sent for events with no words. Eleven v4 reads bracketed
  tags such as ``[laughs]`` (the vendor says they are not always followed),
  but refuses a tag with no text, so each has a little text after it.
* ``seed``: the same seed and text usually give a similar take. Change it to
  hear another one.

Speed. The overlap check may ask for a clip 0.85 to 1.15 times as fast. Eleven
v4 has no speed setting, so the clip is rendered once at normal speed and then
time-stretched here (WSOLA, which keeps the pitch). This also means a speed
change costs no credits.

Delivery marks (stress, pitch steps, quiet, fast and so on) are not sent to the
engine yet: that is step 5 of the build order. Each one is reported in the
clip's ``notes`` so nothing is dropped silently.

Every response is cached on disk by its request, so re-running a render costs
nothing unless the text, voice, model, tag or seed changes.

The API key is read from the ``ELEVENLABS_API_KEY`` environment variable or an
untracked ``.env`` file. It is never logged or written into the cache.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import json
import math
import os
import sys
import urllib.error
import urllib.request
from array import array
from pathlib import Path

from .engine import Clip, Engine

API = "https://api.elevenlabs.io"
PCM_RATES = (16000, 22050, 24000)   # raw PCM rates the free tier allows

DEFAULTS = {
    "model": "eleven_v4",
    # premade British voices: Alice (female), George (male)
    "voices": ["Xb7hH8MSUJpSbSDYk0k2", "JBFqnCBsd6RMkjVDRZzb"],
    "seed": 1,
    "stability": 0.5,
    "similarity_boost": 0.75,
    "cache_dir": "",
    # silences the engine puts inside a stretch of talk longer than this are
    # cut down to it: the app makes every pause (seconds; 0 turns this off)
    "max_internal_gap": 0.06,
    "silence_db": -40.0,            # default: .cache/elevenlabs next to the package
    "tags": {
        "inbreath": "[inhales] ...",
        "outbreath": "[exhales] ...",
        "laughter": "[laughs] ha ha",
        "click": "[tsk] tch",
    },
}

# Premade voices that Saul's free-tier key could use (checked 17 Dec 2026;
# Charlotte and Rachel are library voices, which the free tier refuses). The
# descriptions are rough: listen with the page's "Hear" button before choosing.
VOICES = [
    ("Xb7hH8MSUJpSbSDYk0k2", "Alice", "female, British"),
    ("pFZP5JQG7iQjIQuC4Bku", "Lily", "female, British"),
    ("JBFqnCBsd6RMkjVDRZzb", "George", "male, British"),
    ("onwK4e9ZLuTAKqWW03F9", "Daniel", "male, British"),
    ("N2lVS1w4EtoT3dr4eOWO", "Callum", "male, transatlantic"),
    ("IKne3meq5aSn9XLyUdCD", "Charlie", "male, Australian"),
    ("XrExE9yKIg1WjnnlVkGX", "Matilda", "female, American"),
    ("cgSgspJ2msm6clMCkdW9", "Jessica", "female, American"),
    ("FGY2WhTYpPnrIDTdsKH5", "Laura", "female, American"),
    ("EXAVITQu4vr4xnSDxMaL", "Sarah", "female, American"),
    ("SAz9YHcvj6GT2YYXdXww", "River", "neutral, American"),
    ("nPczCjzI2devNBz1zQrb", "Brian", "male, American"),
    ("iP95p4xoKVk53GoZ742B", "Chris", "male, American"),
    ("cjVigY5qzO86Huf0OWal", "Eric", "male, American"),
    ("TX3LPaxmHKxFdv7VOQHJ", "Liam", "male, American"),
    ("CwhRBWXzGAHq8TQ4Fs17", "Roger", "male, American"),
    ("bIHbv24MWmeRgasZH58o", "Will", "male, American"),
    ("pNInz6obpgDQGcFmaJgB", "Adam", "male, American"),
]
PREVIEW_TEXT = "Oh, that's awful. What did you do then?"


def valid_voice_id(v: str) -> bool:
    return isinstance(v, str) and 10 <= len(v) <= 40 and v.isascii() and v.isalnum()


# features the engine does not render yet; final intonation is carried by the
# punctuation that stays in the text, so it is not reported
UNRENDERED = {
    "stretch": "stretched sound", "pitch_up": "pitch step up", "pitch_down": "pitch step down",
    "quiet": "quiet", "very_quiet": "very quiet", "fast": "fast", "slow": "slow",
    "loud": "loud", "stress": "stress", "cutoff": "cut-off", "creak": "creak",
    "smile": "smile voice", "laughter_particle": "laughter in a word",
    "jump_start": "jump start", "uncertain": "uncertain hearing",
}
SILENT = {"intonation", "latch", "inbreath", "outbreath", "click", "laughter"}


class EngineError(RuntimeError):
    pass


def find_key(start: Path | None = None) -> str | None:
    """The API key from the environment, or from a .env file in the package's
    parent folder or the current folder."""
    if os.environ.get("ELEVENLABS_API_KEY"):
        return os.environ["ELEVENLABS_API_KEY"].strip()
    try:
        here = Path.cwd()
    except OSError:  # the folder the program started in has gone
        here = None
    for folder in [start, Path(__file__).resolve().parent.parent, here]:
        if folder is None:
            continue
        env = Path(folder) / ".env"
        if env.is_file():
            for line in env.read_text("utf-8").splitlines():
                name, _, value = line.partition("=")
                if name.strip() == "ELEVENLABS_API_KEY" and value.strip():
                    return value.strip().strip("'\"")
    return None


def _http(url: str, body: dict, key: str) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"xi-api-key": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as f:
            out = json.load(f)
            out["_credits"] = f.headers.get("character-cost")
            return out
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8", "replace")).get("detail", {})
            msg = detail.get("message") if isinstance(detail, dict) else str(detail)
        except Exception:
            msg = ""
        raise EngineError(f"ElevenLabs refused the request (HTTP {e.code}): {msg}") from None
    except urllib.error.URLError as e:
        raise EngineError(f"Could not reach ElevenLabs: {e.reason}") from None


# --------------------------------------------------------------------------
# audio helpers

def pcm16_to_float(raw: bytes) -> array:
    a = array("h")
    a.frombytes(raw[: len(raw) // 2 * 2])
    if sys.byteorder != "little":
        a.byteswap()
    return array("f", (x / 32768.0 for x in a))


def resample(s: array, src: int, dst: int) -> array:
    """Linear resampling (only used when the mix rate is not a PCM rate)."""
    if src == dst or not s:
        return s
    n = int(round(len(s) * dst / src))
    out = array("f")
    r = src / dst
    last = len(s) - 1
    for i in range(n):
        x = i * r
        j = int(x)
        f = x - j
        out.append(s[j] * (1 - f) + s[min(j + 1, last)] * f)
    return out


def stretch(s: array, speed: float, sr: int) -> array:
    """Change duration by 1/speed without changing pitch (WSOLA)."""
    if abs(speed - 1.0) < 1e-6 or len(s) < 4:
        return array("f", s)
    win = int(0.03 * sr)          # 30 ms frames
    hop_out = win // 2
    hop_in = hop_out * speed
    tol = int(0.008 * sr)         # search +-8 ms for the best join
    n_out = int(round(len(s) / speed))
    window = [0.5 - 0.5 * math.cos(2 * math.pi * i / win) for i in range(win)]
    out = [0.0] * (n_out + win)
    norm = [0.0] * (n_out + win)
    pos_in = 0.0
    prev = 0                      # where the last frame was taken from
    k = 0
    step = 2                      # correlation on every other sample: fast enough
    padded = list(s) + [0.0] * (win + tol + 2)
    while k * hop_out < n_out:
        target = int(round(pos_in))
        if k == 0:
            best = 0
        else:
            # the natural continuation of the previous frame
            nat = prev + hop_out
            best, best_c = target, -1e30
            lo, hi = max(0, target - tol), min(len(s) - 1, target + tol)
            for c in range(lo, hi + 1, 2):
                acc = 0.0
                for i in range(0, hop_out, step):
                    acc += padded[c + i] * padded[nat + i]
                if acc > best_c:
                    best, best_c = c, acc
        o = k * hop_out
        for i in range(win):
            w = window[i]
            out[o + i] += padded[best + i] * w
            norm[o + i] += w
        prev = best
        k += 1
        pos_in += hop_in
    return array("f", (out[i] / norm[i] if norm[i] > 1e-3 else out[i] for i in range(n_out)))


def close_gaps(s: array, sr: int, times: list[float], max_gap: float,
               silence_db: float = -40.0) -> tuple[array, list[float], list[float]]:
    """Shorten silences inside a clip to ``max_gap`` seconds.

    Eleven v4 sometimes pauses inside a line (for example after a cut-off),
    but every pause should come from the transcript. Leading and trailing
    silence is left for ``trim``. Character times are moved to match. Returns
    the new samples, the new times and the length of each gap removed.
    """
    if max_gap <= 0 or not s:
        return s, times, []
    frame = max(1, int(0.01 * sr))
    peak = max(abs(x) for x in s) or 1.0
    thr = peak * 10 ** (silence_db / 20)
    loud = []
    for i in range(0, len(s), frame):
        seg = s[i:i + frame]
        loud.append(math.sqrt(sum(x * x for x in seg) / len(seg)) >= thr)
    if True not in loud:
        return s, times, []
    first, last = loud.index(True), len(loud) - 1 - loud[::-1].index(True)
    cuts = []                       # (start sample, samples removed)
    i = first
    while i <= last:
        if loud[i]:
            i += 1
            continue
        j = i
        while j <= last and not loud[j]:
            j += 1
        a, b = i * frame, j * frame
        keep = int(max_gap * sr)
        if b - a - keep > 0.04 * sr:   # ignore trims too small to hear
            mid = a + keep // 2      # keep half the allowed gap at each side
            cuts.append((mid, b - a - keep))
        i = j
    if not cuts:
        return s, times, []
    out, pos = array("f"), 0
    for start, n in cuts:
        out.extend(s[pos:start])
        pos = start + n
    out.extend(s[pos:])

    def move(t):
        x = t * sr
        shift = 0
        for start, n in cuts:
            if x >= start + n:
                shift += n
            elif x > start:
                shift += x - start
        return (x - shift) / sr
    return out, [move(t) for t in times], [n / sr for _, n in cuts]


def char_times_for(text: str, alignment: dict, duration: float) -> tuple[list[float], list[str]]:
    """``len(text) + 1`` times: when each character of ``text`` starts, then the end.

    ElevenLabs returns one entry per character of the text it was sent, but
    may alter it (normalisation). Characters it dropped get the time of the
    next character it kept.
    """
    notes = []
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    got = "".join(chars)
    if not chars:
        notes.append("ElevenLabs returned no character times; spread them evenly")
        n = len(text)
        return [duration * i / max(n, 1) for i in range(n)] + [duration], notes
    end = min(max(ends, default=duration), duration)
    if got == text:
        return [min(t, duration) for t in starts] + [end], notes
    notes.append("ElevenLabs changed the text it timed; character times are matched up")
    times: list[float | None] = [None] * len(text)
    sm = difflib.SequenceMatcher(a=text, b=got, autojunk=False)
    for a, b, n in sm.get_matching_blocks():
        for i in range(n):
            times[a + i] = starts[b + i]
    nxt = end
    for i in range(len(text) - 1, -1, -1):
        if times[i] is None:
            times[i] = nxt
        nxt = times[i]
    return [min(t, duration) for t in times] + [end], notes


# --------------------------------------------------------------------------
# the engine

class ElevenLabsEngine(Engine):
    name = "elevenlabs"

    def __init__(self, settings: dict | None = None, key: str | None = None,
                 transport=None, log=None):
        cfg = dict(DEFAULTS)
        user = (settings or {}).get("elevenlabs", {})
        cfg.update({k: v for k, v in user.items() if k not in ("tags", "speakers")})
        cfg["tags"] = {**DEFAULTS["tags"], **user.get("tags", {})}
        self.cfg = cfg
        self.speaker_voices = dict(user.get("speakers", {}))
        self._key = key
        self._transport = transport or _http
        self._log = log or (lambda msg: print(msg, file=sys.stderr))
        cache = cfg.get("cache_dir") or Path(__file__).resolve().parent.parent / ".cache" / "elevenlabs"
        self.cache = Path(cache)
        self.credits_used = 0
        self.requests = 0
        # take number per transcript line (1 = the settings seed). A new take
        # of a line changes only that line's seed, so every other line still
        # comes from the cache.
        self.takes: dict[int, int] = {}

    def __repr__(self):  # never show the key
        return f"ElevenLabsEngine(model={self.cfg['model']!r})"

    # ---- choices

    def voice_for(self, speaker) -> str:
        key = str(speaker)
        if key not in self.speaker_voices:
            used = len(self.speaker_voices)
            voices = self.cfg["voices"]
            self.speaker_voices[key] = voices[used % len(voices)]
        return self.speaker_voices[key]

    def seed_for(self, event: dict) -> int:
        take = int(self.takes.get(event.get("line"), 1) or 1)
        return int(self.cfg["seed"]) + take - 1

    def text_for(self, event: dict) -> tuple[str, list[str]]:
        """What is sent, and notes on anything that is not rendered."""
        kind = event["kind"]
        tags = self.cfg["tags"]
        notes = []
        if kind == "talk":
            text = event["text"]
            seen = []
            for f in event.get("features", []):
                t = f["type"]
                if t in SILENT:
                    continue
                label = UNRENDERED.get(t, t)
                if label not in seen:
                    seen.append(label)
            if seen:
                notes.append("not rendered yet: " + ", ".join(seen))
            return text, notes
        if kind == "breath":
            t = next((f["type"] for f in event.get("features", [])
                      if f["type"] in ("inbreath", "outbreath")), "outbreath")
            return tags[t], ["breath sent as a tag; its length is not controlled"]
        if kind in ("laughter", "click"):
            return tags[kind], [f"{kind} sent as a tag"]
        return "", []

    # ---- API with cache

    def _request(self, voice: str, text: str, rate: int, seed: int | None = None) -> dict:
        body = {
            "text": text,
            "model_id": self.cfg["model"],
            "seed": int(self.cfg["seed"]) if seed is None else int(seed),
            "voice_settings": {"stability": self.cfg["stability"],
                               "similarity_boost": self.cfg["similarity_boost"]},
        }
        url = f"{API}/v1/text-to-speech/{voice}/with-timestamps?output_format=pcm_{rate}"
        h = hashlib.sha256(json.dumps([url, body], sort_keys=True).encode()).hexdigest()[:24]
        path = self.cache / f"{h}.json"
        if path.is_file():
            return json.loads(path.read_text("utf-8"))
        if self._key is None:
            self._key = find_key()
        if not self._key:
            raise EngineError("No ElevenLabs API key: set ELEVENLABS_API_KEY or put it in .env")
        out = self._transport(url, body, self._key)
        self.requests += 1
        try:
            self.credits_used += int(out.get("_credits") or len(text))
        except ValueError:
            self.credits_used += len(text)
        keep = {"request": {"voice": voice, **body, "output_format": f"pcm_{rate}"},
                "audio_base64": out["audio_base64"],
                "alignment": out.get("alignment"),
                "normalized_alignment": out.get("normalized_alignment")}
        self.cache.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(keep), "utf-8")
        return keep

    def preview(self, voice: str, sample_rate: int = 24000) -> array:
        """A short invented sentence in this voice (cached after the first time)."""
        if not valid_voice_id(voice):
            raise EngineError("That is not an ElevenLabs voice id.")
        data = self._request(voice, PREVIEW_TEXT, sample_rate)
        return pcm16_to_float(base64.b64decode(data["audio_base64"]))

    # ---- Engine interface

    def render(self, event: dict, speed: float = 1.0, sample_rate: int = 24000) -> Clip:
        kind = event["kind"]
        if kind not in ("talk", "breath", "click", "laughter"):
            return Clip(array("f"), sample_rate, [0.0, 0.0], speed)
        text, notes = self.text_for(event)
        if not text.strip():
            return Clip(array("f"), sample_rate, [0.0] * (len(event.get("text", "")) + 1), speed)
        rate = sample_rate if sample_rate in PCM_RATES else 24000
        data = self._request(self.voice_for(event["speaker"]), text, rate, self.seed_for(event))
        samples = pcm16_to_float(base64.b64decode(data["audio_base64"]))
        dur = len(samples) / rate
        if kind == "talk":
            times, more = char_times_for(text, data.get("alignment") or {}, dur)
            notes += more
        else:
            al = data.get("alignment") or {}
            ends = al.get("character_end_times_seconds") or [dur]
            times = [0.0, min(max(ends), dur)]
        if kind == "talk":
            samples, times, removed = close_gaps(samples, rate, times,
                                                 float(self.cfg["max_internal_gap"]),
                                                 float(self.cfg["silence_db"]))
            if removed:
                notes.append("removed the engine's own pause inside the line ("
                             + ", ".join(f"{g:.2f} s" for g in removed) + ")")
        if rate != sample_rate:
            samples = resample(samples, rate, sample_rate)
        if abs(speed - 1.0) > 1e-6:
            samples = stretch(samples, speed, sample_rate)
            times = [t / speed for t in times]
        dur = len(samples) / sample_rate
        times = [min(t, dur) for t in times]
        return Clip(samples, sample_rate, times, speed, notes)
