# JefferSonic

Hear what a Jeffersonian transcript encodes. JefferSonic turns a conversation-analysis
transcript in Jefferson notation into spoken dialogue, placing every pause, latch and
overlap where the transcript says it falls.

**Demo:** https://saulalbert.github.io/jeffersonic/ plays a rendered example with the
transcript lit up line by line, and explains how to run the app.

There is no hosted version. Run it on your own computer, with test tones (free, nothing
leaves your computer) or with your own ElevenLabs API key:

    pip install fastapi uvicorn python-multipart
    echo "ELEVENLABS_API_KEY=your-key-here" > .env     # optional, for real voices
    python -m jeffersonic.web                          # then open http://127.0.0.1:8000

Only send a transcript to ElevenLabs if it is invented, or if your participants' consent
covers sending it to a hosted service.

# How it works

Turns a Jeffersonian transcript into a list of events (talk, pause, breath,
click, laughter, comment), each with clean text for a voice engine, its
delivery marks as character ranges, and its timing relative to other events.

## Use

    python -m jeffersonic transcript.txt            # readable table + warnings
    python -m jeffersonic transcript.docx --json out.json
    python -m pytest                                # tests

Python 3.11 or later, no dependencies (pytest for the tests). Timing defaults
(micropause, default gap between lines, latch gap) are in
`jeffersonic/settings.toml`; pass `--settings my.toml` to use another file.

## Input

* Word (`.docx`). Each paragraph or manual line break is a line; a table row
  is a line with its cells joined by tabs. Underlined runs are read as stress.
  Word's automatic line numbers are not in the text, so lines are then
  numbered by the parser.
* RTF (`.rtf`, or any file starting `{\rtf`). Underlining is read as stress,
  `\u8593?` as ↑ and `\u163?` as £.
* Plain text (`.txt`), one transcript line per line, with optional line
  numbers and `Name:` labels. Underline a character by following it with a
  combining low line (U+0332).

Lines, numbers and speakers:

* When the transcript has line numbers, only numbered lines are read, and the
  number is never read out. Anything before the first numbered line (such as
  "Example 1") is the title (`title` in the output). Other unnumbered lines
  are listed under `skipped`. A number may be followed by `.`, `)`, spaces,
  tabs or non-breaking spaces.
* Without line numbers, lines before the first speaker label are the title.
* A line with no speaker label continues the last labelled speaker.
* A label is a short capitalised name and a colon with talk after it. Words
  ending in a stretch colon ("and then she said:", "the: (0.2)") are not
  labels unless the transcript writes labels the same way.
* `((descriptions))` are never read out, may run over a line break, and are
  not reported as problems.

Overlap brackets are paired by column first, using the document's tab stop
and font size and assuming a monospaced font such as Courier New. If the
columns do not line up, they are paired by order and a warning says so.

## What is read

| Mark | Becomes |
| --- | --- |
| `(0.7)` `(.)` | pause event (micropause length from settings) |
| `=` | latch: next event starts with no gap; also splits talk inside a turn |
| `[` `]` | overlap; brackets paired across lines by column, then by order |
| `.hhh` `hh` | breath event (in or out, with length) |
| `.mt` `.tch` etc. | click event |
| `hahaha` `heh` | laughter event |
| `kno(h)w` | laughter particle inside a word |
| `:` | stretch on the sound before it, with count |
| `-` before a space or mark | cut-off |
| `↑` `↓` | pitch step before the next sound |
| `°..°` `°°..°°` | quiet, very quiet |
| `>..<` `<..>` | fast, slow; an unclosed `<` is a jump start |
| `#..#` `£..£` | creak, smile voice |
| CAPITALS (two or more) | loud; the text is lower-cased |
| underlining (Word, RTF, or U+0332 in plain text) | stress |
| `.` `,` `?` `¿` `!` | final intonation (kept in the text too) |
| `(words)` | uncertain hearing; `(a/b)` keeps the first; `( )` is reported |
| `((description))` | comment event, no sound, never reported |

Anything else is reported in `warnings`, never dropped silently.

## Output

See the docstring at the top of `jeffersonic/parser.py`. In short, each event
has `id`, `line`, `speaker`, `kind`, `text`, `notation` (the original),
`features` and `timing`. Timing is either "after these events, with this gap"
or "when event X reaches character N" for overlaps. `overlaps` lists every
bracket pair with both ends, for the scheduler's speed adjustment.

# Step 2: scheduler and mixer

    python -m jeffersonic.render transcript.rtf --out dialogue.wav --timeline t.json --stems

* `engine.py`: the engine interface (one event in, one clip plus character
  times out), silence trimming, and `FakeEngine`, which returns tones of known
  length (one pitch per speaker, quiet noise for breaths) padded with
  near-silence so that trimming is tested.
* `scheduler.py`: places every clip. `after` timings start the stated gap after
  the latest end of the listed events; overlaps start when the overlapped talk
  reaches the first `[`. When both `]` are known, the second speaker's talk,
  breaths and laughter between their brackets are sped up or slowed down
  (at most `max_speed_change`, 15%) so the ends meet; anything still more than
  `overlap_tolerance` (50 ms) apart is reported.
* `mixer.py`: one track per speaker, spread across the stereo field, scaled
  down only if overlapping talk would clip; 16-bit WAV.

Optional `[audio]` settings (defaults in `scheduler.py`): `sample_rate`
(24000), `trim_threshold_db` (-40), `trim_keep` (0 s), `overlap_tolerance`
(0.05 s), `stereo_spread` (0.6).

`tests/test_audio.py` measures the rendered audio: every pause and gap in the
extract's mix, the latch, and every cleanly measurable overlap onset in the
Nicky Morgan transcript land within 10 ms of target.

# Step 3: ElevenLabs

    python -m jeffersonic.render tests/data/extract.txt --engine elevenlabs --hosted-ok --out x.wav --timeline x.json

* `elevenlabs.py`: sends each event on its own to the single-voice
  `with-timestamps` endpoint (never the dialogue endpoint), as raw 24 kHz PCM,
  and turns the returned character times into the engine's `char_times`.
* The key comes from `ELEVENLABS_API_KEY` or the untracked `.env`.
* `--hosted-ok` is required: use it only for invented extracts, or where
  consent covers sending the transcript to a hosted service.
* Model, voices, seed and the tags sent for breaths, clicks and laughter are in
  the `[elevenlabs]` table of `settings.toml`.
* Eleven v4 has no speed setting, so the overlap speed change is a local
  time-stretch (WSOLA, pitch kept). It costs no credits.
* Responses are cached in `.cache/elevenlabs/` (untracked); re-rendering the
  same text, voice, model and seed is free.
* Delivery marks are not sent yet (build step 5); each is listed as a warning.

# Step 4: the web page

    pip install fastapi uvicorn python-multipart
    python -m jeffersonic.web                # then open http://127.0.0.1:8000

* Upload a Word (.docx), RTF or plain-text file, or paste a transcript.
  Pasting from Word, Google Docs or a web page keeps underlining (each
  underlined character gets a combining low line). Old .doc and .cha files are
  refused with a message saying what to save as instead.
* "Check transcript" shows the transcript as read, with a count on each line
  of anything the parser could not read. After rendering, the counts include
  what the voice engine could not render yet.
* Voices: test tones (free, nothing leaves the computer) or ElevenLabs. The
  page only sends a transcript to ElevenLabs when the box confirming it is
  invented, or that consent covers it, is ticked; the server checks this too.
* With ElevenLabs chosen, each speaker gets a voice menu (the premade voices
  the free tier allows, listed in `VOICES` in `elevenlabs.py`, or any voice id
  pasted in). "Hear" plays a short invented sentence in that voice, never the
  transcript. Choices are remembered in the browser by speaker name. Changing
  a speaker's voice sends all of their lines again.
* Playback lights up each line as it is heard, with one lane per speaker.
  Click a line or the lanes to jump; "Download WAV" saves the mix.
* "New take" on a line sends only that line's events again with the next seed
  (`seed + take - 1`); every other line comes from the cache, and the whole
  dialogue is re-timed around the new take. The arrow steps back to earlier
  takes, which are cached and cost nothing. Takes are kept by line number
  while the page is open.
* `settings.toml` is shown at the bottom of the page and read afresh for every
  request, so edits apply on the next render without restarting.
* The server listens on this computer only (`--host` to change) and keeps
  uploaded transcripts in memory and renders in a temporary folder, never in
  the project.

Code: `jeffersonic/web.py` (FastAPI) and `jeffersonic/static/index.html` (plain
HTML and JavaScript, no build step). Tests: `tests/test_web.py` (test tones
only).
