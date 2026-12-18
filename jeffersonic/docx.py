"""Read a Word (.docx) transcript as lines of (character, underlined).

Each paragraph is a line, and so is each manual line break inside one. A table
row becomes one line with its cells joined by tabs, so a transcript laid out as
| number | speaker | talk | reads like the plain-text layout.

Underlining is read from each run's formatting, including a character style
that underlines. Word's automatic line numbers are not part of the text, so
when they are used the parser numbers lines itself.
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _underlined(rpr, char_styles: dict[str, bool], default: bool = False) -> bool:
    if rpr is None:
        return default
    u = rpr.find(W + "u")
    if u is not None:
        return u.get(W + "val", "single") != "none"
    st = rpr.find(W + "rStyle")
    if st is not None:
        return char_styles.get(st.get(W + "val"), default)
    return default


def _paragraph(p, char_styles, out_lines):
    line = out_lines[-1]
    for el in p.iter():
        tag = el.tag
        if tag == W + "r":
            ul = _underlined(el.find(W + "rPr"), char_styles)
            for child in el:
                ct = child.tag
                if ct == W + "t" and child.text:
                    line.extend((c, ul and not c.isspace()) for c in child.text)
                elif ct == W + "tab":
                    line.append(("\t", False))
                elif ct in (W + "br", W + "cr"):
                    out_lines.append([])
                    line = out_lines[-1]
                elif ct == W + "noBreakHyphen":
                    line.append(("-", ul))
                elif ct == W + "sym":
                    try:
                        line.append((chr(int(child.get(W + "char"), 16)), ul))
                    except (TypeError, ValueError):
                        pass


def read_docx(path: str | Path) -> tuple[list[list[tuple[str, bool]]], int]:
    """Return (lines, tab width in characters)."""
    with zipfile.ZipFile(path) as z:
        doc = ET.fromstring(z.read("word/document.xml"))
        styles = ET.fromstring(z.read("word/styles.xml")) if "word/styles.xml" in z.namelist() else None
        settings = ET.fromstring(z.read("word/settings.xml")) if "word/settings.xml" in z.namelist() else None

    char_styles: dict[str, bool] = {}
    font_half_points = 24
    if styles is not None:
        for st in styles.iter(W + "style"):
            if st.get(W + "type") == "character":
                char_styles[st.get(W + "styleId")] = _underlined(st.find(W + "rPr"), {})
        sz = styles.find(f"{W}docDefaults/{W}rPrDefault/{W}rPr/{W}sz")
        if sz is not None:
            font_half_points = int(sz.get(W + "val", 24))
    default_tab = 720
    if settings is not None:
        dt = settings.find(W + "defaultTabStop")
        if dt is not None:
            default_tab = int(dt.get(W + "val", 720))

    body = doc.find(W + "body")
    lines: list[list[tuple[str, bool]]] = []
    first_tab = None
    run_size = None
    for block in body:
        if block.tag == W + "p":
            lines.append([])
            _paragraph(block, char_styles, lines)
            if first_tab is None:
                t = block.find(f"{W}pPr/{W}tabs/{W}tab")
                if t is not None:
                    first_tab = int(t.get(W + "pos", 0)) or None
            if run_size is None:
                sz = block.find(f".//{W}rPr/{W}sz")
                if sz is not None:
                    run_size = int(sz.get(W + "val"))
        elif block.tag == W + "tbl":
            for tr in block.iter(W + "tr"):
                lines.append([])
                for i, tc in enumerate(tr.iter(W + "tc")):
                    if i:
                        lines[-1].append(("\t", False))
                    for p in tc.iter(W + "p"):
                        _paragraph(p, char_styles, lines)

    size = run_size or font_half_points
    char_twips = size / 2 * 0.6 * 20  # monospaced font, 0.6 em per character
    tab_width = max(1, round((first_tab or default_tab) / char_twips))
    return lines, tab_width
