import os
import shutil
from typing import Optional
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
    mode: str = "video"       # video | audio | gif
    quality: int = 1080
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    cookies: Optional[str] = None

def cleanup_file(file_path: str):
    parent_dir = os.path.dirname(file_path)
    if os.path.exists(parent_dir):
        shutil.rmtree(parent_dir, ignore_errors=True)

@app.api_route("/", methods=["GET", "HEAD"])
def health_check():
    return {"status": "online", "engine": "Save2Offline Universal API v2.0"}

@app.post("/api/analyze")
def api_analyze(req: AnalyzeRequest):
    try:
        return analyze_url(req.url, req.cookies)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/download")
def api_download(req: DownloadRequest, background_tasks: BackgroundTasks):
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
        raise HTTPException(status_code=400, detail=str(e))
