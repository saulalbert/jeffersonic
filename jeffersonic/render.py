"""Render a transcript to audio.

    python -m jeffersonic.render transcript.rtf --out dialogue.wav
    python -m jeffersonic.render transcript.txt --out d.wav --timeline d.json --stems

Engines: ``fake`` (tones of known length, no API key) and ``elevenlabs``.
ElevenLabs is a hosted service, so ``--engine elevenlabs`` also needs
``--hosted-ok``: only use it for invented extracts, or where participants'
consent covers sending the transcript to a hosted engine. ``--timeline`` writes when every event starts and ends, how far each
overlap's ends were from meeting, and any warnings.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .elevenlabs import ElevenLabsEngine, EngineError
from .engine import FakeEngine
from .mixer import mix, tracks, write_wav
from .parser import load_settings, parse_file
from .scheduler import schedule

ENGINES = {"fake": lambda settings: FakeEngine(),
           "elevenlabs": lambda settings: ElevenLabsEngine(settings)}
HOSTED = {"elevenlabs"}


def render_parsed(parsed: dict, settings: dict, engine: str = "fake", hosted_ok: bool = False,
                  takes: dict | None = None, voices: dict | None = None):
    """Schedule and mix parser output. Returns (schedule, timeline dict, tracks, (left, right))."""
    if engine in HOSTED and not hosted_ok:
        raise SystemExit(f"{engine} is a hosted engine: pass --hosted-ok to confirm the transcript "
                         "is invented, or that consent covers sending it there")
    eng = ENGINES[engine](settings)
    if takes and hasattr(eng, "takes"):
        eng.takes.update({int(k): int(v) for k, v in takes.items()})
    if voices and hasattr(eng, "speaker_voices"):
        eng.speaker_voices.update({str(k): v for k, v in voices.items() if v})
    sch = schedule(parsed, eng, settings)
    trs = tracks(sch)
    spread = settings.get("audio", {}).get("stereo_spread", 0.6)
    stereo = mix(trs, spread)
    d = sch.to_dict()
    d["parser_warnings"] = parsed["warnings"]
    d["engine"] = engine
    if hasattr(eng, "credits_used"):
        d["engine_requests"] = eng.requests
        d["engine_credits"] = eng.credits_used
    return sch, d, trs, stereo


def render_file(transcript, out, settings=None, engine="fake", timeline=None, stems=False,
                hosted_ok=False):
    settings = settings or load_settings()
    if engine in HOSTED and not hosted_ok:
        raise SystemExit(f"{engine} is a hosted engine: pass --hosted-ok to confirm the transcript "
                         "is invented, or that consent covers sending it there")
    parsed = parse_file(transcript, settings).to_dict()
    sch, d, trs, (left, right) = render_parsed(parsed, settings, engine, hosted_ok)
    write_wav(out, [left, right], sch.sample_rate)
    if stems:
        base = Path(out)
        for name, tr in trs.items():
            safe = "".join(c if c.isalnum() else "_" for c in str(name))
            write_wav(base.with_name(f"{base.stem}-{safe}.wav"), [tr], sch.sample_rate)
    if timeline:
        Path(timeline).write_text(json.dumps(d, ensure_ascii=False, indent=2), "utf-8")
    return sch, d


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="jeffersonic.render",
                                 description="Render a Jeffersonian transcript to audio.")
    ap.add_argument("transcript")
    ap.add_argument("--out", required=True, help="WAV file to write")
    ap.add_argument("--timeline", help="write the timeline as JSON to this file")
    ap.add_argument("--stems", action="store_true", help="also write one WAV per speaker")
    ap.add_argument("--engine", default="fake", choices=sorted(ENGINES))
    ap.add_argument("--settings", help="a settings.toml to use instead of the default")
    ap.add_argument("--hosted-ok", action="store_true",
                    help="confirm the transcript may be sent to a hosted engine (invented, or consent covers it)")
    a = ap.parse_args(argv)
    settings = load_settings(a.settings) if a.settings else None
    try:
        sch, d = render_file(a.transcript, a.out, settings, a.engine, a.timeline, a.stems,
                             a.hosted_ok)
    except EngineError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"{d['length']:.2f}s, {len(d['events'])} events, {len(d['speakers'])} speakers -> {a.out}")
    if "engine_credits" in d:
        print(f"  {d['engine_requests']} new requests, about {d['engine_credits']} credits")
    for o in d["overlaps"]:
        if "end_error" in o:
            print(f"  {o['overlap']} line {o['line']} {o['speaker']}: speed {o['speed']:.2f}x, "
                  f"ends {o['end_error']*1000:+.0f} ms apart")
    for w in d["warnings"]:
        print(f"  line {w['line']}: {w['message']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
