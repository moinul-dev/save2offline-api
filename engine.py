import os
import re
import uuid
import shutil
import tempfile
import subprocess
from urllib.parse import quote
from typing import Optional
import requests
import yt_dlp
import imageio_ffmpeg

FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
YT_RELAY_BASE = "https://save2offline-yt-relay.moinulislammohabbat723.workers.dev"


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


def _extract_youtube_id(url: str) -> Optional[str]:
    m = re.search(
        r"(?:v=|/shorts/|youtu\.be/|/embed/|/live/)([0-9A-Za-z_-]{11})", url
    )
    return m.group(1) if m else None


def _write_cookie_file(temp_dir: str, cookie_text: Optional[str]) -> Optional[str]:
    raw = (
        cookie_text
        or os.environ.get("YOUTUBE_COOKIES", "")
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


def _process_youtube_via_relay(
    video_id: str,
    temp_dir: str,
    mode: str,
    quality: int,
    start_sec: Optional[float],
    end_sec: Optional[float],
) -> str:
    """Fetches YouTube video + audio streams via Cloudflare Worker relay (no bot block) and trims/merges with FFmpeg."""
    res = requests.post(
        f"{YT_RELAY_BASE}/player",
        json={"videoId": video_id},
        timeout=25,
    )
    payload = res.json()
    if not payload.get("ok") or not payload.get("data"):
        raise RuntimeError(payload.get("error") or "YouTube relay stream failed.")

    data = payload["data"]
    ua = payload.get("ua") or ""
    sd = data.get("streamingData") or {}
    title = (data.get("videoDetails") or {}).get("title") or "YouTube_Video"
    safe_title = re.sub(r'[\\/*?:"<>|]', "", title)[:60].strip() or "YouTube_Video"

    adaptive = sd.get("adaptiveFormats") or []
    muxed = sd.get("formats") or []

    # Pick best audio stream
    audios = [
        f
        for f in adaptive
        if f.get("url") and str(f.get("mimeType", "")).startswith("audio/")
    ]
    audios.sort(key=lambda x: x.get("bitrate", 0), reverse=True)

    # Pick best video stream <= requested quality
    videos = [
        f
        for f in adaptive
        if f.get("url") and str(f.get("mimeType", "")).startswith("video/")
    ]
    videos.sort(key=lambda x: (x.get("height", 0), x.get("bitrate", 0)), reverse=True)
    picked_video = next(
        (v for v in videos if (v.get("height") or 0) <= quality),
        videos[0] if videos else None,
    )

    # Fallback to muxed if adaptive missing
    if not picked_video and muxed:
        muxed_valid = [f for f in muxed if f.get("url")]
        muxed_valid.sort(key=lambda x: x.get("height", 0), reverse=True)
        picked_video = muxed_valid[0] if muxed_valid else None

    if not picked_video and mode != "audio":
        raise RuntimeError("No downloadable YouTube video stream found.")

    def make_proxy(raw_url: str) -> str:
        return f"{YT_RELAY_BASE}/proxy?url={quote(raw_url, safe='')}&ua={quote(ua, safe='')}"

    has_trim = (start_sec is not None and start_sec > 0) or (
        end_sec is not None and end_sec > 0
    )
    suffix = "_trimmed" if has_trim else ""
    ext = "mp3" if mode == "audio" else ("gif" if mode == "gif" else "mp4")
    final_path = os.path.join(temp_dir, f"{safe_title}{suffix}.{ext}")

    trim_args = []
    if start_sec is not None and start_sec > 0:
        trim_args += ["-ss", f"{start_sec:.3f}"]
    if end_sec is not None and end_sec > 0:
        if start_sec is not None and end_sec > start_sec:
            trim_args += ["-t", f"{(end_sec - start_sec):.3f}"]
        elif start_sec is None:
            trim_args += ["-t", f"{end_sec:.3f}"]

    if mode == "audio":
        if not audios:
            raise RuntimeError("No audio stream found for this YouTube video.")
        audio_proxy = make_proxy(audios[0]["url"])
        cmd = [FFMPEG_PATH, "-y"] + trim_args + [
            "-i",
            audio_proxy,
            "-vn",
            "-acodec",
            "libmp3lame",
            "-b:a",
            "320k",
            final_path,
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return final_path

    video_proxy = make_proxy(picked_video["url"])

    if mode == "gif":
        cmd = [FFMPEG_PATH, "-y"] + trim_args + [
            "-i",
            video_proxy,
            "-vf",
            "fps=12,scale=480:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
            "-loop",
            "0",
            final_path,
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return final_path

    # Video mode: combine adaptive video + adaptive audio with fast seeking before inputs
    if audios and "mp4a" not in str(picked_video.get("mimeType", "")):
        audio_proxy = make_proxy(audios[0]["url"])
        cmd = (
            [FFMPEG_PATH, "-y"]
            + trim_args
            + ["-i", video_proxy]
            + trim_args
            + [
                "-i",
                audio_proxy,
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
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
                "-movflags",
                "+faststart",
                final_path,
            ]
        )
    else:
        cmd = (
            [FFMPEG_PATH, "-y"]
            + trim_args
            + [
                "-i",
                video_proxy,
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
                "-movflags",
                "+faststart",
                final_path,
            ]
        )

    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return final_path


def _process_with_ffmpeg(
    input_path: str,
    output_path: str,
    start_sec: Optional[float],
    end_sec: Optional[float],
    mode: str,
) -> str:
    cmd = [FFMPEG_PATH, "-y"]

    if start_sec is not None and start_sec > 0:
        cmd += ["-ss", f"{start_sec:.3f}"]

    cmd += ["-i", input_path]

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
            "-movflags",
            "+faststart",
            output_path,
        ]

    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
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

    # Route YouTube URLs through Cloudflare Worker relay + FFmpeg (avoids Render IP bot block & preserves audio)
    yt_id = _extract_youtube_id(url)
    if yt_id:
        return _process_youtube_via_relay(
            yt_id, temp_dir, mode, quality, start_sec, end_sec
        )

    # All other platforms (Facebook, Instagram, TikTok, X, etc.) remain untouched
    cookie_path = _write_cookie_file(temp_dir, cookie_text)
    opts = _base_ydl_opts(cookie_path)
    uid = uuid.uuid4().hex[:8]
    opts["outtmpl"] = os.path.join(temp_dir, f"raw_{uid}.%(ext)s")

    if mode == "audio":
        opts["format"] = "bestaudio/best"
    else:
        opts["format"] = (
            f"bestvideo[height<={quality}]+bestaudio/"
            f"best[height<={quality}]/best"
        )
        opts["merge_output_format"] = "mkv"

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if "entries" in info and info["entries"]:
            info = info["entries"][0]

    actual_file = None
    for fname in os.listdir(temp_dir):
        if fname.startswith(f"raw_{uid}"):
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

    return _process_with_ffmpeg(actual_file, final_path, start_sec, end_sec, mode)
