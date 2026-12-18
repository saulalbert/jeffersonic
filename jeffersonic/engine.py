"""Engine adapters: one event in, one audio clip out.

An engine turns a single event (talk, breath, click, laughter) into a mono
clip plus the time at which each character of the event's text is reached.
The scheduler needs those character times to start an overlap when the first
speaker reaches their ``[``.

Every engine must:

* return mono float samples in the range -1..1 at the sample rate it was given;
* return ``char_times`` with ``len(text) + 1`` entries for talk (the time each
  character starts, then the end), or ``[0, duration]`` for events with no
  text; times are seconds from the start of the clip as returned;
* accept a ``speed`` (1.0 normal, 1.1 ten per cent faster) for the overlap
  speed adjustment.

The clip may have silence at either end. ``trim`` removes it and moves the
character times to match, so every engine is trimmed the same way.

``FakeEngine`` returns tones of known length, so the scheduler and mixer can be
tested without an API key. It deliberately pads each clip with near-silence,
as real engines do, to check that trimming works.
"""

from __future__ import annotations

import math
import random
from array import array
from dataclasses import dataclass, field


@dataclass
class Clip:
    samples: array            # mono float samples ('f')
    sample_rate: int
    char_times: list[float]   # seconds from the start of ``samples``
    speed: float = 1.0
    notes: list[str] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return len(self.samples) / self.sample_rate

    def time_at(self, char: int) -> float:
        """Seconds into the clip when character ``char`` is reached."""
        if not self.char_times:
            return 0.0
        char = max(0, min(char, len(self.char_times) - 1))
        return self.char_times[char]


def trim(clip: Clip, threshold_db: float = -40.0, keep: float = 0.0) -> Clip:
    """Remove leading and trailing silence.

    Silence is anything quieter than ``threshold_db`` below the clip's peak.
    ``keep`` seconds of the silence are left at each end (default none, so
    gaps are exactly what the transcript says). Character times are moved and
    clamped to the trimmed clip.
    """
    s = clip.samples
    if not s:
        return clip
    peak = max(abs(x) for x in s)
    if peak == 0:
        return Clip(array("f"), clip.sample_rate, [0.0] * len(clip.char_times or [0, 0]),
                    clip.speed, clip.notes)
    thr = peak * 10 ** (threshold_db / 20)
    n = len(s)
    first = 0
    while first < n and abs(s[first]) < thr:
        first += 1
    last = n - 1
    while last > first and abs(s[last]) < thr:
        last -= 1
    k = int(round(keep * clip.sample_rate))
    a, b = max(0, first - k), min(n, last + 1 + k)
    off = a / clip.sample_rate
    dur = (b - a) / clip.sample_rate
    times = [min(max(t - off, 0.0), dur) for t in clip.char_times]
    return Clip(s[a:b], clip.sample_rate, times, clip.speed, clip.notes)


class Engine:
    """Interface. Subclasses implement ``render``."""

    name = "engine"

    def render(self, event: dict, speed: float = 1.0, sample_rate: int = 24000) -> Clip:
        raise NotImplementedError


# --------------------------------------------------------------------------
# fake engine: tones of known length

class FakeEngine(Engine):
    """Tones of known, deterministic length.

    Talk: each letter lasts ``letter`` seconds, each space ``space`` seconds,
    punctuation takes no time, and a stretched sound gets ``stretch`` seconds
    more for each colon. Words are separated by a dip in loudness (not
    silence, so the clip has no internal gaps). Each speaker has their own
    pitch. Breaths are quiet noise, ``breath`` seconds per h; clicks are a
    short burst; laughter is a pulsed tone.

    The clip is padded with ``lead`` and ``tail`` seconds of very quiet noise,
    which trimming must remove.
    """

    name = "fake"

    def __init__(self, letter=0.07, space=0.04, stretch=0.12, breath=0.12,
                 click=0.03, laugh_pulse=0.12, laugh_pulses=4,
                 lead=0.08, tail=0.15, floor=1e-4, amplitude=0.4, seed=1):
        self.letter, self.space, self.stretch = letter, space, stretch
        self.breath, self.click = breath, click
        self.laugh_pulse, self.laugh_pulses = laugh_pulse, laugh_pulses
        self.lead, self.tail, self.floor, self.amplitude = lead, tail, floor, amplitude
        self.seed = seed
        self._pitches: dict[str | None, float] = {}

    # ---- timing, exposed so tests can predict it independently

    def char_durations(self, event: dict) -> list[float]:
        """Seconds for each character of the text at speed 1."""
        text = event["text"]
        out = []
        for c in text:
            if c.isalnum() or c == "'":
                out.append(self.letter)
            elif c.isspace():
                out.append(self.space)
            else:
                out.append(0.0)
        for f in event.get("features", []):
            if f["type"] == "stretch" and 0 <= f.get("char", -1) < len(out):
                out[f["char"]] += self.stretch * f.get("count", 1)
        return out

    def sound_length(self, event: dict) -> float:
        """Seconds of sound (after trimming) at speed 1."""
        kind = event["kind"]
        if kind == "talk":
            return sum(self.char_durations(event))
        if kind == "breath":
            n = next((f.get("length", 1) for f in event["features"]
                      if f["type"] in ("inbreath", "outbreath")), 1)
            return self.breath * max(1, n)
        if kind == "click":
            return self.click
        if kind == "laughter":
            return self.laugh_pulse * self.laugh_pulses
        return 0.0

    # ---- audio

    def pitch(self, speaker) -> float:
        if speaker not in self._pitches:
            base = [196.0, 262.0, 330.0, 147.0, 392.0, 220.0]
            self._pitches[speaker] = base[len(self._pitches) % len(base)]
        return self._pitches[speaker]

    def render(self, event: dict, speed: float = 1.0, sample_rate: int = 24000) -> Clip:
        sr = sample_rate
        rng = random.Random(f"{self.seed}:{event['id']}:{speed}")
        kind = event["kind"]
        if kind not in ("talk", "breath", "click", "laughter"):
            return Clip(array("f"), sr, [0.0, 0.0], speed)
        if kind == "talk":
            durs = [d / speed for d in self.char_durations(event)]
        else:
            durs = [self.sound_length(event) / speed]
        body = sum(durs)
        lead_n = int(round(self.lead * sr))
        body_n = int(round(body * sr))
        tail_n = int(round(self.tail * sr))
        out = array("f", (rng.uniform(-self.floor, self.floor) for _ in range(lead_n)))

        # envelope per sample: 1 inside letters, 0.35 in spaces
        f0 = self.pitch(event["speaker"])
        amp = self.amplitude
        fade = max(1, int(0.005 * sr))
        level = []
        if kind == "talk":
            for c, d in zip(event["text"], durs):
                n = int(round(d * sr))
                level.extend([0.35 if c.isspace() else 1.0] * n)
        # fix rounding so the body has exactly body_n samples
        level = (level + [1.0] * body_n)[:body_n]
        two_pi = 2 * math.pi
        for i in range(body_n):
            t = i / sr
            env = min(1.0, (i + 1) / fade, (body_n - i) / fade)
            if kind == "talk":
                x = math.sin(two_pi * f0 * t) * level[i]
            elif kind == "breath":
                x = rng.uniform(-1, 1) * 0.35
            elif kind == "click":
                x = rng.uniform(-1, 1)
            else:  # laughter: pulses at 1.5 x the speaker's pitch
                pulse = int(t * speed / self.laugh_pulse)
                inside = (t * speed - pulse * self.laugh_pulse) < self.laugh_pulse * 0.6
                x = math.sin(two_pi * f0 * 1.5 * t) * (1.0 if inside else 0.2)
            out.append(amp * env * x)
        out.extend(rng.uniform(-self.floor, self.floor) for _ in range(tail_n))

        start = lead_n / sr
        if kind == "talk":
            times, t = [], start
            for d in durs:
                times.append(t)
                t += d
            times.append(start + body_n / sr)
        else:
            times = [start, start + body_n / sr]
        return Clip(out, sr, times, speed)
