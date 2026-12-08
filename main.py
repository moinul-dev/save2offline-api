import os
import uuid
import shutil
import tempfile
import subprocess
from typing import Optional
from fastapi import FastAPI, HTTPException, BackgroundTasks, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from engine import analyze_url, process_download, _parse_time_to_seconds, _process_with_ffmpeg, FFMPEG_PATH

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
    return {"status": "online", "engine": "Save2Offline Universal API v2.2"}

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

@app.post("/api/process-upload")
async def api_process_upload(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    audio_file: Optional[UploadFile] = File(None),
    mode: str = Form("video"),
    start_time: Optional[str] = Form(None),
    end_time: Optional[str] = Form(None),
):
    temp_dir = tempfile.mkdtemp(prefix="s2o_up_")
    try:
        start_sec = _parse_time_to_seconds(start_time)
        end_sec = _parse_time_to_seconds(end_time)
        if start_sec is not None and end_sec is not None and end_sec <= start_sec:
            raise ValueError("Trim End time must be greater than Trim Start time.")

        uid = uuid.uuid4().hex[:8]
        input_path = os.path.join(temp_dir, f"in_{uid}.mp4")
        with open(input_path, "wb") as f:
            while chunk := await file.read(1024 * 512):
                f.write(chunk)

        ext = "mp3" if mode == "audio" else ("gif" if mode == "gif" else "mp4")
        has_trim = (start_sec is not None and start_sec > 0) or (end_sec is not None and end_sec > 0)
        suffix = "_trimmed" if has_trim else ""
        output_path = os.path.join(temp_dir, f"Save2Offline_YT{suffix}.{ext}")

        # If separate audio stream was uploaded (for silent 720p/1080p Shorts), merge video + audio
        if audio_file is not None and mode == "video":
            audio_path = os.path.join(temp_dir, f"aud_{uid}.m4a")
            with open(audio_path, "wb") as f:
                while chunk := await audio_file.read(1024 * 512):
                    f.write(chunk)

            trim_args = []
            if start_sec is not None and start_sec > 0:
                trim_args += ["-ss", f"{start_sec:.3f}"]
            if end_sec is not None and end_sec > 0:
                if start_sec is not None and end_sec > start_sec:
                    trim_args += ["-t", f"{(end_sec - start_sec):.3f}"]
                elif start_sec is None:
                    trim_args += ["-t", f"{end_sec:.3f}"]

            cmd = (
                [FFMPEG_PATH, "-y"]
                + trim_args
                + ["-i", input_path]
                + trim_args
                + [
                    "-i", audio_path,
                    "-map", "0:v:0",
                    "-map", "1:a:0",
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-crf", "23",
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-ar", "44100",
                    "-movflags", "+faststart",
                    output_path,
                ]
            )
            subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            final_path = output_path
        else:
            final_path = _process_with_ffmpeg(input_path, output_path, start_sec, end_sec, mode)

        background_tasks.add_task(cleanup_file, final_path)
        return FileResponse(
            path=final_path,
            filename=os.path.basename(final_path),
            media_type="application/octet-stream"
        )
    except Exception as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(e))
