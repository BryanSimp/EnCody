"""The single background worker: scans, follows the schedule, runs encodes, logs progress."""
import datetime as dt
import logging
import os
import threading
import time
from collections import Counter

from . import audio, cleanup, encoder, integrations, media, paths, replace, scanner, schedule, sysstats, verify
from .log import human_bytes as hb, human_time as ht

log = logging.getLogger("reencoder")

PROGRESS_EVERY = 60
JELLYFIN_EVERY = 30
THROTTLE_CYCLE = 20  # seconds: at 50% ffmpeg runs 10 s, pauses 10 s


def throttle_off(pct, t):
    """True during the paused part of the run/pause cycle (first pct% of each cycle runs)."""
    return t % THROTTLE_CYCLE >= THROTTLE_CYCLE * pct / 100.0


class Job:
    def __init__(self, row, s):
        self.path = row["path"]
        self.size = row["size"]
        self.probe = row["probe"]
        self.remux = media.copies_video(row["reason"])   # video is copied, not re-encoded
        self.audio_only = row["reason"].startswith(media.AUDIO_ONLY)
        self.measuring = False     # measuring the loudness before the encode
        self.final = encoder.final_path(self.path, s)
        self.tmp = paths.temp_path(self.final)
        self.encode = None
        self.started = time.time()
        self.stop_reason = ""
        self.stalled = False       # set by the watchdog before it kills ffmpeg
        self.decoder = None        # QSV decoder in use, None = CPU decode

    def remaining_media(self):
        done = self.encode.media_sec if self.encode else 0
        return max(0.0, self.probe["duration"] - done)

    def file_eta(self):
        e = self.encode
        if not e or e.speed <= 0:
            return None
        return self.remaining_media() / e.speed

    def info(self):
        e = self.encode
        return {"path": self.path, "display": paths.display(self.path), "size": self.size,
                "codec": self.probe["codec"], "res": media.resolution(self.probe),
                "percent": round(e.percent, 1) if e else 0, "fps": e.fps if e else 0,
                "speed": e.speed if e else 0, "eta": self.file_eta(),
                "paused": bool(e and e.paused), "remux": self.remux,
                "decode": "" if self.remux else (self.decoder or "cpu"),
                "phase": "measuring" if self.measuring else "encoding" if e and e.proc and e.proc.poll() is None else "verifying"}


class Worker:
    def __init__(self, db):
        self.db = db
        self.jobs = {}                 # path -> Job
        self.lock = threading.Lock()
        self.manual = False            # "Run now" pressed: run regardless of schedule
        self.stopped_window = None     # window start the user pressed Stop in
        self.window = None             # id of the window we are in: night start time or "day:<date>"
        self.mode = None               # "night" | "day" | None
        self.scan_requested = True
        self.scanning = False
        self.last_scan = 0.0
        self.last_progress = 0.0
        self.last_jf = 0.0
        self.jf_busy = False
        self.run_started = 0           # jobs started in this window / manual run
        self.stats = Counter()         # this window / manual run
        self.idle_logged = False
        self.dry_logged = False
        self.no_space = set()
        self.sysmon = sysstats.Sampler()
        self.cleaner = cleanup.Cleaner(db)
        self._stop = threading.Event()

    # ---- lifecycle -------------------------------------------------------
    def start(self):
        self.recover()
        threading.Thread(target=self.loop, name="worker", daemon=True).start()

    def shutdown(self):
        self._stop.set()
        with self.lock:
            for j in self.jobs.values():
                j.stop_reason = "shutdown"
                if j.encode:
                    j.encode.abort()

    def recover(self):
        """Crash safety: remove stale temp files and put interrupted jobs back in the queue."""
        s = self.db.settings()
        n = self.db.x("UPDATE files SET status='todo', reason='' WHERE status='running'")
        removed = replace.clean_stale_temps(s["folders"])
        for p in removed:
            log.info(f"Recovery: removed stale temp file {p}")
        if n or removed:
            log.info(f"Recovery: {n} interrupted job(s) reset to pending, {len(removed)} temp file(s) removed")
        if s["delete_original"]:
            replace.purge_trash(s["trash_days"])

    def loop(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("Worker error")
            self._stop.wait(2)

    # ---- controls (called from the API) ------------------------------------
    def run_now(self):
        self.manual = True
        self.stopped_window = None
        self._begin_run("Run now pressed.")

    def stop(self):
        self.manual = False
        self.stopped_window = self.window
        with self.lock:
            jobs = list(self.jobs.values())
        for j in jobs:
            j.stop_reason = "stopped by user"
            if j.encode:
                j.encode.abort()
        log.info("Stop pressed. Current job aborted; waiting for the next window.")

    def request_scan(self):
        self.scan_requested = True

    # ---- main tick ---------------------------------------------------------
    def tick(self, now=None):
        s = self.db.settings()
        now = now or dt.datetime.now()
        interval = s["scan_interval_hours"] * 3600
        if not self.scanning and (self.scan_requested or (interval and time.time() - self.last_scan > interval)):
            self.scan_requested = False
            self.scanning = True
            threading.Thread(target=self._scan, args=(s,), name="scan", daemon=True).start()
        self.cleaner.maybe_start(s)

        win = schedule.current_window(now, s)
        if win:
            win_id, mode = win[0], "night"
        elif s["daytime_enabled"] and s["schedule_enabled"]:
            win_id, mode = f"day:{now.date()}", "day"
        else:
            win_id, mode = None, None
        if win_id != self.window:
            if self.window is not None and not self.manual:
                self._end_run("Daytime mode ended." if self.mode == "day" else "Window closed.", s)
            self.window, self.mode = win_id, mode
            if win_id is not None and not self.manual:
                self._begin_run(f"Daytime mode on ({s['daytime_limit_pct']}% speed limit)." if mode == "day"
                                else "Window open.")

        active = self.manual or (win_id is not None and win_id != self.stopped_window)
        with self.lock:
            jobs = list(self.jobs.values())

        if not active and jobs and s["window_end_action"] == "abort":
            for j in jobs:
                if not j.stop_reason:
                    j.stop_reason = "window ended"
                    j.encode and j.encode.abort()

        self.sysmon.sample([j.encode.proc.pid for j in jobs if j.encode and j.encode.proc])
        self._watchdog(s, jobs)
        self._jellyfin_check(s)
        off = self.throttled(s) and throttle_off(s["daytime_limit_pct"], time.time())
        for j in jobs:
            if j.encode:
                j.encode.pause(self.jf_busy or off)

        if active and not self.scanning:
            if s["dry_run"]:
                if not self.dry_logged:
                    self._log_dry_run(s)
                    self.dry_logged = True
                    if self.manual:
                        self.manual = False
            else:
                while len(self.jobs) < s["concurrent_jobs"] and not self.jf_busy:
                    row = self._next_job(s)
                    if not row:
                        break
                    self._start_job(row, s)
                if not self.jobs and not self.idle_logged and not self.jf_busy:
                    self.idle_logged = True
                    if self.manual:
                        self.manual = False
                        self._end_run("Queue empty. Manual run finished.", s)
                    else:
                        log.info("Queue empty. Waiting for the next scan.")

        if self.jobs and time.time() - self.last_progress >= PROGRESS_EVERY:
            self.last_progress = time.time()
            self._log_progress(s, now)

    # ---- scanning ----------------------------------------------------------
    def _scan(self, s):
        try:
            if not s["folders"]:
                log.info("SCAN skipped: no folders selected.")
                return
            log.info(f"SCAN started: {len(s['folders'])} folder(s)")
            n = integrations.refresh_animation(s)
            if n is not None:
                log.info(f"Jellyfin: {n['series']} animated series ({n['episodes']} episodes) and "
                         f"{n['movies']} animated movies found (quality {s['quality_animation']})"
                         + (f"; {n['outside']} of them are outside Encody's media folders" if n["outside"] else ""))
            n = audio.refresh_languages(s)
            if n:
                log.info(f"Sonarr/Radarr: original language known for {n} series and movies")
            r = scanner.scan(self.db, s, running=self.jobs)
            c = r["counts"]
            q = self.queue_totals()
            reasons = ", ".join(f"{k}: {v}" for k, v in sorted(r["skip_reasons"].items(), key=lambda x: -x[1]))
            log.info(f"SCAN done in {r['seconds']:.0f}s | {c['total']} files | done {c['done']} | "
                     f"to do {c['todo']} ({hb(q['bytes'])}) | failed {c['failed']} | skipped {c['skipped']}"
                     + (f" | needs review {c['review']}" if c["review"] else "")
                     + (f" ({reasons})" if reasons else ""))
            self.idle_logged = False
            self.dry_logged = False
            self.no_space.clear()
        except Exception:
            log.exception("SCAN failed")
        finally:
            self.last_scan = time.time()
            self.scanning = False

    # ---- queue -------------------------------------------------------------
    def queue_totals(self):
        """media_sec leaves out audio-only jobs: they run many times faster than an encode."""
        r = self.db.q("SELECT COUNT(*) n, COALESCE(SUM(size),0) b, COALESCE(SUM(CASE WHEN reason LIKE ? THEN 0 "
                      "ELSE json_extract(probe,'$.duration') END),0) d FROM files WHERE status='todo'",
                      (media.AUDIO_ONLY + "%",))[0]
        return {"files": r["n"], "bytes": r["b"], "media_sec": r["d"]}

    def speed(self):
        """Rolling encode speed: media seconds per wall-clock second."""
        pairs = self.db.recent_speeds(10)
        with self.lock:
            for j in self.jobs.values():
                if j.encode and j.encode.media_sec > 0 and not (j.measuring or j.remux):
                    pairs.append((j.encode.media_sec, j.encode.active_seconds()))
        media_s = sum(p[0] for p in pairs)
        wall = sum(p[1] for p in pairs)
        return media_s / wall if wall > 0 else None

    def queue_eta(self, s, now=None):
        q = self.queue_totals()
        with self.lock:
            jobs = list(self.jobs.values())
        left = q["media_sec"] + sum(j.remaining_media() for j in jobs)
        speed = self.speed()
        par = max(1, min(s["concurrent_jobs"], q["files"] + len(jobs)))
        eta = left / (speed * par) if speed else None
        windows, label = None, "nights"
        if eta and s["schedule_enabled"]:
            if s["daytime_enabled"]:
                windows, label = schedule.days_needed(eta, s), "days"
            else:
                windows = schedule.windows_needed(eta, now or dt.datetime.now(), s)
        return {"files": q["files"] + len(jobs), "bytes": q["bytes"] + sum(j.size for j in jobs),
                "eta": eta, "windows": windows, "windows_label": label, "speed": speed}

    def _next_job(self, s):
        for row in self.db.queue(s["sort"], limit=50):
            p = row["path"]
            if p in self.jobs or p in self.no_space:
                continue
            try:
                paths.safe_path(p)
                st = os.stat(p)
            except (OSError, paths.PathError):
                self.scan_requested = True
                continue
            if st.st_size != row["size"] or st.st_mtime != row["mtime"]:
                self.scan_requested = True  # changed since the scan: re-evaluate first
                continue
            reason = media.stat_skip(st, s)
            if reason:
                self.db.set_status(p, "skipped", reason)
                continue
            if not row["probe"]:
                continue
            if audio.enabled(s) and "tracks" not in row["probe"]:
                self.scan_requested = True
                continue
            # Decide again: a retried or interrupted job has lost its reason, and settings may have changed.
            status, row["reason"] = media.classify(p, row["probe"], s, st.st_size)
            if status != "todo":
                self.db.set_status(p, status, row["reason"])
                continue
            free = replace.free_space(p)
            if free < row["size"]:
                log.warning(f"SKIP {paths.display(p)}: only {hb(free)} free on the drive, "
                            f"need {hb(row['size'])}")
                self.no_space.add(p)
                continue
            return row
        return None

    # ---- runs and windows ----------------------------------------------------
    def _begin_run(self, msg):
        self.run_started = 0
        self.stats = Counter()
        self.idle_logged = False
        self.dry_logged = False
        self.no_space.clear()
        q = self.queue_totals()
        log.info(f"{msg} Queue: {q['files']} files, {hb(q['bytes'])} to process.")

    def _end_run(self, msg, s):
        st = self.stats
        q = self.queue_eta(s)
        log.info(f"{msg} This run: {st['done']} done, {st['failed']} failed, {st['no_savings']} not smaller, "
                 f"saved {hb(st['saved'])} | total saved {hb(self.db.total_saved())} | "
                 f"queue: {q['files']} left, ETA ~{ht(q['eta'])}")
        if st["done"] and s["refresh_after_replace"]:
            threading.Thread(target=integrations.refresh_libraries, args=(s,), daemon=True).start()
        if s["delete_original"]:
            replace.purge_trash(s["trash_days"])

    def _log_dry_run(self, s):
        rows = self.db.queue(s["sort"])
        log.info(f"DRY RUN: {len(rows)} file(s) would be encoded, {hb(sum(r['size'] for r in rows))} total. "
                 "Nothing will be changed.")
        for r in rows:
            p = r["probe"] or {}
            log.info(f"DRY RUN would encode {paths.display(r['path'])}  {p.get('codec', '?')} "
                     f"{media.resolution(p)} {hb(r['size'])}  q={encoder.quality_for(r['path'], s)} "
                     f"({encoder.tier(r['path'])})" + (f"  ({r['reason']})" if r["reason"] else ""))

    def _log_progress(self, s, now):
        q = self.queue_eta(s, now)
        with self.lock:
            jobs = list(self.jobs.values())
        for j in jobs:
            e = j.encode
            if not e:
                continue
            unit = q["windows_label"] if q["windows"] != 1 else q["windows_label"][:-1]
            nights = f" ({q['windows']} {unit})" if q["windows"] else ""
            paused = " | PAUSED (Jellyfin transcoding)" if self.jf_busy else ""
            if self.throttled(s):
                paused += f" | THROTTLED {s['daytime_limit_pct']}%"
            st = self.sysmon.latest
            usage = (f" | CPU {st['cpu']:.0f}%" if st["cpu"] is not None else "") + \
                (f" | GPU {st['gpu']['video']:.0f}%" if "video" in st["gpu"] else "")
            log.info(f"{'MEASURE' if j.measuring else 'PROGRESS'} {e.percent:.0f}% | {e.fps:.0f} fps | {e.speed:.1f}x | file ETA {ht(j.file_eta())} | "
                     f"QUEUE: {q['files'] - 1} left, ETA ~{ht(q['eta'])}{nights}{usage}{paused}")

    def throttled(self, s):
        """Daytime run/pause throttle applies (Run now always runs at full speed)."""
        return self.mode == "day" and not self.manual and s["daytime_limit_pct"] < 100

    def _jellyfin_check(self, s):
        if not s["pause_on_jellyfin_transcode"]:
            self.jf_busy = False
            return
        if time.time() - self.last_jf < JELLYFIN_EVERY:
            return
        self.last_jf = time.time()
        busy = integrations.jellyfin_transcoding(s)
        if busy != self.jf_busy:
            log.info("Jellyfin is transcoding: pausing encodes." if busy else "Jellyfin idle: resuming encodes.")
        self.jf_busy = busy

    def _watchdog(self, s, jobs):
        """Kill an ffmpeg whose output time and frame count both stood still for stall_minutes
        (paused time does not count). The job is then marked failed in _encode_and_replace."""
        limit = s["stall_minutes"] * 60
        if not limit:
            return
        for j in jobs:
            e = j.encode
            if not e or j.stalled or j.stop_reason or not e.running() or e.stalled_for() < limit:
                continue
            j.stalled = True
            log.warning(f"STALLED {paths.display(j.path)}: no progress for {s['stall_minutes']} min "
                        f"(at {e.percent:.0f}%, frame {e.frames}); killing ffmpeg")
            e.abort()

    # ---- one job -------------------------------------------------------------
    def _start_job(self, row, s):
        job = Job(row, s)
        job.decoder = None if job.remux else encoder.hw_decoder(job.probe, s)
        with self.lock:
            self.jobs[job.path] = job
        self.db.set_status(job.path, "running")
        self.run_started += 1
        total = self.run_started + self.queue_totals()["files"]
        p = job.probe
        log.info(f"START ({self.run_started}/{total}) {paths.display(job.path)}  {p['codec']} "
                 f"{media.resolution(p)} {hb(job.size)}"
                 + (f"  [{row['reason']}]" if row["reason"] else "")
                 + ("" if job.remux else
                    f"  q={encoder.quality_for(job.path, s)} ({encoder.tier(job.path)})"
                    f"  decode={job.decoder or 'cpu'}"))
        self.last_progress = time.time()
        threading.Thread(target=self._run_job, args=(job, dict(s)), name="encode", daemon=True).start()

    def _run_job(self, job, s):
        try:
            self._encode_and_replace(job, s)
        except Exception as e:
            log.exception(f"FAIL {paths.display(job.path)}: unexpected error")
            self._failed(job, s, f"unexpected error: {e}")
        finally:
            replace.remove_temp(job.tmp)
            with self.lock:
                self.jobs.pop(job.path, None)
            self.idle_logged = False

    def _ffmpeg(self, job, cmd, **kw):
        """Run ffmpeg once. Returns (exit code, Encode)."""
        log.debug("ffmpeg: " + " ".join(cmd))
        enc = encoder.Encode(cmd, job.probe["duration"], job.probe.get("fps"), **kw)
        job.encode = enc
        if job.stop_reason:  # Stop pressed between two attempts
            enc.aborted = True
        try:
            code = enc.run()
        except OSError as e:
            code = -1
            enc.stderr.append(str(e))
        return code, enc

    def _encode_and_replace(self, job, s):
        if not job.probe.get("fps"):  # rows scanned before fps was stored: needed for frame-based progress
            try:
                job.probe["fps"] = media.probe(job.path).get("fps", 0.0)
            except media.ProbeError:
                pass
        # Audio plan: tracks to keep and the gain of every track that is off the target loudness.
        keep, gains, lufs = None, {}, {}
        if audio.enabled(s) and job.probe.get("tracks"):
            keep, _ = audio.language_plan(job.path, job.probe, s)
            pending = audio.level_pending(job.path, job.probe, s, keep)
            if pending and not self._measure(job, s, pending):
                return
            lufs = job.probe.get("lufs") or {}
            for i in pending:
                g = audio.gain_for(lufs[str(i)], s["audio_target_lufs"])
                if g is not None:
                    gains[i] = g
            if len(keep) == len(job.probe["tracks"]) and not gains:
                keep = None
        audio_note = audio.describe(job.probe, keep, gains, {int(i): v for i, v in lufs.items()}) if keep else ""
        if job.audio_only and not keep:
            if s["audio_normalize"]:
                job.probe["level_checked"] = s["audio_target_lufs"]
                self.db.set_probe(job.path, job.probe)
            self.db.set_status(job.path, *self._settled(job.path, job.probe, s, job.size))
            log.info(f"OK {paths.display(job.path)}: audio needs no change, file untouched")
            return

        def encode(hw_decode):
            extra = {"keep": keep, "gains": gains} if keep else {}
            return self._ffmpeg(job, encoder.build_cmd(job.path, job.tmp, job.probe, s, remux=job.remux,
                                                       hw_decode=hw_decode, **extra))

        code, enc = encode(bool(job.decoder))
        if code != 0 and job.decoder and not (job.stop_reason or enc.aborted or job.stalled):
            tail = " | ".join(list(enc.stderr)[-3:]) or f"exit code {code}"
            log.warning(f"HW DECODE failed ({job.decoder}) for {paths.display(job.path)}: {tail}; "
                        "retrying with CPU decode")
            replace.remove_temp(job.tmp)
            job.decoder = None
            code, enc = encode(False)
        if self._interrupted(job, s, enc):
            return

        out_size = verify.file_size(job.tmp)
        out = None
        if code == 0 and out_size:
            try:
                out = media.probe(job.tmp)
            except media.ProbeError:
                out = None
        orig = dict(job.probe, audio=len(keep)) if keep else job.probe
        res = verify.check(orig, out, job.size, out_size, s, code, remux=job.remux)
        if res.ok and s["decode_test"]:
            err = verify.decode_test(job.tmp, out["duration"], s["decode_head_sec"], s["decode_tail_sec"])
            if err:
                res = verify.Result(False, err)
        if not res.ok:
            if code != 0 and enc.stderr:
                log.warning("ffmpeg said: " + " | ".join(list(enc.stderr)[-5:]))
            replace.remove_temp(job.tmp)
            if res.no_savings:
                # Shown as skipped; stays skipped while the file is unchanged (Retry puts it back).
                # Audio work, if any, is queued again as an audio-only job.
                job.probe["video_final"] = ["no_savings", res.reason]
                self.db.set_probe(job.path, job.probe)
                self.db.set_status(job.path, *media.classify(job.path, job.probe, s, job.size))
                self._history(job, "no_savings", res.reason, new_size=out_size)
                self.stats["no_savings"] += 1
                log.info(f"SKIP {paths.display(job.path)}: {res.reason}; encode discarded, original kept, "
                         "will not retry")
            else:
                self._failed(job, s, res.reason)
            return

        note = replace.replace(job.path, job.tmp, job.final, s)
        st = os.stat(job.final)
        saved = job.size - st.st_size
        if job.final != job.path:
            self.db.delete_files([job.path])
            log.warning(f"RENAMED {paths.display(job.path)} -> {os.path.basename(job.final)} "
                        "(Sonarr/Radarr/Jellyfin will see a new path)")
        # The new file inherits what was decided about the old one.
        for k in ("lang_choice", "video_final"):
            if k in job.probe:
                out[k] = job.probe[k]
        if s["audio_normalize"]:
            out["level_checked"] = s["audio_target_lufs"]
        status, reason = "done", f"saved {hb(saved)}"
        if job.audio_only:
            status, reason = self._settled(job.final, out, s, st.st_size)
        if audio_note:
            note = f"{audio_note}; {note}"
        self.db.put_files([{"path": job.final, "size": st.st_size, "mtime": st.st_mtime, "status": status,
                            "reason": reason, "failures": 0, "probe": out}])
        self._history(job, "done", note, new_size=st.st_size, saved=saved)
        self.stats["done"] += 1
        self.stats["saved"] += saved
        pct = 100.0 * saved / job.size if job.size else 0
        log.info(f"DONE saved {hb(saved)} ({pct:.0f}%) | verify OK | {note} | total saved {hb(self.db.total_saved())}")

    def _interrupted(self, job, s, enc):
        """Clean up after a stall or an abort. True if the job is over."""
        if job.stalled:
            replace.remove_temp(job.tmp)
            tail = " | ".join(list(enc.stderr)[-5:]) or "ffmpeg printed no error"
            self._failed(job, s, f"stalled: no progress for {s['stall_minutes']} min at {enc.percent:.0f}% "
                                 f"(frame {enc.frames}); ffmpeg: {tail}", final=True)
            return True
        if job.stop_reason or enc.aborted:
            replace.remove_temp(job.tmp)
            self.db.set_status(job.path, "todo", "")
            self._history(job, "aborted", job.stop_reason or "aborted")
            log.info(f"ABORT {paths.display(job.path)}: {job.stop_reason or 'aborted'}; temp removed, original untouched")
            return True
        return False

    @staticmethod
    def _settled(path, probe, s, size):
        """Status after an audio-only job. Never 'todo', so a file cannot loop through the queue."""
        status, reason = media.classify(path, probe, s, size)
        return ("done", "audio done") if status == "todo" else (status, reason)

    def _measure(self, job, s, indexes):
        """Measure the loudness of these audio tracks into probe["lufs"] (kept in the index, so a second
        job on the unchanged file does not measure again). False if the job ended here."""
        lufs = job.probe.setdefault("lufs", {})
        missing = [i for i in indexes if str(i) not in lufs]
        if not missing:
            return True
        job.measuring = True
        try:
            code, enc = self._ffmpeg(job, audio.measure_cmd(job.path, job.probe, missing), stderr_lines=2000)
        finally:
            job.measuring = False
        if self._interrupted(job, s, enc):
            return False
        found = audio.parse_loudness(list(enc.stderr))
        if code != 0 or any(i not in found for i in missing):
            tail = " | ".join(list(enc.stderr)[-3:])
            self._failed(job, s, f"loudness measurement failed (exit code {code}): {tail}")
            return False
        lufs.update({str(i): found[i] for i in missing})
        self.db.set_probe(job.path, job.probe)
        return True

    def _failed(self, job, s, reason, final=False):
        """final=True: failed right away (no automatic retry), e.g. after a stall."""
        row = self.db.file(job.path)
        failures = (row["failures"] if row else 0) + 1
        status = "failed" if final or failures >= s["max_failures"] else "todo"
        self.db.set_status(job.path, status, reason[:300], failures=failures)
        self._history(job, "failed", reason[:300])
        self.stats["failed"] += 1
        extra = " (will not retry until you press Retry)" if status == "failed" else " (will retry)"
        log.warning(f"FAIL {paths.display(job.path)}: {reason}; temp removed, original untouched{extra}")

    def _history(self, job, result, message, new_size=0, saved=0):
        self.db.add_history(path=job.path, new_path=job.final if result == "done" else None,
                            started=job.started, finished=time.time(), orig_size=job.size,
                            new_size=new_size, saved=saved,
                            media_sec=job.probe["duration"] if result == "done" and not job.remux else 0,
                            result=result, message=message,
                            active_sec=job.encode.active_seconds() if job.encode else None)
