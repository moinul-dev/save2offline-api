import os
import re
import json
import uuid
import tempfile
import subprocess
from urllib.request import Request, urlopen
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


def _extract_yt_id(url: str) -> Optional[str]:
    m = re.search(r'(?:v=|/shorts/|youtu\.be/|/embed/|/live/)([0-9A-Za-z_-]{11})', url)
    return m.group(1) if m else None


def _analyze_via_relays(vid_id: str) -> Optional[Dict[str, Any]]:
    piped_nodes = [
        "https://pipedapi.kavin.rocks",
        "https://pipedapi.tokhmi.xyz",
        "https://pipedapi.moomoo.me",
        "https://api-piped.mha.fi",
    ]
    for node in piped_nodes:
        try:
            req = Request(f"{node}/streams/{vid_id}", headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("title"):
                return {
                    "status": "success",
                    "title": data.get("title"),
                    "uploader": data.get("uploader") or "YouTube",
                    "platform": "YouTube",
                    "duration": int(data.get("duration") or 0),
                    "thumbnail": data.get("thumbnailUrl") or f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg",
                    "resolutions": [1080, 720, 480, 360],
                    "is_carousel": False,
                    "carousel": [],
                    "direct_url": "",
                }
        except Exception:
            continue

    inv_nodes = [
        "https://inv.nadeko.net",
        "https://invidious.nerdvpn.de",
        "https://invidious.privacyredirect.com",
        "https://yt.artemislena.eu",
    ]
    for node in inv_nodes:
        try:
            req = Request(f"{node}/api/v1/videos/{vid_id}", headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("title"):
                return {
                    "status": "success",
                    "title": data.get("title"),
                    "uploader": data.get("author") or "YouTube",
                    "platform": "YouTube",
                    "duration": int(data.get("lengthSeconds") or 0),
                    "thumbnail": f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg",
                    "resolutions": [1080, 720, 480, 360],
                    "is_carousel": False,
                    "carousel": [],
                    "direct_url": "",
                }
        except Exception:
            continue

    try:
        oembed_url = f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid_id}&format=json"
        with urlopen(Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"}), timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("title"):
            return {
                "status": "success",
                "title": data.get("title"),
                "uploader": data.get("author_name") or "YouTube",
                "platform": "YouTube",
                "duration": 0,
                "thumbnail": data.get("thumbnail_url") or f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg",
                "resolutions": [1080, 720, 480, 360],
                "is_carousel": False,
                "carousel": [],
                "direct_url": "",
            }
    except Exception:
        pass
    return None


def _download_via_relays(url: str, vid_id: Optional[str], mode: str, quality: int, out_dir: str, file_id: str) -> Optional[str]:
    is_audio = mode == "audio"

    # 1. Try Cobalt API nodes (supports 1080p & MP3)
    cobalt_nodes = [
        "https://cobalt-api.kwiatekmiki.com/",
        "https://api.cobalt.tools/",
        "https://cobalt.canine.tools/",
        "https://co.wuk.sh/",
    ]
    payload = json.dumps({
        "url": url,
        "videoQuality": str(quality if quality in [1080, 720, 480, 360] else 1080),
        "audioFormat": "mp3",
        "downloadMode": "audio" if is_audio else "auto",
        "filenameStyle": "basic",
        "youtubeVideoCodec": "h264",
    }).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    for node in cobalt_nodes:
        try:
            req = Request(node, data=payload, headers=headers, method="POST")
            with urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            stream_url = data.get("url") or (data.get("picker")[0].get("url") if data.get("picker") else None)
            if stream_url and stream_url.startswith("http"):
                ext = ".mp3" if is_audio else ".mp4"
                out_file = os.path.join(out_dir, f"{file_id}_cob{ext}")
                with urlopen(Request(stream_url, headers={"User-Agent": "Mozilla/5.0"}), timeout=60) as dl, open(out_file, "wb") as f:
                    while True:
                        chunk = dl.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                if os.path.exists(out_file) and os.path.getsize(out_file) > 2048:
                    return out_file
        except Exception:
            continue

    # 2. Try Piped API nodes
    if vid_id:
        piped_nodes = [
            "https://pipedapi.kavin.rocks",
            "https://pipedapi.tokhmi.xyz",
            "https://pipedapi.moomoo.me",
            "https://api-piped.mha.fi",
        ]
        for node in piped_nodes:
            try:
                req = Request(f"{node}/streams/{vid_id}", headers={"User-Agent": "Mozilla/5.0"})
                with urlopen(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                stream_url, ext = None, ".mp4"
                if is_audio:
                    astreams = data.get("audioStreams") or []
                    if astreams:
                        astreams.sort(key=lambda x: int(x.get("bitrate") or 0), reverse=True)
                        stream_url, ext = astreams[0].get("url"), ".m4a"
                else:
                    vstreams = [v for v in (data.get("videoStreams") or []) if not v.get("videoOnly")]
                    if vstreams:
                        vstreams.sort(key=lambda x: abs(int(re.sub(r'\D', '', str(x.get("quality", "720"))) or 720) - quality))
                        stream_url = vstreams[0].get("url")
                if stream_url and stream_url.startswith("http"):
                    out_file = os.path.join(out_dir, f"{file_id}_pip{ext}")
                    with urlopen(Request(stream_url, headers={"User-Agent": "Mozilla/5.0"}), timeout=60) as dl, open(out_file, "wb") as f:
                        while True:
                            chunk = dl.read(65536)
                            if not chunk:
                                break
                            f.write(chunk)
                    if os.path.exists(out_file) and os.path.getsize(out_file) > 2048:
                        return out_file
            except Exception:
                continue

    return None


def _extract_ytdlp(url: str, base_extra: Dict[str, Any], cookie_path: Optional[str], download: bool = False):
    is_yt = any(d in url.lower() for d in ("youtube.com", "youtu.be"))
    attempts = []

    if is_yt:
        # 1. Cookie-free VR/TV clients first (bypasses web format blocks)
        attempts.append({
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "ffmpeg_location": FFMPEG_PATH,
            "extractor_args": {"youtube": {"player_client": ["android_vr", "tv"]}},
        })
        # 2. Cookie-authenticated mweb/web fallback
        if cookie_path:
            attempts.append({
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "ffmpeg_location": FFMPEG_PATH,
                "cookiefile": cookie_path,
                "extractor_args": {"youtube": {"player_client": ["mweb", "web"]}},
            })
    else:
        # Non-YouTube platforms (Facebook, TikTok, Instagram, X)
        opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "ffmpeg_location": FFMPEG_PATH,
        }
        if cookie_path:
            opts["cookiefile"] = cookie_path
        attempts.append(opts)

    errors = []
    for opts in attempts:
        run_opts = dict(opts)
        run_opts.update(base_extra)
        try:
            with yt_dlp.YoutubeDL(run_opts) as ydl:
                info = ydl.extract_info(url, download=download)
                if info:
                    return info
        except Exception as e:
            errors.append(str(e))
            continue
    raise RuntimeError(errors[0] if errors else "ভিডিও ফরম্যাট লোড করা সম্ভব হয়নি।")


def analyze_url(url: str, cookie_text: Optional[str] = None) -> Dict[str, Any]:
    cookie_path = _write_temp_cookie(cookie_text)
    is_yt = any(d in url.lower() for d in ("youtube.com", "youtu.be"))
    try:
        try:
            info = _extract_ytdlp(url, {}, cookie_path, download=False)
        except Exception as e:
            if is_yt:
                vid_id = _extract_yt_id(url)
                if vid_id:
                    relay_res = _analyze_via_relays(vid_id)
                    if relay_res:
                        return relay_res
            raise e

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
    cookie_path = _write_temp_cookie(cookie_text)
    temp_dir = tempfile.mkdtemp(prefix="s2o_")
    file_id = uuid.uuid4().hex[:10]
    raw_template = os.path.join(temp_dir, f"{file_id}.%(ext)s")
    is_yt = any(d in url.lower() for d in ("youtube.com", "youtu.be"))
    vid_id = _extract_yt_id(url) if is_yt else None

    extra: Dict[str, Any] = {
        "outtmpl": raw_template,
        "merge_output_format": "mp4",
    }

    if mode == "audio":
        extra["format"] = "ba/b"
        extra["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "320",
        }]
    else:
        extra["format"] = (
            f"bv*[height<={quality}]+ba/"
            f"b[height<={quality}]/"
            f"bv*+ba/b"
        )

    try:
        try:
            _extract_ytdlp(url, extra, cookie_path, download=True)
        except Exception as e:
            if is_yt:
                relay_file = _download_via_relays(url, vid_id, mode, quality, temp_dir, file_id)
                if not relay_file:
                    raise e
            else:
                raise e

        downloaded_files = os.listdir(temp_dir)
        if not downloaded_files:
            raise RuntimeError("মিডিয়া ফাইলটি ডাউনলোড করা সম্ভব হয়নি।")

        input_path = os.path.join(temp_dir, downloaded_files[0])

        if mode == "audio" and not input_path.endswith(".mp3"):
            mp3_path = os.path.join(temp_dir, f"{file_id}.mp3")
            subprocess.run([FFMPEG_PATH, "-y", "-i", input_path, "-vn", "-ab", "320k", mp3_path], check=True)
            os.remove(input_path)
            return mp3_path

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
