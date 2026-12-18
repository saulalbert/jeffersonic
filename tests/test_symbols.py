"""Single symbols and edge cases, on invented lines."""

from jeffersonic import load_settings, parse_text
from jeffersonic.rtf import read_rtf


def parse(text, **settings):
    s = load_settings()
    for k, v in settings.items():
        section, key = k.split("__")
        s[section][key] = v
    return parse_text(text, s).to_dict()


def talk(d, n=0):
    return [e for e in d["events"] if e["kind"] == "talk"][n]


def types(e):
    return [f["type"] for f in e["features"]]


def test_hyphen_inside_word_is_not_a_cutoff():
    e = talk(parse("A: a well-known thing"))
    assert e["text"] == "a well-known thing" and "cutoff" not in types(e)


def test_cutoff_before_latch():
    d = parse("A: fifty-=tha- there")
    a, b = talk(d, 0), talk(d, 1)
    assert a["text"] == "fifty" and "cutoff" in types(a)
    assert b["timing"]["gap"] == 0.0


def test_very_quiet():
    e = talk(parse("A: °°yes°° no"))
    (f,) = [f for f in e["features"] if f["type"] == "very_quiet"]
    assert e["text"][f["start"]:f["end"]] == "yes"


def test_double_arrow():
    e = talk(parse("A: ↑↑Well"))
    assert e["features"][0] == {"type": "pitch_up", "char": 0, "count": 2}


def test_slow_and_jump_start():
    e = talk(parse("A: <slowly> then"))
    (f,) = [f for f in e["features"] if f["type"] == "slow"]
    assert e["text"][f["start"]:f["end"]] == "slowly"
    e = talk(parse("A: <Right so"))
    assert {"type": "jump_start", "char": 0} in e["features"]
    assert "slow" not in types(e)


def test_fast_across_latch_and_pause():
    d = parse("A: >No:=What we wer- (.) What we're saying< is")
    talks = [e for e in d["events"] if e["kind"] == "talk"]
    fast = [[f for f in e["features"] if f["type"] == "fast"] for e in talks]
    assert all(fast)
    assert d["warnings"] == []
    last = fast[-1][0]
    assert talks[-1]["text"][last["start"]:last["end"]] == "What we're saying"


def test_unclosed_range_is_reported():
    d = parse("A: £I think so")
    assert any("smile" in w["message"] for w in d["warnings"])


def test_unintelligible_is_reported():
    d = parse("A: so (     ) then")
    assert talk(d)["text"] == "so then"
    assert any("Unintelligible" in w["message"] for w in d["warnings"])


def test_uncertain_hearing():
    e = talk(parse("A: (That's Nicky.) yes"))
    (f,) = [f for f in e["features"] if f["type"] == "uncertain"]
    assert e["text"][f["start"]:f["end"]] == "That's Nicky."


def test_unknown_symbol_is_reported_not_dropped_silently():
    d = parse("A: so *what")
    assert talk(d)["text"] == "so what"
    assert any("'*'" in w["message"] for w in d["warnings"])


def test_comment_is_an_event():
    d = parse("1 ((Start 3 minutes in))\n2 A: hi")
    assert d["events"][0]["kind"] == "comment"
    assert d["events"][0]["text"] == "Start 3 minutes in"


def test_click_and_laughter():
    d = parse("A: .mt hahaha .hh yes")
    assert [e["kind"] for e in d["events"]] == ["click", "laughter", "breath", "talk"]


def test_he_is_a_word_not_laughter():
    assert talk(parse("A: he said"))["text"] == "he said"


def test_settings_change_gaps():
    d = parse("A: yes\nB: no\nA: so (.) then", timing__line_gap=0.5, timing__micropause=0.15)
    assert talk(d, 1)["timing"]["gap"] == 0.5
    assert [e for e in d["events"] if e["kind"] == "pause"][0]["duration"] == 0.15


def test_plain_text_combining_low_line():
    e = talk(parse("A: we d\u0332i\u0332d\u0332 go"))
    assert e["text"] == "we did go"
    (f,) = [f for f in e["features"] if f["type"] == "stress"]
    assert e["text"][f["start"]:f["end"]] == "did"


def test_three_party_overlap():
    d = parse(
        "1 A:  so then [we went]\n"
        "2 B:          [yeah   ]\n"
        "3 C:          [mm     ]\n"
    )
    (o,) = d["overlaps"]
    assert [p["speaker"] for p in o["parts"]] == ["A", "B", "C"]


def test_adjacent_brackets_keep_word_boundary():
    d = parse(
        "1 A:  =[moment I feel][like one]\n"
        "2 B:   [ha ha        ][I'd never]\n"
    )
    assert talk(d)["text"] == "moment I feel like one"
    assert len(d["overlaps"]) == 2


def test_stray_close_bracket_is_reported():
    d = parse("A: yes] no")
    assert any("Closing bracket" in w["message"] for w in d["warnings"])


def test_rtf_reader_unicode_and_underline():
    up = "\\" + "u8593?"  # the up arrow as RTF writes it
    lines = read_rtf(r"{\rtf1\ansi {\*\ud\uc0 junk}" + up + r"y\ul o\ulnone u \u163?ha\u163?\par next}")
    first = "".join(c for c, _ in lines[0])
    assert first == "↑you £ha£"
    assert [c for c, u in lines[0] if u] == ["o"]
    assert "".join(c for c, _ in lines[1]) == "next"


# --- line numbers, titles, labels and descriptions (Saul, 17 Dec 2026) ---

def test_title_before_first_numbered_line_is_not_read():
    d = parse("Example 1\n\n1 A:  so I said\n2 B:  no")
    assert d["title"] == ["Example 1"]
    assert [e["text"] for e in d["events"]] == ["so I said", "no"]
    assert d["warnings"] == []


def test_unnumbered_lines_are_not_read():
    d = parse("1 A:  so I said\nan aside\n2 B:  no")
    assert [e["text"] for e in d["events"]] == ["so I said", "no"]
    assert d["skipped"][0]["text"] == "an aside"


def test_line_numbers_never_read_out():
    for sep in ["\u00a0", ". ", ") ", "\t", "   "]:
        d = parse(f"1{sep}A:  so I said\n2{sep}and then she said:\n3{sep}B:  no")
        texts = [e["text"] for e in d["events"]]
        assert texts == ["so I said and then she said", "no"], (sep, texts)
        assert d["speakers"] == ["A", "B"]


def test_unlabelled_line_ending_in_colon_continues_last_speaker():
    d = parse("1\tA:\tso I said\n2\tand then she:\n3\tthe: (0.2) truth\n4\tSo: I said\n5\tB:\tno")
    assert d["speakers"] == ["A", "B"]
    a = [e for e in d["events"] if e["speaker"] == "A" and e["kind"] == "talk"]
    assert [e["text"] for e in a] == ["so I said and then she the", "truth So I said"]


def test_unaligned_labels_still_work():
    d = parse("1 A: hi\n2 Bob: no\n3 A: yes")
    assert d["speakers"] == ["A", "Bob"]


def test_description_is_never_read_or_flagged():
    d = parse("1 A:  so ((points\n2      at the screen)) there\n3 B:  ((laughs)) no")
    assert d["warnings"] == []
    comments = [e["text"] for e in d["events"] if e["kind"] == "comment"]
    assert comments == ["points at the screen", "laughs"]
    talk = [e["text"] for e in d["events"] if e["kind"] == "talk"]
    assert talk == ["so", "there", "no"]


def test_unclosed_description_is_reported_and_not_read():
    d = parse("1 A:  so ((points\n2 B:  no\n3 A:  yes")
    assert [e["text"] for e in d["events"] if e["kind"] == "talk"] == ["so", "no", "yes"]
    assert any("never closed" in w["message"] for w in d["warnings"])
