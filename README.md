# Video Revision Playbook: GBS Playbook 10

Revise an edited video without re-rendering the whole thing. Keep one JSON edit list (EDL) per film. Each act is rendered to a cached segment keyed by a content hash. A music-only fix reuses the cached picture and remuxes the audio with `-c:v copy`. A shot swap re-renders only the segment that changed.

## What it does

| Command | Purpose |
| --- | --- |
| `render` | Render an EDL at 540p (proxy). Unchanged segments come from the cache. `--lock` renders at full size. |
| `notes` | Apply one batched, timestamped note list for a revision round (swap a shot, replace audio, change a transition, edit a card, trim, move a cut). |
| `music-lock` | Detect tempo, beats, downbeats and candidate drops. Writes the lock as unapproved. |
| `snap` | Move interior cuts to the nearest approved beat, keeping the total length. Refuses an unapproved lock unless `--force`. |
| `plan` | Dry run: show which segments would re-render. |
| `qa` | One-call QA: contact sheet, loudness (-14 LUFS ±1, true peak ≤ -1.5 dBTP), audio seam scan, beat/chroma checks at joins, black-dip/flash/freeze checks, optional sync check. |

## Requirements

- `ffmpeg` and `ffprobe`
- Python 3.9+
- `python -m pip install -r requirements.txt` (numpy and librosa for `music-lock` and `qa`; pytest for the tests; PyYAML only for YAML notes)

No network calls, no API keys, no tokens and no environment variables are needed.

## Quickstart (synthetic media)

```bash
git clone https://github.com/BenFrohman/video-revision-playbook.git
cd video-revision-playbook
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# Generate test-pattern clips and sine-tone music, then run baseline, music fix, shot swap and QA
bash examples/demo.sh

# Tests
python -m pytest -q tests
```

All demo media is synthetic: ffmpeg test patterns (`testsrc2`, `smptebars`, `rgbtestsrc`, `mandelbrot`, `gradients`) and sine-tone click tracks. The demo EDL has 14 shots in 7 segments.

## Revision workflow

1. Write the EDL (`schema/edl.schema.json`). Consecutive shots with the same `segment` form one cached segment.
2. Lock the music: `python scripts/vrp.py music-lock song.wav --out lock.json`, review it, set `"approved": true`, then `python scripts/vrp.py snap edl.json lock.json --out snapped.json`.
3. Baseline: `python scripts/vrp.py render edl.json --out base_540p.mp4 --cache cache`.
4. For each round, write `notes.json` (`schema/notes.schema.json`), run `notes`, then `render` with the same `--cache`.
   - Music only: `{"notes": [{"op": "replace_audio", "path": "music_v2.wav"}]}` gives `"mode": "audio_remux"` and 1 ffmpeg call.
   - Shot swap: `{"notes": [{"shot": "08", "op": "swap_shot", "src": "shot_08_alt.mp4"}]}` re-renders only that shot's segment.
5. QA: `python scripts/vrp.py qa out.mp4 --edl edl.json --out qa.json`.
6. Lock: `python scripts/vrp.py render edl.json --out master.mp4 --cache cache --lock`.

Relative paths in an EDL resolve against the EDL's folder. Paths in a notes file resolve against the current working directory.

## Layout

| Path | Purpose |
| --- | --- |
| `skill/SKILL.md` | Drop-in skill describing the workflow and rules |
| `scripts/vrp.py` | CLI entry point |
| `scripts/vrp_lib.py`, `scripts/vrp_qa.py` | EDL, cache, rendering, snapping, notes, QA |
| `schema/` | JSON schemas for EDLs and notes |
| `examples/make_synthetic.py` | Generates the synthetic demo media with ffmpeg |
| `examples/demo.sh` | End-to-end demo on synthetic media |
| `tests/` | pytest suite: unit tests plus end-to-end tests on synthetic media |
| `.github/workflows/ci.yml` | CI on GitHub-hosted `ubuntu-24.04`, Python 3.9 and 3.12 |

## Limits

- A transition across a segment boundary renders as a blend from black, so keep overlaps that must overlap inside one segment.
- Seam, freeze and sync detection are heuristics. Static test patterns can trip the freeze check. Treat flags as places to review, not as proof.
- Timings depend on the machine and its load.

## License

MIT. See [LICENSE](LICENSE).
