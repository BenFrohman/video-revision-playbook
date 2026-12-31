#!/usr/bin/env bash
# Synthetic demo of the video revision playbook: baseline render, music-only fix, single-shot swap.
# Usage: bash examples/demo.sh [WORK_DIR]   (default: a new folder under the system temp dir)
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-python3}"
WORK="${1:-$(mktemp -d -t vrp-demo-XXXXXX)}"
mkdir -p "$WORK"
cd "$WORK"

vmd5() { ffmpeg -v error -i "$1" -map 0:v -c copy -f md5 - | cut -d= -f2; }
amd5() { ffmpeg -v error -i "$1" -map 0:a -c copy -f md5 - | cut -d= -f2; }

echo "== generate synthetic media in $WORK/media"
"$PY" "$HERE/examples/make_synthetic.py" media >/dev/null

echo "== baseline render (540p proxy)"
"$PY" "$HERE/scripts/vrp.py" render media/edl.json --out base.mp4 --cache cache

echo "== music lock + beat snap"
"$PY" "$HERE/scripts/vrp.py" music-lock media/audio/music_v1.wav --out lock.json
# The demo approves its own generated beat grid; review the beats of real music before approving.
"$PY" -c '
import json, sys
lock = json.load(open(sys.argv[1]))
lock["approved"] = True
with open(sys.argv[1], "w") as f:
    json.dump(lock, f, indent=1)
' lock.json
"$PY" "$HERE/scripts/vrp.py" snap media/edl.json lock.json --out edl_snapped.json

echo "== round 1: music-only fix (replace_audio)"
cat > notes_music.json <<'EOF'
{"round": 1, "notes": [{"op": "replace_audio", "path": "media/audio/music_v2.wav"}]}
EOF
"$PY" "$HERE/scripts/vrp.py" notes media/edl.json notes_music.json --out edl_music.json
"$PY" "$HERE/scripts/vrp.py" render edl_music.json --out music_fix.mp4 --cache cache
echo "video MD5 base:      $(vmd5 base.mp4)"
echo "video MD5 music fix: $(vmd5 music_fix.mp4)"
echo "audio MD5 base:      $(amd5 base.mp4)"
echo "audio MD5 music fix: $(amd5 music_fix.mp4)"

echo "== round 2: single-shot swap (shot 08)"
cat > notes_swap.json <<'EOF'
{"round": 2, "notes": [{"shot": "08", "op": "swap_shot", "src": "media/clips/shot_08_alt.mp4"}]}
EOF
"$PY" "$HERE/scripts/vrp.py" notes edl_music.json notes_swap.json --out edl_swap.json
"$PY" "$HERE/scripts/vrp.py" plan edl_swap.json --cache cache
"$PY" "$HERE/scripts/vrp.py" render edl_swap.json --out swap.mp4 --cache cache

echo "== QA on the swapped render"
"$PY" "$HERE/scripts/vrp.py" qa swap.mp4 --edl edl_swap.json --out qa.json
"$PY" -c '
import json, sys
rep = json.load(open(sys.argv[1]))
if rep.get("pass") is not True:
    sys.exit("QA failed: see " + sys.argv[1])
' qa.json
echo "demo outputs: $WORK"
