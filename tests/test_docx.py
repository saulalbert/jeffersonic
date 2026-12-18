"""Word input. Real Word transcripts were not available, so these files are
written by the tests themselves."""

from pathlib import Path

from jeffersonic import parse_file
from jeffersonic.rtf import read_rtf_file

from .conftest import EXTRACT
from .docx_helper import make_docx


def plain(line):
    return [(c, False) for c in line]


def test_extract_as_docx_matches_plain_text(tmp_path):
    lines = EXTRACT.read_text("utf-8").splitlines()
    p = tmp_path / "extract.docx"
    make_docx(p, [plain(l) for l in lines], tab_pos=720, size=24)
    assert parse_file(p).to_dict() == parse_file(EXTRACT).to_dict()


def test_underline_runs_become_stress(tmp_path):
    p = tmp_path / "u.docx"
    make_docx(p, [plain("1 A:  we ") + [("d", True), ("i", True), ("d", True)] + plain(" go")])
    (e,) = parse_file(p).to_dict()["events"]
    (f,) = [f for f in e["features"] if f["type"] == "stress"]
    assert e["text"][f["start"]:f["end"]] == "did"


def test_table_layout(tmp_path):
    p = tmp_path / "t.docx"
    make_docx(p, [], table_rows=[
        [plain("1"), plain("A:"), plain("so did you ring them?")],
        [plain("2"), plain(""), plain("(0.7)")],
        [plain("3"), plain("B:"), plain("We:ll")],
    ])
    d = parse_file(p).to_dict()
    assert [(e["line"], e["speaker"], e["kind"]) for e in d["events"]] == [
        (1, "A", "talk"), (2, None, "pause"), (3, "B", "talk")]


def test_nicky_morgan_as_docx_matches_rtf(tmp_path, rtf_path):
    """The same transcript, laid out as Word would hold it, parses identically."""
    lines, _ = read_rtf_file(rtf_path)
    p = tmp_path / "nm.docx"
    make_docx(p, lines, tab_pos=1728, size=18)
    assert parse_file(p).to_dict() == parse_file(rtf_path).to_dict()
