"""Turn a transcript file into numbered lines with speaker labels.

Accepted layouts (one line per transcript line):

    Example 1                                   <- title: not read out
    01 A:  So did you (.) did you ring them?
    02     (0.7)
    03 and then she said:                       <- A is still speaking
      3 Susanna:<TAB>Okay. .hhh let's talk

Rules (agreed with Saul, 17 Dec 2026):

* When the transcript has line numbers, only numbered lines are read. Lines
  before the first numbered line are the title; other unnumbered lines are
  skipped. The line number itself is never part of the talk. A number may be
  followed by "." or ")" and by any white space, including non-breaking spaces.
* A line without a speaker label continues the last labelled speaker.
* A speaker label is a short name followed by a colon. Because stretched
  words also end in colons ("the: (0.2) truth", "and then she said:"), a
  candidate only counts as a label when it looks like one: it starts with a
  capital, has talk after it, and either is followed by a tab or two or more
  spaces (as aligned transcripts are), or labels the same speaker on another
  line, or the transcript never aligns its labels.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_NUM = re.compile(r"^\s*(\d{1,5})[.)]?(?=\s|$)")
# a candidate label: a name with no transcription symbols, then a colon
_LABEL = re.compile(r"^([A-Za-z\u00C0-\u024F][^:\t\[\]()=°<>↑↓#£.,?!]{0,24}?):(?=\s|$)")


@dataclass
class Ch:
    """One character of the transcript, with where it came from."""

    c: str
    ul: bool
    line: int
    col: int


@dataclass
class RawLine:
    number: int          # the transcript's own line number, or file line
    speaker: str | None  # label on this line, if any
    chars: list[Ch] = field(default_factory=list)  # the body, after the label

    @property
    def text(self) -> str:
        return "".join(ch.c for ch in self.chars)


def _columns(chars: list[tuple[str, bool]], tab_width: int) -> list[int]:
    cols = []
    col = 0
    for c, _ in chars:
        cols.append(col)
        if c == "\t":
            col = (col // tab_width + 1) * tab_width
        else:
            col += 1
    return cols


COMBINING_LOW_LINE = "\u0332"


def _apply_combining_underline(chars: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    """Plain text: a combining low line (U+0332) underlines the character before it."""
    out: list[tuple[str, bool]] = []
    for c, ul in chars:
        if c == COMBINING_LOW_LINE:
            if out:
                out[-1] = (out[-1][0], True)
            continue
        out.append((c, ul))
    return out


@dataclass
class Document:
    lines: list[RawLine]
    title: list[str] = field(default_factory=list)    # lines before the first numbered line
    skipped: list[dict] = field(default_factory=list)  # other lines that are not read


@dataclass
class _Pre:
    index: int
    number: int | None
    chars: list[tuple[str, bool]]
    cols: list[int]
    start: int           # index of the first character after the number and white space
    gap: int             # columns between the line start (or number) and the text
    name: str | None = None
    label_end: int = 0   # index just after the colon
    sep: str = ""        # white space after the colon
    after: str = ""      # text after the label


def _looks_like_name(name: str) -> bool:
    words = name.split()
    return 1 <= len(words) <= 3 and name[0].isupper()


def split_document(lines: list[list[tuple[str, bool]]], tab_width: int = 8) -> Document:
    doc = Document([])
    pre: list[_Pre] = []
    for idx, chars in enumerate(lines, start=1):
        chars = _apply_combining_underline(chars)
        text = "".join(c for c, _ in chars)
        if not text.strip():
            continue
        cols = _columns(chars, tab_width)
        pre.append(_Pre(idx, None, chars, cols, 0, 0))

    # numbered mode: at least two lines start with a number
    # numbered mode: two or more lines start with a number, or every line from
    # the first numbered one on does (a one-line transcript)
    flags = [bool(_NUM.match("".join(c for c, _ in p.chars))) for p in pre]
    first = flags.index(True) if True in flags else None
    numbered = first is not None and (sum(flags) >= 2 or all(flags[first:]))
    for p in pre:
        text = "".join(c for c, _ in p.chars)
        pos = 0
        if numbered:
            m = _NUM.match(text)
            if m:
                p.number = int(m.group(1))
                pos = m.end()
        origin = p.cols[pos] if pos < len(p.cols) else 0
        while pos < len(text) and text[pos].isspace():
            pos += 1
        p.start = pos
        p.gap = (p.cols[pos] if pos < len(p.cols) else origin) - origin
        lm = _LABEL.match(text[pos:])
        if lm:
            p.name = lm.group(1).strip()
            p.label_end = pos + lm.end()
            rest = text[p.label_end:]
            p.sep = rest[:len(rest) - len(rest.lstrip())]
            p.after = rest.strip()

    # which candidates are labels
    def aligned(p):
        return "\t" in p.sep or len(p.sep) >= 2

    cands = [p for p in pre if p.name and _looks_like_name(p.name) and p.after
             and (p.number is not None or not numbered)]
    counts: dict[str, int] = {}
    for p in cands:
        counts[p.name] = counts.get(p.name, 0) + 1
    any_aligned = any(aligned(p) for p in cands)
    labels = [p for p in cands if aligned(p) or counts[p.name] >= 2 or not any_aligned]
    # a label is never indented further than the other labels
    if labels:
        label_gap = min(p.gap for p in labels)
        labels = [p for p in labels if p.gap <= label_gap + 1]
    label_ids = {id(p) for p in labels}
    known = {p.name for p in labels}
    # a known speaker's name with nothing after it ("A:" alone on a line) is a label too
    for p in pre:
        if p.name in known and not p.after and (p.number is not None or not numbered):
            label_ids.add(id(p))

    seen_start = False
    for p in pre:
        text = "".join(c for c, _ in p.chars)
        is_label = id(p) in label_ids
        if numbered and p.number is None:
            if not seen_start:
                doc.title.append(text.strip())
            else:
                doc.skipped.append({"line": None, "text": text.strip(),
                                    "message": "Line without a line number; not read out"})
            continue
        if not numbered and not seen_start and not is_label:
            # without line numbers, anything before the first speaker label is the title
            doc.title.append(text.strip())
            continue
        seen_start = True
        number = p.number if p.number is not None else p.index
        speaker = p.name if is_label else None
        pos = p.label_end if is_label else p.start
        while pos < len(text) and text[pos].isspace():
            pos += 1
        body = [Ch(c, ul, number, p.cols[i]) for i, (c, ul) in enumerate(p.chars) if i >= pos]
        while body and body[-1].c.isspace():
            body.pop()
        if not body and speaker is None:
            continue
        doc.lines.append(RawLine(number, speaker, body))
    return doc


def split_lines(
    lines: list[list[tuple[str, bool]]],
    tab_width: int = 8,
) -> list[RawLine]:
    """Split decoded lines into RawLine records (see split_document)."""
    return split_document(lines, tab_width).lines
