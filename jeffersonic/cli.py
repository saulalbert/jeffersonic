"""Command line: python -m jeffersonic transcript.txt [--json out.json]"""

from __future__ import annotations

import argparse
import json
import sys

from .parser import load_settings, parse_file


def _timing(ev: dict) -> str:
    t = ev["timing"]
    if t["type"] == "overlap":
        return f"overlaps {t.get('event')} at char {t.get('char')}"
    after = ",".join(t["after"]) or "start"
    return f"{t['gap']:.2f}s after {after} ({t['reason']})"


def _features(ev: dict) -> str:
    bits = []
    text = ev["text"]
    for f in ev["features"]:
        kind = f["type"]
        if "start" in f and ev["kind"] == "talk":
            bits.append(f"{kind}[{text[f['start']:f['end']]}]")
        elif "char" in f and ev["kind"] == "talk":
            c = f["char"]
            extra = f" x{f['count']}" if f.get("count", 1) > 1 else ""
            if kind == "stretch":
                bits.append(f"stretch[{text[c:c + 1]}{extra}]")
            else:
                bits.append(f"{kind}@{c}{extra}")
        elif kind not in ("inbreath", "outbreath", "click", "laughter"):
            bits.append(kind)
        else:
            bits.append(f"{kind}" + (f" x{f['length']}" if "length" in f else ""))
    return " ".join(bits)


def render_table(d: dict) -> str:
    rows = []
    for ev in d["events"]:
        what = ev["text"] if ev["kind"] in ("talk", "comment") else ev["notation"]
        if ev["kind"] == "pause":
            what = f"{ev['duration']}s"
        rows.append(f"{ev['id']:>5} {ev['line'] or '':>4} {(ev['speaker'] or '-'):<9} "
                    f"{ev['kind']:<9} {what!r:<45} {_timing(ev)}  {_features(ev)}")
    out = ["   id line speaker   kind      text" + " " * 37 + "timing  features", *rows, ""]
    if d.get("title"):
        out.append("Title (not read out): " + " / ".join(d["title"]))
    for sk in d.get("skipped", []):
        out.append(f"Skipped (no line number): {sk['text']!r}")
    out.append(f"Overlaps: {len(d['overlaps'])}")
    for o in d["overlaps"]:
        parts = "; ".join(f"{p['speaker']} line {p['line']} ({p['role']})" for p in o["parts"])
        out.append(f"  {o['id']}: {parts}")
    out.append("")
    out.append(f"Warnings: {len(d['warnings'])}")
    for w in d["warnings"]:
        out.append(f"  line {w['line']}: {w['message']}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="jeffersonic", description="Parse a Jeffersonian transcript.")
    ap.add_argument("transcript", help="a .txt or .rtf transcript")
    ap.add_argument("--json", help="write the events as JSON to this file ('-' for standard output)")
    ap.add_argument("--settings", help="a settings.toml to use instead of the default")
    args = ap.parse_args(argv)
    tr = parse_file(args.transcript, load_settings(args.settings) if args.settings else None)
    d = tr.to_dict()
    if args.json == "-":
        json.dump(d, sys.stdout, ensure_ascii=False, indent=2)
        print()
        return 0
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    print(render_table(d))
    return 0
