"""The invented test extract from the brief (CLAUDE.md)."""

import pytest

from jeffersonic import parse_file

from .conftest import EXTRACT


@pytest.fixture(scope="module")
def d():
    return parse_file(EXTRACT).to_dict()


def ev(d, line, kind="talk", n=0):
    found = [e for e in d["events"] if e["line"] == line and e["kind"] == kind]
    return found[n]


def feats(e, type_):
    return [f for f in e["features"] if f["type"] == type_]


def test_no_warnings(d):
    assert d["warnings"] == []


def test_speakers(d):
    assert d["speakers"] == ["A", "B"]


def test_event_sequence(d):
    seq = [(e["line"], e["speaker"], e["kind"], e["text"]) for e in d["events"]]
    assert seq == [
        (1, "A", "talk", "So did you"),
        (1, "A", "pause", ""),
        (1, "A", "talk", "did you ring them?"),
        (2, None, "pause", ""),
        (3, "B", "talk", "Well I tried to."),
        (4, "A", "talk", "Oh no."),
        (5, "B", "breath", ""),
        (5, "B", "talk", "They put me on hold for forty minutes."),
        (6, "A", "talk", "No."),
        (7, "B", "talk", "An' then it cut off."),
        (8, None, "pause", ""),
        (9, "A", "talk", "Oh that's awful."),
        (10, "B", "talk", "I know."),
        (10, "B", "breath", ""),
        (11, None, "pause", ""),
        (12, "A", "talk", "what did you what did you do then?"),
        (13, "B", "talk", "Rang back."),
    ]


def test_first_event_starts_at_zero(d):
    t = d["events"][0]["timing"]
    assert t["after"] == [] and t["gap"] == 0


def test_micropause_and_timed_pause(d):
    micro = ev(d, 1, "pause")
    assert micro["duration"] == 0.1 and micro["micro"] is True
    timed = ev(d, 2, "pause")
    assert timed["duration"] == 0.7 and timed["micro"] is False
    # talk after a pause starts straight after it
    assert ev(d, 3)["timing"] == {"type": "after", "after": [timed["id"]], "gap": 0.0,
                                  "reason": "after pause"}


def test_latching(d):
    first, second = ev(d, 3), ev(d, 4)
    assert feats(first, "latch")
    assert second["timing"]["after"] == [first["id"]]
    assert second["timing"]["gap"] == 0.0 and second["timing"]["reason"] == "latch"


def test_unmarked_line_break_gets_default_gap(d):
    t = ev(d, 5, "breath")["timing"]
    assert t["gap"] == 0.2 and t["reason"] == "new turn"


def test_stretch_marks_one_sound(d):
    e = ev(d, 3)
    assert feats(e, "stretch") == [{"type": "stretch", "char": 1, "count": 1,
                                    "colon_underlined": False, "letter_underlined": False}]
    no = ev(d, 6)
    s = feats(no, "stretch")[0]
    assert no["text"][s["char"]] == "o" and s["count"] == 2


def test_pitch_step(d):
    e = ev(d, 3)
    (p,) = feats(e, "pitch_up")
    assert e["text"][p["char"]:].startswith("tried")


def test_inbreath(d):
    e = ev(d, 5, "breath")
    assert e["features"] == [{"type": "inbreath", "length": 3}]
    assert e["notation"] == ".hhh"


def test_outbreath(d):
    e = ev(d, 10, "breath")
    assert e["features"] == [{"type": "outbreath", "length": 2}]


def test_overlap_onset_and_end(d):
    first, second = ev(d, 5), ev(d, 6)
    t = second["timing"]
    assert t["type"] == "overlap"
    assert t["event"] == first["id"]
    assert first["text"][t["char"]:].startswith("forty")
    (o,) = d["overlaps"]
    a, b = o["parts"]
    assert (a["speaker"], a["role"], b["speaker"], b["role"]) == ("B", "first", "A", "second")
    assert first["text"][a["open"]["char"]:a["close"]["char"]] == "forty mi"
    assert b["open"] == {"event": second["id"], "char": 0}
    assert b["close"] == {"event": second["id"], "char": len("No.")}


def test_talk_after_overlap_waits_for_both_speakers(d):
    t = ev(d, 7)["timing"]
    assert sorted(t["after"]) == sorted([ev(d, 5)["id"], ev(d, 6)["id"]])
    assert t["gap"] == 0.2


def test_fast(d):
    e = ev(d, 7)
    assert feats(e, "fast") == [{"type": "fast", "start": 0, "end": len(e["text"])}]


def test_quiet(d):
    e = ev(d, 9)
    assert feats(e, "quiet") == [{"type": "quiet", "start": 0, "end": len(e["text"])}]


def test_laughter_in_word(d):
    e = ev(d, 10)
    (lp,) = feats(e, "laughter_particle")
    assert e["text"] == "I know." and e["text"][:lp["char"]] == "I kno"


def test_loud_and_cutoff(d):
    e = ev(d, 12)
    (loud,) = feats(e, "loud")
    assert e["text"][loud["start"]:loud["end"]] == "what did you"
    (cut,) = feats(e, "cutoff")
    assert e["text"][:cut["char"]] == "what did you"


def test_final_intonation(d):
    assert feats(ev(d, 1, n=1), "intonation") == [{"type": "intonation", "value": "rising", "char": 17}]
    assert feats(ev(d, 13), "intonation")[0]["value"] == "falling"


def test_every_event_has_timing(d):
    ids = {e["id"] for e in d["events"]}
    for e in d["events"]:
        t = e["timing"]
        if t["type"] == "after":
            assert set(t["after"]) <= ids
        else:
            assert t["event"] in ids
