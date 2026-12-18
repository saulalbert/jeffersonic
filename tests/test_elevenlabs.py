"""Step 3: the ElevenLabs adapter, tested offline with a stand-in for the API.

No request leaves the machine: ``transport`` is replaced by a function that
returns a tone with character times, shaped like the real response.
"""

import base64
import json
import math
from array import array

import pytest

from jeffersonic import parse_file
from jeffersonic.elevenlabs import (ElevenLabsEngine, EngineError, char_times_for,
                                     stretch)
from jeffersonic.render import render_file
from jeffersonic.scheduler import schedule

from .conftest import EXTRACT

SR = 24000
PER_CHAR = 0.06
LEAD = 0.1


def fake_api(calls):
    def transport(url, body, key):
        calls.append((url, body, key))
        text = body["text"]
        n = int((LEAD * 2 + PER_CHAR * len(text)) * SR)
        a = array("h", (int(8000 * math.sin(2 * math.pi * 200 * i / SR))
                        if LEAD * SR <= i < n - LEAD * SR else 0 for i in range(n)))
        starts = [LEAD + PER_CHAR * i for i in range(len(text))]
        return {"audio_base64": base64.b64encode(a.tobytes()).decode(),
                "alignment": {"characters": list(text),
                              "character_start_times_seconds": starts,
                              "character_end_times_seconds": [t + PER_CHAR for t in starts]},
                "_credits": str(len(text))}
    return transport


@pytest.fixture
def engine(tmp_path):
    calls = []
    eng = ElevenLabsEngine({"elevenlabs": {"cache_dir": str(tmp_path)}}, key="test-key",
                           transport=fake_api(calls))
    eng.calls = calls
    return eng


def talk(text, speaker="A", eid="e1", features=()):
    return {"id": eid, "line": 1, "speaker": speaker, "kind": "talk", "text": text,
            "features": list(features), "timing": {"type": "after", "after": [], "gap": 0}}


def test_char_times_have_one_entry_per_character_plus_end(engine):
    clip = engine.render(talk("Rang back."))
    assert len(clip.char_times) == len("Rang back.") + 1
    assert clip.char_times[0] == pytest.approx(LEAD)
    assert clip.char_times[5] == pytest.approx(LEAD + 5 * PER_CHAR)
    assert clip.char_times[-1] == pytest.approx(LEAD + 10 * PER_CHAR)


def test_request_uses_single_voice_endpoint_and_raw_pcm(engine):
    engine.render(talk("Oh no."))
    url, body, key = engine.calls[0]
    assert "/v1/text-to-speech/" in url and "/with-timestamps" in url
    assert "dialogue" not in url
    assert url.endswith("output_format=pcm_24000")
    assert body["model_id"] == "eleven_v4" and body["text"] == "Oh no."


def test_responses_are_cached_and_cost_nothing_twice(engine):
    engine.render(talk("Oh no."))
    engine.render(talk("Oh no."))
    assert len(engine.calls) == 1
    assert engine.credits_used == 6
    # the key is never written to the cache
    for f in engine.cache.iterdir():
        assert "test-key" not in f.read_text()


def test_speed_is_applied_locally_without_a_new_request(engine):
    a = engine.render(talk("They put me on hold."), speed=1.0)
    b = engine.render(talk("They put me on hold."), speed=1.15)
    assert len(engine.calls) == 1
    assert b.duration == pytest.approx(a.duration / 1.15, abs=0.002)
    assert b.char_times[-1] == pytest.approx(a.char_times[-1] / 1.15, abs=0.002)


def test_stretch_keeps_pitch():
    sr = 8000
    s = array("f", (math.sin(2 * math.pi * 300 * i / sr) for i in range(sr)))
    out = stretch(s, 0.85, sr)
    assert len(out) == round(sr / 0.85)
    crossings = sum(1 for i in range(1, len(out)) if out[i - 1] < 0 <= out[i])
    assert crossings / (len(out) / sr) == pytest.approx(300, rel=0.03)


def test_speakers_get_different_voices(engine):
    engine.render(talk("Hello.", speaker="A"))
    engine.render(talk("Hello.", speaker="B", eid="e2"))
    assert engine.calls[0][0] != engine.calls[1][0]


def test_unrendered_marks_are_reported(engine):
    clip = engine.render(talk("Well I tried to.", features=[
        {"type": "stretch", "char": 1, "count": 1}, {"type": "pitch_up", "char": 7},
        {"type": "intonation", "char": 15, "value": "."}]))
    assert any("stretched sound" in n and "pitch step up" in n for n in clip.notes)
    assert not any("intonation" in n for n in clip.notes)


def test_breath_is_sent_as_a_tag(engine):
    ev = {"id": "e7", "line": 5, "speaker": "B", "kind": "breath", "text": "",
          "features": [{"type": "inbreath", "length": 3}]}
    clip = engine.render(ev)
    assert engine.calls[0][1]["text"] == "[inhales] ..."
    assert len(clip.char_times) == 2 and clip.notes


def test_changed_text_is_matched_up():
    al = {"characters": list("Its 4."), "character_start_times_seconds": [0, .1, .2, .3, .4, .5],
          "character_end_times_seconds": [.1, .2, .3, .4, .5, .6]}
    times, notes = char_times_for("It's 4.", al, 1.0)
    assert len(times) == 8 and notes
    assert times == sorted(times)


def test_api_errors_do_not_show_the_key(tmp_path):
    def refuse(url, body, key):
        raise EngineError("ElevenLabs refused the request (HTTP 401): quota")
    eng = ElevenLabsEngine({"elevenlabs": {"cache_dir": str(tmp_path)}}, key="secret-xyz",
                           transport=refuse)
    with pytest.raises(EngineError) as e:
        eng.render(talk("Hi."))
    assert "secret-xyz" not in str(e.value) and "secret-xyz" not in repr(eng)


def test_extract_schedules_with_the_adapter(engine):
    parsed = parse_file(EXTRACT).to_dict()
    sch = schedule(parsed, engine)
    assert sch.length > 0
    assert any("not rendered yet" in w["message"] for w in sch.warnings)
    # the overlap starts where B reaches the [ (char 24 of e8)
    e8, e9 = sch.placed["e8"], sch.placed["e9"]
    assert e9.start == pytest.approx(e8.abs_time(24), abs=0.01)


def test_hosted_engine_needs_confirmation(tmp_path):
    with pytest.raises(SystemExit):
        render_file(EXTRACT, tmp_path / "x.wav", engine="elevenlabs")


def test_engine_pauses_inside_a_line_are_removed():
    from jeffersonic.elevenlabs import close_gaps
    sr = 8000
    tone = [0.5 * math.sin(2 * math.pi * 200 * i / sr) for i in range(sr // 2)]
    s = array("f", [0.0] * 800 + tone + [0.0] * 3200 + tone + [0.0] * 800)
    times = [0.1, 0.6, 1.0, 1.5]          # before, end of tone 1, start of tone 2, end
    out, t2, removed = close_gaps(s, sr, times, 0.06)
    assert len(removed) == 1 and removed[0] == pytest.approx(0.4 - 0.06, abs=0.011)
    assert len(out) / sr == pytest.approx(len(s) / sr - removed[0], abs=1e-6)
    assert t2[0] == pytest.approx(0.1) and t2[2] - t2[1] == pytest.approx(0.06, abs=0.011)
    assert t2 == sorted(t2)
