---
name: video-revision-playbook
description: Revise an edited film at low cost and without repeated work. Keep one JSON edit list (EDL) per film, render acts to content-hashed cached segments, remux audio-only changes with -c:v copy, lock the music and snap cuts to its beat grid before cutting picture, preview at 540p and render 1080p only on lock, apply one batched timestamped note list per revision round, and run one-call automatic QA (contact sheet, loudness, audio seams, beat/chroma at joins, picture transition faults).
---

# Low-cost video revision playbook

Use this when a finished or draft film needs revisions (swap a shot, fix the music, move a cut, change a text card) and you want each fix to be one edit plus one render, with no full re-render and no repeated analysis.

Files (relative to the repository root):
- `scripts/vrp.py`: the CLI (`render`, `notes`, `music-lock`, `snap`, `qa`, `plan`).
- `scripts/vrp_lib.py`: EDL parsing, cache keys, segment rendering, beat snapping, note application.
- `scripts/vrp_qa.py`: the one-call QA.
- `schema/edl.schema.json`, `schema/notes.schema.json`: the JSON formats.
- `examples/`: a synthetic media generator and a demo script.
- `tests/`: pytest suite for the parser, cache keys, beat snapping, notes and end-to-end synthetic renders.

Requirements: `ffmpeg`/`ffprobe`, Python 3.9+, and for `music-lock` and `qa` also numpy + librosa (`python -m pip install -r requirements.txt`). PyYAML only if notes are written as YAML. No network or API calls, and no tokens or environment variables are needed.

## Rules that save the most time and tokens
1. **One EDL per film.** Never edit render scripts per revision. Change the EDL, re-run `render`.
2. **Work on copies.** Read source media in place (absolute paths or relative paths). Write outputs, caches and QA only to your own results folder. Check free disk first (`df -h`) and keep a safe margin.
3. **Music lock first.** Approve the song, its beats and its drops before cutting picture. Then snap cuts to the beat grid.
4. **Drafts at 540p.** Render proxies by default. Use `--lock` (full size, 1080p for 1920x1080 sources) only when the cut is approved.
5. **Batch feedback.** Collect every note for a round into one timestamped note list and apply it in one pass.
6. **One QA call** per render, then read the compact JSON summary it prints. Open the contact sheet only if something fails.
7. Keep a baseline render of each version, so later versions can be compared against it.

## Workflow
1. **Import or write the EDL** (`schema/edl.schema.json`). Each shot has `src`, `in`, `duration` (or `start_s`/`end_s`), optional `speed`, `segment` (act name), and `transition_in` {`type`, `duration`}. `duration` 0 on a transition means a hard cut; >0 means an overlap (xfade). Top level: `audio.path`, `cards` (start, end, text). Consecutive shots with the same `segment` form one cached segment. Named transitions (dissolve, flash_white, whip_left, zoom_through, ...) map to ffmpeg xfade transitions.
2. **Music lock:** `python scripts/vrp.py music-lock song.wav --out lock.json`. It writes tempo, beats, downbeats and candidate drops with `"approved": false`. Review them (listen or check against the cue sheet), then set `"approved": true`. `snap` refuses an unapproved lock unless `--force`.
3. **Snap cuts:** `python scripts/vrp.py snap edl.json lock.json --out edl_snapped.json [--tolerance 0.12]`. Interior cuts within the tolerance move to the nearest beat; total length is preserved.
4. **Baseline render (proxy):** `python scripts/vrp.py render edl.json --out out_540p.mp4 --cache cache_dir`. Shots are normalized once and cached; each segment is cached under a hash of its shot entries, transitions, overlapping cards, source file signatures and profile. Segments are joined with concat stream copy, then audio is muxed.
5. **Revision round:** write `notes_roundN.json` (`schema/notes.schema.json`), for example
   `{"round": 2, "notes": [{"at": "0:36", "op": "replace_audio", "path": "score_v2.wav"}, {"shot": "08", "op": "swap_shot", "src": "new_take.mp4"}, {"shot": "11", "op": "transition", "type": "dissolve", "duration": 0.5}, {"op": "set_card", "index": 1, "text": "New line"}]}`
   then `python scripts/vrp.py notes edl.json notes_roundN.json --out edl_rN.json` and `python scripts/vrp.py render edl_rN.json --out out_rN_540p.mp4 --cache cache_dir`.
   - Audio-only change: the render reports `"mode": "audio_remux"`. It reuses the cached picture and runs one ffmpeg call with `-c:v copy`, so there is no video re-encode and no shot regeneration.
   - Picture change: only the segments whose hash changed re-render (`segments_rendered` vs `segments_reused` in the printed summary and in `<out>.render.json`). Unchanged segments are reused.
   - `python scripts/vrp.py plan edl.json --cache cache_dir` shows which segments would re-render, without rendering.
6. **QA:** `python scripts/vrp.py qa out.mp4 --edl edl.json --out qa.json [--audio-joins 0:36,1:40] [--expect 0:36,1:40] [--ref original_song.wav]`. One call produces:
   - a contact sheet (48 frames);
   - loudness: pass if integrated is -14 LUFS ±1 and true peak is ≤ -1.5 dBTP;
   - blind audio seam scan: sustained level jumps, short level steps that coincide with a harmony (chroma) change, and timbre (MFCC) shifts that coincide with a chroma change. Known audio crossfade times can be checked directly with `--audio-joins`;
   - beat and chroma checks at each join (EDL cuts, or detected picture cuts if no EDL is given): off-beat (>80 ms from the nearest beat) and chroma mismatch;
   - picture transition checks: black dip right after a cut, flash across a transition, freeze after a cut;
   - optional `--ref` sync check against a reference song. It reports "inconclusive" when the film audio does not correlate with the reference (for example a re-edited or hybrid mix).
   The command prints one compact pass/fail summary; the full report is `qa.json`.
7. **Lock:** when approved, `python scripts/vrp.py render edl.json --out master_1080p.mp4 --cache cache_dir --lock`.
8. **Report results** with measured numbers only: wall time, number of commands, segments rendered/reused, and whether video was re-encoded (compare video stream MD5 before and after an audio-only fix: `ffmpeg -i f.mp4 -map 0:v -c copy -f md5 -`). Mark anything not measured as an estimate.

## Limits
- Segment boundaries are joined by stream copy, so a transition that crosses a segment boundary renders as a blend from black at the head of the next segment, not as an overlap with the previous segment. Keep cross-segment overlaps inside one segment if they must overlap.
- EDLs that list only timeline positions have no source in-points; set `in` if a shot should start later in its source.
- Seam and sync detection are heuristics. Static or near-static test patterns can trip the freeze check. Treat flags as places to listen or look, not as proof.
- Relative paths in an EDL resolve against the EDL's folder; paths inside a notes file resolve against the current working directory.

## Examples
- Music-only fix: notes `[{"op": "replace_audio", "path": "music_v2.wav"}]` → `notes` → `render`. Expect `mode: audio_remux`, 1 ffmpeg call, identical video stream MD5.
- Single-shot swap: notes `[{"shot": "08", "op": "swap_shot", "src": "shot_08_alt.mp4"}]` → `notes` → `render`. Expect only that shot's segment in `segments_rendered`.
- A shot-list EDL given as a JSON list of `{idx, start_s, end_s, dur_s, source, act, transition_in}` works directly with `render`; `act` becomes the segment.
- Try it all on synthetic media: `bash examples/demo.sh`.
