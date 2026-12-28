"""Audio rules: language decisions, volume levelling, the review list."""
import os
import subprocess
import time

import pytest

from reencoder import audio, config, encoder, media as media_mod, scanner
from reencoder.db import DB
from reencoder.worker import Worker

from .conftest import needs_svt
from .test_animation import server  # noqa: F401  (fixture)
from .test_app import AUTH, client  # noqa: F401  (fixture)
from .test_scanner import make, probe_for


@pytest.fixture(autouse=True)
def reset_languages():
    yield
    audio._by_dir, audio._by_name = {}, {}


def track(lang="", codec="ac3", ch=6, title="", default=False, profile="", level="", extra=False):
    return {"codec": codec, "profile": profile, "channels": ch, "lang": lang, "title": title,
            "default": default, "extra": extra, "level": level}


def test_language_codes():
    for code, name in {"eng": "English", "en-US": "English", "spa": "Spanish", "es-419": "Spanish",
                       "Spanish (Latino)": "Spanish", "Portuguese (Brazil)": "Portuguese", "ger": "German",
                       "deu": "German", "Flemish": "Dutch", "und": "", "": "", None: "", "Unknown": "",
                       "qaa": "", "xyz": "xyz"}.items():
        assert audio.language(code) == name, code


def test_summarize_track():
    t = audio.summarize_track({"codec_name": "aac", "channels": 2, "tags": {"title": "English 2.0"}})
    assert t["lang"] == "English" and not t["extra"]
    t = audio.summarize_track({"tags": {"language": "eng", "title": "Director's Commentary"}})
    assert t["extra"]
    assert audio.summarize_track({"tags": {"language": "eng"}, "disposition": {"visual_impaired": 1}})["extra"]


E, S, F, U = track("English"), track("Spanish"), track("French"), track()
COMMENTARY = track("English", extra=True)


@pytest.mark.parametrize("original,tracks,keep,review", [
    ("English", [S, E, F], [1], ""),                       # dubs go
    ("English", [E, U, S], [0, 1], ""),                    # untagged is never removed
    ("English", [E], [0], ""),
    ("English", [U], [0], ""),                             # single untagged track: fine
    ("English", [U, S], [0, 1], ""),                       # untagged may be the English one
    ("English", [S], [0], "no English audio, only: Spanish"),
    ("English", [S, COMMENTARY], [0, 1], "no English audio, only: Spanish, English"),
    ("Spanish", [S], [0], ""),                             # The Motorcycle Diaries
    ("Spanish", [S, E, F], [0, 1, 2], ""),                 # non-English title: untouched
    ("Japanese", [E], [0], ""),
    ("Japanese", [F], [0], "no English or Japanese audio, only: French"),
    ("", [E, S], [0, 1], "original language unknown, audio: English, Spanish"),
    ("", [S], [0], "no English audio, only: Spanish (original language unknown)"),
])
def test_language_plan(monkeypatch, s, original, tracks, keep, review):
    monkeypatch.setattr(audio, "original_language", lambda p: original)
    s["audio_remove_foreign"] = True
    p = {"tracks": tracks}
    assert audio.language_plan("/x.mkv", p, s) == (keep, review)
    everything = list(range(len(tracks)))
    assert audio.language_plan("/x.mkv", dict(p, lang_choice="keep"), s) == (everything, "")
    s["audio_remove_foreign"] = False
    assert audio.language_plan("/x.mkv", p, s) == (everything, "")


def test_strip_choice(s):
    s["audio_remove_foreign"] = True
    assert audio.language_plan("/x", {"tracks": [S, E], "lang_choice": "strip"}, s) == ([1], "")
    assert audio.language_plan("/x", {"tracks": [S], "lang_choice": "strip"}, s)[1]   # nothing would be left


def test_languages_from_arrs(media, s, server, logs):  # noqa: F811
    sonarr = server([{"path": "/tv/Bob's Burgers", "originalLanguage": {"name": "English"}},
                     {"path": "/tv/Dark", "originalLanguage": {"name": "German"}}, {"path": "/tv/Old API"}])
    radarr = server([{"path": str(media / "movies" / "Diarios (2004)"), "originalLanguage": {"name": "Spanish"}}])
    s.update(audio_remove_foreign=True, sonarr_url=sonarr.url, sonarr_key="k", radarr_url=radarr.url,
             radarr_key="k", cleanup_path_map=[f"/tv => {media}/tvshows"])
    assert audio.refresh_languages(s) == 3
    orig = audio.original_language
    assert orig(str(media / "tvshows" / "Dark" / "Season 1" / "e.mkv")) == "German"
    assert orig(str(media / "movies" / "Diarios (2004)" / "d.mkv")) == "Spanish"
    assert orig("/data/media3/tvshows/Bob's Burgers/Season 2/e.mkv") == "English"   # other drive: by folder name
    assert orig(str(media / "tvshows" / "Old API" / "e.mkv")) == ""
    # one service down: keep what we had
    s["sonarr_url"] = "http://127.0.0.1:9"
    assert audio.refresh_languages(s) == 3
    assert any("Sonarr language lookup failed" in m for _, m in logs)


def test_gain():
    assert audio.gain_for(-30, -24) == 6 and audio.gain_for(-18.5, -24) == -5.5
    assert audio.gain_for(-24.9, -24) is None and audio.gain_for(-70, -24) is None
    assert audio.gain_for(-55, -24) == audio.MAX_GAIN_DB


def test_what_can_be_levelled(s):
    s["audio_normalize"] = True
    p = {"tracks": [track(), track(ch=8, codec="dts"), track(codec="eac3", profile="Dolby Digital Plus + Dolby Atmos"),
                    track(level="-24")]}
    assert audio.level_pending("/x", p, s, [0, 1, 2, 3]) == [0]
    s["audio_target_lufs"] = -20.0
    assert audio.level_pending("/x", p, s, [0, 1, 2, 3]) == [0, 3]           # other target: again
    assert audio.level_pending("/x", dict(p, level_checked=-20.0), s, [0, 3]) == []


def test_lossless_and_dts_are_protected(s):
    s["audio_normalize"] = True
    for codec in ("dts", "truehd", "flac", "pcm_s24le"):
        main = track("English", codec=codec, default=True)
        p = {"tracks": [main, track("English", codec="ac3")]}
        assert audio.level_pending("/x", p, s, [0, 1]) == [], codec       # nor its AC-3 companion
        assert audio.work("/x", p, s) == ("", "")                          # not queued at all
        p = {"tracks": [track("English", default=True), main | {"default": False}]}
        assert audio.level_pending("/x", p, s, [0, 1]) == [0]
    s["audio_protect_hq"] = False
    assert audio.level_pending("/x", {"tracks": [track(codec="dts")]}, s, [0]) == [0]


def test_level_tv_only(media, s):
    s.update(audio_normalize=True, audio_level_scope="tv")
    p = {"tracks": [track("English")]}
    assert audio.work(str(media / "movies" / "a.mkv"), p, s) == ("", "")
    assert audio.work(str(media / "tvshows" / "Show" / "e.mkv"), p, s) == ("level volume", "")


def test_output_args_index_and_default():
    p = {"tracks": [track("Spanish", default=True), track("English", extra=True), track("English", codec="dts")]}
    cmd = audio.output_args(p, [1, 2], {2: 6.0}, -24.0)
    assert cmd[:2] == ["-map", "-0:a:0"]
    assert cmd[cmd.index("-c:a:1") + 1] == "eac3" and "-c:a:0" not in cmd      # output index, not input index
    assert cmd[-2:] == ["-disposition:a:1", "+default"]                        # main track, not the commentary


def test_parse_loudness():
    lines = ["[ebur128@t0 @ 0x1] Summary:", "", "    I:         -37.0 LUFS", "    Threshold: -47.0 LUFS",
             "[ebur128@t2 @ 0x2] Summary:", "    I:          -inf LUFS"]
    assert audio.parse_loudness(lines) == {0: -37.0, 2: -200.0}


# ---- scanner -------------------------------------------------------------------------------
def test_scan_finds_audio_work_in_finished_files(media, s, tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "original_language", lambda p: "English")
    m = media / "movies"
    files = {n: make(m / f"{n}.mkv", size_mb=mb) for n, mb in
             (("av1", 300), ("done", 100), ("nosave", 300), ("todo", 300), ("small", 50), ("dv", 300), ("dub", 300))}
    s.update(folders=[str(m)])
    db = DB(str(tmp_path / "t.db"))

    def old_probe(path):
        name = os.path.basename(path)[:-4]
        return probe_for("av1" if name in ("av1", "done") else "h264", dv=name == "dv")

    scanner.scan(db, s, probe=old_probe)                                # indexed by an older version
    db.set_status(files["done"], "done", "saved 1GB")
    db.set_status(files["nosave"], "no_savings", "not smaller: x")

    def new_probe(path):
        return dict(old_probe(path), tracks=[S] if "dub" in path else [E, S])

    s["audio_remove_foreign"] = True
    scanner.scan(db, s, probe=new_probe)
    st = {n: (db.file(p)["status"], db.file(p)["reason"]) for n, p in files.items()}
    only = ("todo", "audio only: remove Spanish audio")
    assert st["av1"] == st["done"] == st["nosave"] == st["small"] == only
    assert st["todo"] == ("todo", "remove Spanish audio")
    assert st["dv"][1].startswith("Dolby Vision")
    assert st["dub"] == ("review", "no English audio, only: Spanish") and db.counts()["review"] == 1

    s["audio_remove_foreign"] = False                                   # turned off: everything as before
    scanner.scan(db, s, probe=new_probe)
    st = {n: (db.file(p)["status"], db.file(p)["reason"]) for n, p in files.items()}
    assert st["done"] == ("done", "saved 1GB") and st["nosave"] == ("no_savings", "not smaller: x")
    assert st["av1"][0] == "ok" and st["small"] == ("skipped", "smaller than 200 MB") and st["dub"] == ("todo", "")


# ---- real ffmpeg ---------------------------------------------------------------------------
def clip(path, vcodec, tracks, seconds=8):
    """tracks: (language, volume dB, codec)"""
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24:duration={seconds}"]
    for _ in tracks:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=1000:duration={seconds}"]
    cmd += ["-map", "0"]
    for i, (lang, db, codec) in enumerate(tracks):
        cmd += ["-map", str(i + 1), f"-filter:a:{i}", f"volume={db}dB", f"-c:a:{i}", codec,
                f"-metadata:s:a:{i}", f"language={lang}"]
    cmd += ["-c:v", vcodec] + (["-qp", "0", "-preset", "ultrafast"] if vcodec == "libx264" else ["-preset", "12"])
    subprocess.run(cmd + ["-disposition:a:0", "default", str(path)], check=True, stderr=subprocess.DEVNULL)
    return str(path)


def loudness(path):
    p = media_mod.probe(path)
    idx = list(range(len(p["tracks"])))
    r = subprocess.run(audio.measure_cmd(path, p, idx), capture_output=True, text=True)
    return [audio.parse_loudness(r.stderr.splitlines())[i] for i in idx]


def video_md5(path):
    return subprocess.run([config.FFMPEG, "-v", "error", "-i", path, "-map", "0:v", "-c", "copy", "-f", "md5", "-"],
                          capture_output=True, text=True).stdout


def run_all(w, db):
    n = 0
    while row := w._next_job(db.settings()):
        w._start_job(row, db.settings())
        n += 1
        assert n < 10, "job loop"
        t = time.time() + 60
        while w.jobs:
            assert time.time() < t
            time.sleep(0.05)
    return n


@pytest.fixture
def lib(media, tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "original_language", lambda p: "English")
    db = DB(str(tmp_path / "t.db"))
    db.set_settings({"folders": [str(media)], "codec": "libsvtav1", "quality": 45, "quality_tv": 45, "preset": "12",
                     "min_size_mb": 0, "skip_recent_minutes": 0, "dry_run": False, "decode_tail_sec": 2,
                     "audio_remove_foreign": True, "audio_normalize": True})
    return media / "tvshows" / "Show", db, Worker(db)


@needs_svt
def test_episodes_end_up_equally_loud(lib):
    show, db, w = lib
    quiet = clip(show / "quiet.mkv", "libsvtav1", [("spa", -10, "aac"), ("eng", -20, "ac3")])   # video done already
    loud = clip(show / "loud.mkv", "libx264", [("eng", 12, "aac")])                             # needs encoding too
    before = loudness(quiet)[1], loudness(loud)[0]
    assert abs(before[0] - before[1]) > 20
    quiet_video = video_md5(quiet)
    w._scan(db.settings())
    assert db.file(quiet)["reason"] == "audio only: remove Spanish audio, level volume"
    assert run_all(w, db) == 2
    for f in (quiet, loud):
        (lufs,) = loudness(f)                                            # one track left
        assert abs(lufs - -24) < 1, (f, lufs)
        assert media_mod.probe(f)["codec"] == "av1"
    p = media_mod.probe(quiet)
    assert p["tracks"][0]["lang"] == "English" and p["tracks"][0]["default"] and p["tracks"][0]["codec"] == "ac3"
    assert video_md5(quiet) == quiet_video                               # video copied bit for bit
    # nothing left to do, also with a fresh database (tag in the file)
    w._scan(db.settings())
    assert run_all(w, db) == 0
    db.x("DELETE FROM files")
    w._scan(db.settings())
    assert run_all(w, db) == 0


@needs_svt
def test_file_at_target_is_not_rewritten(lib, logs):
    show, db, w = lib
    f = clip(show / "a.mp4", "libsvtav1", [("eng", 0, "aac")])
    db.set_settings({"audio_target_lufs": round(loudness(f)[0])})
    before = open(f, "rb").read()
    w._scan(db.settings())
    assert run_all(w, db) == 1                                           # measured once
    assert open(f, "rb").read() == before and db.file(f)["status"] == "ok"
    w._scan(db.settings())
    assert run_all(w, db) == 0
    assert any("audio needs no change" in m for _, m in logs)


@needs_svt
def test_not_smaller_video_still_gets_audio_work(lib):
    show, db, w = lib
    f = clip(show / "a.mkv", "libx264", [("eng", -20, "aac"), ("fre", 0, "aac")])
    db.set_settings({"min_savings_pct": 99})
    w._scan(db.settings())
    assert run_all(w, db) == 2                                           # encode discarded, then audio only
    p = media_mod.probe(f)
    assert p["codec"] == "h264" and p["audio"] == 1
    assert db.file(f)["status"] == "no_savings"
    w._scan(db.settings())
    assert run_all(w, db) == 0


@needs_svt
def test_failed_audio_job_is_retried_as_audio_job(lib, monkeypatch):
    show, db, w = lib
    f = clip(show / "a.mkv", "libsvtav1", [("eng", -20, "aac")])
    before, video = open(f, "rb").read(), video_md5(f)
    w._scan(db.settings())
    real = encoder.build_cmd
    monkeypatch.setattr(encoder, "build_cmd", lambda *a, **k: ["false"])
    row = w._next_job(db.settings())
    w._start_job(row, db.settings())
    while w.jobs:
        time.sleep(0.05)
    assert open(f, "rb").read() == before and db.file(f)["failures"] == 1
    monkeypatch.setattr(encoder, "build_cmd", real)
    assert run_all(w, db) == 1
    assert video_md5(f) == video and abs(loudness(f)[0] + 24) < 1


# ---- review API ----------------------------------------------------------------------------
@pytest.fixture
def reviewing(client, media):  # noqa: F811
    db = client.app.state.db
    db.set_settings({"folders": [str(media)], "audio_remove_foreign": True, "dry_run": False})
    dub, both = make(media / "movies" / "dub.mkv"), make(media / "movies" / "both.mkv")
    scanner.scan(db, db.settings(), probe=lambda p: dict(probe_for(), tracks=[S] if "dub" in p else [E, S]))
    assert db.counts()["review"] == 2
    post = lambda action, *p: client.post("/api/review", json={"action": action, "paths": list(p)}, headers=AUTH)
    return db, dub, both, post


def test_review_list_and_auth(client, reviewing):  # noqa: F811
    assert client.post("/api/review").status_code == 401
    rows = {r["display"]: r for r in client.get("/api/files?status=review", headers=AUTH).json()}
    assert rows["movies/dub.mkv"]["can_strip"] is False and rows["movies/both.mkv"]["can_strip"] is True
    assert rows["movies/dub.mkv"]["tracks"] == ["Spanish ac3 5.1"]


def test_review_keep_and_strip(reviewing):
    db, dub, both, post = reviewing
    assert post("strip", dub, both).json() == {"done": 1, "errors": ["movies/dub.mkv: has no English track to keep"]}
    assert (db.file(both)["status"], db.file(both)["reason"]) == ("todo", "remove Spanish audio")
    assert post("keep", dub).json()["done"] == 1
    scanner.scan(db, db.settings(), probe=None)                          # remembered, not asked again
    assert db.file(dub)["status"] == "todo" and db.counts()["review"] == 0


def test_review_delete(reviewing, media):
    db, dub, both, post = reviewing
    other = make(media / "movies" / "other.mkv")
    db.set_settings({"dry_run": True})
    assert post("delete", dub).status_code == 409 and os.path.exists(dub)
    db.set_settings({"dry_run": False})
    assert post("delete", "/etc/passwd").status_code == 400
    assert post("delete", other).json()["done"] == 0 and os.path.exists(other)   # only files under review
    assert post("nope", dub).status_code == 400
    assert post("delete", dub).json()["done"] == 1
    assert not os.path.exists(dub) and db.file(dub) is None and db.history()[0]["result"] == "deleted"
    db.set_settings({"trash_days": 7})
    assert post("delete", both).json()["done"] == 1
    assert not os.path.exists(both) and [f for _, _, f in os.walk(media / ".reencoder-trash") if f] == [["both.mkv"]]


def test_review_delete_refuses_changed_file(reviewing):
    db, dub, _, post = reviewing
    with open(dub, "ab") as f:
        f.write(b"new download")
    assert "changed since the last scan" in post("delete", dub).json()["errors"][0] and os.path.exists(dub)
