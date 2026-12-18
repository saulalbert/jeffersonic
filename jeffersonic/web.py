"""Step 4: the web page.

    pip install fastapi uvicorn python-multipart
    python -m jeffersonic.web            # then open http://127.0.0.1:8000

Upload a Word (.docx), RTF or plain-text transcript, or paste one. The page
shows the transcript as read, everything the parser or engine could not
render, and plays the rendered dialogue with each line highlighted as it is
heard. Any line can be given a new take: only that line is sent to the voice
engine again, and the whole dialogue is re-timed around it.

ElevenLabs is a hosted service, so the page only uses it when the person ticks
a box saying the transcript is invented or that consent covers sending it.
Test tones never leave the computer.

``settings.toml`` is read again for every request, so edits to it apply on the
next render without restarting the server.
"""

from __future__ import annotations

import argparse
import re
import secrets
import tempfile
import threading
import time
from collections import OrderedDict
from importlib import resources
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from .elevenlabs import VOICES, ElevenLabsEngine, EngineError, find_key, valid_voice_id
from .lines import _NUM, _apply_combining_underline
from .mixer import write_wav
from .parser import UnsupportedFile, load_settings, parse_lines, read_transcript
from .render import ENGINES, HOSTED, render_parsed

MAX_UPLOAD = 10 * 1024 * 1024
KEEP_DOCS = 50
KEEP_RENDERS = 60
SOUNDING = ("talk", "breath", "click", "laughter")

app = FastAPI(title="JefferSonic")
_lock = threading.Lock()
_docs: "OrderedDict[str, dict]" = OrderedDict()
_renders: "OrderedDict[str, Path]" = OrderedDict()
_audio_dir = Path(tempfile.mkdtemp(prefix="jeffersonic-"))


def _remember(store: OrderedDict, key: str, value, keep: int, on_drop=None) -> None:
    with _lock:
        store[key] = value
        while len(store) > keep:
            _, old = store.popitem(last=False)
            if on_drop:
                on_drop(old)


# --------------------------------------------------------------------------
# the transcript as it will be shown

def display_lines(lines: list[list[tuple[str, bool]]], tab_width: int) -> list[dict]:
    """Each non-blank line with its transcript number, tabs expanded so that
    overlap brackets line up, and its underlined stretches as [start, end)."""
    out = []
    for idx, chars in enumerate(lines, start=1):
        chars = _apply_combining_underline(chars)
        raw = "".join(c for c, _ in chars)
        if not raw.strip():
            continue
        m = _NUM.match(raw)
        number = int(m.group(1)) if m else idx
        numbered = bool(m)
        text, ul, col = [], [], 0
        for c, u in chars:
            if c == "\t":
                n = (col // tab_width + 1) * tab_width - col
                text.append(" " * n)
                col += n
                continue
            if u and ul and ul[-1][1] == col:
                ul[-1][1] = col + 1
            elif u:
                ul.append([col, col + 1])
            text.append(c)
            col += 1
        out.append({"number": number, "numbered": numbered, "text": "".join(text).rstrip(),
                    "underline": ul})
    return out


def mark_unread(lines: list[dict], parsed: dict) -> list[dict]:
    """Mark the lines the parser does not read out: the title (before the
    first numbered line, or the first speaker label in an unnumbered
    transcript) and, in a numbered transcript, any line without a number."""
    flags = [l["numbered"] for l in lines]
    first = flags.index(True) if True in flags else None
    numbered = first is not None and (sum(flags) >= 2 or all(flags[first:]))
    heard = {e["line"] for e in parsed["events"] if e.get("line") is not None}
    started = False
    for l in lines:
        if numbered and not l["numbered"]:
            l["unread"] = "skipped" if started else "title"
        elif not numbered and not started and l["number"] not in heard:
            l["unread"] = "title"
        else:
            started = True
            continue
        l["number"] = None
    return lines


def _settings_path() -> Path:
    return Path(str(resources.files("jeffersonic").joinpath("settings.toml")))


# --------------------------------------------------------------------------
# API

@app.get("/", response_class=HTMLResponse)
def page():
    return resources.files("jeffersonic").joinpath("static/index.html").read_text("utf-8")


@app.get("/api/settings")
def settings_info():
    return {"text": _settings_path().read_text("utf-8"), "path": str(_settings_path()),
            "engines": sorted(ENGINES), "hosted": sorted(HOSTED),
            "elevenlabs_key": bool(find_key()),
            "voices": [{"id": v, "name": n, "description": d} for v, n, d in VOICES]}


def default_voices(speakers: list, settings: dict) -> dict:
    """The voice each speaker gets if nobody chooses (settings, then in turn)."""
    eng = ElevenLabsEngine(settings, log=lambda m: None)
    return {str(sp): eng.voice_for(sp) for sp in speakers}


@app.post("/api/transcript")
async def transcript(file: UploadFile | None = File(None), text: str = Form("")):
    if file is not None and file.filename:
        data = await file.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "That file is over 10 MB, which is too big for a transcript.")
        name = file.filename
    elif text.strip():
        data, name = text.encode("utf-8"), "pasted.txt"
    else:
        raise HTTPException(400, "Choose a file or paste a transcript first.")
    try:
        lines, tab_width = read_transcript(data, name)
    except UnsupportedFile as e:
        raise HTTPException(415, str(e))
    except Exception as e:  # a damaged file should not take the server down
        raise HTTPException(422, f"Could not read {name}: {e}")
    settings = load_settings()
    parsed = parse_lines(lines, settings, tab_width).to_dict()
    if not parsed["events"]:
        raise HTTPException(422, "No transcript lines were found in that file.")
    doc = secrets.token_urlsafe(8)
    _remember(_docs, doc, {"name": name, "lines": lines, "tab_width": tab_width}, KEEP_DOCS)
    return {"doc": doc, "name": name,
            "lines": mark_unread(display_lines(lines, tab_width), parsed),
            "title": parsed.get("title", []), "skipped": parsed.get("skipped", []),
            "speakers": parsed["speakers"], "warnings": parsed["warnings"],
            "default_voices": default_voices(parsed["speakers"], settings),
            "events": parsed["events"],
            "takeable": sorted({e["line"] for e in parsed["events"]
                                if e["kind"] in SOUNDING and e["line"] is not None})}


class RenderRequest(BaseModel):
    doc: str
    engine: str = "fake"
    hosted_ok: bool = False
    takes: dict[int, int] = {}
    voices: dict[str, str] = {}


@app.post("/api/render")
def render(req: RenderRequest):
    d = _docs.get(req.doc)
    if d is None:
        raise HTTPException(404, "The server has forgotten this transcript (it may have restarted). "
                                 "Check the transcript again, then render.")
    if req.engine not in ENGINES:
        raise HTTPException(400, f"Unknown engine {req.engine!r}.")
    if req.engine in HOSTED and not req.hosted_ok:
        raise HTTPException(400, "Tick the box to confirm this transcript may be sent to "
                                 "ElevenLabs (it is invented, or consent covers it).")
    bad = [sp for sp, v in req.voices.items() if v and not valid_voice_id(v)]
    if bad:
        raise HTTPException(400, f"The voice for {bad[0]} is not an ElevenLabs voice id.")
    settings = load_settings()
    parsed = parse_lines(d["lines"], settings, d["tab_width"]).to_dict()
    started = time.monotonic()
    try:
        sch, tl, _, (left, right) = render_parsed(parsed, settings, req.engine, req.hosted_ok,
                                                  req.takes, req.voices)
    except EngineError as e:
        raise HTTPException(502, str(e))
    rid = secrets.token_urlsafe(8)
    path = _audio_dir / f"{rid}.wav"
    write_wav(path, [left, right], sch.sample_rate)
    _remember(_renders, rid, path, KEEP_RENDERS, lambda p: p.unlink(missing_ok=True))

    # when each transcript line is heard (an event spanning lines lights all of them)
    lines_of = {e["id"]: (e.get("lines") or [e["line"]]) for e in parsed["events"]}
    spans: dict[int, list[float]] = {}
    for ev in tl["events"]:
        if ev["end"] <= ev["start"] and ev["kind"] != "pause":
            continue
        for ln in lines_of.get(ev["id"], []):
            if ln is None:
                continue
            s = spans.setdefault(ln, [ev["start"], ev["end"]])
            s[0], s[1] = min(s[0], ev["start"]), max(s[1], ev["end"])
    return {"audio": f"/audio/{rid}.wav", "length": tl["length"], "speakers": tl["speakers"],
            "events": tl["events"], "spans": spans, "overlaps": tl["overlaps"],
            "warnings": tl["warnings"], "parser_warnings": tl["parser_warnings"],
            "engine": req.engine, "requests": tl.get("engine_requests", 0),
            "credits": tl.get("engine_credits", 0),
            "seconds": round(time.monotonic() - started, 1)}


@app.get("/api/preview/{voice}")
def preview(voice: str):
    """A short invented sentence in one voice. It sends no transcript text."""
    if not valid_voice_id(voice):
        raise HTTPException(400, "That is not an ElevenLabs voice id.")
    path = _audio_dir / f"preview-{voice}.wav"
    if not path.is_file():
        try:
            samples = ElevenLabsEngine(load_settings(), log=lambda m: None).preview(voice)
        except EngineError as e:
            raise HTTPException(502, str(e))
        write_wav(path, [samples, samples], 24000)
    return FileResponse(path, media_type="audio/wav", content_disposition_type="inline")


@app.get("/audio/{name}")
def audio(name: str):
    m = re.fullmatch(r"([A-Za-z0-9_-]+)\.wav", name)
    path = _renders.get(m.group(1)) if m else None
    if path is None or not path.is_file():
        raise HTTPException(404, "That recording is no longer kept. Render again.")
    return FileResponse(path, media_type="audio/wav", filename="jeffersonic.wav",
                        content_disposition_type="inline")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="jeffersonic.web", description="Run the JefferSonic web page.")
    ap.add_argument("--host", default="127.0.0.1",
                    help="address to listen on (default: this computer only)")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args(argv)
    import uvicorn
    print(f"JefferSonic: open http://{a.host}:{a.port} in a browser")
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
