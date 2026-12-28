# Encody

One small Docker container that re-encodes your media library to AV1 (or HEVC/H.264) on an Intel GPU,
overnight, one file at a time, and only replaces a file after the new one has been verified.

- Pick folders, a schedule and a quality in a small web UI.
- Scans the folders, finds videos that are not already in the target codec, biggest first.
- Encodes next to the original, verifies the result, then swaps it in atomically.
- Logs plain progress lines with files left, fps, speed and an ETA for the whole queue.

Stack: Python 3.12, FastAPI, SQLite, jellyfin-ffmpeg (Intel QSV). No Redis, no Celery, no build step.

---

## 1. Deploy

Encody runs as its own stack: [`deploy/docker-compose.yml`](deploy/docker-compose.yml).

1. `mkdir -p /home/bryan/encody` (it holds the database and logs).
2. Make the image pullable (see [GHCR access](#ghcr-access)).
3. Portainer → Stacks → Add stack → name `encody` → paste `deploy/docker-compose.yml` → add the environment
   variable `UI_PASS` (and `UI_USER` if you don't want `admin`) → Deploy.
   Without Portainer: `UI_PASS=... docker compose -f deploy/docker-compose.yml up -d`.
4. **Check the GPU first** (build step 1):
   ```sh
   docker exec -it encody qsv-test.sh
   ```
   It prints the devices, the `vainfo` AV1 profiles and encodes a 20 s 1080p test clip with `av1_qsv`.
   It must end with `PASS`. While it runs, `sudo intel_gpu_top` on the host (or
   `docker exec -it encody intel_gpu_top`) should show the *Video* engine busy. Expect roughly 100+ fps for 1080p.
   If it fails, see [Troubleshooting](#troubleshooting) and do not go further.
5. Open `https://encody.brysimp.com` and log in with `UI_USER` / `UI_PASS`.

### First test (recommended order)

1. **Dry run is ON by default.** Go to *Folders*, open `/data/media/tvshows`, tick ONE small series.
2. Press *Scan now*, then *Run now*. Check the *Queue* tab and the *Logs* tab: it lists what *would* be
   encoded. Check *Failed / skipped* to see why other files were skipped.
3. Settings → turn *Dry run* off. Tick a folder with about 10 files (or exclude the rest). Press *Run now*.
   Check the history, play a few results in Jellyfin.
4. Tune the quality. Then add full libraries and let the schedule run.

### Updating

Automatic: the container carries `com.centurylinklabs.watchtower.enable=true`, so the watchtower already running in
your game manager stack pulls the new `:latest` within 5 minutes of a push to `main` and restarts Encody.
Manual: Portainer → stack → *Update the stack* with *Re-pull image*, or
`docker compose -f deploy/docker-compose.yml pull && docker compose -f deploy/docker-compose.yml up -d`.
A restart mid-encode is safe (see [Safety](#safety)): the current file is redone later, the original is untouched.
To avoid that wasted work, remove the watchtower label and update by hand during the day.

### GHCR access

The GitHub Actions workflow pushes `ghcr.io/bryansimp/encody:latest` and `:<commit sha>` on every push to `main`.
Your server needs to be able to pull it. Pick one:

- **Make the package public (simplest):** GitHub → your profile → *Packages* → `encody` →
  *Package settings* → *Change visibility* → *Public*. Nothing to do on the server. The code repo can stay private.
- **Keep it private:** GitHub → Settings → Developer settings → Personal access tokens → *Tokens (classic)* →
  new token with only `read:packages`. On the server, once:
  ```sh
  echo <TOKEN> | sudo docker login ghcr.io -u bryansimp --password-stdin
  ```
  You already did this for the game manager images (`/root/.docker/config.json`, which watchtower also reads), so
  the same login covers Encody as long as that token has `read:packages`.

---

## 2. Settings

All settings are in the UI and stored in `/config/reencoder.db`.

### Encode
| Setting | Default | Notes |
|---|---|---|
| Video codec | `av1_qsv` | `hevc_qsv`, `h264_qsv` (Intel GPU) or `libsvtav1` (CPU, slow fallback). |
| Quality: live-action movies | `26` | Everything not under `tvshows/` and not animated. `global_quality` for QSV, CRF for `libsvtav1`. Lower = better and bigger. av1_qsv: try 22-23. |
| Quality: live-action TV | `26` | Files under `<drive>/tvshows/`. av1_qsv: try 24-25. |
| Quality: animation | `26` | Animated movies and shows, detected from Jellyfin genres (below). av1_qsv: try 27-28. |
| Detect animation | off | Uses Jellyfin genres `Animation` / `Anime`. Needs the Jellyfin URL + API key (Integrations). Without it, animated titles use the movie/TV value. |
| Preset | `slow` | QSV: `veryfast` … `veryslow`. SVT-AV1: `0`-`13` (QSV names are mapped). |
| Bit depth | Match source | 10-bit sources stay 10-bit. HDR is always 10-bit. `h264_qsv` is always 8-bit. |
| Also convert container to MKV | off | When on, every non-MKV file becomes `.mkv` (files already in the target codec are remuxed, no re-encode). |
| GPU render device | `/dev/dri/renderD128` | Change if you have more than one GPU. |
| Decode on the GPU too | on | QSV codecs only. Adds `-hwaccel qsv -hwaccel_output_format qsv -c:v <codec>_qsv`, so frames stay on the GPU from decoder to encoder (CPU stays low). GPU-decoded: H.264 8-bit, HEVC 8/10-bit, AV1, VP9, MPEG-2, VC-1. Always CPU-decoded: Xvid/DivX, WMV, VP8, 10-bit H.264, 4:2:2/4:4:4. If ffmpeg fails with GPU decode, that file is retried right away with CPU decode (`HW DECODE failed ... retrying with CPU decode`). `START` lines and the dashboard show `decode=hevc_qsv` or `cpu`. |
| Stuck job watchdog | `10` min | Kills ffmpeg when neither the output time nor the video frame count moved for N minutes (paused time not counted), marks the file failed with the ffmpeg error tail, and moves on. `0` = off. |
| Concurrent jobs | `1` | One at a time is best for a single A310. |

Subtitles, attachments and chapters are always copied (`-map 0 -c copy`), and so is audio unless an
[audio rule](#audio) is on; only the main video stream is re-encoded. Data streams (e.g. MP4 timecode tracks) are dropped. MP4 text subtitles (`mov_text`) are converted to SRT
when the output is MKV, because MKV cannot hold `mov_text`.

**Output name:** the extension is kept when the container can hold the result (`.mkv`, `.mp4`, `.m4v`, `.mov`).
Other files (`.avi`, `.wmv`, `.ts`, `.webm`) become `.mkv`. A rename is logged as `RENAMED ... (Sonarr/Radarr/Jellyfin
will see a new path)`.

### Audio
Both rules are off by default. They also apply to files whose video is already done, in the target codec, "not
smaller", HDR or below the minimum size: those get an *audio only* job, which copies the video bit for bit. Hardlinked,
recent and Dolby Vision files are still left alone. **Turning a rule on makes Encody look at the whole library again**:
the first scan probes every file once more, and every file that needs work is rewritten once.

| Setting | Default | Notes |
|---|---|---|
| Remove non-English audio tracks | off | See below. |
| Level the volume | off | Brings every audio track to the target loudness. |
| Level the volume of | movies and TV | Or TV shows only (files under `<drive>/tvshows/`). |
| Never re-encode lossless or DTS audio | on | TrueHD, DTS (all kinds), FLAC, ALAC and PCM are not levelled. |
| Target loudness | `-24` LUFS | US TV level. `-20` is louder. Changing it later processes every file again. |

**Removing languages.** The original language comes from Sonarr/Radarr (URL + API key under Integrations), looked up on
every scan by folder. Path mappings from Download cleanup are used too.

| Title | Audio in the file | What happens |
|---|---|---|
| English | English + others | The others are removed. Untagged tracks stay. |
| English | only other languages (a commentary track does not count as English) | **Needs review** |
| Not English (*The Motorcycle Diaries*) | has the original language or English | Not touched, all tracks stay. |
| Not English | neither | **Needs review** |
| Unknown (not in Sonarr/Radarr) | has any non-English track | **Needs review** |
| Any | only untagged and/or English | Not touched. |

**Needs review tab.** These files are not encoded until you choose: *Keep as is* (never asked again for this file),
*English only*, or *Delete file*. Tick several to decide on a whole season at once. Delete follows the "original"
settings below (trash or gone for good) and is refused while dry run is on. If Sonarr/Radarr still monitors a deleted
episode or movie, it may download it again.

**Levelling.** Each track is decoded once to measure its loudness (EBU R128 integrated), then gets one constant gain, at
most +20 dB, so quiet and loud scenes keep their difference. A limiter catches peaks above -1.5 dBFS when a track is
turned up. Tracks within 1 LU of the target, and silent ones, are not changed. Levelling has to re-encode the track:
AC-3, E-AC-3, AAC and Opus keep their codec, at a high bitrate (5.1: 640k AC-3/E-AC-3, 512k AAC). That is a small
quality loss. Lossless and DTS tracks are protected by default; with the protection off, DTS, TrueHD and PCM become
E-AC-3 640k (mono/stereo: AAC). 7.1 and Atmos tracks are never levelled, because re-encoding would lose channels or
objects. When the main track of a file is not levelled, its other tracks are not either. Levelled tracks carry an
`ENCODY_LOUDNESS` tag (MKV), so they are not levelled twice. The queue ETA does not count audio-only jobs.

### Skip rules
| Rule | Default |
|---|---|
| Target codec | always skipped |
| Also skip these source codecs | `hevc, av1` (already efficient; re-encoding HEVC saves little and costs quality). Clear it to encode HEVC too. |
| Modified in the last N minutes | 30 (may still be downloading) |
| Hardlinked (`st_nlink > 1`) | on (see [Hardlinks](#hardlinks-and-seeding)) |
| HDR sources | skipped. Turn off to encode HDR10/HLG as 10-bit with the colour tags kept. |
| Dolby Vision | **always skipped**: the DV layer cannot be carried over, and the rule is "never silently strip HDR". |
| Smaller than N MB | 200 (video only; audio rules still apply) |
| Failed N times | 2. Press *Retry* on the *Failed / skipped* tab. |
| Not smaller (output not at least N % smaller, see Verify) | counted as skipped, original kept, never retried automatically while the file is unchanged (Retry button available). |

Rescans are fast: each file is remembered by path + size + mtime. Only new or changed files are probed again.

### Verify and replace
| Setting | Default |
|---|---|
| Duration tolerance | 1 s or 0.5 %, whichever is larger |
| Require at least N % savings | 10 %. Otherwise the encode is discarded, the original kept and the file skipped with reason `not smaller: ...`. Many HEVC sources around 2 Mbps end up here. |
| Quick decode test | on: first 180 s and last 60 s are decoded |
| Delete original after successful verify | on |
| Keep originals N days in `.reencoder-trash` | 0 (delete immediately) |

How the two "original" settings combine:

| Delete original | Trash days | Result |
|---|---|---|
| on | 0 | Original deleted right after the swap (default). |
| on | N > 0 | Original moved to `<drive>/.reencoder-trash/<date>/<path>`, purged after N days. |
| off | any | Original moved to `.reencoder-trash` and kept until you delete it. |

The trash lives on the same drive as the file (it is a hardlink + unlink, so it is instant), e.g.
`/mnt/hard2/media/.reencoder-trash/2026-10-28/tvshows/Show/S01E01.mkv`. Files in trash still use space.

### Schedule
Days + start/end time, default every day 22:00 → 07:00 America/Chicago. A day means the day the window *starts*
(Friday 22:00 → Saturday 07:00 is "Friday"). *Run now* runs until the queue is empty, ignoring the schedule.
*Stop* aborts the current file (temp deleted, original untouched, not counted as a failure) and waits for the next window.

When the window ends: **finish the current file** (default) or **abort** it and delete the temp file.

**Daytime mode** (off by default): keep encoding outside the window, throttled. Encody runs ffmpeg for part of
every 20 s cycle and pauses it (SIGSTOP/SIGCONT) for the rest, so *Daytime speed limit 50 %* means ffmpeg runs
10 s, pauses 10 s: about half the GPU encoder and half the speed on average. A GPU percentage can't be set
directly; this is the closest reliable control. The window always runs at full speed, and so does *Run now*.
*Stop* during the day stops until the next window. With daytime mode on, the queue ETA is shown in days
(night at full speed + day at the limit). Combine it with *Pause while Jellyfin is transcoding* so daytime
viewers always get the GPU.

### System usage
The status cards and every `PROGRESS` line show:
- **CPU** and **RAM** of the whole server (read from `/proc`).
- **GPU encoder**: how busy the Arc's video engine is *from Encody's own ffmpeg* (read from the Intel driver's
  per-process counters, no extra privileges). Jellyfin's GPU use is not included; for the full picture run
  `sudo intel_gpu_top` on the host. While throttled, the value swings between ~100 % and 0 %.

Scans run on start, every N hours (default 6), after a settings change, and on *Scan now*.

### Dry run
On by default. Scans and lists what would be encoded (Queue tab, and `DRY RUN would encode ...` log lines when a
window opens or you press *Run now*). Nothing is encoded, renamed or deleted.

### Integrations (all off by default)
- **Refresh after replace:** after a run that replaced files, sends `RescanSeries` to Sonarr, `RescanMovie` to
  Radarr and `Library/Refresh` to Jellyfin (only for the ones with URL + API key filled in). Use container names
  on the `proxy` network, e.g. `http://sonarr:8989`.
- **Jellyfin auth:** every Jellyfin call sends `Authorization: MediaBrowser Token="<API key>"`. Newer Jellyfin
  servers answer 401 to the old `X-Emby-Token` header and `?api_key=` query parameter, so those are not used.
  Create the key in Jellyfin: Dashboard → API Keys. Test from the container:
  `docker exec encody curl -s -o /dev/null -w "%{http_code}" -H 'Authorization: MediaBrowser Token="KEY"' "http://jellyfin:8096/Items?Limit=1&Recursive=true"` (expect `200`).
- **Detect animation:** on every scan Encody asks Jellyfin (`/Items`, one call for movies, series and episodes)
  which titles have the genre `Animation` or `Anime` (any case), and uses the animation quality for them. Genres
  live on the series: an episode is animated when its series is (matched by `SeriesId`, and by the series folder),
  so seasons on another drive are covered too. Paths are compared as normalized absolute paths
  (`/data/media3/movies/...`), never the short `movies/...` form shown in the UI; Jellyfin must see the media at
  the same `/data/media*` paths (the log warns if none of Jellyfin's animated titles are under them). If Jellyfin is
  down or rejects the key, the previous list is kept and one warning per scan names the HTTP status and URL. Check
  the result in the `Jellyfin: N animated series (N episodes) and N animated movies found` log line, the Queue tab
  (Quality column) or the `q=.. (animation|tv|movie)` part of `START` and `DRY RUN` lines.
  Wrong genre on a title? Fix it in Jellyfin (Edit metadata → Genres), then *Scan now*.
- **Pause while Jellyfin transcodes:** checks Jellyfin `/Sessions` every 30 s. While someone is being video-transcoded,
  ffmpeg is paused (SIGSTOP) and no new file starts; it resumes when they stop.
- **Errors:** a failed Sonarr/Radarr/Jellyfin/Transmission call is logged with method, URL and HTTP status, e.g.
  `GET http://jellyfin:8096/Items?... -> HTTP 401 Unauthorized (check the API key)`. API keys are sent in headers
  and never logged.

### Download cleanup (Transmission, off by default)
Sonarr/Radarr download to the SSD, then *copy* the file to a media drive (a hardlink is impossible across drives) and
leave the torrent seeding. This removes those leftovers. Every N hours (default 1) Encody asks Transmission for its
torrents and removes a torrent **with its data** only when all of these hold:

1. Transmission has all of it (nothing left to download, not verifying).
2. It finished at least *Keep finished torrents N hours* ago (default 0).
3. Sonarr or Radarr grabbed it, and their history has an import **from this download** for every episode/movie it was
   grabbed for (the same rule they use for "fully imported"; a season pack with 9 of 10 episodes imported is kept).
4. Every imported file exists, as a regular non-empty file (not a symlink), on one of the media drives
   (`/data/media*`). If the imported path is gone, the episode's/movie's *current* file is accepted instead (Sonarr/Radarr
   upgraded or moved it, or Encody renamed `.avi` → `.mkv`).

Anything else is kept: hand-added torrents, partial imports, files not found on a drive, and everything when
Sonarr/Radarr can't be reached. Transmission deletes the files itself (`torrent-remove` with delete-local-data), so
Encody never deletes anything in the downloads folder and the SSD does not need to be mounted in Encody.

Setup: fill in the Sonarr and Radarr URL + API key (above), then Settings → *Download cleanup*: Transmission URL (same
host/port as in Sonarr → Settings → Download Clients, e.g. `http://transmission:9091`; Encody must share a Docker network
with it) and the RPC username/password if you set one. *Cleanup dry run* is on by default: press *Clean up now* on the
*Downloads* tab and read the *Why* column, then turn dry run off and tick *Clean up automatically*. Removed torrents
show in *History* as `cleaned`; the *Downloads cleaned* card is the total freed.

Path mappings are only needed if Sonarr/Radarr see the library at other paths than Encody, e.g. Sonarr's root folder is
`/tv` while Encody has that drive at `/data/media/tvshows`: add `/tv => /data/media/tvshows`. The *Why* column says
"add a path mapping" when this is the problem.

Built-in alternative: Sonarr/Radarr → Settings → Download Clients → Transmission → *Remove Completed*. They only remove
a torrent once Transmission has *stopped* it at a seed limit (Transmission → Preferences → Seeding: ratio or idle
limit, or per indexer *Seed Ratio* / *Seed Time*). With no seed limit, torrents seed forever and are never removed.

---

## 3. Safety

The pipeline for every file:

1. Re-check the file (size/mtime unchanged, not hardlinked, not recent) and that the drive has at least the
   original's size free. Otherwise skip and log.
2. Encode to `.<name>.reencode.tmp.<ext>` **in the same folder**. The leading dot makes Jellyfin, Sonarr and Radarr
   ignore it; the same folder means the final rename is atomic.
3. Verify, all must pass: ffmpeg exit code 0; ffprobe reads the output and it is not empty; duration within
   tolerance; at least 1 video stream; audio (minus tracks removed on purpose) and subtitle stream counts equal the original; output at least N %
   smaller (else: skipped as `not smaller`, never retried); decode test (if on). Any failure → temp deleted,
   original untouched.
4. Only then: atomic `rename()` of the temp file over the final name, then the original is deleted / trashed.
   **The original is never removed before the verified replacement exists.**
5. Result and bytes saved go to the history table.

Crash safety: on start-up, stale `.*.reencode.tmp.*` files in the selected folders are deleted and any "running"
job goes back to pending. If the server dies mid-encode, the original is intact.

Paths: the UI can only browse and select folders under `/data/media*`. Every path from the UI is resolved
(symlinks included) and rejected if it falls outside those roots. Symlinked files are never processed.

Auth: every route except `GET /health` needs HTTP basic auth (`UI_USER` / `UI_PASS`). The container refuses to
start if either is empty. Put Cloudflare Access in front as well.

### Hardlinks and seeding
Sonarr/Radarr import torrents as hardlinks, so the same data appears in the download folder (seeding in
Transmission) and in the library, using the space once. Re-encoding a hardlinked file breaks the link: the library
gets a new file while the torrent keeps the old one, so you use *more* space, not less. That is why files with
`st_nlink > 1` are skipped by default. Once a torrent is removed from Transmission, the link count drops to 1 and the
next scan picks the file up.

### Free-space tradeoff
There is no scratch disk: the temp file sits next to the original, on the media drive. A drive needs free space for
the output (roughly half the original for AV1). To be safe, a file is skipped (and logged) unless the drive has at
least the original's size free.

### Things to know
- Jellyfin shares the A310. The default schedule keeps encodes overnight; the optional Jellyfin pause covers late
  viewers.
- Jellyfin/Sonarr/Radarr see a changed file (new size and mtime). Same name = no path change. A renamed file
  (`.avi` → `.mkv`) needs a rescan in Sonarr/Radarr; turn on the refresh integration or rescan by hand.

---

## 4. Logs

Plain lines on stdout (`docker logs -f encody`), a rolling file in `/config/logs/reencoder.log` (5 MB × 4) and the
last 500 lines in the UI:

```
[2026-10-28 22:00:01] Window open. Queue: 412 files, 6.8TB to process.
[2026-10-28 22:00:03] START (1/412) tvshows/Show/S01E01.mkv  h264 1080p 4.2GB
[2026-10-28 22:04:10] PROGRESS 38% | 112 fps | 3.9x | file ETA 6m | QUEUE: 411 left, ETA ~41h 20m (5 nights) | CPU 34% | GPU 91%
[2026-10-28 22:11:30] DONE saved 1.9GB (45%) | verify OK | original deleted | total saved 1.9GB
[2026-10-29 07:00:00] Window closed. This run: 38 done, 1 failed, 0 not smaller, saved 61.2GB | ...
```

Queue ETA = remaining media seconds ÷ rolling encode speed (media seconds per wall second over the last 10 files
plus the current one), and the number of schedule windows that takes. `LOG_LEVEL=DEBUG` also logs the full ffmpeg
command line.

Progress = the larger of ffmpeg's `out_time` and *video frames ÷ source fps*. ffmpeg 7 reports `out_time=N/A`
(shown as 0 % and 0.0x before) until **every** output stream has written a packet, and afterwards the time of the
stream that is furthest behind. A copied subtitle track whose first line comes late, or an empty one, kept old
versions at "0% | 131 fps | 0.0x" while the video encoded fine. The watchdog only treats a job as stuck when the
frame count stands still too.

---

## 5. Environment variables

| Variable | Default | |
|---|---|---|
| `PUID` / `PGID` | 1000 | User the app runs as. Must be able to read/write your media. |
| `TZ` | America/Chicago | Schedule and log times. |
| `UI_USER` / `UI_PASS` | (required) | Basic auth for the UI. |
| `LOG_LEVEL` | INFO | `DEBUG` for ffmpeg command lines. |

Volumes: `/config` (database + logs) and the media drives at `/data/media`, `/data/media2`, `/data/media3`.
The GPU: `/dev/dri` device + `group_add: ["993"]` (the host's `render` group, `getent group render`).

---

## 6. Troubleshooting

| Problem | Check |
|---|---|
| `qsv-test.sh` fails, "Failed to initialise VAAPI" / "Permission denied" | `ls -ln /dev/dri` on the host; the render device group must match `group_add` (993). Check `docker exec encody id` shows 993. |
| `vainfo` lists no `VAProfileAV1` | Host kernel too old for Arc (needs 6.2+), or `i915`/`xe` not loaded. `dmesg | grep -i -E "i915|xe"`. Jellyfin AV1 transcoding failing too points to the host. |
| Encode works but slow (< 50 fps at 1080p) | Run `intel_gpu_top`: if *Video* is idle, it is falling back. Check the `decode=` part of the `START` line: `cpu` means the source cannot be GPU-decoded (Xvid, 10-bit H.264) or *Decode on the GPU* is off; a `HW DECODE failed` line means GPU decode failed for that file. `qsv-test.sh` also tests GPU decode. |
| Animated titles get the movie/TV quality | Log after *Scan now*: `Jellyfin genre lookup failed ... HTTP 401` = wrong API key (test with the curl line under Integrations); `none of its N animated titles are under Encody's media folders` = Jellyfin uses other paths; `0 animated` = the genres are missing in Jellyfin. *Detect animation* must be on. |
| Download cleanup keeps a torrent | *Downloads* tab, *Why* column. "add a path mapping": Sonarr/Radarr use other paths than `/data/media*`. "could not reach Transmission": wrong URL, or Encody is not on Transmission's Docker network (behind a VPN container, use that container's name). |
| Files never get picked up | *Failed / skipped* tab shows the reason. Most common: hardlinked (still seeding), modified recently, below minimum size. |
| Everything "not smaller" | Quality number too low (= high quality), or efficient sources (HEVC ~2 Mbps). Raise the quality number by 2-4, or add `hevc` to *Also skip these source codecs*. |
| "only X free on the drive" | Free up space on that drive; the file is retried after the next scan. |
| Login loop behind Cloudflare Access | Basic auth and Access both work; make sure Traefik passes the `Authorization` header (it does by default). |
| UI says "Connection problem" | `docker logs encody`; `curl http://<container>:8080/health`. |

Manual QSV test without the script:
```sh
docker exec -it encody vainfo --display drm --device /dev/dri/renderD128
docker exec -it encody ffmpeg -hide_banner -init_hw_device vaapi=va:/dev/dri/renderD128 \
  -init_hw_device qsv=qs@va -filter_hw_device qs -f lavfi -i testsrc2=size=1920x1080:rate=24:duration=20 \
  -vf format=nv12,hwupload=extra_hw_frames=64 -c:v av1_qsv -global_quality 26 -preset slow -y /tmp/t.mkv
```

---

## 7. Development

```sh
pip install -r requirements.txt pytest httpx
python -m pytest -q tests          # pipeline tests need ffmpeg with libsvtav1; they skip otherwise
CONFIG_DIR=./config MEDIA_ROOT_GLOB="$PWD/testmedia*" UI_USER=a UI_PASS=b python -m reencoder
```

Layout: `reencoder/` – `media.py` (ffprobe + skip rules), `scanner.py`, `encoder.py` (ffmpeg command + progress),
`verify.py`, `replace.py` (safe swap, trash, crash cleanup), `schedule.py`, `worker.py` (the loop), `cleanup.py`
(Transmission download cleanup), `app.py` (API + auth), `static/` (the page).
