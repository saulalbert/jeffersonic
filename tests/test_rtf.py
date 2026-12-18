"""The Nicky Morgan transcript (RTF). Skipped unless the file is available."""

import pytest

from jeffersonic import parse_file


@pytest.fixture(scope="module")
def d(rtf_path):
    return parse_file(rtf_path).to_dict()


def at(d, line, kind="talk", n=0):
    return [e for e in d["events"] if e["line"] == line and e["kind"] == kind][n]


def test_speakers(d):
    assert d["speakers"] == ["Susanna", "Nicky", "Piers"]


def test_symbols_decoded(d):
    assert at(d, 12)["text"].startswith("If you have")
    assert any(f["type"] == "pitch_up" for f in at(d, 12)["features"])
    smile = [e for e in d["events"] if any(f["type"] == "smile" for f in e["features"])]
    assert smile


def test_underline_becomes_stress(d):
    e = at(d, 3)
    assert e["text"] == "Okay."
    assert {"type": "stress", "start": 1, "end": 2} in e["features"]


def test_stretch_after_overlap_bracket(d):
    e = at(d, 3, n=1)
    assert e["text"].endswith("manifesto.")
    s = [f for f in e["features"] if f["type"] == "stretch"][-1]
    assert e["text"][s["char"]] == "o" and s["count"] == 2


def test_every_bracket_paired(d):
    """Overlap pairs checked by hand against the transcript."""
    pairs = {tuple((p["line"], p["speaker"]) for p in o["parts"]) for o in d["overlaps"]}
    expected = {
        ((4, "Susanna"), (5, "Nicky")),
        ((10, "Nicky"), (11, "Susanna")),
        ((26, "Nicky"), (27, "Susanna")),
        ((28, "Susanna"), (29, "Nicky")),
        ((97, "Nicky"), (98, "Piers"), (99, "Susanna")),
        ((100, "Nicky"), (101, "Piers")),
        ((198, "Nicky"), (199, "Susanna"), (200, "Piers")),
    }
    assert expected <= pairs
    assert len(d["overlaps"]) == 52


def test_two_overlaps_on_one_line(d):
    second = [e for e in d["events"] if e["line"] == 29 and e["timing"]["type"] == "overlap"]
    anchors = [d["events"][int(e["timing"]["event"][1:]) - 1] for e in second]
    assert [a["text"][e["timing"]["char"]:][:3] for a, e in zip(anchors, second)] == ["tho", "who"]


def test_known_problems_are_reported(d):
    msgs = [(w["line"], w["message"]) for w in d["warnings"]]
    assert any(line == 142 and "Alternative" in m for line, m in msgs)    # (Well/No:)
    assert any(line == 118 and "creak" in m for line, m in msgs)          # #Hahaha with no closing #
    assert any(line == 197 and "smile" in m for line, m in msgs)          # three £ marks
    assert len(msgs) == 3


def test_every_event_has_timing(d):
    ids = {e["id"] for e in d["events"]}
    for e in d["events"]:
        t = e["timing"]
        assert t["type"] in ("after", "overlap")
        if t["type"] == "after":
            assert set(t["after"]) <= ids
        else:
            assert t["event"] in ids
