#!/usr/bin/env python3
"""vrp - low-cost video revision playbook CLI.
  vrp.py render EDL.json --out OUT.mp4 [--cache DIR] [--lock] [--force]
  vrp.py notes  EDL.json NOTES.json|yaml --out NEW_EDL.json
  vrp.py music-lock SONG --out LOCK.json
  vrp.py snap   EDL.json LOCK.json --out NEW_EDL.json [--tolerance 0.12] [--force]
  vrp.py qa     VIDEO [--edl EDL.json] [--joins 36,100] [--expect 36,100] --out REPORT.json
  vrp.py plan   EDL.json [--cache DIR] [--lock]     # dry run: which segments would re-render
"""
import argparse, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vrp_lib as L


def edl_joins(edl):
    L.compute_timeline(edl)
    return [s["start"] for s in edl["shots"][1:]]


def main():
    ap = argparse.ArgumentParser(prog="vrp")
    sp = ap.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("render"); r.add_argument("edl"); r.add_argument("--out", required=True)
    r.add_argument("--cache", default=None); r.add_argument("--lock", action="store_true"); r.add_argument("--force", action="store_true")
    n = sp.add_parser("notes"); n.add_argument("edl"); n.add_argument("notes"); n.add_argument("--out", required=True)
    m = sp.add_parser("music-lock"); m.add_argument("song"); m.add_argument("--out", required=True)
    s = sp.add_parser("snap"); s.add_argument("edl"); s.add_argument("lock"); s.add_argument("--out", required=True)
    s.add_argument("--tolerance", type=float, default=0.12); s.add_argument("--force", action="store_true")
    q = sp.add_parser("qa"); q.add_argument("video"); q.add_argument("--edl"); q.add_argument("--joins"); q.add_argument("--expect")
    q.add_argument("--out", required=True); q.add_argument("--sheet")
    q.add_argument("--audio-joins", help="known audio crossfade times, e.g. 0:36,1:40"); q.add_argument("--ref", help="reference song to check sync against")
    p = sp.add_parser("plan"); p.add_argument("edl"); p.add_argument("--cache", default=None); p.add_argument("--lock", action="store_true")
    a = ap.parse_args()

    if a.cmd == "render":
        cache = a.cache or os.path.join(os.path.dirname(os.path.abspath(a.out)), ".vrp_cache")
        man = L.render(a.edl, a.out, cache, lock=a.lock, force=a.force)
        print(json.dumps({k: man[k] for k in ("out", "profile", "mode", "segments_total", "segments_rendered",
                                              "segments_reused", "shots_rendered", "ffmpeg_calls", "wall_s")}))
    elif a.cmd == "notes":
        edl = L.load_edl(a.edl)
        applied = L.apply_notes(edl, L.load_notes(a.notes))
        # re-validate paths after swaps
        L.normalize_edl(json.loads(json.dumps({k: v for k, v in edl.items()})), os.path.dirname(os.path.abspath(a.out)))
        L.save_edl(edl, a.out)
        print(json.dumps({"out": a.out, "applied": applied}))
    elif a.cmd == "music-lock":
        lk = L.music_lock(a.song, a.out)
        print(json.dumps({"out": a.out, "tempo_bpm": lk["tempo_bpm"], "beats": len(lk["beats"]), "drops": lk["drops"]}))
    elif a.cmd == "snap":
        lk = json.load(open(a.lock))
        if not lk.get("approved") and not a.force:
            sys.exit("music lock is not approved: review beats/drops and set approved=true (or pass --force)")
        edl = L.load_edl(a.edl)
        moved = L.snap_edl(edl, lk, tolerance=a.tolerance)
        L.save_edl(edl, a.out)
        print(json.dumps({"out": a.out, "cuts_snapped": len(moved), "moved": moved}))
    elif a.cmd == "qa":
        import vrp_qa as Q
        joins = None
        if a.joins:
            joins = [L._t(x) for x in a.joins.split(",")]
        elif a.edl:
            joins = edl_joins(L.load_edl(a.edl))
        expect = [L._t(x) for x in a.expect.split(",")] if a.expect else None
        aj = [L._t(x) for x in a.audio_joins.split(",")] if a.audio_joins else None
        rep = Q.qa(a.video, a.out, sheet=a.sheet, joins=joins, expect=expect, audio_joins=aj, ref=a.ref)
        print(json.dumps({"pass": rep["pass"], "loudness": rep["loudness"], "seams": rep["audio_seams"]["found"],
                          "joins_flagged": len(rep["joins"]["flagged"]), "joins": rep["joins"]["count"],
                          "expected": rep.get("expected_seams"),
                          "audio_join_checks": rep.get("audio_join_checks"), "picture_flagged": rep.get("picture", {}).get("flagged"),
                          "sync": (rep.get("sync") or {}).get("verdict"), "sheet": rep["contact_sheet"]["path"]}))
    elif a.cmd == "plan":
        edl = L.load_edl(a.edl)
        prof = L.profile(a.lock, edl["fps"], edl["size"])
        cache = a.cache or ".vrp_cache"
        sk = [L.shot_key(s, prof) for s in edl["shots"]]
        res = []
        for seg in L.group_segments(edl):
            k = L.segment_key(edl, seg, prof, sk)
            res.append({"segment": seg["name"], "cached": os.path.exists(os.path.join(cache, f"seg_{k}.mp4"))})
        print(json.dumps(res))


if __name__ == "__main__":
    main()
