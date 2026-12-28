"""FastAPI app: JSON API + one static page. Every route except /health needs basic auth."""
import base64
import datetime as dt
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from . import audio, config, encoder, log as logmod, media, paths, replace, schedule
from .db import DB
from .settings import DEFAULTS, SECRET_KEYS, validate
from .worker import Worker

log = logging.getLogger("reencoder")
STATIC = os.path.join(os.path.dirname(__file__), "static")


def create_app(db=None, start_worker=True):
    logmod.setup()
    if not (config.UI_USER and config.UI_PASS):
        raise SystemExit("UI_USER and UI_PASS must be set. Refusing to start without authentication.")
    if config.UI_PASS == "change-me":
        log.warning("UI_PASS is still 'change-me'. Please set a real password.")
    if db is None:
        os.makedirs(config.CONFIG_DIR, exist_ok=True)
        db = DB(config.DB_PATH)
    worker = Worker(db)

    @asynccontextmanager
    async def lifespan(app):
        roots = config.media_roots()
        log.info(f"Encody starting. Media roots: {', '.join(roots) or 'none found'}")
        if start_worker:
            worker.start()
        yield
        worker.shutdown()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db, app.state.worker = db, worker

    @app.middleware("http")
    async def auth(request: Request, call_next):
        if request.url.path == "/health":
            return await call_next(request)
        header = request.headers.get("authorization", "")
        ok = False
        if header.lower().startswith("basic "):
            try:
                user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(user.encode(), config.UI_USER.encode()) & \
                    secrets.compare_digest(pw.encode(), config.UI_PASS.encode())
            except (ValueError, UnicodeDecodeError):
                ok = False
        if not ok:
            return Response("Authentication required", status_code=401,
                            headers={"WWW-Authenticate": 'Basic realm="encody"'})
        return await call_next(request)

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/")
    def index():
        return FileResponse(os.path.join(STATIC, "index.html"))

    @app.get("/static/{name}")
    def static(name: str):
        if name not in ("app.js", "style.css"):
            raise HTTPException(404)
        return FileResponse(os.path.join(STATIC, name))

    def public_settings():
        s = db.settings()
        for k in SECRET_KEYS:
            s[k] = "********" if s[k] else ""
        return s

    @app.get("/api/state")
    def state():
        s = db.settings()
        now = dt.datetime.now()
        win = schedule.current_window(now, s)
        nxt = schedule.next_window(now, s)
        with worker.lock:
            jobs = [j.info() for j in worker.jobs.values()]
        return {
            "settings": public_settings(),
            "counts": db.counts(),
            "queue": worker.queue_eta(s, now),
            "jobs": jobs,
            "total_saved": db.total_saved(),
            "scanning": worker.scanning,
            "manual": worker.manual,
            "jellyfin_busy": worker.jf_busy,
            "throttled": worker.throttled(s),
            "system": worker.sysmon.latest,
            "cleanup": worker.cleaner.status(s),
            "window": {"open": bool(win), "end": win[1].isoformat() if win else None,
                       "next": nxt[0].isoformat() if nxt else None,
                       "stopped": bool(win) and worker.stopped_window == win[0]},
            "now": now.isoformat(timespec="seconds"),
        }

    @app.put("/api/settings")
    async def put_settings(request: Request):
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(400, "expected an object")
        clean = {}
        try:
            for k, v in body.items():
                if k in SECRET_KEYS and v == "********":
                    continue  # unchanged masked secret
                v = validate(k, v)
                if k in ("folders", "excludes"):
                    v = sorted({paths.safe_path(p) for p in v})
                clean[k] = v
        except (ValueError, paths.PathError) as e:
            raise HTTPException(400, str(e))
        current = db.settings()
        clean = {k: v for k, v in clean.items() if current[k] != v}
        db.set_settings(clean)
        if clean:
            log.info(f"Settings changed: {', '.join(sorted(clean))}")
        worker.request_scan()
        return public_settings()

    @app.get("/api/defaults")
    def defaults():
        return DEFAULTS

    @app.get("/api/browse")
    def browse(path: str = ""):
        roots = config.media_roots()
        if not path:
            return {"path": "", "parent": None, "dirs": [{"name": r, "path": r} for r in roots]}
        try:
            real = paths.safe_path(path, roots)
        except paths.PathError as e:
            raise HTTPException(400, str(e))
        try:
            names = sorted(n for n in os.listdir(real)
                           if not n.startswith(".") and os.path.isdir(os.path.join(real, n)))
        except OSError as e:
            raise HTTPException(400, str(e))
        parent = None if real in roots else os.path.dirname(real)
        return {"path": real, "parent": parent if parent is not None else "",
                "dirs": [{"name": n, "path": os.path.join(real, n)} for n in names]}

    @app.get("/api/files")
    def files(status: str = "todo", limit: int = 300):
        s = db.settings()
        if status == "todo":
            rows = db.queue(s["sort"], limit=limit)
        else:
            rows = db.q("SELECT * FROM files WHERE status = ? ORDER BY size DESC LIMIT ?", (status, limit))
            for r in rows:
                probe = r.pop("probe", None)
                if status == "review" and probe:
                    probe = json.loads(probe)
                    r["tracks"] = [audio.track_label(t) for t in probe.get("tracks") or []]
                    r["can_strip"] = audio.can_strip(probe)
        out = []
        for r in rows:
            p = r.pop("probe", None) or {}
            out.append(dict(r, display=paths.display(r["path"]), codec=p.get("codec", ""),
                            duration=p.get("duration", 0), tier=encoder.tier(r["path"]),
                            quality=encoder.quality_for(r["path"], s)))
        return out

    @app.get("/api/history")
    def history(limit: int = 200):
        return [dict(h, display=paths.display(h["path"])) for h in db.history(limit)]

    @app.post("/api/retry")
    async def retry(request: Request):
        body = await request.json() if await request.body() else {}
        path = body.get("path")
        if path:
            n = db.x("UPDATE files SET status='todo', failures=0, reason='', "
                     "probe=CASE status WHEN 'no_savings' THEN json_remove(probe, '$.video_final') ELSE probe END "
                     "WHERE path=? AND status IN ('failed','no_savings')", (paths.safe_path(path),))
        else:
            n = db.x("UPDATE files SET status='todo', failures=0, reason='' WHERE status='failed'")
        log.info(f"Retry: {n} file(s) back in the queue")
        return {"reset": n}

    @app.post("/api/review")
    async def review(request: Request):
        """Decide on files in "Needs review": keep (as it is) | strip (English audio only) | delete."""
        body = await request.json()
        action, wanted = body.get("action"), body.get("paths")
        if action not in ("keep", "strip", "delete") or not isinstance(wanted, list):
            raise HTTPException(400, "expected {action: keep|strip|delete, paths: [...]}")
        s = db.settings()
        if worker.scanning:
            raise HTTPException(409, "A scan is running, try again when it is done")
        if action == "delete" and s["dry_run"]:
            raise HTTPException(409, "Dry run is on: turn it off in Settings to delete files")
        done, errors = 0, []
        for path in wanted:
            path = paths.safe_path(str(path))
            row, name = db.file(path), paths.display(path)
            if not row or row["status"] != "review" or not row["probe"]:
                errors.append(f"{name}: not waiting for review")
                continue
            try:
                st = os.stat(path)
                if (st.st_size, st.st_mtime) != (row["size"], row["mtime"]):
                    errors.append(f"{name}: changed since the last scan, scan again")
                    continue
                if action == "delete":
                    note = replace.delete(path, s)
                    db.delete_files([path])
                    now = time.time()
                    db.add_history(path=path, started=now, finished=now, orig_size=row["size"], new_size=0,
                                   saved=0, media_sec=0, result="deleted", message=f"{row['reason']}; {note}")
                    log.info(f"REVIEW {name}: {note} ({row['reason']})")
                else:
                    if action == "strip" and not audio.can_strip(row["probe"]):
                        errors.append(f"{name}: has no English track to keep")
                        continue
                    row["probe"]["lang_choice"] = action
                    db.set_probe(path, row["probe"])
                    db.set_status(path, *media.classify(path, row["probe"], s, row["size"]))
                    log.info(f"REVIEW {name}: " + ("keep all audio" if action == "keep" else "keep English audio only"))
                done += 1
            except OSError as e:
                errors.append(f"{name}: {e}")
        worker.idle_logged = False
        return {"done": done, "errors": errors}

    @app.post("/api/scan")
    def scan():
        worker.request_scan()
        return {"ok": True}

    @app.post("/api/run")
    def run():
        worker.run_now()
        return {"ok": True}

    @app.post("/api/stop")
    def stop():
        worker.stop()
        return {"ok": True}

    @app.get("/api/cleanup")
    def cleanup_report():
        r = worker.cleaner.report or {}
        return {"status": worker.cleaner.status(db.settings()), "dry_run": r.get("dry_run"),
                "rows": r.get("rows", [])}

    @app.post("/api/cleanup")
    def cleanup_now():
        if not db.settings()["transmission_url"]:
            raise HTTPException(400, "Set the Transmission URL first (Settings > Download cleanup)")
        worker.cleaner.requested = True
        return {"ok": True}

    @app.get("/api/logs")
    def logs():
        return {"lines": list(logmod.recent)}

    @app.exception_handler(paths.PathError)
    async def path_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    return app
