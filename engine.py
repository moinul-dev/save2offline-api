import os
import re
import uuid
import shutil
import tempfile
import subprocess
from typing import Optional
import yt_dlp
from yt_dlp.utils import download_range_func
import imageio_ffmpeg

FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()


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
    raw = cookie_text or os.environ.get("DEFAULT_COOKIES", "")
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
        "extractor_args": {
            "youtube": {
                "player_client": ["ios", "web"],
            }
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
            "extractor": (info.get("extractor_key") or "Web").upper(),
            "qualities": formats if formats else [1080, 720, 480, 360],
        }
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _ensure_aac_mp4(input_path: str, output_path: str) -> str:
    """Guarantees universal H.264 video + AAC audio so Shorts & mobile devices always have sound."""
    cmd = [
        FFMPEG_PATH,
        "-y",
        "-i",
        input_path,
        "-c:v",
        "copy",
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
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if res.returncode != 0:
        # Fallback full re-encode if video stream is VP9/AV1 inside webm/mkv
        cmd_reencode = [
            FFMPEG_PATH,
            "-y",
            "-i",
            input_path,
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
        subprocess.run(cmd_reencode, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return output_path


def _trim_with_ffmpeg(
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
    cookie_path = _write_cookie_file(temp_dir, cookie_text)

    start_sec = _parse_time_to_seconds(start_time)
    end_sec = _parse_time_to_seconds(end_time)
    has_trim = (start_sec is not None and start_sec > 0) or (
        end_sec is not None and end_sec > 0
    )

    if start_sec is not None and end_sec is not None and end_sec <= start_sec:
        raise ValueError("Trim End time must be greater than Trim Start time.")

    opts = _base_ydl_opts(cookie_path)
    uid = uuid.uuid4().hex[:8]
    outtmpl = os.path.join(temp_dir, f"raw_{uid}.%(ext)s")
    opts["outtmpl"] = outtmpl

    if mode == "audio":
        opts["format"] = "bestaudio/best"
        if not has_trim:
            opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "320",
                }
            ]
    else:
        # Strictly require audio+video merge (never download silent video-only stream)
        opts["format"] = (
            f"bestvideo[height<={quality}]+bestaudio/"
            f"best[height<={quality}]/best"
        )
        opts["merge_output_format"] = "mp4"

    used_range = False
    if has_trim:
        s_val = start_sec if start_sec is not None else 0.0
        e_val = end_sec if end_sec is not None else float("inf")
        try:
            range_opts = dict(opts)
            range_opts["download_ranges"] = download_range_func(None, [(s_val, e_val)])
            range_opts["force_keyframes_at_cuts"] = True
            with yt_dlp.YoutubeDL(range_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if "entries" in info and info["entries"]:
                    info = info["entries"][0]
                downloaded_path = ydl.prepare_filename(info)
            used_range = True
        except Exception:
            used_range = False

    if not used_range:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]
            downloaded_path = ydl.prepare_filename(info)

    actual_file = None
    if os.path.exists(downloaded_path):
        actual_file = downloaded_path
    else:
        for fname in os.listdir(temp_dir):
            if fname.startswith(f"raw_{uid}"):
                actual_file = os.path.join(temp_dir, fname)
                break

    if not actual_file or not os.path.exists(actual_file):
        raise FileNotFoundError("Media download failed before post-processing.")

    safe_title = re.sub(r'[\\/*?:"<>|]', "", info.get("title") or "Save2Offline")[:60].strip()
    if not safe_title:
        safe_title = "Save2Offline_Media"

    if (has_trim and not used_range) or mode == "gif":
        ext = "mp3" if mode == "audio" else ("gif" if mode == "gif" else "mp4")
        final_path = os.path.join(temp_dir, f"{safe_title}_trimmed.{ext}")
        return _trim_with_ffmpeg(actual_file, final_path, start_sec, end_sec, mode)

    if mode == "video":
        suffix = "_trimmed" if has_trim else ""
        final_path = os.path.join(temp_dir, f"{safe_title}{suffix}.mp4")
        return _ensure_aac_mp4(actual_file, final_path)

    final_ext = os.path.splitext(actual_file)[1] or ".mp3"
    suffix = "_trimmed" if has_trim else ""
    final_path = os.path.join(temp_dir, f"{safe_title}{suffix}{final_ext}")
    if actual_file != final_path:
        os.replace(actual_file, final_path)

    return final_path
