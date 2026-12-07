import os
import uuid
import tempfile
import subprocess
from typing import Optional, Dict, Any, List
import yt_dlp
import imageio_ffmpeg

FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()


def _write_temp_cookie(cookie_text: Optional[str]) -> Optional[str]:
    """ইউজার কুকি দিলে সেটি নেবে, নাহলে Render-এর YOUTUBE_COOKIES বা DEFAULT_COOKIES ব্যবহার করবে"""
    env_cookie = os.getenv("YOUTUBE_COOKIES") or os.getenv("DEFAULT_COOKIES") or ""
    raw_cookie = cookie_text.strip() if (cookie_text and cookie_text.strip()) else env_cookie.strip()
    if not raw_cookie:
        return None
    fd, path = tempfile.mkstemp(suffix=".txt", prefix="cookies_")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(raw_cookie + "\n")
    return path


def _base_ydl_opts(cookie_path: Optional[str]) -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "ignore_no_formats_error": True,
        "ffmpeg_location": FFMPEG_PATH,
        "extractor_args": {
            "youtube": {
                "player_client": ["tv_embedded", "mweb", "android"]
            }
        },
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 13; Pixel 7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Mobile Safari/537.36"
            )
        },
    }
    if cookie_path:
        opts["cookiefile"] = cookie_path
    return opts


def analyze_url(url: str, cookie_text: Optional[str] = None) -> Dict[str, Any]:
    """যেকোনো পাবলিক/প্রাইভেট লিংক বিশ্লেষণ করে ভিডিও, অডিও ও ফটো ক্যারোসেল বের করে"""
    cookie_path = _write_temp_cookie(cookie_text)
    ydl_opts = _base_ydl_opts(cookie_path)
    ydl_opts["extract_flat"] = False

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)

        if not info:
            raise RuntimeError("লিংক থেকে কোনো মিডিয়া তথ্য পাওয়া যায়নি।")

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
        resolutions = set()
        for f in formats:
            height = f.get("height")
            if height and height in [2160, 1440, 1080, 720, 480, 360]:
                resolutions.add(height)

        sorted_res = sorted(list(resolutions), reverse=True)
        if not sorted_res:
            sorted_res = [1080, 720, 480, 360]

        return {
            "status": "success",
            "title": info.get("title") or "Social Media Content",
            "uploader": info.get("uploader") or info.get("extractor_key") or "Unknown",
            "platform": info.get("extractor_key") or "Web",
            "duration": info.get("duration") or 0,
            "thumbnail": info.get("thumbnail") or (carousel_items[0]["thumbnail"] if carousel_items else ""),
            "resolutions": sorted_res,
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
    """ভিডিও (অডিওসহ মার্জ করা), MP3, GIF অথবা ট্রিম করা ক্লিপ জেনারেট করে ফাইলের পাথ দেয়"""
    cookie_path = _write_temp_cookie(cookie_text)
    temp_dir = tempfile.mkdtemp(prefix="s2o_")
    file_id = uuid.uuid4().hex[:10]
    raw_template = os.path.join(temp_dir, f"{file_id}.%(ext)s")

    ydl_opts = _base_ydl_opts(cookie_path)
    ydl_opts["ignore_no_formats_error"] = False
    ydl_opts["outtmpl"] = raw_template
    ydl_opts["merge_output_format"] = "mp4"

    if mode == "audio":
        ydl_opts["format"] = "ba/b"
        ydl_opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "320",
        }]
    else:
        ydl_opts["format"] = (
            f"bv*[height<={quality}]+ba/"
            f"b[height<={quality}]/"
            f"bv*+ba/b"
        )

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])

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
