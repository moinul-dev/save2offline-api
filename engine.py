import os
import re
import json
import uuid
import tempfile
import subprocess
from urllib.parse import quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from typing import Optional, Dict, Any, List
import yt_dlp
import imageio_ffmpeg

FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _get_relay_url() -> str:
    raw = os.getenv("YT_RELAY_URL", "").strip().rstrip("/")
    if raw and not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    return raw


def _write_temp_cookie(cookie_text: Optional[str]) -> Optional[str]:
    if not cookie_text or not cookie_text.strip():
        return None
    fd, path = tempfile.mkstemp(suffix=".txt", prefix="cookies_")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(cookie_text.strip() + "\n")
    return path


def _is_youtube(url: str) -> bool:
    u = url.lower()
    return "youtube.com" in u or "youtu.be" in u


def _extract_yt_id(url: str) -> Optional[str]:
    m = re.search(r'(?:v=|/shorts/|youtu\.be/|/embed/|/live/)([0-9A-Za-z_-]{11})', url)
    return m.group(1) if m else None


def _yt_relay_player(video_id: str) -> Dict[str, Any]:
    relay = _get_relay_url()
    if not relay:
        raise RuntimeError("Render Environment-এ YT_RELAY_URL সেট করা নেই।")
    req = Request(
        f"{relay}/player",
        data=json.dumps({"videoId": video_id}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": BROWSER_UA,
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=25) as resp:
            res = json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        raise RuntimeError(f"Relay HTTP {e.code}: YT_RELAY_URL সঠিক আছে কি না চেক করুন ({relay})")
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or "YouTube stream extraction failed")
    return res


def _download_relayed_stream(stream_url: str, ua: str, out_path: str) -> None:
    relay = _get_relay_url()
    proxied = f"{relay}/stream?url={quote(stream_url, safe='')}&ua={quote(ua, safe='')}"
    req = Request(proxied, headers={"User-Agent": BROWSER_UA})
    with urlopen(req, timeout=120) as resp, open(out_path, "wb") as f:
        while True:
            chunk = resp.read(131072)
            if not chunk:
                break
            f.write(chunk)


def _analyze_youtube(url: str) -> Dict[str, Any]:
    vid_id = _extract_yt_id(url)
    if not vid_id:
        raise RuntimeError("সঠিক YouTube ভিডিও লিংক দিন।")

    res = _yt_relay_player(vid_id)
    data = res["data"]
    details = data.get("videoDetails") or {}
    streaming = data.get("streamingData") or {}

    all_formats = (streaming.get("formats") or []) + (streaming.get("adaptiveFormats") or [])
    resolutions = sorted(
        {f.get("height") for f in all_formats if f.get("height") in [2160, 1440, 1080, 720, 480, 360]},
        reverse=True,
    ) or [1080, 720, 480, 360]

    thumbs = (details.get("thumbnail") or {}).get("thumbnails") or []
    thumb_url = thumbs[-1]["url"] if thumbs else f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"

    return {
        "status": "success",
        "title": details.get("title") or "YouTube Video",
        "uploader": details.get("author") or "YouTube",
        "platform": "YouTube",
        "duration": int(details.get("lengthSeconds") or 0),
        "thumbnail": thumb_url,
        "resolutions": resolutions,
        "is_carousel": False,
        "carousel": [],
        "direct_url": "",
    }


def _download_youtube(url: str, mode: str, quality: int, temp_dir: str, file_id: str) -> str:
    vid_id = _extract_yt_id(url)
    if not vid_id:
        raise RuntimeError("সঠিক YouTube ভিডিও লিংক দিন।")

    res = _yt_relay_player(vid_id)
    ua = res["ua"]
    streaming = res["data"].get("streamingData") or {}
    adaptive = [f for f in (streaming.get("adaptiveFormats") or []) if f.get("url")]
    muxed = [f for f in (streaming.get("formats") or []) if f.get("url")]

    audio_streams = [f for f in adaptive if str(f.get("mimeType", "")).startswith("audio/")]
    audio_streams.sort(key=lambda x: int(x.get("bitrate") or 0), reverse=True)

    if mode == "audio":
        if not audio_streams:
            raise RuntimeError("এই ভিডিওর কোনো অডিও স্ট্রিম পাওয়া যায়নি।")
        raw_audio = os.path.join(temp_dir, f"{file_id}_raw.m4a")
        mp3_out = os.path.join(temp_dir, f"{file_id}.mp3")
        _download_relayed_stream(audio_streams[0]["url"], ua, raw_audio)
        subprocess.run([FFMPEG_PATH, "-y", "-i", raw_audio, "-vn", "-ab", "320k", mp3_out], check=True)
        os.remove(raw_audio)
        return mp3_out

    video_streams = [f for f in adaptive if str(f.get("mimeType", "")).startswith("video/")]
    eligible = [v for v in video_streams if int(v.get("height") or 0) <= quality] or video_streams
    eligible.sort(
        key=lambda x: (
            int(x.get("height") or 0),
            1 if "video/mp4" in str(x.get("mimeType", "")) else 0,
            int(x.get("bitrate") or 0),
        ),
        reverse=True,
    )

    if eligible and audio_streams:
        raw_vid = os.path.join(temp_dir, f"{file_id}_v.mp4")
        raw_aud = os.path.join(temp_dir, f"{file_id}_a.m4a")
        merged_out = os.path.join(temp_dir, f"{file_id}.mp4")
        _download_relayed_stream(eligible[0]["url"], ua, raw_vid)
        _download_relayed_stream(audio_streams[0]["url"], ua, raw_aud)
        subprocess.run(
            [FFMPEG_PATH, "-y", "-i", raw_vid, "-i", raw_aud, "-c:v", "copy", "-c:a", "aac", merged_out],
            check=True,
        )
        os.remove(raw_vid)
        os.remove(raw_aud)
        return merged_out

    if muxed:
        muxed.sort(key=lambda x: int(x.get("height") or 0), reverse=True)
        out_mp4 = os.path.join(temp_dir, f"{file_id}.mp4")
        _download_relayed_stream(muxed[0]["url"], ua, out_mp4)
        return out_mp4

    raise RuntimeError("YouTube ভিডিও স্ট্রিম ডাউনলোড করা সম্ভব হয়নি।")


def analyze_url(url: str, cookie_text: Optional[str] = None) -> Dict[str, Any]:
    if _is_youtube(url):
        return _analyze_youtube(url)

    cookie_path = _write_temp_cookie(cookie_text)
    ydl_opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "ffmpeg_location": FFMPEG_PATH,
    }
    if cookie_path:
        ydl_opts["cookiefile"] = cookie_path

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
    temp_dir = tempfile.mkdtemp(prefix="s2o_")
    file_id = uuid.uuid4().hex[:10]

    if _is_youtube(url):
        input_path = _download_youtube(url, mode, quality, temp_dir, file_id)
    else:
        cookie_path = _write_temp_cookie(cookie_text)
        raw_template = os.path.join(temp_dir, f"{file_id}.%(ext)s")
        ydl_opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "ffmpeg_location": FFMPEG_PATH,
            "outtmpl": raw_template,
            "merge_output_format": "mp4",
        }
        if cookie_path:
            ydl_opts["cookiefile"] = cookie_path

        if mode == "audio":
            ydl_opts["format"] = "bestaudio/best"
            ydl_opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "320",
            }]
        else:
            ydl_opts["format"] = (
                f"bestvideo[height<={quality}]+bestaudio/"
                f"best[height<={quality}]/"
                f"bestvideo+bestaudio/best"
            )

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])
        finally:
            if cookie_path and os.path.exists(cookie_path):
                os.remove(cookie_path)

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
