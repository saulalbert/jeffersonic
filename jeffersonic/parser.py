"""Parse a Jeffersonian transcript into a list of timed events.

Output (see ``Transcript.to_dict``)::

    {
      "speakers": [...],
      "events": [ {id, line, lines, speaker, kind, text, notation,
                   features, timing, [duration]} ... ],
      "overlaps": [ {id, parts: [{bracket, speaker, line, open, close}]} ],
      "warnings": [ {line, message} ]
    }

Event kinds: talk, pause, breath, click, laughter, comment.

Positions inside an event are character offsets into its ``text``. Events
without text (breaths, clicks, laughter, pauses) count as one unit long, so
position 0 is their start and 1 their end.

Timing is one of:

* ``{"type": "after", "after": [ids], "gap": seconds, "reason": ...}``: start
  ``gap`` seconds after the latest end of the listed events.
* ``{"type": "overlap", "overlap": id, "event": id, "char": n}``: start when
  the event ``event`` reaches character ``char`` (the first speaker's ``[``).
"""

from __future__ import annotations

import re
import tomllib
import zipfile
from xml.etree import ElementTree as ET
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from .lines import Ch, RawLine, split_document
from .docx import read_docx
from .rtf import read_rtf_with_layout


# --------------------------------------------------------------------------
# settings

def load_settings(path: str | Path | None = None) -> dict:
    """Load settings.toml (the packaged one unless a path is given)."""
    if path is None:
        text = resources.files("jeffersonic").joinpath("settings.toml").read_text("utf-8")
    else:
        text = Path(path).read_text("utf-8")
    return tomllib.loads(text)


# --------------------------------------------------------------------------
# overlap brackets: pairing across lines

@dataclass
class Bracket:
    id: str
    speaker: str | None
    line: int
    col: int
    group: str | None = None
    role: str = "first"  # "first" (the talk being overlapped) or "second"
    closed: bool = False


def _pair_brackets(lines: list[RawLine], warnings: list, tolerance: int = 2, window: int = 3):
    """Give each [ and ] an id, and group the [ that open the same overlap.

    A [ is paired with an unmatched [ from another speaker on one of the
    previous ``window`` lines, preferring the one in the closest column.
    A third speaker joining an overlap at the same point joins its group.
    """
    brackets: dict[str, Bracket] = {}
    groups: dict[str, list[str]] = {}
    pending: list[Bracket] = []
    open_stack: dict[str | None, list[Bracket]] = {}
    counter = 0
    speaker = None
    for ln in lines:
        if ln.speaker is not None:
            speaker = ln.speaker
            # a ] can only close a [ from the same turn
            open_stack[speaker] = []
        new_pending = []
        # expire old pending brackets
        for b in list(pending):
            if ln.number - b.line > window:
                warnings.append({"line": b.line, "message":
                                 "Overlap bracket [ has no matching [ from another speaker"})
                pending.remove(b)
        for ch in ln.chars:
            if ch.c == "[":
                counter += 1
                b = Bracket(f"b{counter}", speaker, ln.number, ch.col)
                brackets[b.id] = b
                ch.bracket = b.id  # type: ignore[attr-defined]
                open_stack.setdefault(speaker, []).append(b)
                cands = [p for p in pending if p.speaker != speaker and p.line < ln.number]
                near = sorted((abs(p.col - b.col), i, p) for i, p in enumerate(cands)
                              if abs(p.col - b.col) <= tolerance)
                if near:
                    p = near[0][2]
                    _join(p, b, groups)
                    pending.remove(p)
                    continue
                joined = False
                for gid, members in reversed(list(groups.items())):
                    first = brackets[members[0]]
                    if ln.number - first.line > window:
                        continue
                    if any(brackets[m].speaker == speaker for m in members):
                        continue
                    if any(abs(brackets[m].col - b.col) <= tolerance for m in members):
                        b.group = gid
                        b.role = "second"
                        members.append(b.id)
                        joined = True
                        break
                if joined:
                    continue
                if cands:
                    p = cands[0]
                    warnings.append({"line": ln.number, "message":
                                     f"Overlap bracket [ is not aligned with its partner on line {p.line}; "
                                     "paired by order instead"})
                    _join(p, b, groups)
                    pending.remove(p)
                    continue
                new_pending.append(b)
            elif ch.c == "]":
                stack = open_stack.get(speaker) or []
                if not stack:
                    warnings.append({"line": ln.number, "message":
                                     "Closing bracket ] with no opening [ from this speaker; ignored"})
                    ch.bracket = None  # type: ignore[attr-defined]
                    continue
                b = stack.pop()
                b.closed = True
                ch.bracket = b.id  # type: ignore[attr-defined]
        pending.extend(new_pending)
    for b in pending:
        warnings.append({"line": b.line, "message":
                         "Overlap bracket [ has no matching [ from another speaker"})
    for b in brackets.values():
        if not b.closed:
            warnings.append({"line": b.line, "message":
                             "Overlap bracket [ is never closed with ]; the end of the overlap is not known"})
    return brackets, groups


def _join(first: Bracket, second: Bracket, groups: dict) -> None:
    if first.group is None:
        gid = f"o{len(groups) + 1}"
        first.group = gid
        first.role = "first"
        groups[gid] = [first.id]
    second.group = first.group
    second.role = "second"
    groups[first.group].append(second.id)


# --------------------------------------------------------------------------
# tokenising one line

_TOKEN = re.compile(
    r"(?P<comment>\(\(.*?(?:\)\)|$))"
    r"|(?P<pause>\((?P<dur>\d*\.\d+|\d+|\.)\))"
    r"|(?P<latch>=+)"
    r"|(?P<open>\[)"
    r"|(?P<close>\])"
    r"|(?P<ws>\s+)"
    r"|(?P<chunk>(?:(?!\(\(|\((?:\d*\.\d+|\d+|\.)\))[^\s\[\]=])+)"
)

_LEAD = set("#£°<>↑↓")
_TRAIL_MARKS = set("#£°<>")
_TRAIL_PUNCT = set(".,?¿!")
_BREATH = re.compile(r"^(?:\.[hH]+|[hH]{2,})-?$")
_CLICK = re.compile(r"^\.(?![hH])[a-zA-Z]{1,4}-?$")
_LAUGH = re.compile(r"^(?i:m?(?:h[aeiou]){2,}h?|hah|heh|hih|hoh|ha)-?$")


@dataclass
class Tok:
    kind: str           # comment pause latch open close ws text sound
    chars: list[Ch]
    value: object = None


def _tokenise(ln: RawLine) -> list[Tok]:
    text = ln.text
    toks: list[Tok] = []
    for m in _TOKEN.finditer(text):
        chars = ln.chars[m.start():m.end()]
        kind = m.lastgroup
        if kind == "pause":
            d = m.group("dur")
            toks.append(Tok("pause", chars, None if d == "." else float(d)))
        elif kind == "comment":
            body = m.group()[2:]
            body = body[:-2] if body.endswith("))") else body
            toks.append(Tok("comment", chars, body.strip()))
        elif kind == "latch":
            toks.append(Tok("latch", chars, len(m.group())))
        elif kind == "open":
            toks.append(Tok("open", chars, getattr(chars[0], "bracket", None)))
        elif kind == "close":
            toks.append(Tok("close", chars, getattr(chars[0], "bracket", None)))
            if m.end() < len(text) and text[m.end()] == "[":
                # "][" : two overlaps side by side, with a word boundary between
                toks.append(Tok("ws", [Ch(" ", False, ln.number, -1)]))
        elif kind == "ws":
            toks.append(Tok("ws", chars))
        elif kind == "chunk":
            toks.extend(_classify_chunk(chars))
    return toks


def _classify_chunk(chars: list[Ch]) -> list[Tok]:
    a, b = 0, len(chars)
    while a < b and chars[a].c in _LEAD:
        a += 1
    z = b
    while z > a and (chars[z - 1].c in _TRAIL_MARKS or chars[z - 1].c in _TRAIL_PUNCT):
        z -= 1
    core = "".join(ch.c for ch in chars[a:z])
    kind = None
    if _BREATH.match(core):
        kind = "breath"
    elif _CLICK.match(core):
        kind = "click"
    elif _LAUGH.match(core):
        kind = "laughter"
    if kind is None:
        return [Tok("text", chars)]
    out = []
    if a:
        out.append(Tok("text", chars[:a]))
    trail = chars[z:]
    punct = [ch for ch in trail if ch.c in _TRAIL_PUNCT]
    marks = [ch for ch in trail if ch.c in _TRAIL_MARKS]
    out.append(Tok("sound", chars[a:z], {"kind": kind, "core": core, "punct": punct}))
    if marks:
        out.append(Tok("text", marks))
    return out


# --------------------------------------------------------------------------
# building events

@dataclass
class Marker:
    """An overlap bracket waiting to be given a position in an event."""

    kind: str  # "open" or "close"
    bracket: str
    ch: Ch


@dataclass
class _Range:
    name: str
    start_event: str | None
    start: int
    feats: list = field(default_factory=list)


@dataclass
class _Turn:
    speaker: str | None
    last: str | None = None
    ranges: dict = field(default_factory=dict)


_RANGE_NAMES = {"#": "creak", "£": "smile", "°": "quiet", "°°": "very_quiet"}
_INTONATION = {".": "falling", ",": "continuing", "?": "rising", "¿": "rise_mid", "!": "animated"}
_KNOWN_TEXT = set("'’\"“”‘;")


class Transcript:
    def __init__(self, settings: dict):
        self.settings = settings
        self.events: list[dict] = []
        self.by_id: dict[str, dict] = {}
        self.warnings: list[dict] = []
        self.brackets: dict[str, Bracket] = {}
        self.groups: dict[str, list[str]] = {}
        self.positions: dict[str, dict] = {}  # bracket id -> {"open":..., "close":...}
        self.speakers: list[str] = []
        self.title: list[str] = []
        self.skipped: list[dict] = []

    def to_dict(self) -> dict:
        overlaps = []
        for gid, members in self.groups.items():
            parts = []
            for m in members:
                b = self.brackets[m]
                pos = self.positions.get(m, {})
                parts.append({"bracket": m, "role": b.role, "speaker": b.speaker, "line": b.line,
                              "open": pos.get("open"), "close": pos.get("close")})
            overlaps.append({"id": gid, "parts": parts})
        return {"title": self.title, "speakers": self.speakers, "events": self.events,
                "overlaps": overlaps, "warnings": self.warnings, "skipped": self.skipped}


class _Builder:
    def __init__(self, tr: Transcript):
        self.tr = tr
        t = tr.settings.get("timing", {})
        self.micropause = float(t.get("micropause", 0.1))
        self.line_gap = float(t.get("line_gap", 0.2))
        self.within_gap = float(t.get("within_turn_gap", 0.0))
        self.latch_gap = float(t.get("latch_gap", 0.0))
        self.frontier: list[str] = []
        self.turn: _Turn | None = None
        self.resume_speaker: str | None = None
        self.buf: list = []
        self.pending_markers: list[Marker] = []
        self.next_gap: tuple[float, str] | None = None
        self.pending_overlap: str | None = None
        self.last_sounding_kind: str | None = None
        self.n = 0

    # -- helpers ---------------------------------------------------------
    def warn(self, line, msg):
        self.tr.warnings.append({"line": line, "message": msg})

    def _new_id(self):
        self.n += 1
        return f"e{self.n}"

    def _emit(self, kind: str, line_nums: list[int], text: str = "", features=None,
              notation: str = "", **extra) -> dict:
        eid = self._new_id()
        speaker = self.turn.speaker if self.turn else None
        ev = {"id": eid, "line": line_nums[0] if line_nums else None,
              "lines": sorted(set(line_nums)), "speaker": speaker, "kind": kind,
              "text": text, "notation": notation, "features": features or []}
        ev.update(extra)
        # timing
        if self.pending_overlap and kind != "comment":
            ev["timing"] = {"type": "overlap", "bracket": self.pending_overlap,
                            "overlap": self.tr.brackets[self.pending_overlap].group}
            self.pending_overlap = None
            # nobody overlaps themselves: the speaker's earlier talk has ended
            self.frontier = [f for f in self.frontier if self.tr.by_id[f]["speaker"] != speaker
                             or speaker is None]
            self.frontier.append(eid)
            self.next_gap = None
        else:
            if self.last_sounding_kind is None:
                gap, reason = 0.0, "start"
            elif self.next_gap is not None:
                gap, reason = self.next_gap
            elif kind in ("pause", "comment") or self.last_sounding_kind == "pause":
                gap, reason = 0.0, "after pause" if self.last_sounding_kind == "pause" else "pause"
            elif self.turn and self.turn.last:
                gap, reason = self.within_gap, "same turn"
            else:
                gap, reason = self.line_gap, "new turn"
            if self.turn and self.turn.last:
                after = [self.turn.last]
                if self.turn.last in self.frontier:
                    self.frontier[self.frontier.index(self.turn.last)] = eid
                else:
                    self.frontier.append(eid)
            else:
                after = list(self.frontier)
                self.frontier = [eid]
            ev["timing"] = {"type": "after", "after": after, "gap": gap, "reason": reason}
            if kind != "comment":
                self.next_gap = None
        if self.turn:
            self.turn.last = eid
            if kind != "comment":
                for r in self.turn.ranges.values():
                    if r.start_event is None:
                        r.start_event, r.start = eid, 0
        if kind != "comment":
            self.last_sounding_kind = kind
        self.tr.events.append(ev)
        self.tr.by_id[eid] = ev
        # markers waiting for an event start here
        for mk in self.pending_markers:
            self._place(mk, eid, 0)
        self.pending_markers = []
        # sounds made inside an open range (creak, smile voice...) carry it
        if kind in ("breath", "click", "laughter") and self.turn:
            for r in self.turn.ranges.values():
                f = {"type": r.name, "start": 0, "end": 1}
                ev["features"].append(f)
                r.feats.append((eid, f))
        return ev

    def _place(self, mk: Marker, eid: str, char: int):
        self.tr.positions.setdefault(mk.bracket, {})[mk.kind] = {"event": eid, "char": char}

    # -- turns -----------------------------------------------------------
    def start_turn(self, speaker):
        self.end_turn()
        self.turn = _Turn(speaker)
        if speaker is not None and speaker not in self.tr.speakers:
            self.tr.speakers.append(speaker)

    def end_turn(self):
        self.flush()
        t = self.turn
        if t is None:
            return
        if self.pending_markers:
            if t.last:
                ev = self.tr.by_id[t.last]
                end = len(ev["text"]) if ev["kind"] == "talk" else 1
                for mk in self.pending_markers:
                    self._place(mk, t.last, end)
            self.pending_markers = []
        for r in list(t.ranges.values()):
            if r.name == "slow":
                # a "<" never closed is a jump start (left push), not slow talk
                for eid, f in r.feats:
                    self.tr.by_id[eid]["features"].remove(f)
                if r.start_event:
                    self.tr.by_id[r.start_event]["features"].append(
                        {"type": "jump_start", "char": r.start})
                else:
                    self.warn(None, "Unclosed < could not be placed")
            else:
                ln = None
                if r.start_event:
                    ln = self.tr.by_id[r.start_event]["line"]
                self.warn(ln, f"'{_symbol_for(r.name)}' ({r.name}) is opened but never closed in this turn; "
                              "applied to the end of the turn")
        t.ranges = {}
        self.resume_speaker = t.speaker
        self.turn = None

    # -- tokens ----------------------------------------------------------
    def line(self, ln: RawLine, toks: list[Tok]):
        standalone = all(t.kind in ("pause", "comment", "ws") for t in toks)
        if ln.speaker is not None:
            self.start_turn(ln.speaker)
        elif standalone:
            self.end_turn()
        else:
            if self.turn is None:
                if self.resume_speaker is None:
                    self.warn(ln.number, "Talk before any speaker label")
                self.start_turn(self.resume_speaker)
            elif self.buf:
                self.buf.append(Ch(" ", False, ln.number, -1))
        for t in toks:
            getattr(self, "tok_" + t.kind)(t, ln)

    def tok_ws(self, t, ln):
        if self.turn is not None:
            self.buf.append(t.chars[0])

    def tok_text(self, t, ln):
        self.buf.extend(t.chars)

    def tok_open(self, t, ln):
        bid = t.value
        b = self.tr.brackets[bid]
        mk = Marker("open", bid, t.chars[0])
        if b.role == "second":
            self.flush()
            self.pending_overlap = bid
            self.pending_markers.append(mk)
        else:
            self.buf.append(mk)

    def tok_close(self, t, ln):
        bid = t.value
        if bid is None:
            return
        mk = Marker("close", bid, t.chars[0])
        if any(isinstance(x, Ch) and not x.c.isspace() for x in self.buf) or any(
                isinstance(x, Marker) for x in self.buf):
            self.buf.append(mk)
        elif self.turn and self.turn.last:
            ev = self.tr.by_id[self.turn.last]
            self._place(mk, ev["id"], len(ev["text"]) if ev["kind"] == "talk" else 1)
        else:
            self.pending_markers.append(mk)

    def tok_pause(self, t, ln):
        self.flush()
        if t.value is None:
            self._emit("pause", [ln.number], notation="(.)", duration=self.micropause, micro=True)
        else:
            self._emit("pause", [ln.number], notation=f"({t.value})", duration=t.value, micro=False)

    def tok_comment(self, t, ln):
        self.flush()
        self._emit("comment", [ln.number], text=t.value, notation=f"(({t.value}))")

    def tok_latch(self, t, ln):
        self.flush()
        if self.turn and self.turn.last and self.next_gap is None:
            self.tr.by_id[self.turn.last]["features"].append({"type": "latch", "where": "end"})
        if t.value > 2:
            self.warn(ln.number, f"{'=' * t.value} read as a latch")
        self.next_gap = (self.latch_gap, "latch")

    def tok_sound(self, t, ln):
        self.flush()
        info = t.value
        core = info["core"]
        feats = []
        cut = core.endswith("-")
        core = core.rstrip("-")
        if info["kind"] == "breath":
            n = core.lower().count("h")
            feats.append({"type": "inbreath" if core.startswith(".") else "outbreath", "length": n})
            text = ""
        elif info["kind"] == "click":
            feats.append({"type": "click", "sound": core[1:]})
            text = ""
        else:
            feats.append({"type": "laughter", "pulses": max(1, len(re.findall(r"h[aeiou]", core.lower())))})
            text = core.lower()
        if cut:
            feats.append({"type": "cutoff", "char": 1})
        for ch in info["punct"]:
            feats.append({"type": "intonation", "value": _INTONATION[ch.c], "char": 1})
        self._emit(info["kind"], [ln.number], text=text, features=feats,
                   notation="".join(c.c for c in t.chars) + "".join(c.c for c in info["punct"]))

    # -- turning buffered characters into a talk event ---------------------
    def flush(self):
        buf, self.buf = self.buf, []
        if not buf:
            return
        has_text = any(isinstance(x, Ch) and x.c.isalnum() for x in buf)
        if not has_text:
            self._marks_only(buf)
            return
        lines = [x.line for x in buf if isinstance(x, Ch) and x.line is not None]
        if self.turn is None:
            self.start_turn(self.resume_speaker)
        ev = self._emit("talk", lines, notation=_notation(buf))
        self._scan(ev, buf)
        if not ev["text"]:
            # only marks, no words: keep the event but say so
            self.warn(ev["line"], f"No words left after removing marks from '{ev['notation']}'")

    def _marks_only(self, buf: list):
        """Handle marks that stand between events, with no words of their own."""
        if self.turn is None:
            self.start_turn(self.resume_speaker)
        ranges = self.turn.ranges
        for x in buf:
            if isinstance(x, Marker):
                self.pending_markers.append(x)
                continue
            c = x.c
            if c.isspace():
                continue
            name = {"#": "creak", "£": "smile", "°": "quiet", ">": "fast", "<": "slow"}.get(c)
            if c == ">" and "slow" in ranges:
                name = "slow"
            elif c == "<" and "fast" in ranges:
                name = "fast"
            if name is None:
                self.warn(x.line, f"'{c}' stands on its own with no talk; left out")
                continue
            if name in ranges:
                r = ranges.pop(name)
                if r.feats:  # it ended at the end of the previous event
                    r.feats[-1][1].pop("continues", None)
            else:
                ranges[name] = _Range(name, None, 0)

    def _scan(self, ev: dict, buf: list):
        out: list[str] = []
        ul: list[bool] = []
        feats = ev["features"]
        ranges = self.turn.ranges
        eid = ev["id"]
        i = 0
        n = len(buf)

        def nxt(k=1):
            j = i + k
            return buf[j] if j < n else None

        def open_range(name):
            ranges[name] = _Range(name, eid, len(out))

        def close_range(name):
            r = ranges.pop(name)
            start = r.start if r.start_event == eid else 0
            f = {"type": name, "start": start, "end": len(out)}
            if r.start_event != eid:
                f["continued"] = True
            feats.append(f)

        def toggle(name):
            if name in ranges:
                close_range(name)
            else:
                open_range(name)

        while i < n:
            x = buf[i]
            if isinstance(x, Marker):
                if x.kind == "close" and out and out[-1] == " ":
                    out.pop()  # spaces before ] are alignment padding
                    ul.pop()
                self._place(x, eid, len(out))
                i += 1
                continue
            c = x.c
            if c.isspace():
                if out and out[-1] != " ":
                    out.append(" ")
                    ul.append(False)
            elif c.isalnum() or c in "'’":
                out.append(c)
                ul.append(x.ul)
            elif c in _INTONATION:
                feats.append({"type": "intonation", "value": _INTONATION[c], "char": len(out)})
                out.append("?" if c == "¿" else c)
                ul.append(False)
            elif c == ":":
                count = 0
                colon_ul = False
                while i < n and isinstance(buf[i], Ch) and buf[i].c == ":":
                    colon_ul = colon_ul or buf[i].ul
                    count += 1
                    i += 1
                prev = [f for f in feats if f["type"] == "stretch" and f["char"] == len(out) - 1]
                if prev:
                    prev[0]["count"] += count
                    prev[0]["colon_underlined"] = prev[0]["colon_underlined"] or colon_ul
                elif out and out[-1] != " ":
                    feats.append({"type": "stretch", "char": len(out) - 1, "count": count,
                                  "colon_underlined": colon_ul, "letter_underlined": ul[-1]})
                else:
                    self.warn(x.line, "Colon (stretch) with no sound before it; ignored")
                continue
            elif c == "-":
                follow = nxt()
                if follow is None or isinstance(follow, Marker) or not (
                        follow.c.isalnum() or follow.c in "'’"):
                    feats.append({"type": "cutoff", "char": len(out)})
                else:
                    out.append("-")
                    ul.append(False)
            elif c in "↑↓":
                count = 0
                while i < n and isinstance(buf[i], Ch) and buf[i].c == c:
                    count += 1
                    i += 1
                feats.append({"type": "pitch_up" if c == "↑" else "pitch_down",
                              "char": len(out), "count": count})
                continue
            elif c == "°":
                if isinstance(nxt(), Ch) and nxt().c == "°":
                    toggle("very_quiet")
                    i += 2
                    continue
                toggle("quiet")
            elif c in "#£":
                toggle(_RANGE_NAMES[c])
            elif c == ">":
                if "slow" in ranges:
                    close_range("slow")
                else:
                    open_range("fast")
            elif c == "<":
                if "fast" in ranges:
                    close_range("fast")
                else:
                    open_range("slow")
            elif c == "(":
                a, b = nxt(), nxt(2)
                if isinstance(a, Ch) and a.c in "hH" and isinstance(b, Ch) and b.c == ")":
                    feats.append({"type": "laughter_particle", "char": len(out)})
                    i += 3
                    continue
                # uncertain hearing, or ( ) for talk that could not be heard
                j = i + 1
                while j < n and isinstance(buf[j], Ch) and buf[j].c.isspace():
                    j += 1
                if j < n and isinstance(buf[j], Ch) and buf[j].c == ")":
                    self.warn(x.line, "Unintelligible talk ( ) cannot be rendered; left out")
                    i = j + 1
                    continue
                open_range("uncertain")
            elif c == ")":
                if "uncertain" in ranges:
                    close_range("uncertain")
                else:
                    self.warn(x.line, "Unmatched ) ignored")
            elif c == "/" and "uncertain" in ranges:
                # alternative hearings (Well/No): keep the first
                self.warn(x.line, "Alternative hearings in ( ); using the first")
                while i < n and not (isinstance(buf[i], Ch) and buf[i].c == ")"):
                    if isinstance(buf[i], Marker):
                        self._place(buf[i], eid, len(out))
                    i += 1
                continue
            elif c in _KNOWN_TEXT:
                out.append(c)
                ul.append(False)
            else:
                self.warn(x.line, f"Unknown symbol '{c}' left out of the text")
            i += 1

        # trailing space
        while out and out[-1] == " ":
            out.pop()
            ul.pop()
        length = len(out)

        # loud: runs of two or more capitals
        text = "".join(out)
        for m in re.finditer(r"[A-Z]{2,}(?:[^a-zA-Z]+[A-Z]{2,})*", text):
            feats.append({"type": "loud", "start": m.start(), "end": m.end()})
            for k in range(m.start(), m.end()):
                out[k] = out[k].lower()

        # stress from underlining
        k = 0
        while k < length:
            if ul[k] and out[k].isalnum():
                s = k
                while k < length and ul[k] and out[k].isalnum():
                    k += 1
                feats.append({"type": "stress", "start": s, "end": k})
            else:
                k += 1

        # ranges still open carry on into the next event
        for r in ranges.values():
            start = r.start if r.start_event == eid else 0
            f = {"type": r.name, "start": min(start, length), "end": length, "continues": True}
            if r.start_event != eid:
                f["continued"] = True
            feats.append(f)
            r.feats.append((eid, f))
        # clamp positions
        for f in feats:
            for key in ("char", "start", "end"):
                if key in f and f[key] > length:
                    f[key] = length
        for bid, pos in self.tr.positions.items():
            for v in pos.values():
                if v["event"] == eid and v["char"] > length:
                    v["char"] = length
        ev["text"] = "".join(out)
        feats.sort(key=lambda f: (f.get("start", f.get("char", 0)), f["type"]))

    def finish(self):
        self.end_turn()
        # resolve overlap timings now that every bracket has a position
        for ev in self.tr.events:
            tm = ev.get("timing", {})
            if tm.get("type") != "overlap":
                continue
            b = self.tr.brackets[tm["bracket"]]
            first = self.tr.groups[b.group][0]
            pos = self.tr.positions.get(first, {}).get("open")
            if pos is None:
                self.warn(ev["line"], "Could not find where the overlapped talk starts")
                continue
            tm["event"] = pos["event"]
            tm["char"] = pos["char"]


def _notation(buf: list) -> str:
    s = "".join(x.ch.c if isinstance(x, Marker) else x.c for x in buf)
    return re.sub(r"\s+", " ", s).strip()


def _symbol_for(name: str) -> str:
    return {"creak": "#", "smile": "£", "quiet": "°", "very_quiet": "°°",
            "fast": ">", "uncertain": "("}.get(name, name)


# --------------------------------------------------------------------------
# public entry points

def parse_lines(lines: list[list[tuple[str, bool]]], settings: dict | None = None,
                tab_width: int = 8) -> Transcript:
    settings = settings or load_settings()
    tr = Transcript(settings)
    doc = split_document(lines, tab_width=tab_width)
    tr.title, tr.skipped = doc.title, doc.skipped
    raw = _join_comments(doc.lines, tr.warnings)
    tr.brackets, tr.groups = _pair_brackets(raw, tr.warnings)
    b = _Builder(tr)
    for ln in raw:
        b.line(ln, _tokenise(ln))
    b.finish()
    tr.warnings.sort(key=lambda w: (w["line"] is None, w["line"] or 0))
    return tr


def _join_comments(lines: list[RawLine], warnings: list, reach: int = 3) -> list[RawLine]:
    """Let a ((description)) run over up to ``reach`` line breaks.

    The rest of the description is moved up to the line where it starts, so
    it becomes one comment event and is never read out. A (( that is never
    closed is reported and runs to the end of its own line only.
    """
    lines = [RawLine(ln.number, ln.speaker, list(ln.chars)) for ln in lines]
    out: list[RawLine] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        out.append(ln)
        text = ln.text
        k = 0
        open_at = None
        while k < len(text):
            if text.startswith("((", k):
                close = text.find("))", k + 2)
                if close == -1:
                    open_at = k
                    break
                k = close + 2
            else:
                k += 1
        if open_at is None:
            i += 1
            continue
        # look for the closing )) on the next few lines of the same turn
        closed = False
        for j in range(i + 1, min(i + 1 + reach, len(lines))):
            if lines[j].speaker is not None:
                break
            end = lines[j].text.find("))")
            if end == -1:
                continue
            for m in range(i + 1, j + 1):
                take = lines[m].chars if m < j else lines[m].chars[:end + 2]
                ln.chars.append(Ch(" ", False, lines[m].number, -1))
                ln.chars.extend(take)
            rest = lines[j].chars[end + 2:]
            lines[j] = RawLine(lines[j].number, None, rest)
            i = j if "".join(c.c for c in rest).strip() else j + 1
            closed = True
            break
        if not closed:
            warnings.append({"line": ln.number, "message":
                             "(( is never closed with )); the rest of the line is treated as a description"})
            i += 1
    return out


def parse_text(text: str, settings: dict | None = None, tab_width: int = 8) -> Transcript:
    lines = [[(c, False) for c in line] for line in text.splitlines()]
    return parse_lines(lines, settings, tab_width)


class UnsupportedFile(ValueError):
    """The file is not a transcript format JefferSonic reads."""


def read_transcript(data: bytes, filename: str = "") -> tuple[list[list[tuple[str, bool]]], int]:
    """Decode an uploaded transcript into lines of (character, underlined).

    Returns (lines, tab width in characters). Word (.docx), RTF and UTF-8
    plain text are read; anything else raises ``UnsupportedFile`` with a
    message that can be shown to the person who uploaded it.
    """
    import io
    suffix = Path(filename).suffix.lower()
    if suffix == ".rtf" or data[:5] == b"{\\rtf":
        return read_rtf_with_layout(data.decode("latin-1"))
    if suffix == ".docx" or data[:2] == b"PK":
        try:
            return read_docx(io.BytesIO(data))
        except (KeyError, zipfile.BadZipFile, ET.ParseError):
            raise UnsupportedFile("This does not look like a Word (.docx) file. "
                                  "Save it from Word as .docx or .rtf and try again.") from None
    if suffix == ".doc" or data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise UnsupportedFile("Old Word (.doc) files cannot be read. "
                              "Save the transcript from Word as .docx or .rtf.")
    if suffix in (".cha", ".pdf", ".odt", ".pages"):
        raise UnsupportedFile(f"{suffix} files cannot be read. Use Word (.docx), RTF or plain text.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise UnsupportedFile("This file is not Word (.docx), RTF or UTF-8 plain text.") from None
    return [[(c, False) for c in line] for line in text.splitlines()], 8


def parse_file(path: str | Path, settings: dict | None = None) -> Transcript:
    path = Path(path)
    lines, tab_width = read_transcript(path.read_bytes(), path.name)
    return parse_lines(lines, settings, tab_width)
