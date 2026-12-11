import os
import shutil
from typing import Optional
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
    return detail


@app.post("/api/analyze")
def api_analyze(req: AnalyzeRequest):
    _validate_url(req.url)
    try:
        return analyze_url(req.url, req.cookies)
    except Exception as e:
        raise HTTPException(status_code=400, detail=_friendly_error(e))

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
