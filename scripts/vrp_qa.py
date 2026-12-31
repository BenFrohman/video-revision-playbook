"""One-call automatic QA: contact sheet, loudness, audio seam detection, beat/chroma mismatch at joins,
picture transition checks (black dip, flash, freeze) and optional sync against a reference song."""
import json, os, re, subprocess
import numpy as np

HOP_S = 0.05


def _decode(path, sr=22050):
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"])
    return np.frombuffer(raw, np.float32).copy(), sr


def loudness(path):
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-vn", "-af", "ebur128=peak=true", "-f", "null", "-"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    txt = p.stderr.decode()
    tail = txt[txt.rfind("Summary:"):] if "Summary:" in txt else txt
    I = re.search(r"I:\s+(-?[\d.]+|-inf) LUFS", tail)
    Pk = re.search(r"Peak:\s+(-?[\d.]+|-inf) dBFS", tail)
    lufs = float(I.group(1)) if I else None
    tp = float(Pk.group(1)) if Pk else None
    ok = lufs is not None and tp is not None and abs(lufs + 14.0) <= 1.0 and tp <= -1.5
    return {"integrated_lufs": lufs, "true_peak_dbtp": tp, "target": "-14 LUFS +/-1, TP <= -1.5", "pass": bool(ok)}


def contact_sheet(path, out, cols=8, rows=6):
    dur = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path]).decode())
    n = cols * rows
    rate = n / max(dur, 0.1)
    subprocess.check_call(["ffmpeg", "-y", "-v", "error", "-i", path, "-vf",
                           f"fps={rate:.5f},scale=320:-2,tile={cols}x{rows}", "-frames:v", "1", out])
    return {"path": os.path.abspath(out), "frames": n, "every_s": round(1 / rate, 2)}


def _db(x):
    return 20 * np.log10(x + 1e-9)


def audio_features(y, sr):
    import librosa
    hop = int(round(sr * HOP_S))
    rms = librosa.feature.rms(y=y, frame_length=hop * 2, hop_length=hop, center=True)[0]
    onset = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop)
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr, hop_length=hop)
    mfcc = librosa.feature.mfcc(y=y, sr=sr, hop_length=hop, n_mfcc=13)[1:]
    tempo, beats = librosa.beat.beat_track(onset_envelope=onset, sr=sr, hop_length=hop, units="time")
    n = min(len(rms), chroma.shape[1], mfcc.shape[1], len(onset))
    return {"t": np.arange(n) * HOP_S, "rms_db": _db(rms[:n]), "onset": onset[:n], "chroma": chroma[:, :n],
            "mfcc": mfcc[:, :n], "beats": np.atleast_1d(beats), "tempo": float(np.atleast_1d(tempo)[0])}


def _win_mean(F, key, a, b):
    t = F["t"]
    m = (t >= a) & (t < b)
    if m.sum() == 0:
        return None
    v = F[key]
    return v[m].mean() if v.ndim == 1 else v[:, m].mean(1)


def sustained_jump(F, t, w=0.75, gap=0.1):
    a, b = _win_mean(F, "rms_db", t - w, t - gap), _win_mean(F, "rms_db", t + gap, t + w)
    if a is None or b is None:
        return None
    return float(b - a)


def timbre_novelty(F, t, w=1.0, gap=0.1):
    a, b = _win_mean(F, "mfcc", t - w, t - gap), _win_mean(F, "mfcc", t + gap, t + w)
    if a is None or b is None:
        return None
    return float(np.linalg.norm(b - a))


def chroma_dist(F, t, w=1.0, gap=0.1):
    a, b = _win_mean(F, "chroma", t - w, t - gap), _win_mean(F, "chroma", t + w * 0 + gap, t + w)
    if a is None or b is None:
        return None
    return float(1 - np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))


def step_curve(F, w=0.15):
    """Short level step across t (mean of the next 150 ms minus mean of the previous 150 ms)."""
    t = F["t"]
    out = np.full(len(t), np.nan)
    for i, x in enumerate(t):
        a, b = _win_mean(F, "rms_db", x - w, x), _win_mean(F, "rms_db", x, x + w)
        if a is not None and b is not None:
            out[i] = b - a
    return out


def scan_curves(F):
    t = F["t"]
    J = np.array([np.nan if (v := sustained_jump(F, x)) is None else v for x in t])
    T = np.array([np.nan if (v := timbre_novelty(F, x)) is None else v for x in t])
    C = np.array([np.nan if (v := chroma_dist(F, x)) is None else v for x in t])
    return J, T, C


def _robust_thr(v, k=4.0, floor=0.0):
    v = v[~np.isnan(v)]
    med = np.median(v)
    mad = np.median(np.abs(v - med)) * 1.4826
    return max(floor, float(med + k * mad))


def scan_seams(F, curves, min_gap=2.0, edge=1.5, tail=6.0):
    """Blind scan for edit seams: sustained level jumps, or timbre novelty peaks that coincide with a
    harmonic (chroma) change. Drum hits and ordinary chord changes rarely satisfy both."""
    J, T, C = curves
    t = F["t"]
    dur = t[-1]
    S = step_curve(F)
    step_thr = max(6.0, float(np.nanpercentile(np.abs(S), 97)))
    chr_hi = float(np.nanpercentile(C, 90))
    lvl_thr = _robust_thr(np.abs(J), 5.0, 6.0)
    tim_thr = _robust_thr(T, 4.0)
    chr_thr = float(np.nanpercentile(C, 75))
    cands = []
    for i in range(1, len(t) - 1):
        if t[i] < edge or t[i] > dur - tail:
            continue
        reasons = []
        if not np.isnan(J[i]) and abs(J[i]) >= lvl_thr:
            reasons.append("level_jump")
        if (not np.isnan(T[i]) and T[i] >= tim_thr and T[i] >= T[i - 1] and T[i] >= T[i + 1]
                and not np.isnan(C[i]) and C[i] >= chr_thr):
            reasons.append("timbre_shift")
        if (not np.isnan(S[i]) and abs(S[i]) >= step_thr and abs(S[i]) >= abs(S[i - 1]) and abs(S[i]) >= abs(S[i + 1])
                and not np.isnan(C[i]) and C[i] >= chr_hi):
            reasons.append("level_step_with_harmony_change")
        if reasons:
            score = max(abs(J[i]) / lvl_thr if not np.isnan(J[i]) else 0, (T[i] / tim_thr) if not np.isnan(T[i]) else 0)
            cands.append({"t": round(float(t[i]), 2), "reasons": reasons, "level_jump_db": round(float(J[i]), 2),
                          "timbre_novelty": round(float(T[i]), 1), "chroma_dist": round(float(C[i]), 3), "_s": score})
    merged = []
    for c in cands:
        if merged and c["t"] - merged[-1]["t"] < min_gap:
            if c["_s"] > merged[-1]["_s"]:
                merged[-1] = c
        else:
            merged.append(c)
    for c in merged:
        c.pop("_s")
    return merged, {"level_jump_db": round(lvl_thr, 2), "timbre_novelty": round(tim_thr, 1), "chroma_dist": round(chr_thr, 3),
            "level_step_db": round(step_thr, 2), "chroma_dist_high": round(chr_hi, 3)}


def check_points(F, curves, points, window=2.0):
    """Score specific known seam times (e.g. audio crossfades) against the film's own seam thresholds."""
    J, T, C = curves
    t = F["t"]
    _, thr = scan_seams(F, curves)
    out = []
    for p in points:
        m = np.where((t >= p - 0.5) & (t <= p + window))[0]
        if len(m) == 0:
            continue
        ij = m[np.nanargmax(np.abs(J[m]))]
        it = m[np.nanargmax(T[m])]
        flags = []
        if abs(J[ij]) >= thr["level_jump_db"]:
            flags.append("level_jump")
        if T[it] >= thr["timbre_novelty"] and C[it] >= thr["chroma_dist"]:
            flags.append("timbre_shift")
        S = step_curve(F)
        istep = m[np.nanargmax(np.abs(S[m]))]
        if abs(S[istep]) >= thr["level_step_db"] and C[istep] >= thr["chroma_dist_high"]:
            flags.append("level_step_with_harmony_change")
        out.append({"t": p, "max_level_jump_db": round(float(J[ij]), 2), "at": round(float(t[ij]), 2),
                    "max_timbre_novelty": round(float(T[it]), 1), "timbre_at": round(float(t[it]), 2),
                    "chroma_dist_there": round(float(C[it]), 3),
                    "max_level_step_db": round(float(S[istep]), 2), "step_at": round(float(t[istep]), 2), "flags": flags, "seam": bool(flags)})
    return out


def join_checks(F, joins, beat_tol=0.08):
    out = []
    beats = F["beats"]
    for t in joins:
        cd = chroma_dist(F, t)
        if cd is None:
            continue
        nb = float(beats[np.argmin(np.abs(beats - t))]) if len(beats) else None
        off = None if nb is None else round(t - nb, 3)
        lj = sustained_jump(F, t)
        flags = []
        if lj is not None and abs(lj) >= 6.0:
            flags.append("audio_seam")
        if 1 - cd < 0.80:
            flags.append("chroma_mismatch")
        if off is not None and abs(off) > beat_tol:
            flags.append("off_beat")
        out.append({"t": round(float(t), 3), "chroma_cos": round(1 - cd, 3), "nearest_beat": None if nb is None else round(nb, 3),
                    "beat_offset_s": off, "level_jump_db": None if lj is None else round(lj, 2), "flags": flags})
    return out


def picture_cuts(path, thresh=0.12):
    p = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vf",
                        f"scale=160:-2,select='gt(scene,{thresh})',metadata=print:file=-", "-an", "-f", "null", "-"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return [float(m) for m in re.findall(r"pts_time:([\d.]+)", p.stdout.decode())]


def picture_checks(path, joins, fps=24):
    """Per join: black dip right after the cut, flash across the transition, freeze. Plus frozen runs anywhere."""
    raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", path, "-vf", "scale=96:54,format=gray", "-f", "rawvideo", "-"])
    x = np.frombuffer(raw, np.uint8).reshape(-1, 54, 96).astype(np.float32)
    lum = x.mean((1, 2))
    d = np.abs(np.diff(x, axis=0)).mean((1, 2))
    n = len(lum)
    flagged = []
    for j in joins:
        i = int(round(j * fps))
        if i < 6 or i >= n - 6:
            continue
        pre = float(np.median(lum[i - 6:i]))
        post = lum[i:i + 12]
        flags = []
        if pre > 25 and post.min() < 0.2 * pre and post.min() < 12:
            flags.append("black_dip_after_cut")
        w = lum[max(0, i - 12):i + 12]
        base = float(np.median(np.concatenate([lum[max(0, i - 24):max(0, i - 12)], lum[i + 12:i + 24]]))) if i + 24 <= n else float(np.median(lum))
        if w.max() > 200 and w.max() > base + 80:
            flags.append("flash")
        if len(d[i:i + 12]) and (d[i:i + 12] < 0.15).sum() >= 10 and lum[i:i + 12].mean() > 8:
            flags.append("freeze_after_cut")
        if flags:
            flagged.append({"t": round(float(j), 3), "flags": flags, "lum_before": round(pre, 1), "lum_min_after": round(float(post.min()), 1),
                            "lum_max_around": round(float(w.max()), 1)})
    frozen, run = [], 0
    for i, v in enumerate(d):
        if v < 0.15:
            run += 1
        else:
            if run >= fps and lum[i - 1] > 8:
                frozen.append({"start": round((i - run) / fps, 2), "len_s": round(run / fps, 2)})
            run = 0
    return {"joins_checked": len(joins), "flagged": flagged, "frozen_runs_ge_1s": frozen[:20], "pass": not flagged}


def sync_to_reference(path, ref, win=10.0, maxlag=1.0):
    """Per-window lag of the film's audio against a reference song, from onset-envelope cross-correlation."""
    import librosa
    def oe(p):
        y, sr = _decode(p)
        hop = 220
        o = librosa.onset.onset_strength(y=y, sr=sr, hop_length=hop)
        return (o - o.mean()) / (o.std() + 1e-9), len(y) / sr
    a, da = oe(path)
    b, _ = oe(ref)
    rows = []
    t = 0.0
    while t + win <= da - 3:
        i0, i1 = int(t * 100), int((t + win) * 100)
        best = (-9.0, 0.0)
        for L in range(-int(maxlag * 100), int(maxlag * 100) + 1):
            j0, j1 = i0 + L, i1 + L
            if j0 < 0 or j1 > len(b):
                continue
            x, z = a[i0:i1], b[j0:j1]
            c = float(np.dot(x, z) / (np.linalg.norm(x) * np.linalg.norm(z) + 1e-9))
            if c > best[0]:
                best = (c, L / 100)
        rows.append({"window_start": t, "lag_s": round(best[1], 2), "corr": round(best[0], 2)})
        t += win
    good = [r for r in rows if r["corr"] >= 0.4]
    offs = [r for r in good if abs(r["lag_s"]) > 0.08]
    return {"reference": os.path.abspath(ref), "windows": rows, "windows_confident": len(good),
            "windows_off_by_gt_80ms": len(offs),
            "verdict": ("inconclusive: film audio does not correlate with this reference (re-edited or different mix)"
                        if len(good) < max(1, len(rows) // 2) else ("out_of_sync" if offs else "in_sync"))}


def qa(path, out_json, sheet=None, joins=None, expect=None, expect_tol=2.0, audio_joins=None, ref=None, picture=True):
    y, sr = _decode(path)
    F = audio_features(y, sr)
    curves = scan_curves(F)
    sheet = sheet or os.path.splitext(out_json)[0] + "_contact.jpg"
    rep = {"file": os.path.abspath(path), "duration_s": round(len(y) / sr, 2)}
    rep["contact_sheet"] = contact_sheet(path, sheet)
    rep["loudness"] = loudness(path)
    seams, thr = scan_seams(F, curves)
    rep["audio_seams"] = {"thresholds": thr, "found": seams, "pass": not seams}
    if joins is None:
        joins = picture_cuts(path)
        rep["joins_source"] = "detected picture cuts"
    else:
        rep["joins_source"] = "EDL"
    jc = join_checks(F, joins)
    flagged = [j for j in jc if j["flags"]]
    rep["joins"] = {"count": len(jc), "flagged_count": len(flagged), "flagged": flagged, "pass": not flagged,
                    "off_beat": sum("off_beat" in j["flags"] for j in jc),
                    "chroma_mismatch": sum("chroma_mismatch" in j["flags"] for j in jc),
                    "audio_seam": sum("audio_seam" in j["flags"] for j in jc)}
    rep["tempo_bpm"] = round(F["tempo"], 1)
    if picture:
        pj = sorted(set([round(j, 3) for j in joins] + [round(c, 3) for c in picture_cuts(path, 0.25)]))
        rep["picture"] = picture_checks(path, pj)
    if audio_joins:
        rep["audio_join_checks"] = check_points(F, curves, audio_joins)
    if expect:
        hits = {}
        for e in expect:
            near = [s for s in seams if abs(s["t"] - e) <= expect_tol]
            hits[str(e)] = {"caught": bool(near), "nearest": near[0] if near else None}
        rep["expected_seams"] = hits
    if ref:
        rep["sync"] = sync_to_reference(path, ref)
    rep["pass"] = bool(rep["loudness"]["pass"] and rep["audio_seams"]["pass"] and rep["joins"]["pass"]
                       and rep.get("picture", {}).get("pass", True))
    with open(out_json, "w") as f:
        json.dump(rep, f, indent=1)
    return rep
