import os
import re
import uuid
import shutil
import tempfile
import subprocess
from typing import Optional
import yt_dlp
import imageio_ffmpeg

FFMPEG_PATH = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()


def _parse_time_to_seconds(time_str: Optional[str]) -> Optional[float]:
    if not time_str or not str(time_str).strip():
        return None
    s = str(time_str).strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    parts = s.split(":")
    try:
        parts_f = [float(p) for p in parts]
    except ValueError:
        return None
    if len(parts_f) == 3:
        return parts_f[0] * 3600 + parts_f[1] * 60 + parts_f[2]
    if len(parts_f) == 2:
        return parts_f[0] * 60 + parts_f[1]
    if len(parts_f) == 1:
        return parts_f[0]
    return None


def _write_cookie_file(temp_dir: str, cookie_text: Optional[str]) -> Optional[str]:
    raw = (
        cookie_text
        or os.environ.get("INSTAGRAM_COOKIES", "")
        or os.environ.get("DEFAULT_COOKIES", "")
    )
    if not raw or not raw.strip():
        return None
    cookie_path = os.path.join(temp_dir, "cookies.txt")
    with open(cookie_path, "w", encoding="utf-8") as f:
        f.write(raw.strip() + "\n")
    return cookie_path


def _base_ydl_opts(cookie_path: Optional[str] = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "ffmpeg_location": FFMPEG_PATH,
        "geo_bypass": True,
        "nocheckcertificate": True,
        # FIX: never hang forever on a dead extractor / login wall.
        # A stuck request used to block the single uvicorn worker for minutes.
        "socket_timeout": 15,
        "retries": 2,
        "fragment_retries": 2,
        "extractor_retries": 2,
        "http_headers": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        },
    }
    if cookie_path and os.path.exists(cookie_path):
        opts["cookiefile"] = cookie_path
    return opts


def analyze_url(url: str, cookies: Optional[str] = None) -> dict:
    temp_dir = tempfile.mkdtemp(prefix="s2o_info_")
    try:
        cookie_path = _write_cookie_file(temp_dir, cookies)
        opts = _base_ydl_opts(cookie_path)
        opts["skip_download"] = True

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]

        formats = []
        seen_heights = set()
        for f in info.get("formats", []):
            h = f.get("height")
            if h and h >= 144 and h not in seen_heights:
                seen_heights.add(h)
                formats.append(h)
        formats.sort(reverse=True)

        return {
            "title": info.get("title") or "Untitled Media",
            "thumbnail": info.get("thumbnail") or "",
            "duration": info.get("duration") or 0,
            "uploader": info.get("uploader") or info.get("channel") or "Unknown",
            "platform": (info.get("extractor_key") or "Web").upper(),
            "resolutions": formats if formats else [1080, 720, 480, 360],
        }
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _process_with_ffmpeg(
    input_source: str,
    output_path: str,
    start_sec: Optional[float],
    end_sec: Optional[float],
    mode: str,
) -> str:
    cmd = [FFMPEG_PATH, "-y"]

    if start_sec is not None and start_sec > 0:
        cmd += ["-ss", f"{start_sec:.3f}"]

    cmd += ["-i", input_source]

    if end_sec is not None and end_sec > 0:
        if start_sec is not None and end_sec > start_sec:
            duration = end_sec - start_sec
            cmd += ["-t", f"{duration:.3f}"]
        elif start_sec is None:
            cmd += ["-t", f"{end_sec:.3f}"]

    if mode == "audio":
        cmd += ["-vn", "-acodec", "libmp3lame", "-b:a", "320k", output_path]
    elif mode == "gif":
        cmd += [
            "-vf",
            "fps=12,scale=480:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
            "-loop",
            "0",
            output_path,
        ]
    else:
        cmd += [
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            output_path,
        ]

    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg error: {proc.stderr[-300:]}")
    return output_path


def _remux_copy(input_source: str, output_path: str) -> str:
    """Fast stream-copy remux (mkv/webm -> mp4) without re-encoding.

    Takes seconds instead of the minutes a full libx264 re-encode needs
    on the small Render instance. Raises on failure so the caller can
    fall back to the full re-encode.
    """
    cmd = [
        FFMPEG_PATH, "-y", "-i", input_source,
        "-map", "0:v:0", "-map", "0:a:0?",
        "-c", "copy", "-movflags", "+faststart", output_path,
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg remux error: {proc.stderr[-300:]}")
    return output_path


def process_download(
    url: str,
    mode: str = "video",
    quality: int = 1080,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    cookie_text: Optional[str] = None,
) -> str:
    temp_dir = tempfile.mkdtemp(prefix="s2o_dl_")
    start_sec = _parse_time_to_seconds(start_time)
    end_sec = _parse_time_to_seconds(end_time)
    has_trim = (start_sec is not None and start_sec > 0) or (
        end_sec is not None and end_sec > 0
    )

    if start_sec is not None and end_sec is not None and end_sec <= start_sec:
        raise ValueError("Trim End time must be greater than Trim Start time.")

    cookie_path = _write_cookie_file(temp_dir, cookie_text)
    opts = _base_ydl_opts(cookie_path)
    uid = uuid.uuid4().hex[:8]
    opts["outtmpl"] = os.path.join(temp_dir, f"raw_{uid}.%(ext)s")

    if mode == "audio":
        opts["format"] = "bestaudio/best"
    else:
        # Force merged DASH video+audio (crucial for Instagram Reels audio)
        opts["format"] = (
            f"bv*[height<={quality}]+ba/"
            f"bestvideo[height<={quality}]+bestaudio/"
            f"b[height<={quality}]/best"
        )
        opts["merge_output_format"] = "mkv"

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if "entries" in info and info["entries"]:
            info = info["entries"][0]

    actual_file = None
    for fname in sorted(os.listdir(temp_dir)):
        if fname.startswith(f"raw_{uid}") and not re.search(r"\.f\d+\.", fname):
            actual_file = os.path.join(temp_dir, fname)
            break

    if not actual_file or not os.path.exists(actual_file):
        raise FileNotFoundError("Media download failed before post-processing.")

    safe_title = re.sub(r'[\\/*?:"<>|]', "", info.get("title") or "Save2Offline")[:60].strip()
    if not safe_title:
        safe_title = "Save2Offline_Media"

    ext = "mp3" if mode == "audio" else ("gif" if mode == "gif" else "mp4")
    suffix = "_trimmed" if has_trim else ""
    final_path = os.path.join(temp_dir, f"{safe_title}{suffix}.{ext}")

    # FIX: without a trim there is no reason to re-encode the whole video.
    # The old code always ran libx264 ultrafast on every download, which
    # took minutes on Render's small instance and often looked "hung".
    # Now: mp3/mp4 files are copied as-is, anything else is remuxed
    # with a stream copy (seconds). Full re-encode stays only for
    # trims, GIFs and audio conversion, where it is actually needed.
    if not has_trim and mode == "video":
        if actual_file.lower().endswith(".mp4"):
            shutil.copyfile(actual_file, final_path)
            return final_path
        try:
            return _remux_copy(actual_file, final_path)
        except RuntimeError:
            pass  # fall through to the full re-encode below
    if not has_trim and mode == "audio" and actual_file.lower().endswith(".mp3"):
        shutil.copyfile(actual_file, final_path)
        return final_path

    return _process_with_ffmpeg(actual_file, final_path, start_sec, end_sec, mode)
