import json, os, sys
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import vrp_lib as L  # noqa: E402


@pytest.fixture
def clips(tmp_path):
    a = tmp_path / "a.mp4"; b = tmp_path / "b.mp4"; w = tmp_path / "score.wav"
    for p in (a, b):
        p.write_bytes(b"fake")
    w.write_bytes(b"fake")
    return str(a), str(b), str(w)


def base_edl(clips):
    a, b, w = clips
    return {"film": "t", "fps": 24, "audio": {"path": w}, "shots": [
        {"id": "1", "src": a, "duration": 4.0, "segment": "act1"},
        {"id": "2", "src": b, "duration": 4.0, "segment": "act1", "transition_in": {"type": "dissolve", "duration": 1.0}},
        {"id": "3", "src": a, "duration": 3.0, "segment": "act2", "transition_in": "cut"},
        {"id": "4", "src": b, "duration": 3.0, "segment": "act2"},
    ], "cards": [{"start": "0:01", "end": 3.0, "text": "hello"}]}


# ---------------- EDL parser
def test_parse_defaults_and_timeline(clips):
    e = L.normalize_edl(base_edl(clips))
    assert [s["id"] for s in e["shots"]] == ["1", "2", "3", "4"]
    assert e["shots"][1]["start"] == 3.0          # 4.0 - 1.0 overlap
    assert e["duration"] == 13.0
    assert e["cards"][0]["start"] == 1.0          # "0:01" parsed
    assert e["shots"][2]["transition_in"] == {"type": "cut", "duration": 0.0}


def test_parse_timeline_shot_list(clips):
    a, b, _ = clips
    raw = [{"idx": 1, "start_s": 0.0, "end_s": 2.0, "dur_s": 2.0, "source": a, "act": "act1", "transition_in": "fade_in"},
           {"idx": 2, "start_s": 2.0, "end_s": 5.5, "dur_s": 3.5, "source": b, "act": "act1", "transition_in": "roll_cw"}]
    e = L.normalize_edl(raw)
    assert e["duration"] == 5.5 and e["shots"][1]["segment"] == "act1"


def test_parse_rejects_bad_input(clips):
    bad = base_edl(clips); bad["shots"][1]["duration"] = -1
    with pytest.raises(L.EDLError):
        L.normalize_edl(bad)
    miss = base_edl(clips); miss["shots"][0]["src"] = "/nonexistent/clip.mp4"
    with pytest.raises(L.EDLError):
        L.normalize_edl(miss)
    dup = base_edl(clips); dup["shots"][1]["id"] = "1"
    with pytest.raises(L.EDLError):
        L.normalize_edl(dup)
    with pytest.raises(L.EDLError):
        L.normalize_edl({"shots": []})


def test_transition_longer_than_shot_rejected(clips):
    bad = base_edl(clips); bad["shots"][1]["transition_in"]["duration"] = 4.0
    with pytest.raises(L.EDLError):
        L.normalize_edl(bad)


def test_save_roundtrip(clips, tmp_path):
    e = L.normalize_edl(base_edl(clips))
    p = tmp_path / "e.json"
    L.save_edl(e, str(p))
    e2 = L.load_edl(str(p))
    assert e2["duration"] == e["duration"] and e2["shots"][1]["start"] == e["shots"][1]["start"]


# ---------------- cache keys
def _keys(e, lock=False):
    prof = L.profile(lock, e["fps"], e["size"])
    sk = [L.shot_key(s, prof) for s in e["shots"]]
    return [L.segment_key(e, seg, prof, sk) for seg in L.group_segments(e)]


def test_cache_key_stable(clips):
    e = L.normalize_edl(base_edl(clips))
    assert _keys(e) == _keys(L.normalize_edl(base_edl(clips)))


def test_audio_change_keeps_all_segment_keys(clips, tmp_path):
    e = L.normalize_edl(base_edl(clips))
    new = tmp_path / "score2.wav"; new.write_bytes(b"other")
    e2 = L.normalize_edl(base_edl(clips))
    L.apply_notes(e2, {"notes": [{"op": "replace_audio", "path": str(new)}]})
    assert _keys(e) == _keys(e2)


def test_shot_swap_changes_only_its_segment(clips, tmp_path):
    e = L.normalize_edl(base_edl(clips))
    c = tmp_path / "c.mp4"; c.write_bytes(b"new")
    e2 = L.normalize_edl(base_edl(clips))
    L.apply_notes(e2, {"notes": [{"shot": "4", "op": "swap_shot", "src": str(c)}]})
    k1, k2 = _keys(e), _keys(e2)
    assert k1[0] == k2[0] and k1[1] != k2[1]


def test_card_change_only_affects_overlapping_segment(clips):
    e = L.normalize_edl(base_edl(clips))
    e2 = L.normalize_edl(base_edl(clips))
    L.apply_notes(e2, {"notes": [{"op": "set_card", "index": 0, "text": "changed"}]})
    k1, k2 = _keys(e), _keys(e2)
    assert k1[0] != k2[0] and k1[1] == k2[1]


def test_profile_changes_keys_and_proxy_size(clips):
    e = L.normalize_edl(base_edl(clips))
    assert _keys(e) != _keys(e, lock=True)
    assert L.profile(False, 24, [1920, 1080])["h"] == 540
    assert L.profile(False, 24, [1920, 1080])["w"] == 960
    assert L.profile(True, 24, [1920, 1080])["h"] == 1080


def test_source_file_change_invalidates(clips):
    a, _, _ = clips
    e = L.normalize_edl(base_edl(clips))
    k = _keys(e)
    with open(a, "ab") as f:
        f.write(b"more")
    os.utime(a, None)
    assert _keys(L.normalize_edl(base_edl(clips)))[0] != k[0]


def test_repeated_segment_names_get_unique_labels(clips):
    d = base_edl(clips)
    d["shots"][3]["segment"] = "act1"   # act1, act2, act1 -> 3 segments
    e = L.normalize_edl(d)
    assert [s["name"] for s in L.group_segments(e)] == ["act1", "act2", "act1#2"]


# ---------------- beat snapping
def test_snap_moves_cut_to_nearest_beat_and_keeps_total(clips):
    d = base_edl(clips)
    for s in d["shots"]:
        s["transition_in"] = "cut"
    e = L.normalize_edl(d)
    total = e["duration"]
    lock = {"beats": [3.9, 8.05, 11.0]}
    moved = L.snap_edl(e, lock, tolerance=0.12)
    assert {"shot": "2", "from": 4.0, "to": 3.9} in moved
    assert e["shots"][1]["start"] == pytest.approx(3.9)
    assert e["shots"][2]["start"] == pytest.approx(8.05)
    assert e["duration"] == pytest.approx(total)


def test_snap_respects_tolerance(clips):
    e = L.normalize_edl(base_edl(clips))
    moved = L.snap_edl(e, {"beats": [4.5, 7.5, 11.5]}, tolerance=0.12)
    assert moved == []


def test_snap_never_moves_film_start(clips):
    e = L.normalize_edl(base_edl(clips))
    L.snap_edl(e, {"beats": [0.05, 4.0]}, tolerance=0.12)
    assert e["shots"][0]["start"] == 0.0


# ---------------- note application
def test_notes_apply_batch_in_one_pass(clips, tmp_path):
    e = L.normalize_edl(base_edl(clips))
    c = tmp_path / "c.mp4"; c.write_bytes(b"x")
    w2 = tmp_path / "w2.wav"; w2.write_bytes(b"x")
    notes = {"round": 1, "notes": [
        {"at": "0:02", "op": "swap_shot", "src": str(c)},
        {"op": "replace_audio", "path": str(w2)},
        {"shot": "3", "op": "transition", "type": "dissolve", "duration": 0.5},
        {"op": "card", "index": 0, "text": "new text"},
        {"shot": "4", "op": "trim", "in": 0.5},
    ]}
    applied = L.apply_notes(e, notes)
    assert len(applied) == 5
    assert e["shots"][0]["src"] == str(c)          # 0:02 falls in shot 1
    assert e["audio"]["path"] == str(w2)
    assert e["shots"][2]["transition_in"] == {"type": "dissolve", "duration": 0.5}
    assert e["cards"][0]["text"] == "new text"
    assert e["shots"][3]["in"] == 0.5


def test_note_move_cut(clips):
    e = L.normalize_edl(base_edl(clips))
    L.apply_notes(e, {"notes": [{"shot": "3", "op": "move_cut", "to": 7.5}]})
    assert e["shots"][2]["start"] == pytest.approx(7.5)
    assert e["duration"] == pytest.approx(13.0)


def test_note_unknown_op_or_shot_errors(clips):
    e = L.normalize_edl(base_edl(clips))
    with pytest.raises(L.EDLError):
        L.apply_notes(e, {"notes": [{"op": "explode"}]})
    with pytest.raises(L.EDLError):
        L.apply_notes(e, {"notes": [{"op": "trim", "shot": "99", "in": 1}]})


def test_notes_yaml_loader(tmp_path):
    p = tmp_path / "n.yaml"
    p.write_text("round: 2\nnotes:\n  - at: '1:40'\n    op: replace_audio\n    path: /x/y.wav\n")
    n = L.load_notes(str(p))
    assert n["round"] == 2 and n["notes"][0]["op"] == "replace_audio"


def test_music_lock_snap_requires_beats(clips):
    e = L.normalize_edl(base_edl(clips))
    with pytest.raises(L.EDLError):
        L.snap_edl(e, {"beats": []})
