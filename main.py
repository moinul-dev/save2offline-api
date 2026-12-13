import os
import queue
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
from typing import Dict, Optional
from urllib.parse import urlparse
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from engine import analyze_url, process_download

app = FastAPI(title="Save2Offline Universal Media Engine")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class AnalyzeRequest(BaseModel):
    url: str
    cookies: Optional[str] = None

class DownloadRequest(BaseModel):
    url: str
    mode: str = "video"
    quality: int = 1080
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    cookies: Optional[str] = None

def _validate_url(url: str):
    """Reject non-URLs instantly instead of letting yt-dlp burn
    ~9 seconds on them before failing (e.g. the old 'hello' input)."""
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        raise HTTPException(status_code=400, detail="Please enter a valid video link.")
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Please enter a valid video link.")

def cleanup_file(file_path: str):
    parent_dir = os.path.dirname(file_path)
    if os.path.exists(parent_dir):
        shutil.rmtree(parent_dir, ignore_errors=True)

@app.api_route("/", methods=["GET", "HEAD"])
def health_check():
    return {"status": "online", "engine": "Save2Offline Universal API v2.0"}


# ---------------------------------------------------------------------------
# PO-token provider (bgutil) for YouTube
#
# YouTube bot-checks Render's datacenter IP for Shorts. A PO token minted
# by the local bgutil server (127.0.0.1:4416) may make the mweb client
# look legitimate enough to pass. The Docker CMD starts the server, but
# if it ever dies (or the service runs without the Dockerfile CMD), this
# watchdog relaunches it. Failure is non-fatal: YouTube downloads simply
# degrade to the previous behaviour (friendly cookie-guidance error).
# ---------------------------------------------------------------------------
_BGUTIL_MAIN = "/opt/bgutil/server/build/main.js"


def _pot_ping(timeout=1.5):
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:4416/ping", timeout=timeout
        ) as r:
            return r.status == 200
    except Exception:
        return False


def _ensure_pot_server():
    # Give a CMD-launched server a chance to come up first.
    for _ in range(8):
        if _pot_ping():
            return
        time.sleep(2)
    node = shutil.which("node")
    if not node or not os.path.exists(_BGUTIL_MAIN):
        return
    while True:
        try:
            env = dict(os.environ, NODE_OPTIONS="--max-old-space-size=128")
            proc = subprocess.Popen(
                [node, _BGUTIL_MAIN, "--port", "4416"], env=env
            )
            proc.wait()
        except Exception:
            pass
        time.sleep(10)
        if _pot_ping():
            return


threading.Thread(target=_ensure_pot_server, daemon=True).start()


@app.get("/api/pot-status")
def pot_status():
    """Diagnostic: is the PO-token stack actually alive on this host?"""
    import importlib.metadata as _md
    info = {"pot_server_up": _pot_ping(), "bgutil_main_exists": os.path.exists(_BGUTIL_MAIN)}
    node = shutil.which("node")
    info["node"] = node
    if node:
        try:
            info["node_version"] = subprocess.run(
                [node, "--version"], capture_output=True, text=True, timeout=5
            ).stdout.strip()
        except Exception:
            info["node_version"] = None
    info["ffmpeg"] = shutil.which("ffmpeg")
    info["ffprobe"] = shutil.which("ffprobe")
    try:
        info["bgutil_plugin_version"] = _md.version("bgutil-ytdlp-pot-provider")
    except Exception:
        info["bgutil_plugin_version"] = None
    try:
        info["yt_dlp_version"] = _md.version("yt-dlp")
    except Exception:
        info["yt_dlp_version"] = None
    return info

def _friendly_error(e: Exception) -> str:
    """Turn raw yt-dlp errors into something a user can act on."""
    detail = str(e)
    if "No video formats found" in detail:
        return ("This post has no downloadable video. Photo posts sometimes "
                "need login — try pasting cookies in the app, or try a video post.")
    if "Video not available" in detail or "10231" in detail:
        return ("This TikTok video is not available right now — it may have "
                "been deleted, made private, or blocked in this region. "
                "If it still plays on TikTok, try again later.")
    if "Sign in to confirm" in detail or "not a bot" in detail:
        return ("YouTube is asking to sign in for this video, so it cannot "
                "be downloaded without login. Paste your YouTube cookies in "
                "the app's cookie box and try again, or try a different video.")
    if "facebook.com/login" in detail or "login_required" in detail.lower():
        return ("Facebook is asking to log in for this post, so it cannot "
                "be downloaded without login. Paste your Facebook cookies "
                "in the app's cookie box and try again, or try a different post.")
    if detail.startswith("ERROR:") or "Unsupported URL" in detail:
        # Never surface raw yt-dlp text (URLs, github links) to the user.
        return ("This link could not be downloaded. It may be private, "
                "deleted, or need login — try pasting cookies in the app, "
                "or try a different link.")
    return detail


@app.post("/api/analyze")
def api_analyze(req: AnalyzeRequest):
    _validate_url(req.url)
    try:
        return analyze_url(req.url, req.cookies)
    except Exception as e:
        raise HTTPException(status_code=400, detail=_friendly_error(e))


# ---------------------------------------------------------------------------
# Background downloads (v2.9)
#
# Render's free tier kills connections after ~270s, so long/slow downloads
# (Facebook long videos, slow Instagram fetches) can never finish on the
# synchronous /api/download endpoint. Background jobs run the same
# process_download in a worker thread, one job at a time (a second
# simultaneous ffmpeg re-encode could OOM the 512MB instance), and the
# frontend polls for completion. Job files are swept after 1 hour.
# ---------------------------------------------------------------------------
_JOBS: Dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()
_JOB_QUEUE: "queue.Queue[str]" = queue.Queue()
_JOB_TTL_SECONDS = 3600


def _sweep_jobs():
    now = time.time()
    with _JOBS_LOCK:
        stale = [
            jid for jid, j in _JOBS.items()
            if now - j["created_at"] > _JOB_TTL_SECONDS and j["status"] in ("done", "failed")
        ]
    for jid in stale:
        with _JOBS_LOCK:
            job = _JOBS.pop(jid, None)
        if job and job.get("file_path"):
            cleanup_file(job["file_path"])


def _job_worker():
    while True:
        job_id = _JOB_QUEUE.get()
        try:
            with _JOBS_LOCK:
                job = _JOBS.get(job_id)
            if job is None:
                continue
            with _JOBS_LOCK:
                job["status"] = "processing"
                job["progress"] = 5

            def _cb(pct):
                with _JOBS_LOCK:
                    job["progress"] = max(0, min(95, int(pct)))

            file_path = process_download(
                url=job["url"],
                mode=job["mode"],
                quality=job["quality"],
                start_time=job["start_time"],
                end_time=job["end_time"],
                cookie_text=job["cookies"],
                progress_cb=_cb,
            )
            with _JOBS_LOCK:
                job["status"] = "done"
                job["progress"] = 100
                job["file_path"] = file_path
                job["filename"] = os.path.basename(file_path)
        except Exception as e:
            with _JOBS_LOCK:
                job = _JOBS.get(job_id)
                if job is not None:
                    job["status"] = "failed"
                    job["error"] = _friendly_error(e)
        finally:
            _JOB_QUEUE.task_done()


threading.Thread(target=_job_worker, daemon=True).start()


class JobRequest(BaseModel):
    url: str
    mode: str = "video"
    quality: int = 1080
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    cookies: Optional[str] = None


@app.post("/api/jobs")
def api_create_job(req: JobRequest):
    _validate_url(req.url)
    if req.mode not in ("video", "audio", "gif", "photo"):
        raise HTTPException(status_code=400, detail="Unsupported download mode.")
    _sweep_jobs()
    job_id = uuid.uuid4().hex[:12]
    job = {
        "job_id": job_id, "status": "queued", "progress": 0, "error": None,
        "file_path": None, "filename": None, "created_at": time.time(),
        "url": req.url, "mode": req.mode, "quality": req.quality,
        "start_time": req.start_time, "end_time": req.end_time,
        "cookies": req.cookies,
    }
    with _JOBS_LOCK:
        _JOBS[job_id] = job
    _JOB_QUEUE.put(job_id)
    return {"job_id": job_id, "status": "queued"}


def _public_job(job: dict) -> dict:
    return {
        "job_id": job["job_id"], "status": job["status"],
        "progress": job["progress"], "error": job["error"],
        "filename": job["filename"],
    }


@app.get("/api/jobs/{job_id}")
def api_job_status(job_id: str):
    _sweep_jobs()
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Download job not found (it may have expired).")
    return _public_job(job)


@app.get("/api/jobs/{job_id}/download")
def api_job_download(job_id: str):
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Download job not found (it may have expired).")
    if job["status"] != "done" or not job.get("file_path") or not os.path.exists(job["file_path"]):
        raise HTTPException(status_code=409, detail="Download is not ready yet.")
    return FileResponse(
        path=job["file_path"],
        filename=job["filename"],
        media_type="application/octet-stream",
    )

@app.post("/api/download")
def api_download(req: DownloadRequest, background_tasks: BackgroundTasks):
    _validate_url(req.url)
    if req.mode not in ("video", "audio", "gif", "photo"):
        raise HTTPException(status_code=400, detail="Unsupported download mode.")
    try:
        file_path = process_download(
            url=req.url,
            mode=req.mode,
            quality=req.quality,
            start_time=req.start_time,
            end_time=req.end_time,
            cookie_text=req.cookies
        )
        filename = os.path.basename(file_path)
        background_tasks.add_task(cleanup_file, file_path)
        return FileResponse(
            path=file_path,
            filename=filename,
            media_type="application/octet-stream"
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=_friendly_error(e))
