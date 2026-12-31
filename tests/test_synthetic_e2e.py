"""End-to-end tests on synthetic media generated with ffmpeg (test patterns and sine tones)."""
import json, os, shutil, subprocess, sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
VRP = os.path.join(ROOT, "scripts", "vrp.py")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import vrp_lib as L  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                reason="ffmpeg/ffprobe not installed")


def vrp(*args, check=True):
    p = subprocess.run([sys.executable, VRP] + [str(a) for a in args], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, text=True, cwd=None)
    if check and p.returncode != 0:
        raise AssertionError(f"vrp {' '.join(map(str, args))} failed:\n{p.stdout}\n{p.stderr}")
    return p


def stream_md5(path, kind):
    out = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:{kind}", "-c", "copy",
                                   "-f", "md5", "-"]).decode()
    return out.strip().split("=")[1]


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    subprocess.run([sys.executable, os.path.join(ROOT, "examples", "make_synthetic.py"), str(d)], check=True,
                   stdout=subprocess.PIPE)
    return d


@pytest.fixture(scope="module")
def rendered(media, tmp_path_factory):
    """Baseline render, then a music-only fix, then a single-shot swap, all sharing one cache."""
    w = tmp_path_factory.mktemp("work")
    cache = w / "cache"
    base = json.loads(vrp("render", media / "edl.json", "--out", w / "base.mp4", "--cache", cache).stdout)
    notes = w / "notes_music.json"
    notes.write_text(json.dumps({"round": 1, "notes": [{"op": "replace_audio", "path": str(media / "audio" / "music_v2.wav")}]}))
    vrp("notes", media / "edl.json", notes, "--out", w / "edl_music.json")
    music = json.loads(vrp("render", w / "edl_music.json", "--out", w / "music.mp4", "--cache", cache).stdout)
    swap = w / "notes_swap.json"
    swap.write_text(json.dumps({"round": 2, "notes": [{"shot": "08", "op": "swap_shot",
                                                       "src": str(media / "clips" / "shot_08_alt.mp4")}]}))
    vrp("notes", w / "edl_music.json", swap, "--out", w / "edl_swap.json")
    plan = json.loads(vrp("plan", w / "edl_swap.json", "--cache", cache).stdout)
    swapped = json.loads(vrp("render", w / "edl_swap.json", "--out", w / "swap.mp4", "--cache", cache).stdout)
    return {"w": w, "cache": cache, "base": base, "music": music, "plan": plan, "swap": swapped}


def test_synthetic_media_generated(media):
    clips = sorted(os.listdir(media / "clips"))
    assert len(clips) == 15 and "shot_08_alt.mp4" in clips
    assert (media / "audio" / "music_v1.wav").exists() and (media / "edl.json").exists()


def test_baseline_render_builds_all_segments(rendered):
    b = rendered["base"]
    assert b["segments_total"] == 7
    assert len(b["segments_rendered"]) == 7 and b["segments_reused"] == []
    assert os.path.exists(b["out"])


def test_music_only_fix_is_audio_remux(rendered):
    m = rendered["music"]
    assert m["mode"] == "audio_remux"
    assert m["segments_rendered"] == [] and len(m["segments_reused"]) == 7
    assert m["ffmpeg_calls"] == 1
    manifest = json.loads((rendered["w"] / "music.render.json").read_text())
    assert manifest["video_reencoded_in_final_mux"] is False


def test_music_only_fix_keeps_video_stream_identical(rendered):
    w = rendered["w"]
    assert stream_md5(w / "base.mp4", "v") == stream_md5(w / "music.mp4", "v")
    assert stream_md5(w / "base.mp4", "a") != stream_md5(w / "music.mp4", "a")


def test_plan_predicts_single_segment_for_shot_swap(rendered):
    stale = [p["segment"] for p in rendered["plan"] if not p["cached"]]
    assert stale == ["seg4"]


def test_shot_swap_rerenders_only_its_segment(rendered):
    s = rendered["swap"]
    assert s["mode"] == "segments_rendered"
    assert s["segments_rendered"] == ["seg4"]
    assert len(s["segments_reused"]) == 6 and s["shots_rendered"] == 1


def test_shot_swap_changes_picture_and_keeps_duration(rendered):
    w = rendered["w"]
    assert stream_md5(w / "music.mp4", "v") != stream_md5(w / "swap.mp4", "v")
    assert L.probe_duration(str(w / "swap.mp4")) == pytest.approx(L.probe_duration(str(w / "music.mp4")), abs=0.1)


def test_proxy_profile_is_540p(rendered):
    out = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                   "stream=width,height", "-of", "csv=p=0", rendered["base"]["out"]]).decode()
    assert out.strip() == "960,540"


def test_repeat_render_reuses_everything(rendered):
    w = rendered["w"]
    again = json.loads(vrp("render", w / "edl_swap.json", "--out", w / "swap_again.mp4", "--cache", rendered["cache"]).stdout)
    assert again["mode"] == "audio_remux" and again["segments_rendered"] == []
    assert stream_md5(w / "swap.mp4", "v") == stream_md5(w / "swap_again.mp4", "v")


def test_music_lock_writes_unapproved_lock_and_snap_refuses_it(media, tmp_path):
    lock = tmp_path / "lock.json"
    info = json.loads(vrp("music-lock", media / "audio" / "music_v1.wav", "--out", lock).stdout)
    data = json.loads(lock.read_text())
    assert data["approved"] is False and info["beats"] > 10
    assert 110 <= info["tempo_bpm"] <= 130          # generated at 120 BPM
    p = vrp("snap", media / "edl.json", lock, "--out", tmp_path / "snapped.json", check=False)
    assert p.returncode != 0 and "not approved" in (p.stderr + p.stdout)
    data["approved"] = True
    lock.write_text(json.dumps(data))
    res = json.loads(vrp("snap", media / "edl.json", lock, "--out", tmp_path / "snapped.json").stdout)
    assert res["cuts_snapped"] >= 1
    before = L.load_edl(str(media / "edl.json"))["duration"]
    after = L.load_edl(str(tmp_path / "snapped.json"))["duration"]
    assert after == pytest.approx(before)


def test_qa_reports_loudness_and_contact_sheet(rendered, tmp_path):
    w = rendered["w"]
    p = vrp("qa", w / "swap.mp4", "--edl", w / "edl_swap.json", "--out", tmp_path / "qa.json")
    summary = json.loads(p.stdout)
    rep = json.loads((tmp_path / "qa.json").read_text())
    assert summary["loudness"]["integrated_lufs"] == pytest.approx(-14.0, abs=1.5)
    assert os.path.exists(rep["contact_sheet"]["path"])
    assert rep["joins"]["count"] >= 1


def test_missing_source_fails_cleanly(media, tmp_path):
    bad = json.loads((media / "edl.json").read_text())
    bad["shots"][0]["src"] = "clips/does_not_exist.mp4"
    (tmp_path / "bad.json").write_text(json.dumps(bad))
    p = vrp("render", tmp_path / "bad.json", "--out", tmp_path / "x.mp4", check=False)
    assert p.returncode != 0 and "not found" in (p.stderr + p.stdout)
