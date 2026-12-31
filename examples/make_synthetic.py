#!/usr/bin/env python3
"""Generate the synthetic demo media with ffmpeg: test-pattern clips plus sine-tone music.

Nothing here is real footage or real music. Every file is made from ffmpeg's built-in
lavfi sources (testsrc2, smptebars, rgbtestsrc, mandelbrot, gradients, sine).

  python3 examples/make_synthetic.py OUT_DIR

Writes OUT_DIR/clips/shot_01.mp4 .. shot_14.mp4, OUT_DIR/clips/shot_08_alt.mp4,
OUT_DIR/audio/music_v1.wav, OUT_DIR/audio/music_v2.wav and OUT_DIR/edl.json
(14 shots in 7 segments, with a few dissolves and two text cards).
"""
import json, os, subprocess, sys

W, H, FPS = 1280, 720, 24
PATTERNS = ["testsrc2", "smptebars", "rgbtestsrc", "mandelbrot", "gradients", "testsrc", "smptehdbars"]
HUES = [0, 40, 90, 140, 190, 240, 290]


def ff(args):
    subprocess.run(["ffmpeg", "-y", "-v", "error"] + args, check=True)


def clip(path, pattern, hue, seconds=6.0):
    src = f"{pattern}=s={W}x{H}:r={FPS}"
    if pattern == "gradients":
        src = f"gradients=s={W}x{H}:r={FPS}:speed=0.05"
    vf = f"hue=h={hue},format=yuv420p" if hue else "format=yuv420p"
    ff(["-f", "lavfi", "-i", src, "-t", f"{seconds}", "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "20", "-an", path])


def music(path, freqs, seconds=40.0, bpm=120):
    """A click track at the given tempo over a chord of sine tones, normalized to about -14 LUFS."""
    beat = 60.0 / bpm
    inputs, mix = [], []
    for i, f in enumerate(freqs):
        inputs += ["-f", "lavfi", "-i", f"sine=frequency={f}:sample_rate=48000:duration={seconds}"]
        mix.append(f"[{i}:a]volume=0.25[t{i}]")
    n = len(freqs)
    inputs += ["-f", "lavfi", "-i", f"sine=frequency=1000:sample_rate=48000:duration={seconds}"]
    # short clicks on every beat
    mix.append(f"[{n}:a]volume='if(lt(mod(t,{beat}),0.03),1.2,0)':eval=frame[clk]")
    labels = "".join(f"[t{i}]" for i in range(n)) + "[clk]"
    fc = ";".join(mix) + f";{labels}amix=inputs={n + 1}:normalize=0,loudnorm=I=-14:TP=-2:LRA=11,aresample=48000[a]"
    ff(inputs + ["-filter_complex", fc, "-map", "[a]", "-ac", "2", "-c:a", "pcm_s16le", path])


def edl(root):
    shots = []
    for i in range(14):
        s = {"id": f"{i + 1:02d}", "src": f"clips/shot_{i + 1:02d}.mp4", "in": 0.5, "duration": 2.6,
             "segment": f"seg{i // 2 + 1}"}
        if i in (3, 7, 11):
            s["transition_in"] = {"type": "dissolve", "duration": 0.5}
        shots.append(s)
    return {"film": "synthetic-demo", "fps": FPS, "size": [W, H],
            "audio": {"path": "audio/music_v1.wav"}, "shots": shots,
            "cards": [{"start": 1.0, "end": 4.0, "text": "Synthetic demo"},
                      {"start": 20.0, "end": 23.0, "text": "Act three"}]}


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "demo_media"
    os.makedirs(os.path.join(out, "clips"), exist_ok=True)
    os.makedirs(os.path.join(out, "audio"), exist_ok=True)
    for i in range(14):
        clip(os.path.join(out, "clips", f"shot_{i + 1:02d}.mp4"), PATTERNS[i % len(PATTERNS)], HUES[(i * 3) % len(HUES)])
    clip(os.path.join(out, "clips", "shot_08_alt.mp4"), "rgbtestsrc", 300)
    music(os.path.join(out, "audio", "music_v1.wav"), [220, 277.18, 329.63])
    music(os.path.join(out, "audio", "music_v2.wav"), [196, 246.94, 293.66, 392])
    with open(os.path.join(out, "edl.json"), "w") as f:
        json.dump(edl(out), f, indent=2)
        f.write("\n")
    print(json.dumps({"out": os.path.abspath(out), "clips": 15, "music": 2}))


if __name__ == "__main__":
    main()
