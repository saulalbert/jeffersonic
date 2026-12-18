"""A small RTF reader that keeps only what a Jeffersonian transcript needs.

It returns the document as lines of characters, each flagged as underlined or
not. Fonts, colours and layout are discarded. Unicode escapes (``\\u8593?`` for
the up arrow, ``\\u163?`` for the pound sign) and code-page escapes are decoded.
"""

from __future__ import annotations

from dataclasses import dataclass

# Destination groups whose content is not document text.
_SKIP_DESTINATIONS = {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "header",
    "footer", "headerl", "headerr", "footerl", "footerr", "listtable",
    "listoverridetable", "rsidtbl", "xmlnstbl", "mmathPr", "generator",
    "themedata", "colorschememapping", "datastore", "latentstyles", "pgptbl",
    "upr", "filetbl", "revtbl", "field", "fldinst", "bkmkstart", "bkmkend",
    "pn", "pntext", "pntxta", "pntxtb", "pnseclvl", "expandedcolortbl",
}


@dataclass
class _State:
    ul: bool = False
    uc: int = 1
    skip: bool = False


def read_rtf(data: str) -> list[list[tuple[str, bool]]]:
    """Return a list of lines; each line is a list of (character, underlined)."""
    return read_rtf_with_layout(data)[0]


def read_rtf_with_layout(data: str) -> tuple[list[list[tuple[str, bool]]], int]:
    """Like read_rtf, but also return the tab width in characters.

    Overlap brackets are aligned by column, so the parser needs to know where
    a tab lands. This uses the first tab stop (``\\txN``) and font size
    (``\\fsN``), assuming a monospaced font whose characters are 0.6 em wide.
    """
    first_tx = None
    font_half_points = None
    lines: list[list[tuple[str, bool]]] = [[]]
    stack: list[_State] = []
    st = _State()
    i = 0
    n = len(data)
    pending_skip = 0  # characters to skip after a \u escape
    group_start = False  # True straight after "{"

    def emit(ch: str) -> None:
        nonlocal pending_skip
        if pending_skip:
            pending_skip -= 1
            return
        if st.skip:
            return
        if ch == "\n":
            lines.append([])
        else:
            lines[-1].append((ch, st.ul))

    while i < n:
        c = data[i]
        if c == "{":
            stack.append(_State(st.ul, st.uc, st.skip))
            group_start = True
            pending_skip = 0
            i += 1
            continue
        if c == "}":
            if stack:
                st = stack.pop()
            group_start = False
            pending_skip = 0
            i += 1
            continue
        if c == "\\":
            i += 1
            if i >= n:
                break
            c2 = data[i]
            if c2 == "*":
                if group_start:
                    st.skip = True
                i += 1
                continue
            group_start_here = group_start
            group_start = False
            if c2 in "\\{}":
                emit(c2)
                i += 1
                continue
            if c2 in "\r\n":  # Cocoa writes "\\" + newline for a paragraph
                if pending_skip:
                    pending_skip = 0
                emit("\n")
                i += 1
                continue
            if c2 == "'":
                hexpair = data[i + 1:i + 3]
                i += 3
                try:
                    emit(bytes([int(hexpair, 16)]).decode("cp1252"))
                except (ValueError, UnicodeDecodeError):
                    pass
                continue
            if c2 == "~":
                emit(" ")
                i += 1
                continue
            if c2 == "_":
                emit("-")
                i += 1
                continue
            if c2 == "-":
                i += 1
                continue
            if not c2.isalpha():
                i += 1
                continue
            # control word
            j = i
            while j < n and data[j].isalpha():
                j += 1
            word = data[i:j]
            k = j
            if k < n and (data[k] == "-" or data[k].isdigit()):
                k += 1
                while k < n and data[k].isdigit():
                    k += 1
            param = data[j:k]
            if k < n and data[k] == " ":
                k += 1
            i = k
            if group_start_here and word in _SKIP_DESTINATIONS:
                st.skip = True
                continue
            if word == "tx" and first_tx is None and param:
                first_tx = int(param)
            elif word == "fs" and not st.skip and param:
                font_half_points = int(param)
            if word in ("par", "line"):
                pending_skip = 0
                emit("\n")
            elif word == "tab":
                emit("\t")
            elif word == "ul":
                st.ul = param != "0"
            elif word in ("ulnone", "plain"):
                st.ul = False
            elif word in ("uld", "uldb", "ulw", "ulth", "uldash", "ulwave"):
                st.ul = True
            elif word == "uc":
                st.uc = int(param or 1)
            elif word == "u":
                code = int(param or 0)
                if code < 0:
                    code += 65536
                pending_skip = 0
                emit(chr(code))
                pending_skip = st.uc
            continue
        group_start = False
        if c in "\r\n":
            i += 1
            continue
        emit(c)
        i += 1

    tab_width = 8
    if first_tx and font_half_points:
        char_twips = font_half_points / 2 * 0.6 * 20
        tab_width = max(1, round(first_tx / char_twips))
    return lines, tab_width


def read_rtf_file(path: str) -> tuple[list[list[tuple[str, bool]]], int]:
    with open(path, "rb") as f:
        raw = f.read()
    return read_rtf_with_layout(raw.decode("latin-1"))
