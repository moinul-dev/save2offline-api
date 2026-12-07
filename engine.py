import os
import uuid
import tempfile
import subprocess
from typing import Optional, Dict, Any, List
import yt_dlp
import imageio_ffmpeg

FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()


def _write_temp_cookie(cookie_text: Optional[str]) -> Optional[str]:
    env_cookie = os.getenv("YOUTUBE_COOKIES") or os.getenv("DEFAULT_COOKIES") or ""
    raw_cookie = cookie_text.strip() if (cookie_text and cookie_text.strip()) else env_cookie.strip()
    if not raw_cookie:
        return None
    fd, path = tempfile.mkstemp(suffix=".txt", prefix="cookies_")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(raw_cookie + "\n")
    return path


def _build_opts(cookie_path: Optional[str], use_cookies: bool = True) -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "ffmpeg_location": FFMPEG_PATH,
        "extractor_args": {
            "youtube": {
                "player_client": ["mweb", "web"],
            },
            "youtubepot-bgutilhttp": {
                "base_url": ["http://127.0.0.1:4416"],
            },
        },
    }
    if use_cookies and cookie_path:
        opts["cookiefile"] = cookie_path
    return opts


def _run_ytdlp(url: str, extra: Dict[str, Any], cookie_path: Optional[str], download: bool = False):
    attempts = []
    # ১. কুকি + bgutil PO Token একসাথে চেষ্টা করবে
    if cookie_path:
        attempts.append(_build_opts(cookie_path, use_cookies=True))
    # ২. কুকি বাতিল হলে কুকি ছাড়া শুধু bgutil PO Token দিয়ে চেষ্টা করবে
    attempts.append(_build_opts(None, use_cookies=False))

    last_err = None
    for opts in attempts:
        run_opts = dict(opts)
        run_opts.update(extra)
        try:
            with yt_dlp.YoutubeDL(run_opts) as ydl:
                info = ydl.extract_info(url, download=download)
                if info:
                    return info
        except Exception as e:
            last_err = e
            continue
    raise last_err or RuntimeError("ভিডিও ফরম্যাট লোড করা সম্ভব হয়নি।")


def analyze_url(url: str, cookie_text: Optional[str] = None) -> Dict[str, Any]:
    cookie_path = _write_temp_cookie(cookie_text)
    try:
        info = _run_ytdlp(url, {}, cookie_path, download=False)

        entries = info.get("entries")
        carousel_items: List[Dict[str, Any]] = []
        if entries:
            for idx, entry in enumerate(entries):
                if not entry:
                    continue
                media_url = entry.get("url") or entry.get("webpage_url")
                thumb = entry.get("thumbnail") or ""
                ext = entry.get("ext", "mp4")
                carousel_items.append({
                    "index": idx + 1,
                    "title": entry.get("title") or f"Slide {idx + 1}",
                    "url": media_url,
                    "thumbnail": thumb,
                    "type": "image" if ext in ["jpg", "jpeg", "png", "webp"] else "video"
                })

        formats = info.get("formats") or []
        resolutions = sorted(
            {f.get("height") for f in formats if f.get("height") in [2160, 1440, 1080, 720, 480, 360]},
            reverse=True,
        ) or [1080, 720, 480, 360]

        return {
            "status": "success",
            "title": info.get("title") or "Social Media Content",
            "uploader": info.get("uploader") or info.get("extractor_key") or "Unknown",
            "platform": info.get("extractor_key") or "Web",
            "duration": info.get("duration") or 0,
            "thumbnail": info.get("thumbnail") or (carousel_items[0]["thumbnail"] if carousel_items else ""),
            "resolutions": resolutions,
            "is_carousel": len(carousel_items) > 1,
            "carousel": carousel_items,
            "direct_url": info.get("url") if not formats else ""
        }
    finally:
        if cookie_path and os.path.exists(cookie_path):
            os.remove(cookie_path)


def process_download(
    url: str,
    mode: str = "video",
    quality: int = 1080,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    cookie_text: Optional[str] = None
) -> str:
    cookie_path = _write_temp_cookie(cookie_text)
    temp_dir = tempfile.mkdtemp(prefix="s2o_")
    file_id = uuid.uuid4().hex[:10]
    raw_template = os.path.join(temp_dir, f"{file_id}.%(ext)s")

    extra: Dict[str, Any] = {
        "outtmpl": raw_template,
        "merge_output_format": "mp4",
    }

    if mode == "audio":
        extra["format"] = "bestaudio/best"
        extra["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "320",
        }]
    else:
        extra["format"] = (
            f"bestvideo[height<={quality}]+bestaudio/"
            f"best[height<={quality}]/"
            f"bestvideo+bestaudio/best"
        )

    try:
        _run_ytdlp(url, extra, cookie_path, download=True)

        downloaded_files = os.listdir(temp_dir)
        if not downloaded_files:
            raise RuntimeError("মিডিয়া ফাইলটি ডাউনলোড করা সম্ভব হয়নি।")

        input_path = os.path.join(temp_dir, downloaded_files[0])

        if mode == "gif":
            gif_path = os.path.join(temp_dir, f"{file_id}.gif")
            cmd = [FFMPEG_PATH, "-y"]
            if start_time:
                cmd += ["-ss", start_time]
            if end_time:
                cmd += ["-to", end_time]
            cmd += [
                "-i", input_path,
                "-vf", "fps=15,scale=480:-1:flags=lanczos",
                gif_path
            ]
            subprocess.run(cmd, check=True)
            os.remove(input_path)
            return gif_path

        if start_time or end_time:
            trimmed_path = os.path.join(temp_dir, f"{file_id}_trimmed.mp4")
            cmd = [FFMPEG_PATH, "-y"]
            if start_time:
                cmd += ["-ss", start_time]
            if end_time:
                cmd += ["-to", end_time]
            cmd += [
                "-i", input_path,
                "-c:v", "libx264", "-preset", "ultrafast",
                "-c:a", "aac", "-b:a", "192k",
                trimmed_path
            ]
            subprocess.run(cmd, check=True)
            os.remove(input_path)
            return trimmed_path

        return input_path
    finally:
        if cookie_path and os.path.exists(cookie_path):
            os.remove(cookie_path)
