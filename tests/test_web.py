"""The web page's API (step 4), with test tones only: nothing is sent anywhere."""

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from jeffersonic import web  # noqa: E402

from .conftest import EXTRACT  # noqa: E402
from .docx_helper import make_docx  # noqa: E402

client = TestClient(web.app)


def _check(text=None, file=None):
    if file:
        return client.post("/api/transcript", files={"file": file})
    return client.post("/api/transcript", data={"text": text})


def test_page_and_settings():
    assert "JefferSonic" in client.get("/").text
    s = client.get("/api/settings").json()
    assert "[timing]" in s["text"] and "fake" in s["engines"]


def test_paste_parse_render_and_audio():
    r = _check(EXTRACT.read_text("utf-8"))
    assert r.status_code == 200, r.text
    d = r.json()
    assert [l["number"] for l in d["lines"]] == list(range(1, 14))
    assert d["lines"][5]["text"].index("[") == d["lines"][4]["text"].index("[")
    assert 2 not in d["takeable"] and 5 in d["takeable"]
    out = client.post("/api/render", json={"doc": d["doc"], "engine": "fake"}).json()
    assert out["length"] > 10
    # every line is heard at some point; the overlap (line 6) falls inside line 5
    assert set(map(int, out["spans"])) == set(range(1, 14))
    s5, s6 = out["spans"]["5"], out["spans"]["6"]
    assert s5[0] < s6[0] < s6[1] <= s5[1] + 0.01
    wav = client.get(out["audio"])
    assert wav.status_code == 200 and wav.content[:4] == b"RIFF"


def test_hosted_engine_needs_consent():
    d = _check(EXTRACT.read_text("utf-8")).json()
    r = client.post("/api/render", json={"doc": d["doc"], "engine": "elevenlabs"})
    assert r.status_code == 400 and "ElevenLabs" in r.json()["detail"]


def test_combining_underline_and_docx(tmp_path):
    d = _check("01 A:  I r\u0332e\u0332ally did\n").json()
    assert d["lines"][0]["text"] == "01 A:  I really did"
    assert d["lines"][0]["underline"] == [[9, 11]]
    p = tmp_path / "t.docx"
    make_docx(p, [[(c, False) for c in "01 A:\tHello"], [(c, c == "N") for c in "02 B:\tNo."]])
    d = _check(file=("t.docx", p.read_bytes())).json()
    assert d["lines"][1]["underline"] and d["speakers"] == ["A", "B"]


def test_unsupported_files_are_explained():
    for name, data in [("x.cha", b"@Begin"), ("x.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1rest"),
                       ("x.docx", b"PK\x03\x04broken")]:
        r = _check(file=(name, data))
        assert r.status_code == 415, (name, r.text)
    assert _check("").status_code == 400


def test_forgotten_document():
    r = client.post("/api/render", json={"doc": "nope", "engine": "fake"})
    assert r.status_code == 404


def test_voice_choice():
    s = client.get("/api/settings").json()
    assert any(v["name"] == "Alice" for v in s["voices"])
    d = _check(EXTRACT.read_text("utf-8")).json()
    assert set(d["default_voices"]) == {"A", "B"}
    assert d["default_voices"]["A"] != d["default_voices"]["B"]
    ok = client.post("/api/render", json={"doc": d["doc"], "engine": "fake",
                                          "voices": {"B": "onwK4e9ZLuTAKqWW03F9"}})
    assert ok.status_code == 200
    bad = client.post("/api/render", json={"doc": d["doc"], "engine": "fake",
                                           "voices": {"B": "../../x"}})
    assert bad.status_code == 400
    assert client.get("/api/preview/not%20an%20id").status_code in (400, 404)


def test_title_and_unnumbered_lines_are_marked():
    d = _check("Example 1\n01 A:  Hello\nnote to self\n02 B:  Hi\n").json()
    assert [(l["number"], l.get("unread")) for l in d["lines"]] == [
        (None, "title"), (1, None), (None, "skipped"), (2, None)]
    assert d["title"] == ["Example 1"] and d["skipped"][0]["text"] == "note to self"
