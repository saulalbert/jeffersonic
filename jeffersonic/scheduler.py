"""Place each event's clip on a timeline.

Input: the parser's output (``Transcript.to_dict()``) and an engine.
Output: a ``Schedule`` with a start time, clip and speed for every event.

Rules (from the brief):

* ``after`` timing: start ``gap`` seconds after the latest end of the listed
  events. Pauses are silence of their stated length; comments take no time.
* ``overlap`` timing: start when the overlapped event reaches the character
  where the first speaker's ``[`` is. If the second speaker's ``[`` is not at
  the start of their own event, their event starts earlier by the matching
  amount, so the two brackets line up.
* Closing brackets: when both ``]`` are known, the second speaker's talk inside
  the overlap is sped up or slowed down so the two ends meet, by at most
  ``max_speed_change`` (settings, default 15%). Any remaining mismatch larger
  than ``overlap_tolerance`` is reported.

Every clip is trimmed of leading and trailing silence before it is placed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .engine import Clip, Engine, trim

DEFAULTS = {
    "sample_rate": 24000,
    "trim_threshold_db": -40.0,
    "trim_keep": 0.0,
    "overlap_tolerance": 0.05,
    "speed_iterations": 3,
}

SOUNDING = ("talk", "breath", "click", "laughter")
# kinds whose speed may change to make overlap ends meet (a click has no length to speak of)
STRETCHY = ("talk", "breath", "laughter")


def audio_settings(settings: dict | None) -> dict:
    s = dict(DEFAULTS)
    settings = settings or {}
    s.update(settings.get("audio", {}))
    s["max_speed_change"] = settings.get("overlap", {}).get("max_speed_change", 0.15)
    return s


@dataclass
class Placed:
    event: dict
    start: float = 0.0
    clip: Clip | None = None
    speed: float = 1.0

    @property
    def duration(self) -> float:
        ev = self.event
        if ev["kind"] == "pause":
            return float(ev.get("duration") or 0.0)
        return self.clip.duration if self.clip else 0.0

    @property
    def end(self) -> float:
        return self.start + self.duration

    def time_at(self, char: int) -> float:
        """Seconds into this event when character ``char`` is reached."""
        if self.clip is not None and self.event["kind"] in SOUNDING:
            return self.clip.time_at(char)
        return self.duration if char > 0 else 0.0

    def abs_time(self, char: int) -> float:
        return self.start + self.time_at(char)


@dataclass
class Schedule:
    placed: dict[str, Placed]
    order: list[str]
    speakers: list[str]
    sample_rate: int
    warnings: list[dict] = field(default_factory=list)
    overlaps: list[dict] = field(default_factory=list)  # results of the ] check
    overlaps_src: list[dict] = field(default_factory=list)  # the parser's overlaps

    @property
    def length(self) -> float:
        return max((p.end for p in self.placed.values()), default=0.0)

    def to_dict(self) -> dict:
        evs = []
        for eid in self.order:
            p = self.placed[eid]
            ev = p.event
            row = {"id": eid, "line": ev["line"], "speaker": ev["speaker"], "kind": ev["kind"],
                   "text": ev.get("text", ""), "start": round(p.start, 4),
                   "end": round(p.end, 4)}
            if p.speed != 1.0:
                row["speed"] = round(p.speed, 4)
            evs.append(row)
        return {"length": round(self.length, 4), "sample_rate": self.sample_rate,
                "speakers": self.speakers, "events": evs, "overlaps": self.overlaps,
                "warnings": self.warnings}


def own_open_char(sch: Schedule, ev: dict) -> int:
    """Where the second speaker's own [ is in their event (usually 0)."""
    bid = ev["timing"].get("bracket")
    for ov in sch.overlaps_src:
        for part in ov["parts"]:
            if part["bracket"] == bid and part.get("open") and part["open"]["event"] == ev["id"]:
                return part["open"]["char"]
    return 0


class Scheduler:
    def __init__(self, engine: Engine, settings: dict | None = None):
        self.engine = engine
        self.cfg = audio_settings(settings)

    # ---- rendering

    def _render(self, ev: dict, speed: float) -> Clip | None:
        if ev["kind"] not in SOUNDING:
            return None
        clip = self.engine.render(ev, speed=speed, sample_rate=self.cfg["sample_rate"])
        return trim(clip, self.cfg["trim_threshold_db"], self.cfg["trim_keep"])

    # ---- main entry

    def schedule(self, parsed: dict) -> Schedule:
        events = parsed["events"]
        sch = Schedule({}, [e["id"] for e in events], list(parsed.get("speakers", [])),
                       self.cfg["sample_rate"])
        sch.overlaps_src = parsed.get("overlaps", [])
        for ev in events:
            p = sch.placed[ev["id"]] = Placed(ev, clip=self._render(ev, 1.0))
            # engines report what they could not render; pass it on
            for note in (p.clip.notes if p.clip else []):
                sch.warnings.append({"line": ev["line"], "message": f"{ev['id']}: {note}"})
        self._layout(sch)
        for ov in parsed.get("overlaps", []):
            self._fit_overlap(sch, ov)
        self._check_overlaps(sch, parsed.get("overlaps", []))
        return sch

    # ---- placing

    def _layout(self, sch: Schedule) -> None:
        """Work out every start time from the timing rules."""
        starts: dict[str, float] = {}
        visiting: set[str] = set()
        warned: set[str] = set()

        def start_of(eid: str) -> float:
            if eid in starts:
                return starts[eid]
            p = sch.placed.get(eid)
            if p is None:
                return 0.0
            if eid in visiting:
                if eid not in warned:
                    warned.add(eid)
                    sch.warnings.append({"line": p.event["line"], "message":
                                         f"Timing of {eid} depends on itself; started it at 0"})
                return 0.0
            visiting.add(eid)
            tm = p.event.get("timing", {})
            if tm.get("type") == "overlap" and tm.get("event") in sch.placed:
                ref = sch.placed[tm["event"]]
                t = start_of(ref.event["id"]) + ref.time_at(tm.get("char", 0))
                t -= p.time_at(own_open_char(sch, p.event))
            elif tm.get("type") == "overlap":
                # parser could not find the overlapped talk; fall back to the previous event
                i = sch.order.index(eid)
                t = end_of(sch.order[i - 1]) if i else 0.0
            else:
                after = tm.get("after") or []
                t = max((end_of(a) for a in after), default=0.0) + float(tm.get("gap", 0.0))
            visiting.discard(eid)
            starts[eid] = t
            return t

        def end_of(eid: str) -> float:
            p = sch.placed.get(eid)
            return start_of(eid) + (p.duration if p else 0.0)

        for eid in sch.order:
            start_of(eid)
        shift = -min(starts.values(), default=0.0)
        shift = max(shift, 0.0)
        for eid, t in starts.items():
            sch.placed[eid].start = t + shift

    # ---- closing brackets

    def _span(self, sch: Schedule, part: dict) -> list[str]:
        """Events of this speaker from the part's [ to its ]."""
        a = sch.order.index(part["open"]["event"])
        b = sch.order.index(part["close"]["event"])
        return [eid for eid in sch.order[a:b + 1]
                if sch.placed[eid].event["speaker"] == part["speaker"]
                or eid in (part["open"]["event"], part["close"]["event"])]

    def _talk_time(self, sch: Schedule, part: dict, span: list[str]) -> float:
        """Seconds of talk (the part that speed changes) inside the span."""
        total = 0.0
        for eid in span:
            p = sch.placed[eid]
            if p.event["kind"] not in STRETCHY or p.clip is None:
                continue
            a = p.time_at(part["open"]["char"]) if eid == part["open"]["event"] else 0.0
            b = p.time_at(part["close"]["char"]) if eid == part["close"]["event"] else p.duration
            total += max(0.0, b - a)
        return total

    @staticmethod
    def _ends(part: dict) -> bool:
        return bool(part.get("open") and part.get("close"))

    def _fit_overlap(self, sch: Schedule, ov: dict) -> None:
        parts = ov["parts"]
        first = next((p for p in parts if p["role"] == "first"), None)
        if first is None or not self._ends(first):
            return
        m = self.cfg["max_speed_change"]
        for part in parts:
            if part is first or not self._ends(part):
                continue
            span = self._span(sch, part)
            talk = [e for e in span if sch.placed[e].event["kind"] in STRETCHY
                    and sch.placed[e].event["speaker"] == part["speaker"]]
            if not talk:
                continue
            for _ in range(int(self.cfg["speed_iterations"])):
                P = sch.placed
                d1 = P[first["close"]["event"]].abs_time(first["close"]["char"]) - \
                    P[first["open"]["event"]].abs_time(first["open"]["char"])
                d2 = P[part["close"]["event"]].abs_time(part["close"]["char"]) - \
                    P[part["open"]["event"]].abs_time(part["open"]["char"])
                if abs(d2 - d1) * self.cfg["sample_rate"] < 1:
                    break
                t_talk = self._talk_time(sch, part, span)
                if t_talk <= 0:
                    break
                fixed = d2 - t_talk
                want = d1 - fixed
                cur = P[talk[0]].speed
                new = cur * t_talk / want if want > 0 else 1 + m
                new = min(max(new, 1 - m), 1 + m)
                if abs(new - cur) < 1e-4:
                    break
                for eid in talk:
                    P[eid].speed = new
                    P[eid].clip = self._render(P[eid].event, new)
                self._layout(sch)

    def _check_overlaps(self, sch: Schedule, overlaps: list[dict]) -> None:
        tol = self.cfg["overlap_tolerance"]
        P = sch.placed
        for ov in overlaps:
            first = next((p for p in ov["parts"] if p["role"] == "first"), None)
            if first is None or not first.get("open"):
                continue
            start1 = P[first["open"]["event"]].abs_time(first["open"]["char"])
            end1 = P[first["close"]["event"]].abs_time(first["close"]["char"]) \
                if first.get("close") else None
            for part in ov["parts"]:
                if part is first or not part.get("open"):
                    continue
                start2 = P[part["open"]["event"]].abs_time(part["open"]["char"])
                row = {"overlap": ov["id"], "speaker": part["speaker"], "line": part["line"],
                       "onset_error": round(start2 - start1, 4)}
                if end1 is not None and part.get("close"):
                    end2 = P[part["close"]["event"]].abs_time(part["close"]["char"])
                    row["end_error"] = round(end2 - end1, 4)
                    speeds = [P[e].speed for e in self._span(sch, part)
                              if P[e].event["kind"] in STRETCHY
                              and P[e].event["speaker"] == part["speaker"]]
                    row["speed"] = round(speeds[0], 4) if speeds else 1.0
                    if abs(end2 - end1) > tol:
                        later = "after" if end2 > end1 else "before"
                        m = self.cfg["max_speed_change"]
                        if not speeds:
                            why = "there is nothing between the brackets whose speed can change"
                        elif abs(abs(row["speed"] - 1) - m) < 1e-3:
                            why = f"even at the speed limit ({row['speed']:.2f}x)"
                        else:
                            why = f"after changing speed to {row['speed']:.2f}x"
                        sch.warnings.append({"line": part["line"], "message":
                            f"Overlap {ov['id']}: {part['speaker']}'s ] lands "
                            f"{abs(end2 - end1):.2f}s {later} the first speaker's ], {why}"})
                sch.overlaps.append(row)
        sch.warnings.sort(key=lambda w: (w["line"] is None, w["line"] or 0))


def schedule(parsed: dict, engine: Engine, settings: dict | None = None) -> Schedule:
    return Scheduler(engine, settings).schedule(parsed)
