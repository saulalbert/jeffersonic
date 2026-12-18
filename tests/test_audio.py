"""Step 2: scheduler and mixer, checked by measuring the audio itself.

The fake engine returns tones of known length padded with near-silence. These
tests find where sound starts and stops in the rendered tracks and mix, and
check that pauses, latches and overlap onsets land within 10 ms of where the
transcript puts them.
"""

import json
import wave

import pytest

from jeffersonic import parse_file, parse_text
from jeffersonic.engine import FakeEngine, trim
from jeffersonic.mixer import mix, tracks, write_wav
from jeffersonic.render import render_file
from jeffersonic.scheduler import own_open_char, schedule

from .conftest import EXTRACT

TOL = 0.010     # the brief's target
THR = 0.003     # sound / silence threshold on the tracks
SR = 24000


def runs(samples, sr=SR, thr=THR, bridge=0.005):
    """[(start, end)] in seconds of stretches of sound, bridging tiny gaps."""
    out = []
    start = last = None
    gap = int(bridge * sr)
    for i, x in enumerate(samples):
        if abs(x) >= thr:
            if start is None:
                start = i
            elif i - last > gap:
                out.append((start / sr, (last + 1) / sr))
                start = i
            last = i
    if start is not None:
        out.append((start / sr, (last + 1) / sr))
    return out


def silences(samples, min_len=0.02, sr=SR):
    r = runs(samples, sr)
    return [(a[1], b[0]) for a, b in zip(r, r[1:]) if b[0] - a[1] >= min_len]


def onset_near(samples, t, window=0.05, sr=SR):
    """First sound at or after t - window."""
    i = max(0, int((t - window) * sr))
    while i < len(samples) and abs(samples[i]) < THR:
        i += 1
    return i / sr


def mono_sum(trs):
    names = list(trs)
    n = len(trs[names[0]])
    return [sum(abs(trs[s][i]) for s in names) for i in range(n)]


# --------------------------------------------------------------------------
# the brief's extract

@pytest.fixture(scope="module", params=[(0.08, 0.15), (0.5, 0.7)], ids=["pad", "long-pad"])
def extract(request):
    lead, tail = request.param
    eng = FakeEngine(lead=lead, tail=tail)
    parsed = parse_file(EXTRACT).to_dict()
    sch = schedule(parsed, eng)
    trs = tracks(sch)
    return eng, parsed, sch, trs


def test_pauses_and_gaps_in_mix(extract):
    """Every silence in the mix, in order, matches the transcript."""
    _, _, _, trs = extract
    gaps = [b - a for a, b in silences(mono_sum(trs))]
    # (.) 0.1, (0.7), new turn 0.2 before .hhh, 0.2 before >An' then<, (0.4),
    # 0.2 before I kno(h)w, (1.2), 0.2 before Rang ba:ck. Latches and the
    # breath-to-talk join in line 5 leave no silence at all.
    want = [0.1, 0.7, 0.2, 0.2, 0.4, 0.2, 1.2, 0.2]
    assert len(gaps) == len(want), gaps
    for g, w in zip(gaps, want):
        assert g == pytest.approx(w, abs=TOL)


def test_latch(extract):
    """B's 'tried to.=' ends where A's '=Oh no.' starts."""
    _, _, _, trs = extract
    b_end = runs(trs["B"])[0][1]
    a_start = runs(trs["A"])[2][0]
    assert a_start - b_end == pytest.approx(0.0, abs=TOL)


def test_overlap_onset(extract):
    """A's [No::.] starts when B reaches the [ before 'forty'."""
    eng, parsed, _, trs = extract
    ev = {e["id"]: e for e in parsed["events"]}
    b_line5 = runs(trs["B"])[1]           # .hhh They put me on ho:ld for [forty mi]nutes.
    breath = eng.sound_length(ev["e7"])
    to_bracket = sum(eng.char_durations(ev["e8"])[:24])
    want = b_line5[0] + breath + to_bracket
    a_no = runs(trs["A"])[3][0]
    assert a_no == pytest.approx(want, abs=TOL)


def test_overlap_end_cannot_meet_within_limit(extract):
    """'No::.' is shorter than 'forty mi' even at 0.85x: slowed to the limit, and reported."""
    _, _, sch, _ = extract
    assert sch.placed["e9"].speed == pytest.approx(0.85)
    assert any("o1" in w["message"] and "speed limit" in w["message"] for w in sch.warnings)


def test_trim_removes_padding():
    eng = FakeEngine(lead=0.3, tail=0.4)
    ev = {"id": "x", "speaker": "A", "kind": "talk", "text": "hello there", "features": []}
    raw = eng.render(ev)
    t = trim(raw)
    assert raw.duration - t.duration == pytest.approx(0.7, abs=0.01)
    assert t.duration == pytest.approx(eng.sound_length(ev), abs=0.01)
    assert t.char_times[0] == pytest.approx(0.0, abs=0.002)
    assert t.char_times[-1] == pytest.approx(t.duration, abs=0.002)


# --------------------------------------------------------------------------
# closing brackets that can meet

def test_overlap_ends_meet_by_changing_speed():
    text = ("1 A:  I said that we [should go] home.\n"
            "2 B:                  [shall do]\n")
    parsed = parse_text(text).to_dict()
    assert not parsed["warnings"]
    eng = FakeEngine()
    sch = schedule(parsed, eng)
    trs = tracks(sch)
    ev = {e["id"]: e for e in parsed["events"]}
    a_ev = next(e for e in parsed["events"] if e["speaker"] == "A")
    a_start = runs(trs["A"])[0][0]
    a_close = a_start + sum(eng.char_durations(a_ev)[:a_ev["text"].index(" home")])
    b_start, b_end = runs(trs["B"])[0]
    a_open = a_start + sum(eng.char_durations(a_ev)[:a_ev["text"].index("should")])
    assert b_start == pytest.approx(a_open, abs=TOL)
    assert b_end == pytest.approx(a_close, abs=TOL)
    speed = next(p.speed for p in sch.placed.values() if p.event["speaker"] == "B")
    assert 0.85 < speed < 0.95       # 'shall do' slowed to fill 'should go'
    assert not sch.warnings
    del ev


def test_second_bracket_inside_event_and_negative_start():
    """If the second speaker's [ comes after some of their own talk, that talk starts
    early so the brackets line up; the timeline is shifted so nothing is below zero."""
    parsed = {
        "speakers": ["A", "B"],
        "events": [
            {"id": "e1", "line": 1, "speaker": "A", "kind": "talk", "text": "yes", "features": [],
             "timing": {"type": "after", "after": [], "gap": 0.0, "reason": "start"}},
            {"id": "e2", "line": 2, "speaker": "B", "kind": "talk", "text": "well yes", "features": [],
             "timing": {"type": "overlap", "bracket": "b2", "overlap": "o1", "event": "e1", "char": 0}},
        ],
        "overlaps": [{"id": "o1", "parts": [
            {"bracket": "b1", "role": "first", "speaker": "A", "line": 1,
             "open": {"event": "e1", "char": 0}, "close": None},
            {"bracket": "b2", "role": "second", "speaker": "B", "line": 2,
             "open": {"event": "e2", "char": 5}, "close": None}]}],
        "warnings": [],
    }
    eng = FakeEngine()
    sch = schedule(parsed, eng)
    assert min(p.start for p in sch.placed.values()) == pytest.approx(0.0)
    trs = tracks(sch)
    a0 = runs(trs["A"])[0][0]
    b0 = runs(trs["B"])[0][0]
    assert b0 == pytest.approx(0.0, abs=TOL)
    assert a0 - b0 == pytest.approx(sum(eng.char_durations(parsed["events"][1])[:5]), abs=TOL)


# --------------------------------------------------------------------------
# mixing and files

def test_wav_and_stems(tmp_path):
    out = tmp_path / "x.wav"
    tl = tmp_path / "x.json"
    sch, d = render_file(EXTRACT, out, timeline=tl, stems=True)
    with wave.open(str(out)) as w:
        assert w.getnchannels() == 2 and w.getframerate() == SR
        assert w.getnframes() / SR == pytest.approx(sch.length, abs=0.01)
    assert (tmp_path / "x-A.wav").exists() and (tmp_path / "x-B.wav").exists()
    j = json.loads(tl.read_text())
    assert [e["id"] for e in j["events"]][:3] == ["e1", "e2", "e3"]


def test_mix_panning_and_no_clipping():
    parsed = parse_file(EXTRACT).to_dict()
    trs = tracks(schedule(parsed, FakeEngine(amplitude=0.9)))
    left, right = mix(trs)
    assert max(map(abs, left)) <= 0.9 + 1e-6 and max(map(abs, right)) <= 0.9 + 1e-6
    # A is panned left of B
    a0, a1 = runs(trs["A"])[0]
    i = int((a0 + a1) / 2 * SR)
    assert abs(left[i]) > abs(right[i])


# --------------------------------------------------------------------------
# the Nicky Morgan transcript

@pytest.fixture(scope="module")
def nm(rtf_path):
    eng = FakeEngine()
    parsed = parse_file(rtf_path).to_dict()
    sch = schedule(parsed, eng)
    return parsed, sch, tracks(sch)


def test_nm_timed_pauses_in_mix(nm):
    """Every timed pause with nobody talking through it is that long in the mix."""
    parsed, sch, trs = nm
    mono = mono_sum(trs)
    sil = silences(mono, min_len=0.005)
    sounding = [p for p in sch.placed.values() if p.clip is not None and p.duration > 0]
    checked = 0
    for p in sch.placed.values():
        if p.event["kind"] != "pause" or p.duration < 0.05:
            continue
        if any(q.start < p.end - 1e-6 and q.end > p.start + 1e-6 for q in sounding):
            continue   # someone talks through it
        before = [q for q in sounding if abs(q.end - p.start) < 1e-6]
        after = [q for q in sounding if abs(q.start - p.end) < 1e-6]
        if not before or not after:
            continue   # next to a comment or another pause
        s = min(sil, key=lambda ab: abs(ab[0] - p.start))
        assert s[0] == pytest.approx(p.start, abs=TOL), p.event["id"]
        assert s[1] - s[0] == pytest.approx(p.duration, abs=TOL), p.event["id"]
        checked += 1
    assert checked >= 80


def test_nm_overlap_onsets_in_audio(nm):
    """Each overlapping speaker starts, in the audio, when the other reaches their [."""
    parsed, sch, trs = nm
    P = sch.placed
    checked = 0
    for ev in parsed["events"]:
        tm = ev["timing"]
        if tm["type"] != "overlap" or P[ev["id"]].clip is None:
            continue
        me, ref = P[ev["id"]], P[tm["event"]]
        if ref.clip is None:
            continue
        mine, theirs = trs[ev["speaker"]], trs[ref.event["speaker"]]
        # only where both onsets can be measured cleanly
        if any(abs(mine[i]) >= THR for i in range(max(0, int((me.start - 0.03) * SR)), int(me.start * SR) - 1)):
            continue
        if any(abs(theirs[i]) >= THR for i in range(max(0, int((ref.start - 0.03) * SR)), int(ref.start * SR) - 1)):
            continue
        own = own_open_char(sch, ev)
        want = onset_near(theirs, ref.start) + ref.clip.time_at(tm["char"]) - me.clip.time_at(own)
        assert onset_near(mine, me.start) == pytest.approx(want, abs=TOL), ev["id"]
        checked += 1
    assert checked >= 25


def test_nm_overlap_onsets_exact(nm):
    _, sch, _ = nm
    assert sch.overlaps
    assert max(abs(o["onset_error"]) for o in sch.overlaps) < 0.001
