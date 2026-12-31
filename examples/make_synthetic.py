#!/usr/bin/env python3
"""Generate the synthetic demo media with ffmpeg: test-pattern clips plus sine-tone music.

Nothing here is real footage or real music. Every file is made from ffmpeg's built-in
lavfi sources (testsrc2, mandelbrot, gradients, testsrc, sine). Every clip keeps moving.

  python3 examples/make_synthetic.py OUT_DIR

Writes OUT_DIR/clips/shot_01.mp4 .. shot_14.mp4, OUT_DIR/clips/shot_08_alt.mp4,
OUT_DIR/audio/music_v1.wav, OUT_DIR/audio/music_v2.wav and OUT_DIR/edl.json
(14 shots in 7 segments, 35 s). Every cut lands on a beat of the 120 BPM music.
Segment boundaries are hard cuts; three shots inside a segment start with a dissolve.
"""
import json, os, subprocess, sys
from concurrent.futures import ThreadPoolExecutor

W, H, FPS = 1280, 720, 24
PATTERNS = ["testsrc2", "gradients", "mandelbrot", "testsrc", "gradients", "testsrc2", "mandelbrot"]
HUES = [0, 30, 60, 120, 180, 240, 300]


def ff(args):
    subprocess.run(["ffmpeg", "-y", "-v", "error"] + args, check=True)


def clip(path, pattern, hue, seconds=4.0, palette=0):
    """Moving test pattern: the source animates and the whole frame scrolls."""
    if pattern == "gradients":
        colors = [("0x1e4d8c", "0xe0a030", "0x2a9d8f"), ("0x8c2f6b", "0xf2c14e", "0x3a6ea5"),
                  ("0x264653", "0xe76f51", "0x8ab17d")][palette % 3]
        src = (f"gradients=s={W}x{H}:r={FPS}:speed=0.05:nb_colors=3:"
               f"c0={colors[0]}:c1={colors[1]}:c2={colors[2]}:seed={100 + palette}")
    elif pattern == "mandelbrot":
        src = f"mandelbrot=s={W // 2}x{H // 2}:r={FPS}:maxiter=80:end_pts=144"
    else:
        src = f"{pattern}=s={W}x{H}:r={FPS}"
    direction = 0.004 if palette % 2 == 0 else -0.004
    vf = (f"scale={W}:{H},hue=h={hue},scroll=horizontal={direction}:vertical=0.002,"
          f"eq=contrast=0.85:brightness=-0.03,format=yuv420p")
    ff(["-f", "lavfi", "-i", src, "-t", f"{seconds}", "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "20", "-threads", "2", "-an", path])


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
        # 120 BPM: a beat every 0.5 s. Each shot advances the timeline by 2.5 s.
        s = {"id": f"{i + 1:02d}", "src": f"clips/shot_{i + 1:02d}.mp4", "in": 0.25, "duration": 2.5,
             "segment": f"seg{i // 2 + 1}"}
        if i > 0:
            if i in (3, 7, 11):
                # Dissolve inside one segment. Extend the shot by the overlap so the next cut stays on the beat.
                s["transition_in"] = {"type": "dissolve", "duration": 0.5}
                s["duration"] = 3.0
            else:
                # Hard cut, including every segment boundary.
                s["transition_in"] = {"type": "cut", "duration": 0.0}
        shots.append(s)
    return {"film": "synthetic-demo", "fps": FPS, "size": [W, H],
            "audio": {"path": "audio/music_v1.wav"}, "shots": shots,
            "cards": [{"start": 1.0, "end": 4.0, "text": "Synthetic demo"},
                      {"start": 20.0, "end": 23.0, "text": "Act three"}]}


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "demo_media"
    os.makedirs(os.path.join(out, "clips"), exist_ok=True)
    os.makedirs(os.path.join(out, "audio"), exist_ok=True)
    jobs = []
    for i in range(14):
        jobs.append((os.path.join(out, "clips", f"shot_{i + 1:02d}.mp4"), PATTERNS[i % len(PATTERNS)],
                     HUES[(i * 3) % len(HUES)], 4.0, i))
    jobs.append((os.path.join(out, "clips", "shot_08_alt.mp4"), "testsrc", 180, 4.0, 2))
    with ThreadPoolExecutor(max_workers=max(1, min(4, os.cpu_count() or 1))) as pool:
        list(pool.map(lambda args: clip(*args), jobs))
    music(os.path.join(out, "audio", "music_v1.wav"), [220, 277.18, 329.63])
    music(os.path.join(out, "audio", "music_v2.wav"), [196, 246.94, 293.66, 392])
    with open(os.path.join(out, "edl.json"), "w") as f:
        json.dump(edl(out), f, indent=2)
        f.write("\n")
    print(json.dumps({"out": os.path.abspath(out), "clips": 15, "music": 2}))


if __name__ == "__main__":
    main()
