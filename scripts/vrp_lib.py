"""Low-cost video revision playbook: EDL parsing, cache keys, segment rendering,
beat snapping, batched notes and one-call QA. Standard library + ffmpeg; numpy/librosa for audio analysis."""
import hashlib, json, os, re, shutil, subprocess, time

FPS_DEFAULT = 24
XFADE_MAP = {  # named transitions -> ffmpeg xfade names
    "cut": None, "hard_cut": None, "fade_in": None,
    "fade": "fade", "dissolve": "dissolve", "dissolve_short": "dissolve", "beat_blend": "dissolve",
    "fadewhite": "fadewhite", "flash_white": "fadewhite", "soft_glow": "fadewhite",
    "fadeblack": "fadeblack", "wipe_left": "wipeleft", "whip_left": "slideleft", "whip_right": "slideright",
    "roll_cw": "radial", "roll_ccw": "radial",
    "zoom_through": "zoomin", "zoomin": "zoomin", "pitch_up": "slideup", "pitch_down": "slidedown",
    "pixel_sort": "pixelize", "circleopen": "circleopen",
}
XFADE_OK = {"fade","dissolve","fadewhite","fadeblack","wipeleft","wiperight","slideleft","slideright","smoothleft",
            "radial","zoomin","pixelize","circleopen","slideup","slidedown"}
FONT_DEFAULT = "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"


class EDLError(ValueError):
    pass


def run(cmd, log=None):
    if log is not None:
        log.append(" ".join(cmd))
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError("command failed: %s\n%s" % (" ".join(cmd), p.stderr.decode()[-2000:]))
    return p


def probe_duration(path):
    p = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path])
    return float(p.stdout.decode().strip())


# ---------------------------------------------------------------- EDL parsing
def _t(v):
    """Parse seconds or 'm:ss(.s)' timestamps."""
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if ":" in s:
        m, sec = s.split(":", 1)
        return int(m) * 60 + float(sec)
    return float(s)


def load_edl(path):
    with open(path) as f:
        edl = json.load(f)
    base = os.path.dirname(os.path.abspath(path))
    return normalize_edl(edl, base)


def normalize_edl(edl, base="."):
    """Validate and fill defaults. Returns a normalized EDL dict."""
    if isinstance(edl, list):  # tolerate a bare shot list
        edl = {"shots": edl}
    if not isinstance(edl, dict) or not isinstance(edl.get("shots"), list) or not edl["shots"]:
        raise EDLError("EDL must be an object with a non-empty 'shots' list")
    out = dict(edl)
    out.setdefault("film", "film")
    out["fps"] = int(edl.get("fps", FPS_DEFAULT))
    size = edl.get("size", [1920, 1080])
    out["size"] = [int(size[0]), int(size[1])]
    audio = edl.get("audio") or {}
    if isinstance(audio, str):
        audio = {"path": audio}
    audio = dict(audio)
    if audio.get("path"):
        audio["path"] = _abs(audio["path"], base)
    audio.setdefault("offset", 0.0)
    audio.setdefault("gain_db", 0.0)
    out["audio"] = audio
    shots = []
    ids = set()
    for i, s in enumerate(edl["shots"]):
        if not isinstance(s, dict):
            raise EDLError(f"shot {i} is not an object")
        s = dict(s)
        sid = str(s.get("id", s.get("idx", i + 1)))
        if sid in ids:
            raise EDLError(f"duplicate shot id {sid}")
        ids.add(sid)
        src = s.get("src", s.get("path", s.get("source")))
        if src is None:
            raise EDLError(f"shot {sid}: missing src")
        if "duration" in s:
            dur = float(s["duration"])
        elif "dur_s" in s:
            dur = float(s["dur_s"])
        elif "start_s" in s and "end_s" in s:
            dur = float(s["end_s"]) - float(s["start_s"])
        elif "out" in s and "in" in s:
            dur = (float(s["out"]) - float(s["in"])) / float(s.get("speed", 1.0))
        else:
            raise EDLError(f"shot {sid}: need duration (or start_s/end_s, or in/out)")
        if dur <= 0:
            raise EDLError(f"shot {sid}: duration must be > 0")
        tr = s.get("transition_in", s.get("transition", {}))
        if isinstance(tr, str):
            tr = {"type": tr}
        tr = dict(tr or {})
        tr.setdefault("type", "cut")
        tr.setdefault("duration", 0.0)
        tr["duration"] = float(tr["duration"])
        if i == 0:
            tr = {"type": tr["type"] if tr["type"] == "fade_in" else "cut", "duration": 0.0}
        if tr["duration"] < 0:
            raise EDLError(f"shot {sid}: negative transition duration")
        src_abs = src if src in ("BLACK", "END", "COLOR") else _abs(src, base)
        if src_abs not in ("BLACK", "END", "COLOR") and not os.path.exists(src_abs):
            raise EDLError(f"shot {sid}: source not found: {src_abs}")
        shots.append({
            "id": sid, "src": src_abs, "in": float(s.get("in", 0.0)), "duration": round(dur, 6),
            "speed": float(s.get("speed", 1.0)), "segment": str(s.get("segment", s.get("act", "main"))),
            "transition_in": tr, "label": s.get("label", sid),
            **({"text": s["text"]} if "text" in s else {}),
        })
    out["shots"] = shots
    cards = []
    for c in edl.get("cards", []) or []:
        c = dict(c)
        c["start"], c["end"] = _t(c["start"]), _t(c["end"])
        if c["end"] <= c["start"]:
            raise EDLError(f"card '{c.get('text','')}' ends before it starts")
        cards.append(c)
    out["cards"] = cards
    compute_timeline(out)
    return out


def _abs(p, base):
    return p if os.path.isabs(p) else os.path.normpath(os.path.join(base, p))


def compute_timeline(edl):
    """Fill shot start/end on the film timeline. Overlapping transitions shorten the timeline."""
    t = 0.0
    for i, s in enumerate(edl["shots"]):
        ov = s["transition_in"]["duration"] if i > 0 else 0.0
        if i > 0 and ov >= min(s["duration"], edl["shots"][i - 1]["duration"]):
            raise EDLError(f"shot {s['id']}: transition longer than adjacent shot")
        s["start"] = round(t - ov, 6)
        s["end"] = round(s["start"] + s["duration"], 6)
        t = s["end"]
    edl["duration"] = round(t, 6)
    return edl


def save_edl(edl, path):
    clean = {k: v for k, v in edl.items() if k != "duration"}
    shots = []
    for s in clean["shots"]:
        shots.append({k: v for k, v in s.items() if k not in ("start", "end")})
    clean["shots"] = shots
    with open(path, "w") as f:
        json.dump(clean, f, indent=2)
        f.write("\n")


# ---------------------------------------------------------------- cache keys
def file_sig(path):
    if path in ("BLACK", "END", "COLOR") or not os.path.exists(path):
        return {"path": path}
    st = os.stat(path)
    return {"path": os.path.realpath(path), "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]


def shot_key(shot, prof):
    return _hash({"shot": {k: shot[k] for k in ("src", "in", "duration", "speed") if k in shot},
                  "text": shot.get("text"), "file": file_sig(shot["src"]), "prof": prof})


def group_segments(edl):
    """Consecutive shots sharing a 'segment' label form one segment (act)."""
    segs = []
    seen = {}
    for i, s in enumerate(edl["shots"]):
        if segs and segs[-1]["base"] == s["segment"]:
            segs[-1]["idx"].append(i)
        else:
            seen[s["segment"]] = seen.get(s["segment"], 0) + 1
            n = seen[s["segment"]]
            segs.append({"name": s["segment"] if n == 1 else f"{s['segment']}#{n}", "base": s["segment"], "idx": [i]})
    return segs


def segment_key(edl, seg, prof, shot_keys):
    idx = seg["idx"]
    first = idx[0]
    shots = edl["shots"]
    # incoming boundary transition is baked into this segment's head (except segment 0)
    entries = []
    for j, i in enumerate(idx):
        e = {"k": shot_keys[i]}
        if j > 0 or first > 0:
            e["tr"] = shots[i]["transition_in"]
        entries.append(e)
    a, b = shots[first]["start"], shots[idx[-1]]["end"]
    cards = [c for c in edl["cards"] if c["end"] > a and c["start"] < b]
    tail = None
    if idx[-1] == len(shots) - 1:
        tail = "end"
    return _hash({"seg": seg["name"], "entries": entries, "cards": cards, "origin": round(a, 6),
                  "prof": prof, "tail": tail, "fade_in": shots[0]["transition_in"]["type"] if first == 0 else None})


def picture_key(seg_keys, prof):
    return _hash({"segments": seg_keys, "prof": prof})


# ---------------------------------------------------------------- profiles
def profile(lock, fps, size):
    if lock:
        w, h = size
        return {"name": "lock1080", "w": w, "h": h, "fps": fps, "crf": 18, "preset": "medium", "abitrate": "256k"}
    h = 540
    w = int(round(size[0] * h / size[1] / 2) * 2)
    return {"name": "proxy540", "w": w, "h": h, "fps": fps, "crf": 26, "preset": "veryfast", "abitrate": "128k"}


ENC_COMMON = ["-video_track_timescale", "24000", "-pix_fmt", "yuv420p", "-an"]


def _enc(prof):
    return ["-c:v", "libx264", "-preset", prof["preset"], "-crf", str(prof["crf"]), "-threads", "4"] + ENC_COMMON


# ---------------------------------------------------------------- rendering
def render_shot(shot, prof, out, log):
    W, H, fps = prof["w"], prof["h"], prof["fps"]
    d = shot["duration"]
    if shot["src"] in ("BLACK", "END", "COLOR"):
        cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=black:s={W}x{H}:r={fps}:d={d:.6f}"]
        vf = "format=yuv420p"
        if shot["src"] == "END":
            txt = shot.get("text", "END")
            vf += (f",drawtext=fontfile='{FONT_DEFAULT}':text='{txt}':fontsize={int(H*0.07)}:fontcolor=white:"
                   f"x=(w-text_w)/2:y=(h-text_h)/2")
        cmd += ["-vf", vf, "-frames:v", str(int(round(d * fps)))] + _enc(prof) + [out]
    else:
        spd = shot["speed"]
        need_src = d * spd + 0.1
        vf = (f"setpts=(PTS-STARTPTS)*{spd:.6f},scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,"
              f"crop={W}:{H},setsar=1,fps={fps},tpad=stop_mode=clone:stop_duration=2,trim=duration={d:.6f},"
              f"setpts=PTS-STARTPTS,format=yuv420p")
        cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{shot['in']:.6f}", "-t", f"{need_src:.6f}", "-i", shot["src"],
               "-vf", vf, "-frames:v", str(int(round(d * fps)))] + _enc(prof) + [out]
    run(cmd, log)


def _xfade_name(tr):
    t = tr["type"]
    if t in XFADE_MAP:
        return XFADE_MAP[t]
    return t if t in XFADE_OK else "fade"


def _alpha(c, off):
    st, en = c["start"] - off, c["end"] - off
    fi = float(c.get("fade", 0.6))
    fi = max(0.01, min(fi, (en - st) / 2))
    return (f"if(lt(t,{st:.3f}),0,if(lt(t,{st+fi:.3f}),(t-{st:.3f})/{fi:.3f},"
            f"if(lt(t,{en-fi:.3f}),1,if(lt(t,{en:.3f}),({en:.3f}-t)/{fi:.3f},0))))")


def render_segment(edl, seg, prof, shot_files, out, workdir, log):
    shots = edl["shots"]
    idx = seg["idx"]
    first = idx[0]
    fps = prof["fps"]
    inputs, fc = [], []
    for n, i in enumerate(idx):
        inputs += ["-i", shot_files[i]]
        fc.append(f"[{n}:v]fps={fps},settb=1/{fps*1000},format=yuv420p[s{n}]")
    # incoming boundary transition from the previous segment: blend from black over its duration
    head_tr = shots[first]["transition_in"] if first > 0 else None
    cur, cur_len = "s0", shots[first]["duration"]
    n_in = len(idx)
    if head_tr and head_tr["duration"] > 0 and _xfade_name(head_tr):
        hd = head_tr["duration"]
        inputs += ["-f", "lavfi", "-i", f"color=c=black:s={prof['w']}x{prof['h']}:r={fps}:d={hd:.6f}"]
        fc.append(f"[{n_in}:v]fps={fps},settb=1/{fps*1000},format=yuv420p,trim=duration={hd:.6f}[hb]")
        fc.append(f"[hb][s0]xfade=transition={_xfade_name(head_tr)}:duration={hd:.6f}:offset=0[h0]")
        cur = "h0"
        n_in += 1
    for n in range(1, len(idx)):
        tr = shots[idx[n]]["transition_in"]
        dd = shots[idx[n]]["duration"]
        nxt = f"j{n}"
        if tr["duration"] > 0 and _xfade_name(tr):
            ov = tr["duration"]
            fc.append(f"[{cur}][s{n}]xfade=transition={_xfade_name(tr)}:duration={ov:.6f}:offset={cur_len-ov:.6f}[{nxt}]")
            cur_len = cur_len - ov + dd
        else:
            fc.append(f"[{cur}][s{n}]concat=n=2:v=1:a=0[{nxt}]")
            cur_len += dd
        cur = nxt
    origin = shots[first]["start"]
    seg_end = shots[idx[-1]]["end"]
    post = []
    if first == 0 and shots[0]["transition_in"]["type"] == "fade_in":
        post.append("fade=t=in:st=0:d=1.0")
    if idx[-1] == len(shots) - 1:
        post.append(f"fade=t=out:st={max(0, cur_len-1.0):.3f}:d=1.0")
    k = 0
    chain = cur
    if post:
        fc.append(f"[{chain}]{','.join(post)}[p]")
        chain = "p"
    for c in edl["cards"]:
        if c["end"] <= origin or c["start"] >= seg_end:
            continue
        tf = os.path.join(workdir, f"card_{_hash(c)}.txt")
        with open(tf, "w") as f:
            f.write(c["text"])
        font = c.get("font", FONT_DEFAULT)
        fs = int(prof["h"] * float(c.get("size", 0.047)))
        y = c.get("y", "(h*0.76)-text_h/2")
        nxt = f"c{k}"
        fc.append(f"[{chain}]drawtext=fontfile='{font}':textfile='{tf}':fontsize={fs}:fontcolor=white@0.92:"
                  f"shadowcolor=black@0.85:shadowx=0:shadowy=2:box=1:boxcolor=black@0.38:boxborderw=10:"
                  f"x=(w-text_w)/2:y={y}:alpha='{_alpha(c, origin)}'[{nxt}]")
        chain = nxt
        k += 1
    fc.append(f"[{chain}]format=yuv420p[vout]")
    cmd = ["ffmpeg", "-y", "-v", "error"] + inputs + ["-filter_complex", ";".join(fc), "-map", "[vout]",
           "-frames:v", str(int(round(cur_len * fps)))] + _enc(prof) + [out]
    run(cmd, log)


def frames_of(path):
    p = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries",
             "stream=nb_read_packets", "-of", "csv=p=0", path])
    return int(p.stdout.decode().strip())


def render(edl_path, out, cache_dir, lock=False, force=False):
    t0 = time.time()
    edl = load_edl(edl_path)
    prof = profile(lock, edl["fps"], edl["size"])
    os.makedirs(cache_dir, exist_ok=True)
    work = os.path.join(cache_dir, "work")
    os.makedirs(work, exist_ok=True)
    log = []
    shots = edl["shots"]
    sk = [shot_key(s, prof) for s in shots]
    shot_files, shots_rendered = [], 0
    for s, k in zip(shots, sk):
        f = os.path.join(cache_dir, f"shot_{k}.mp4")
        if force or not os.path.exists(f):
            render_shot(s, prof, f, log)
            shots_rendered += 1
        shot_files.append(f)
    segs = group_segments(edl)
    seg_keys, seg_files, rendered, reused = [], [], [], []
    for seg in segs:
        k = segment_key(edl, seg, prof, sk)
        f = os.path.join(cache_dir, f"seg_{k}.mp4")
        if force or not os.path.exists(f):
            render_segment(edl, seg, prof, shot_files, f, work, log)
            rendered.append(seg["name"])
        else:
            reused.append(seg["name"])
        seg_keys.append(k)
        seg_files.append(f)
    pk = picture_key(seg_keys, prof)
    pic = os.path.join(cache_dir, f"pic_{pk}.mp4")
    picture_built = False
    if force or not os.path.exists(pic):
        lst = os.path.join(work, f"concat_{pk}.txt")
        with open(lst, "w") as f:
            for p in seg_files:
                f.write(f"file '{os.path.abspath(p)}'\n")
        run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", pic], log)
        picture_built = True
    # audio
    a = edl["audio"]
    mode = "segments_rendered" if picture_built else "audio_remux"
    akey = _hash({"a": a, "file": file_sig(a["path"]) if a.get("path") else None, "pk": pk, "prof": prof["name"],
                  "dur": edl["duration"]})
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    dur = edl["duration"]
    if a.get("path"):
        af = []
        if a.get("offset"):
            af.append(f"adelay={int(round(float(a['offset'])*1000))}:all=1" if a["offset"] > 0 else f"atrim=start={-float(a['offset'])}")
        if a.get("gain_db"):
            af.append(f"volume={float(a['gain_db'])}dB")
        af.append("apad")
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", pic, "-i", a["path"], "-map", "0:v:0", "-map", "1:a:0",
               "-c:v", "copy", "-af", ",".join(af), "-c:a", "aac", "-b:a", prof["abitrate"], "-ar", "48000",
               "-t", f"{dur:.6f}", "-movflags", "+faststart", out]
    else:
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", pic, "-c", "copy", "-movflags", "+faststart", out]
    run(cmd, log)
    manifest = {"edl": os.path.abspath(edl_path), "out": os.path.abspath(out), "profile": prof["name"],
                "mode": mode, "video_reencoded_in_final_mux": False,
                "segments_total": len(segs), "segments_rendered": rendered, "segments_reused": reused,
                "shots_rendered": shots_rendered, "picture_rebuilt_by_concat_copy": picture_built,
                "ffmpeg_calls": len(log), "wall_s": round(time.time() - t0, 2), "audio_key": akey,
                "picture_key": pk, "film_duration_s": dur, "commands": log}
    with open(os.path.splitext(out)[0] + ".render.json", "w") as f:
        json.dump(manifest, f, indent=2)
    return manifest


# ---------------------------------------------------------------- music lock + beat snapping
def music_lock(song, out, sr=22050):
    import numpy as np, librosa
    y, sr = librosa.load(song, sr=sr, mono=True)
    hop = 512
    oenv = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop)
    tempo, beats = librosa.beat.beat_track(onset_envelope=oenv, sr=sr, hop_length=hop, units="time")
    beats = [round(float(b), 3) for b in np.atleast_1d(beats)]
    # drops: largest positive jumps of short-term RMS (1 s window) over the track
    rms = librosa.feature.rms(y=y, hop_length=hop)[0]
    t = librosa.frames_to_time(np.arange(len(rms)), sr=sr, hop_length=hop)
    w = max(1, int(1.0 * sr / hop))
    db = 20 * np.log10(rms + 1e-9)
    jump = np.array([db[i:i + w].mean() - db[max(0, i - w):i].mean() if i >= w else 0 for i in range(len(db))])
    order = np.argsort(jump)[::-1]
    drops = []
    for i in order:
        if jump[i] < 3.0 or len(drops) >= 5:
            break
        if all(abs(t[i] - d["t"]) > 4.0 for d in drops):
            tt = float(t[i])
            if beats:
                tt = min(beats, key=lambda b: abs(b - tt))
            drops.append({"t": round(tt, 3), "rise_db": round(float(jump[i]), 2)})
    lock = {"song": os.path.abspath(song), "approved": False, "tempo_bpm": round(float(np.atleast_1d(tempo)[0]), 2),
            "beats": beats, "downbeats": beats[::4], "drops": sorted(drops, key=lambda d: d["t"]),
            "duration": round(len(y) / sr, 3),
            "note": "Review beats/drops, then set approved=true. snap refuses an unapproved lock unless --force."}
    with open(out, "w") as f:
        json.dump(lock, f, indent=1)
    return lock


def snap_edl(edl, lock, tolerance=0.12, keep_total=True):
    """Move interior cut points (shot starts) to the nearest approved beat within tolerance.
    Shot durations are adjusted so the rest of the timeline is unchanged."""
    beats = sorted(float(b) for b in lock.get("beats", []))
    if not beats:
        raise EDLError("music lock has no beats")
    shots = edl["shots"]
    compute_timeline(edl)
    moved = []
    for i in range(1, len(shots)):
        st = shots[i]["start"]
        nb = min(beats, key=lambda b: abs(b - st))
        delta = nb - st
        if abs(delta) < 1e-6 or abs(delta) > tolerance:
            continue
        prev = shots[i - 1]
        # changing this cut by delta changes previous shot duration by delta (overlaps unchanged)
        if prev["duration"] + delta < 0.2 or shots[i]["duration"] - delta < 0.2:
            continue
        prev["duration"] = round(prev["duration"] + delta, 6)
        if not keep_total:
            pass
        else:
            shots[i]["duration"] = round(shots[i]["duration"] - delta, 6)
        moved.append({"shot": shots[i]["id"], "from": round(st, 3), "to": round(nb, 3)})
    compute_timeline(edl)
    return moved


# ---------------------------------------------------------------- batched notes
def _find_shot(edl, note):
    shots = edl["shots"]
    if "shot" in note:
        for s in shots:
            if s["id"] == str(note["shot"]) or s["label"] == str(note["shot"]):
                return s
        raise EDLError(f"note targets unknown shot {note['shot']}")
    if "at" in note:
        t = _t(note["at"])
        compute_timeline(edl)
        for s in shots:
            if s["start"] <= t < s["end"]:
                return s
        return shots[-1]
    raise EDLError("note needs 'shot' or 'at'")


def load_notes(path):
    with open(path) as f:
        txt = f.read()
    if path.endswith((".yaml", ".yml")):
        import yaml
        data = yaml.safe_load(txt)
    else:
        data = json.loads(txt)
    if isinstance(data, list):
        data = {"notes": data}
    return data


def apply_notes(edl, notes):
    """Apply a whole revision round in one pass. Returns a list of applied-change descriptions."""
    applied = []
    for n in notes.get("notes", []):
        op = n.get("op")
        if op in ("swap", "swap_shot", "replace_shot"):
            s = _find_shot(edl, n)
            new = n.get("src", n.get("path"))
            if not new:
                raise EDLError("swap note needs src")
            s["src"] = new if new in ("BLACK", "END") else os.path.abspath(new)
            if "in" in n:
                s["in"] = float(n["in"])
            if "speed" in n:
                s["speed"] = float(n["speed"])
            applied.append(f"swap {s['id']} -> {os.path.basename(s['src'])}")
        elif op in ("audio", "replace_audio", "set_audio"):
            edl["audio"]["path"] = os.path.abspath(n["path"])
            for k in ("offset", "gain_db"):
                if k in n:
                    edl["audio"][k] = float(n[k])
            applied.append(f"audio -> {os.path.basename(n['path'])}")
        elif op == "trim":
            s = _find_shot(edl, n)
            if "in" in n:
                s["in"] = float(n["in"])
            if "duration" in n:
                s["duration"] = float(n["duration"])
            applied.append(f"trim {s['id']}")
        elif op in ("transition", "set_transition"):
            s = _find_shot(edl, n)
            if "type" in n:
                s["transition_in"]["type"] = n["type"]
            if "duration" in n:
                s["transition_in"]["duration"] = float(n["duration"])
            applied.append(f"transition {s['id']} -> {s['transition_in']}")
        elif op in ("card", "set_card"):
            cards = edl["cards"]
            tgt = None
            if "index" in n:
                tgt = cards[int(n["index"])]
            elif "at" in n:
                t = _t(n["at"])
                tgt = next((c for c in cards if c["start"] <= t <= c["end"]), None)
            if n.get("remove") and tgt is not None:
                cards.remove(tgt)
                applied.append("card removed")
                continue
            if tgt is None:
                tgt = {"start": _t(n["start"]), "end": _t(n["end"]), "text": n.get("text", "")}
                cards.append(tgt)
            for k in ("text", "fade", "size", "y"):
                if k in n:
                    tgt[k] = n[k]
            for k in ("start", "end"):
                if k in n and tgt in cards:
                    tgt[k] = _t(n[k])
            applied.append(f"card '{tgt['text'][:30]}'")
        elif op == "move_cut":
            s = _find_shot(edl, n)
            i = edl["shots"].index(s)
            if i == 0:
                raise EDLError("cannot move the start of the film")
            compute_timeline(edl)
            delta = _t(n["to"]) - s["start"]
            edl["shots"][i - 1]["duration"] = round(edl["shots"][i - 1]["duration"] + delta, 6)
            s["duration"] = round(s["duration"] - delta, 6)
            applied.append(f"cut {s['id']} moved by {delta:+.3f}s")
        else:
            raise EDLError(f"unknown note op {op!r}")
    compute_timeline(edl)
    return applied
