"""Audio rules: which language tracks to keep, and levelling the volume between files.

Languages. A movie/show's original language comes from Radarr/Sonarr. Tracks are only removed when the
original language is English and an English main track stays. Non-English titles are never touched, and
anything that cannot be decided safely goes to the "Needs review" list instead of being guessed.

Volume. Every track is measured (EBU R128 integrated loudness) and gets ONE constant gain to reach the
target, so quiet and loud scenes keep their distance. A limiter catches peaks when a track is turned up.
"""
import logging
import os
import re

from . import cleanup, config, paths
from .integrations import CallError, norm_path

log = logging.getLogger("reencoder")

LOUD_TAG = "ENCODY_LOUDNESS"  # written on levelled tracks (MKV), so they are not levelled twice
TOLERANCE_LU = 1.0            # closer than this to the target: leave the track as it is
SILENT_LUFS = -60.0           # (nearly) silent track: do not turn up the noise
MAX_GAIN_DB = 20.0
LIMIT = 0.84                  # -1.5 dBFS

# name as Radarr/Sonarr write it -> codes used in media files (ISO 639-1, 639-2/B, 639-2/T, 639-3)
LANGUAGES = {
    "English": "en eng", "French": "fr fre fra", "Spanish": "es spa", "German": "de ger deu",
    "Italian": "it ita", "Danish": "da dan", "Dutch": "nl dut nld", "Japanese": "ja jpn",
    "Icelandic": "is ice isl", "Chinese": "zh chi zho cmn yue nan", "Russian": "ru rus", "Polish": "pl pol",
    "Vietnamese": "vi vie", "Swedish": "sv swe", "Norwegian": "no nor nb nob nn nno", "Finnish": "fi fin",
    "Turkish": "tr tur", "Portuguese": "pt por", "Greek": "el gre ell", "Korean": "ko kor",
    "Hungarian": "hu hun", "Hebrew": "he iw heb", "Lithuanian": "lt lit", "Czech": "cs cze ces",
    "Hindi": "hi hin", "Romanian": "ro rum ron", "Thai": "th tha", "Bulgarian": "bg bul",
    "Arabic": "ar ara", "Ukrainian": "uk ukr", "Persian": "fa per fas", "Bengali": "bn ben",
    "Slovak": "sk slo slk", "Latvian": "lv lav", "Catalan": "ca cat", "Croatian": "hr hrv",
    "Serbian": "sr srp", "Bosnian": "bs bos", "Estonian": "et est", "Tamil": "ta tam",
    "Indonesian": "id ind", "Telugu": "te tel", "Macedonian": "mk mac mkd", "Slovenian": "sl slv",
    "Malayalam": "ml mal", "Kannada": "kn kan", "Albanian": "sq alb sqi", "Afrikaans": "af afr",
    "Marathi": "mr mar", "Tagalog": "tl tgl fil", "Urdu": "ur urd", "Romansh": "rm roh",
    "Mongolian": "mn mon", "Georgian": "ka geo kat", "Malay": "ms may msa", "Basque": "eu baq eus",
    "Galician": "gl glg", "Irish": "ga gle", "Welsh": "cy wel cym", "Punjabi": "pa pan",
    "Gujarati": "gu guj", "Latin": "la lat",
}
_CODES = {code: name for name, codes in LANGUAGES.items() for code in codes.split()}
_ALIASES = {"flemish": "Dutch", "farsi": "Persian", "mandarin": "Chinese", "cantonese": "Chinese",
            "castilian": "Spanish", "filipino": "Tagalog"}
_NO_LANGUAGE = {"", "und", "mis", "mul", "zxx", "unk", "unknown", "original", "any"}
_NAMES = {**{n.lower(): n for n in LANGUAGES}, **_ALIASES}
_ENGLISH_TITLE = re.compile(r"\benglish\b", re.I)
_EXTRA_TITLE = re.compile(r"comment|descri|\bnarrat", re.I)


def language(code):
    """Language name for a tag or a Radarr/Sonarr name ('spa', 'es-419', 'Spanish (Latino)' -> Spanish).
    '' = no usable language. An unknown code is returned as it is: it is a language, just not one we know."""
    raw = str(code or "").strip()
    low = raw.lower()
    base = re.split(r"[-_ (]", low, maxsplit=1)[0]
    if low in _NO_LANGUAGE or base in _NO_LANGUAGE or re.fullmatch(r"q[a-t][a-z]", base):
        return ""
    return _CODES.get(base) or _NAMES.get(base) or raw


def summarize_track(st):
    """What we keep from one ffprobe audio stream."""
    tags = {k.lower(): v for k, v in (st.get("tags") or {}).items()}
    disp = st.get("disposition") or {}
    title = tags.get("title", "")
    lang = language(tags.get("language"))
    if not lang and _ENGLISH_TITLE.search(title):
        lang = "English"
    return {
        "codec": st.get("codec_name", ""), "profile": st.get("profile") or "",
        "channels": int(st.get("channels") or 0), "lang": lang, "title": title,
        "default": bool(disp.get("default")),
        # commentary / audio description: never counts as the English main track
        "extra": bool(disp.get("comment") or disp.get("visual_impaired") or _EXTRA_TITLE.search(title)),
        "level": tags.get(LOUD_TAG.lower(), ""),
    }


def enabled(s):
    return s["audio_remove_foreign"] or s["audio_normalize"]


# ---- original language (Radarr / Sonarr) ---------------------------------------------------
_by_dir = {}   # movie/series folder -> language name
_by_name = {}  # folder name -> language name, for series spread over several drives


def refresh_languages(s):
    """Load the original language of every movie and series. Returns the number known, or None if off.
    If one of them cannot be reached, everything known before is kept."""
    global _by_dir, _by_name
    if not s["audio_remove_foreign"]:
        _by_dir, _by_name = {}, {}
        return None
    arrs = cleanup.make_arrs(s)
    if not arrs:
        _by_dir, _by_name = {}, {}
        log.warning("Audio languages: no Sonarr/Radarr URL + API key set, so original languages are unknown. "
                    "Files with non-English audio will go to Needs review.")
        return 0
    by_dir, by_name, ok = {}, {}, True
    for arr in arrs:
        arr.timeout = 120
        try:
            items = arr.get("/api/v3/series" if arr.name == "Sonarr" else "/api/v3/movie") or []
        except (CallError, ValueError) as e:
            log.warning(f"{arr.name} language lookup failed, keeping the previous list: {e}")
            ok = False
            continue
        for it in items:
            lang = language((it.get("originalLanguage") or {}).get("name"))
            path = norm_path(cleanup.map_path(it.get("path") or "", s["cleanup_path_map"]))
            if not (lang and path):
                continue
            by_dir[path] = lang
            name = os.path.basename(path)
            by_name[name] = lang if by_name.get(name, lang) == lang else ""  # two titles disagree: unknown
    if not ok:
        by_dir, by_name = {**_by_dir, **by_dir}, {**_by_name, **by_name}
    _by_dir, _by_name = by_dir, by_name
    return len(by_dir)


def original_language(path):
    """Original language of the movie/show this file belongs to, or '' if unknown."""
    parents, d = [], os.path.dirname(norm_path(path))
    while d and d != os.sep:
        parents.append(d)
        d = os.path.dirname(d)
    for d in parents:
        if d in _by_dir:
            return _by_dir[d]
    for d in parents:
        if _by_name.get(os.path.basename(d)):
            return _by_name[os.path.basename(d)]
    return ""


# ---- which tracks to keep ------------------------------------------------------------------
def names(tracks):
    return ", ".join(dict.fromkeys(t["lang"] or "untagged" for t in tracks))


def can_strip(p):
    """An English main track exists, so the other languages can go."""
    return any(t["lang"] == "English" and not t["extra"] for t in p.get("tracks") or [])


def language_plan(path, p, s):
    """Returns (indexes of audio tracks to keep, review reason or '')."""
    tracks = p.get("tracks") or []
    everything = list(range(len(tracks)))
    choice = p.get("lang_choice")  # what the user picked on the Needs review tab
    if not s["audio_remove_foreign"] or choice == "keep":
        return everything, ""
    foreign = [t for t in tracks if t["lang"] not in ("", "English")]
    if not foreign:
        return everything, ""
    english_only = [i for i, t in enumerate(tracks) if t["lang"] in ("", "English")]
    if choice == "strip" and can_strip(p):
        return english_only, ""
    original = original_language(path)
    if original and original != "English":
        if any(t["lang"] in (original, "English", "") for t in tracks):
            return everything, ""  # non-English title: leave it alone
        return everything, f"no English or {original} audio, only: {names(tracks)}"
    if can_strip(p):
        if original:
            return english_only, ""
        return everything, f"original language unknown, audio: {names(tracks)}"
    if any(t["lang"] == "" and not t["extra"] for t in tracks):
        return everything, ""  # the untagged track may well be the English one
    return everything, f"no English audio, only: {names(tracks)}" + ("" if original else
                                                                      " (original language unknown)")


# ---- volume --------------------------------------------------------------------------------
HQ_CODECS = ("dts", "truehd", "mlp", "flac", "alac", "pcm_")


def can_level(t, s):
    """Levelling re-encodes the track. Atmos and 7.1 would lose data, so those are always left alone;
    lossless and DTS tracks are too, unless audio_protect_hq is turned off."""
    if s["audio_protect_hq"] and t["codec"].startswith(HQ_CODECS):
        return False
    return 0 < t["channels"] <= 6 and "atmos" not in f"{t['profile']} {t['title']}".lower()


def _has_level(t, target):
    try:
        return float(t["level"]) == target
    except ValueError:
        return False


def level_pending(path, p, s, keep):
    """Kept tracks whose volume still has to be checked against the target. When the main track cannot be
    levelled the whole file is left alone: levelling only its AC-3 companion would gain nothing."""
    target = s["audio_target_lufs"]
    if not s["audio_normalize"] or p.get("level_checked") == target:
        return []
    if s["audio_level_scope"] == "tv" and not paths.is_tv(path):
        return []
    tracks = p["tracks"]
    main = min(keep, key=lambda i: (tracks[i]["extra"], not tracks[i]["default"], i), default=None)
    if main is None or not can_level(tracks[main], s):
        return []
    return [i for i in keep if can_level(tracks[i], s) and not _has_level(p["tracks"][i], target)]


def work(path, p, s):
    """What has to be done to the audio, as text for the queue ('' = nothing), and the review reason."""
    if not enabled(s) or not p.get("tracks"):
        return "", ""
    keep, review = language_plan(path, p, s)
    if review:
        return "", review
    todo = []
    gone = [t for i, t in enumerate(p["tracks"]) if i not in keep]
    if gone:
        todo.append(f"remove {names(gone)} audio")
    if level_pending(path, p, s, keep):
        todo.append("level volume")
    return ", ".join(todo), ""


def measure_cmd(src, p, indexes):
    """ffmpeg command that measures the loudness of the given audio tracks in one pass."""
    cmd = [config.FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "info", "-nostats", "-progress", "pipe:1",
           "-vn", "-sn", "-dn"]
    cmd += no_drc(p, indexes) + ["-i", src, "-filter_complex",
                                ";".join(f"[0:a:{i}]ebur128@t{i}=framelog=quiet[m{i}]" for i in indexes)]
    for i in indexes:
        cmd += ["-map", f"[m{i}]"]
    return cmd + ["-f", "null", "-"]


def no_drc(p, indexes):
    """Input options: do not bake the (E-)AC-3 decoder's dynamic range compression into the result."""
    out = []
    for i in indexes:
        if p["tracks"][i]["codec"] in ("ac3", "eac3"):
            out += [f"-drc_scale:a:{i}", "0"]
    return out


def parse_loudness(lines):
    """{track index: LUFS} from ffmpeg's ebur128 summaries."""
    out, cur = {}, None
    for line in lines:
        m = re.search(r"ebur128@t(\d+)\b.*Summary", line)
        if m:
            cur = int(m.group(1))
        m = re.match(r"\s*I:\s+(\S+)\s+LUFS", line)
        if m and cur is not None and cur not in out:
            try:
                val = float(m.group(1))
            except ValueError:
                continue
            out[cur] = val if val == val and val > -200 else -200.0  # nan / -inf: silence
    return out


def gain_for(lufs, target):
    """Gain in dB, or None when the track is silent or already close enough."""
    if lufs <= SILENT_LUFS or abs(target - lufs) <= TOLERANCE_LU:
        return None
    return round(min(MAX_GAIN_DB, target - lufs), 1)


def _encoder(t):
    """(ffmpeg encoder, bitrate or None) for a levelled track: same codec where possible, at a high
    bitrate because the source has been compressed once already."""
    codec, ch = t["codec"], t["channels"]
    if codec == "flac":
        return "flac", None
    if codec == "aac" or (ch <= 2 and codec not in ("ac3", "eac3", "opus")):
        return "aac", {1: "128k", 2: "256k"}.get(ch, "512k")
    if codec == "opus":
        return "libopus", {1: "96k", 2: "192k"}.get(ch, "448k")
    # everything else (DTS, TrueHD, PCM with the protection off) becomes E-AC-3
    return "ac3" if codec == "ac3" else "eac3", {1: "128k", 2: "256k"}.get(ch, "640k")


def output_args(p, keep, gains, target):
    """Output options that drop tracks and apply gains. Must come after '-map 0' and '-c copy'."""
    tracks, cmd = p["tracks"], []
    for i in range(len(tracks)):
        if i not in keep:
            cmd += ["-map", f"-0:a:{i}"]
    for n, i in enumerate(keep):
        if i not in gains:
            continue
        g = gains[i]
        enc, rate = _encoder(tracks[i])
        chain = f"volume={g}dB:precision=double"
        if g > 0:
            chain += f",alimiter=limit={LIMIT}:level=0:latency=1"
        cmd += [f"-filter:a:{n}", chain, f"-c:a:{n}", enc]
        if rate:
            cmd += [f"-b:a:{n}", rate]
        cmd += [f"-metadata:s:a:{n}", f"{LOUD_TAG}={target:g}"]
    if len(keep) < len(tracks) and any(t["default"] for t in tracks) and \
            not any(tracks[i]["default"] for i in keep):
        first = next((n for n, i in enumerate(keep) if tracks[i]["lang"] == "English"
                      and not tracks[i]["extra"]), 0)
        cmd += [f"-disposition:a:{first}", "+default"]
    return cmd


def describe(p, keep, gains, lufs):
    """One log/history line about what was done to the audio."""
    parts = []
    gone = [t for i, t in enumerate(p["tracks"]) if i not in keep]
    if gone:
        parts.append(f"removed {names(gone)} audio")
    if gains:
        parts.append("volume " + ", ".join(f"{lufs[i]:.1f} LUFS {g:+.1f} dB" for i, g in gains.items()))
    return "; ".join(parts)


def track_label(t):
    ch = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(t["channels"], f"{t['channels']}ch")
    return f"{t['lang'] or 'untagged'} {t['codec']} {ch}" + (f" ({t['title']})" if t["title"] else "")
