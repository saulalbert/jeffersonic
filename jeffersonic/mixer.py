"""Mix a schedule into one track per speaker, then into stereo, and write WAV.

Each speaker gets their own mono track. Speakers are spread across the stereo
field (equal-power panning, ``spread`` 0 is all centre, 1 is hard left and
right). The mix is scaled down only if overlapping talk would clip.
"""

from __future__ import annotations

import math
import sys
import wave
from array import array
from pathlib import Path

from .scheduler import Schedule


def tracks(sch: Schedule) -> dict[str, array]:
    """One mono float track per speaker, all the same length."""
    sr = sch.sample_rate
    n = int(math.ceil(sch.length * sr)) + 1
    speakers = list(sch.speakers)
    for p in sch.placed.values():
        if p.event["speaker"] not in speakers and p.clip is not None and len(p.clip.samples):
            speakers.append(p.event["speaker"])
    out = {s: array("f", bytes(4 * n)) for s in speakers}
    for p in sch.placed.values():
        if p.clip is None or not len(p.clip.samples):
            continue
        tr = out[p.event["speaker"]]
        i0 = int(round(p.start * sr))
        src = p.clip.samples
        for k in range(min(len(src), n - i0)):
            tr[i0 + k] += src[k]
    return out


def pans(speakers: list, spread: float = 0.6) -> dict:
    """Pan position -1 (left) to 1 (right) for each speaker, evenly spaced."""
    n = len(speakers)
    if n <= 1:
        return {s: 0.0 for s in speakers}
    return {s: spread * (-1 + 2 * i / (n - 1)) for i, s in enumerate(speakers)}


def mix(trs: dict[str, array], spread: float = 0.6, peak: float = 0.9) -> tuple[array, array]:
    """Stereo mix of the speaker tracks; returns (left, right)."""
    names = list(trs)
    n = len(next(iter(trs.values()))) if trs else 0
    left, right = array("f", bytes(4 * n)), array("f", bytes(4 * n))
    for name, pan in pans(names, spread).items():
        ang = (pan + 1) * math.pi / 4
        gl, gr = math.cos(ang), math.sin(ang)
        tr = trs[name]
        for i in range(n):
            x = tr[i]
            if x:
                left[i] += gl * x
                right[i] += gr * x
    top = max(max(map(abs, left), default=0.0), max(map(abs, right), default=0.0))
    if top > peak:
        g = peak / top
        left = array("f", (x * g for x in left))
        right = array("f", (x * g for x in right))
    return left, right


def write_wav(path: str | Path, channels: list[array], sample_rate: int) -> None:
    """Write 16-bit PCM WAV from one or more float channels."""
    n = len(channels[0])
    pcm = array("h", bytes(2 * n * len(channels)))
    k = 0
    for i in range(n):
        for ch in channels:
            v = int(round(ch[i] * 32767))
            pcm[k] = 32767 if v > 32767 else -32768 if v < -32768 else v
            k += 1
    if sys.byteorder == "big":
        pcm.byteswap()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(len(channels))
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm.tobytes())
