import json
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
FFPROBE_PATH = shutil.which("ffprobe")

IMAGE_EXTS = ("jpg", "jpeg", "png", "webp")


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
        # Never hang forever on a dead extractor / login wall.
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


_POT_PING_CACHE = {"at": 0.0, "up": False}


def _pot_server_up() -> bool:
    """Is the local bgutil PO-token server (127.0.0.1:4416) answering?

    The mweb/tv/web_safari YouTube clients only help when a PO token can
    actually be minted; without the server each such attempt just adds a
    slow failure. Cached for 60s so analyze+download don't ping twice.
    """
    import time
    import urllib.request
    now = time.time()
    if now - _POT_PING_CACHE["at"] < 60:
        return _POT_PING_CACHE["up"]
    up = False
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:4416/ping", timeout=1.5
        ) as r:
            up = r.status == 200
    except Exception:
        up = False
    _POT_PING_CACHE.update(at=now, up=up)
    return up


def _extract_info_with_fallback(url, cookie_path, download=False, extra_opts=None):
    """Extract (or download) with per-site fallbacks.

    YouTube: the "Sign in to confirm you're not a bot" check blocks the
    default web client for some videos; the android / ios / tv clients
    usually get through.
    TikTok: the default API host answers "Video not available, status
    code 10231" for videos that are actually public (oEmbed and tikwm
    prove it); other API hostnames usually answer fine.
    Only those retryable errors trigger another attempt.
    """
    low = url.lower()
    is_youtube = "youtube.com" in low or "youtu.be" in low
    is_tiktok = "tiktok.com" in low or "vt.tiktok.com" in low
    attempts = [{}]
    if is_youtube:
        clients = []
        if _pot_server_up():
            # PO-token clients first (bgutil docs: mweb/tv/web_safari are
            # the clients that actually request a token; the default /
            # android / ios clients fail LOGIN_REQUIRED before the token
            # step on flagged datacenter IPs). extractor_retries=0 so a
            # token-mint failure falls through fast instead of repeating
            # 20s provider timeouts.
            clients += ["mweb", "tv", "web_safari"]
        clients += ["android", "ios", "tv_embedded"]
        attempts += [
            {
                "extractor_args": {"youtube": {"player_client": [c]}},
                **({"extractor_retries": 0} if c in ("mweb", "tv", "web_safari") else {}),
            }
            for c in clients
        ]
    elif is_tiktok:
        attempts += [
            {"extractor_args": {"tiktok": {"api_hostname": [h]}}}
            for h in (
                "api22-normal-c-useast1a.tiktokv.com",
                "api16-normal-c-useast2a.tiktokv.com",
                "api19-normal-c-useast1a.tiktokv.com",
            )
        ]
    last_err = None
    for override in attempts:
        opts = _base_ydl_opts(cookie_path)
        opts.update(override)
        if extra_opts:
            opts.update(extra_opts)
        if is_youtube and shutil.which("node"):
            # yt-dlp's EJS challenge solver needs a JS runtime; only deno
            # is enabled by default, so opt node in explicitly.
            opts["js_runtimes"] = {"node": {}}
        opts["skip_download"] = not download
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=download)
        except Exception as e:
            msg = str(e)
            retryable = (
                "confirm you" in msg or "not a bot" in msg
                or "Sign in to confirm" in msg
                or "LOGIN_REQUIRED" in msg
                or "page needs to be reloaded" in msg
                or "10231" in msg or "Video not available" in msg
            )
            if retryable:
                last_err = e
                continue
            raise
    if last_err is not None:
        raise last_err
    raise RuntimeError("Extraction failed.")


def _instagram_og_fallback(url: str) -> Optional[dict]:
    """Photo posts: yt-dlp cannot extract images ("No video formats
    found"), so read the image URL from the post page instead.

    A plain anonymous page fetch gets Instagram's login-wall page (no
    og:image, no media JSON). Warming the session first — the same
    get_ruling_for_content check yt-dlp makes, which sets csrftoken /
    mid / ig_did cookies — makes Instagram serve the full page, whose
    embedded JSON carries image_versions2 candidates (the full-size
    photo; og:image is only a small crop). No login cookies needed.
    Verified 2026-12-12 on post DgtmVoXGg88: 234KB full-size JPEG.
    """
    if "instagram.com" not in url.lower() and "instagr.am" not in url.lower():
        return None
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36")
    try:
        import requests
        session = requests.Session()
        # Warm the session so Instagram serves the full page, not the
        # login wall. Failure here is fine — the page fetch still tries.
        m = re.search(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url)
        if m:
            alphabet = ("ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                        "abcdefghijklmnopqrstuvwxyz0123456789-_")
            media_id = 0
            for ch in m.group(1):
                media_id = media_id * 64 + alphabet.index(ch)
            try:
                session.get(
                    "https://www.instagram.com/api/v1/web/get_ruling_for_content/",
                    params={"content_type": "MEDIA", "target_id": media_id},
                    headers={
                        "X-IG-App-ID": "936619743392459",
                        "X-ASBD-ID": "359341",
                        "X-IG-WWW-Claim": "0",
                        "Origin": "https://www.instagram.com",
                        "Accept": "*/*",
                        "User-Agent": ua,
                    },
                    timeout=10,
                )
            except Exception:
                pass
        r = session.get(url, headers={
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Sec-Fetch-Mode": "navigate",
            "Referer": "https://www.instagram.com/",
        }, timeout=15)
        html = r.text or ""
    except Exception:
        return None

    def _og(prop: str) -> Optional[str]:
        m = re.search(r'<meta[^>]+property=["\']' + prop + r'["\'][^>]+content=["\']([^"\']+)["\']', html)
        if not m:
            m = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']' + prop + r'["\']', html)
        return m.group(1) if m else None

    def _clean(u: str) -> str:
        return (u.replace("\\u0026", "&").replace("\\/", "/")
                 .replace("&amp;", "&"))

    # Full-size photo first; og:image (a small crop) only as backup.
    candidates = re.findall(
        r'"image_versions2":\{"candidates":\[\{"url":"([^"]+)"', html)
    img = _clean(candidates[0]) if candidates else _og("og:image")
    if not img:
        return None
    import html as _html
    return {
        "title": _html.unescape(_og("og:title") or "") or "Instagram Photo",
        "thumbnail": img,
        "directImageUrl": img,
        "duration": 0,
        "uploader": "Instagram",
        "platform": "INSTAGRAM",
        "resolutions": [],
        "mediaType": "image",
    }


def _download_image_via_requests(img_url: str, temp_dir: str) -> str:
    """Download a direct image URL (og:image) to a file and return its path."""
    import requests
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
    }
    r = requests.get(img_url, headers=headers, timeout=60, stream=True)
    r.raise_for_status()
    ctype = (r.headers.get("Content-Type") or "").lower()
    if "png" in ctype:
        ext = "png"
    elif "webp" in ctype:
        ext = "webp"
    else:
        ext = "jpg"
    name = "Instagram_Photo"
    m = re.search(r"/([^/?#]+\.(?:jpg|jpeg|png|webp))", img_url, re.I)
    if m:
        name = re.sub(r'[\\/*?:"<>|]', "", m.group(1).rsplit(".", 1)[0])[:60] or name
    final_path = os.path.join(temp_dir, f"{name}.{ext}")
    with open(final_path, "wb") as f:
        for chunk in r.iter_content(chunk_size=65536):
            if chunk:
                f.write(chunk)
    return final_path


def _probe_streams(path: str) -> Optional[dict]:
    """Probe the file: video/audio codec + whether an audio track exists.

    Uses ffprobe when present; falls back to parsing `ffmpeg -i` output
    so the probe still works on hosts without ffprobe. The silent-video
    guard depends on this — a missing probe must not silently disable it.
    Returns None only when both probes fail.
    """
    if FFPROBE_PATH:
        try:
            proc = subprocess.run(
                [FFPROBE_PATH, "-v", "quiet", "-print_format", "json",
                 "-show_streams", path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
            )
            if proc.returncode == 0:
                streams = json.loads(proc.stdout).get("streams", [])
                video = next((s for s in streams if s.get("codec_type") == "video"), None)
                audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
                return {
                    "vcodec": (video or {}).get("codec_name"),
                    "acodec": (audio or {}).get("codec_name"),
                    "has_video": video is not None,
                    "has_audio": audio is not None,
                }
        except Exception:
            pass
    try:
        proc = subprocess.run(
            [FFMPEG_PATH, "-hide_banner", "-i", path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
        )
        text = proc.stderr or ""
        vm = re.search(r"Video:\s*([a-z0-9_]+)", text)
        am = re.search(r"Audio:\s*([a-z0-9_]+)", text)
        return {
            "vcodec": vm.group(1) if vm else None,
            "acodec": am.group(1) if am else None,
            "has_video": "Video:" in text,
            "has_audio": "Audio:" in text,
        }
    except Exception:
        return None


def _is_phone_safe_mp4(path: str) -> bool:
    """True only if the file is already H.264 + AAC/MP3 (or video-only).

    Anything else (VP9, AV1, Opus, webm, ...) is remuxed/re-encoded below,
    because saving it as .mp4 is what used to play back as a black video
    (or with no sound) on phones.
    """
    probe = _probe_streams(path)
    if not probe or not probe["has_video"]:
        return False
    if probe["vcodec"] != "h264":
        return False
    if probe["has_audio"] and probe["acodec"] not in ("aac", "mp3"):
        return False
    return True


def analyze_url(url: str, cookies: Optional[str] = None) -> dict:
    temp_dir = tempfile.mkdtemp(prefix="s2o_info_")
    try:
        cookie_path = _write_cookie_file(temp_dir, cookies)
        try:
            info = _extract_info_with_fallback(url, cookie_path, download=False)
        except Exception as e:
            # Instagram photo posts: yt-dlp raises "No video formats
            # found" before any info comes back — fall back to og tags.
            fb = _instagram_og_fallback(url)
            if fb:
                return fb
            # X/Twitter: yt-dlp metadata endpoint times out on datacenter IPs.
            fx = _twitter_fx_fallback(url)
            if fx:
                return fx
            raise
        if "entries" in info and info["entries"]:
            info = info["entries"][0]

        # Photo posts (Instagram / Facebook): yt-dlp reports an image
        # extension instead of video formats. The frontend shows a photo
        # card for these instead of video controls.
        ext = (info.get("ext") or "").lower()
        formats = info.get("formats") or []
        is_image = ext in IMAGE_EXTS or (
            bool(formats)
            and all((f.get("ext") or "").lower() in IMAGE_EXTS for f in formats)
        )
        if is_image:
            return {
                "title": info.get("title") or "Photo",
                "thumbnail": info.get("thumbnail") or info.get("url") or "",
                "duration": 0,
                "uploader": info.get("uploader") or info.get("channel") or "Unknown",
                "platform": (info.get("extractor_key") or "Web").upper(),
                "resolutions": [],
                "mediaType": "image",
            }

        # Resolutions are the SHORTER side ("720p" = 1280x720 landscape
        # or 720x1280 portrait), matching the download selector's cap.
        # Heights alone labelled a 1080x1920 portrait video "1920p" and
        # made the quality values mean different things per platform.
        seen_sides = set()
        out_formats = []
        for f in formats:
            w, h = f.get("width"), f.get("height")
            side = min(w, h) if (w and h) else (h or w)
            if side and side >= 144 and side not in seen_sides:
                seen_sides.add(side)
                out_formats.append(side)
        out_formats.sort(reverse=True)

        return {
            "title": info.get("title") or "Untitled Media",
            "thumbnail": info.get("thumbnail") or "",
            "duration": info.get("duration") or 0,
            "uploader": info.get("uploader") or info.get("channel") or "Unknown",
            "platform": (info.get("extractor_key") or "Web").upper(),
            "resolutions": out_formats if out_formats else [1080, 720, 480, 360],
            "mediaType": "video",
        }
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _input_duration_sec(path: str) -> Optional[float]:
    """Duration in seconds of a media file, for ffmpeg progress reporting.
    Tries ffprobe, then parses `ffmpeg -i` output. Returns None if unknown."""
    if FFPROBE_PATH:
        try:
            dp = subprocess.run(
                [FFPROBE_PATH, "-v", "quiet", "-show_entries", "format=duration",
                 "-of", "csv=p=0", path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
            )
            v = float(dp.stdout.strip())
            if v > 0:
                return v
        except Exception:
            pass
    try:
        dp = subprocess.run(
            [FFMPEG_PATH, "-hide_banner", "-i", path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
        )
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", dp.stderr or "")
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return None


def _process_with_ffmpeg(
    input_source: str,
    output_path: str,
    start_sec: Optional[float],
    end_sec: Optional[float],
    mode: str,
    progress_cb=None,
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
        # Smaller + fewer frames: the old 480px/12fps palettegen on a full
        # video could exhaust the 512MB Render instance and crash it.
        cmd += [
            "-vf",
            "fps=10,scale=320:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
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

    # Long re-encodes (e.g. a 270s Facebook 1080p video on Render's slow
    # CPU) used to sit at 70% with no sign of life, so background jobs
    # looked stuck. Report real encode progress (70-95%) via ffmpeg's
    # -progress output when a callback and a known duration are available.
    out_sec = None
    if progress_cb is not None:
        out_sec = _input_duration_sec(input_source)
        if out_sec:
            if start_sec is not None and start_sec > 0:
                out_sec -= start_sec
            if end_sec is not None and end_sec > 0:
                trim_len = (end_sec - start_sec) if (start_sec is not None and start_sec > 0) else end_sec
                if trim_len > 0:
                    out_sec = min(out_sec, trim_len)
            if out_sec is None or out_sec <= 0:
                out_sec = None
    if progress_cb is not None and out_sec:
        cmd = cmd[:-1] + ["-progress", "pipe:1", "-nostats", cmd[-1]]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for line in proc.stdout:
                m = re.match(r"out_time_ms=(\d+)", line.strip())
                if m and out_sec:
                    frac = min(1.0, int(m.group(1)) / 1000000.0 / out_sec)
                    try:
                        progress_cb(70 + int(25 * frac))
                    except Exception:
                        pass
            _, err = proc.communicate()
        except Exception:
            proc.kill()
            _, err = proc.communicate()
            raise RuntimeError(f"FFmpeg error: {err[-300:]}")
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg error: {err[-300:]}")
        return output_path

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


def _trim_copy(input_source: str, output_path: str,
               start_sec: Optional[float], end_sec: Optional[float],
               mode: str) -> str:
    """Fast trim with stream copy (seek before input). Seconds, not minutes.

    Cut points snap to keyframes, so this is used only when the source is
    already phone-safe (H.264 + AAC/MP3). Raises on failure so the caller
    can fall back to the accurate re-encode trim.
    """
    cmd = [FFMPEG_PATH, "-y"]
    if start_sec is not None and start_sec > 0:
        cmd += ["-ss", f"{start_sec:.3f}"]
    cmd += ["-i", input_source]
    if end_sec is not None and end_sec > 0:
        duration = (end_sec - start_sec) if (start_sec is not None and end_sec > start_sec) else end_sec
        if duration > 0:
            cmd += ["-t", f"{duration:.3f}"]
    if mode == "audio":
        cmd += ["-vn", "-c:a", "copy", output_path]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a:0?",
                "-c", "copy", "-movflags", "+faststart", output_path]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg trim-copy error: {proc.stderr[-300:]}")
    return output_path


def _is_twitter_url(url: str) -> bool:
    return re.search(r"^https?://(?:www\.|mobile\.)?(x\.com|twitter\.com)/", url.lower()) is not None


def _twitter_fx_fallback(url: str) -> Optional[dict]:
    """X/Twitter fallback via the public fxtwitter API.

    yt-dlp's Twitter metadata endpoint times out or blocks datacenter IPs
    (the backend download then hangs until Render kills the idle
    connection). fxtwitter returns the tweet JSON including the direct
    video.twimg.com mp4 URL — no auth needed. Returns an analyze-shaped
    dict plus directVideoUrl, or None when unavailable.
    """
    import requests
    m = re.search(r"(?:x\.com|twitter\.com)/([^/?#]+)/status/(\d+)", url, re.I)
    if not m:
        return None
    api_url = f"https://api.fxtwitter.com/{m.group(1)}/status/{m.group(2)}"
    try:
        r = requests.get(api_url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
        }, timeout=20)
        if r.status_code != 200:
            return None
        tw = (r.json() or {}).get("tweet") or {}
        videos = ((tw.get("media") or {}).get("videos") or [])
        if not videos:
            return None
        v = videos[0]
        dur = v.get("duration") or 0
        try:
            dur = int(float(dur))
        except Exception:
            dur = 0
        author = tw.get("author") or {}
        height = v.get("height") or 0
        return {
            "title": (tw.get("text") or "X Video")[:120],
            "thumbnail": v.get("thumbnail_url") or "",
            "duration": dur,
            "uploader": author.get("name") or author.get("screen_name") or "X",
            "platform": "TWITTER",
            "resolutions": [height] if height else [720],
            "mediaType": "video",
            "directVideoUrl": v.get("url"),
        }
    except Exception:
        return None


def _download_video_via_requests(video_url: str, temp_dir: str, filename: str, deadline_s: int = 240) -> Optional[str]:
    """Stream a direct video URL to disk with an overall deadline.

    Returns the saved path, or None on any failure. The deadline matters:
    a trickling CDN stream must fail instead of hanging the request
    forever (Render kills idle connections after ~4-5 min anyway).
    """
    import time as _time
    import requests
    path = os.path.join(temp_dir, filename)
    try:
        with requests.get(video_url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
        }, timeout=30, stream=True) as resp:
            if resp.status_code != 200:
                return None
            start = _time.time()
            with open(path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if _time.time() - start > deadline_s:
                        return None
                    if chunk:
                        f.write(chunk)
        if os.path.getsize(path) < 1024:
            return None
        return path
    except Exception:
        try:
            os.unlink(path)
        except Exception:
            pass
        return None


def _source_has_audio(info: dict) -> bool:
    """True if the source offers any audio at all.

    Checks every listed format first, then falls back to the info's own
    acodec. The formats-list check matters: for some Instagram reels the
    selected ("best") format is video-only from a datacenter IP, so
    info["acodec"] is "none" even though a separate audio DASH stream
    exists in the formats list. Gating the audio rescue on info acodec
    alone would skip the rescue exactly when it is needed most.
    """
    for f in info.get("formats") or []:
        if f.get("acodec") not in (None, "none"):
            return True
    return info.get("acodec") not in (None, "none")


def process_download(
    url: str,
    mode: str = "video",
    quality: int = 1080,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    cookie_text: Optional[str] = None,
    progress_cb=None,
) -> str:
    temp_dir = tempfile.mkdtemp(prefix="s2o_dl_")
    start_sec = _parse_time_to_seconds(start_time)
    end_sec = _parse_time_to_seconds(end_time)
    has_trim = (start_sec is not None and start_sec > 0) or (
        end_sec is not None and end_sec > 0
    )

    if start_sec is not None and end_sec is not None and end_sec <= start_sec:
        raise ValueError("Trim End time must be greater than Trim Start time.")

    # GIFs are capped: a full-length video took minutes to turn into a GIF
    # and always timed out. Max 15s of a trim, else the first 10 seconds.
    if mode == "gif":
        if has_trim and end_sec is not None and start_sec is not None and (end_sec - start_sec) > 15:
            end_sec = start_sec + 15
        elif not has_trim:
            start_sec, end_sec = 0.0, 10.0

    cookie_path = _write_cookie_file(temp_dir, cookie_text)
    uid = uuid.uuid4().hex[:8]
    dl_opts = {"outtmpl": os.path.join(temp_dir, f"raw_{uid}.%(ext)s")}

    # Quality caps the SHORTER side ("720p" = 1280x720 landscape or
    # 720x1280 portrait). A plain height<=quality cap broke portrait
    # video both ways: quality=720 matched nothing and fell through to
    # /best (bigger file than asked), quality=1080 excluded the
    # 720x1280 format and delivered 540x960. The first alternative
    # handles portrait (width capped, height above the cap), the
    # second landscape/square (height capped).
    def _capped(cap):
        return (
            f"bv*[width<={cap}][height>{cap}]+ba/"
            f"bv*[height<={cap}]+ba/"
            f"b[width<={cap}][height>{cap}]/"
            f"b[height<={cap}]/best"
        )

    if mode == "audio":
        dl_opts["format"] = "bestaudio/best"
    elif mode == "photo":
        dl_opts["format"] = "best"
    elif mode == "gif":
        # GIFs only need a low-res source, and download_sections makes
        # yt-dlp fetch just the needed seconds instead of the whole video
        # (the full download + palettegen is what used to crash the
        # 512MB Render instance).
        dl_opts["format"] = _capped(480)
        dl_opts["merge_output_format"] = "mkv"
        dl_opts["download_sections"] = [
            f"*{start_sec or 0:.0f}-{end_sec or 10:.0f}"
        ]
    else:
        # Force merged DASH video+audio (crucial for Instagram Reels audio)
        dl_opts["format"] = _capped(quality)
        dl_opts["merge_output_format"] = "mkv"

    if mode in ("video", "gif"):
        # DASH fragments in parallel: googlevideo throttles single
        # connections from datacenter IPs to a trickle.
        dl_opts["concurrent_fragments"] = 4
        if "youtube.com" in url.lower() or "youtu.be" in url.lower():
            # Prefer H.264 + AAC so the phone-safe stream-copy fast path
            # applies. yt-dlp's default sort picks AV1/VP9 + Opus
            # (YouTube 720p = AV1+Opus), forcing a full re-encode on
            # Render's throttled CPU — a 213s video blew past the 270s
            # connection cutoff. Scoped to YouTube: on TikTok the codec
            # preference outranked resolution (H.264 576p over H.265
            # 720p), which would silently lower the delivered quality.
            dl_opts["format_sort"] = ["vcodec:h264", "acodec:aac"]

    # Background-job progress: report yt-dlp download progress (5-60%).
    if progress_cb is not None:
        def _dl_hook(d):
            try:
                if d.get("status") == "downloading":
                    total = d.get("total_bytes") or d.get("total_bytes_estimate")
                    done = d.get("downloaded_bytes") or 0
                    if total:
                        progress_cb(5 + int(55 * done / total))
                elif d.get("status") == "finished":
                    progress_cb(60)
            except Exception:
                pass
        dl_opts["progress_hooks"] = [_dl_hook]

    try:
        info = _extract_info_with_fallback(
            url, cookie_path, download=True, extra_opts=dl_opts
        )
    except Exception as e:
        # Photo posts: yt-dlp cannot download images — fetch og:image.
        if mode == "photo":
            fb = _instagram_og_fallback(url)
            if fb and fb.get("directImageUrl"):
                return _download_image_via_requests(fb["directImageUrl"], temp_dir)
        # X/Twitter video: yt-dlp metadata times out on datacenter IPs —
        # fetch the direct mp4 via fxtwitter and continue with the normal
        # post-processing flow (saved as raw_<uid>.mp4 so discovery below
        # finds it).
        _fx_ok = False
        if mode == "video" and _is_twitter_url(url):
            fx = _twitter_fx_fallback(url)
            if fx and fx.get("directVideoUrl"):
                dl = _download_video_via_requests(
                    fx["directVideoUrl"], temp_dir, f"raw_{uid}.mp4"
                )
                if dl:
                    info = {
                        "title": fx.get("title") or "Save2Offline",
                        "acodec": "mp4a.40.2",
                        "formats": [{"acodec": "mp4a.40.2", "vcodec": "h264"}],
                    }
                    _fx_ok = True
        if not _fx_ok:
            raise
    if "entries" in info and info["entries"]:
        info = info["entries"][0]

    actual_file = None
    for fname in sorted(os.listdir(temp_dir)):
        if fname.startswith(f"raw_{uid}") and not re.search(r"\.f\d+\.", fname):
            actual_file = os.path.join(temp_dir, fname)
            break

    if not actual_file or not os.path.exists(actual_file):
        raise FileNotFoundError("Media download failed before post-processing.")

    # Never silently deliver a video with no sound. Some Instagram reels
    # serve a video-only file to datacenter IPs even though the reel has
    # audio (the audio lives in a separate DASH stream) — and from some
    # datacenter IPs the formats list shows no audio at all, so gating
    # the rescue on the formats list skips exactly when it is needed.
    # If the download came back video-only:
    #   1. download the audio stream on its own and mux it in with ffmpeg
    #      (tried always — it fails fast when no audio format exists);
    #   2. if that fails and the source lists audio formats, retry once
    #      with the single muxed "best" format;
    #   3. if that still has no audio, fail loudly instead of handing the
    #      user a silent video.
    if mode == "video":
        _pr = _probe_streams(actual_file)
        if _pr is not None and not _pr["has_audio"]:
            # 1. Audio rescue: fetch bestaudio alone and mux it in.
            try:
                audio_opts = {
                    "outtmpl": os.path.join(temp_dir, f"audio_{uid}.%(ext)s"),
                    "format": "ba/bestaudio",
                }
                _extract_info_with_fallback(
                    url, cookie_path, download=True, extra_opts=audio_opts
                )
                audio_file = None
                for fname in sorted(os.listdir(temp_dir)):
                    if fname.startswith(f"audio_{uid}") and not re.search(r"\.f\d+\.", fname):
                        audio_file = os.path.join(temp_dir, fname)
                        break
                if audio_file:
                    _ap = _probe_streams(audio_file)
                    _vp = _probe_streams(actual_file)
                    if _ap and _ap["has_audio"] and _vp and _vp["has_video"]:
                        muxed = os.path.join(temp_dir, f"muxed_{uid}.mp4")
                        if _vp["vcodec"] == "h264" and _ap["acodec"] in ("aac", "mp3"):
                            _mux_cmd = [FFMPEG_PATH, "-y", "-i", actual_file, "-i", audio_file,
                                        "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                                        "-shortest", "-movflags", "+faststart", muxed]
                        else:
                            _mux_cmd = [FFMPEG_PATH, "-y", "-i", actual_file, "-i", audio_file,
                                        "-map", "0:v:0", "-map", "1:a:0",
                                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                                        "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
                                        "-shortest", "-movflags", "+faststart", muxed]
                        subprocess.run(_mux_cmd, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, timeout=300, check=True)
                        _mp = _probe_streams(muxed)
                        if _mp and _mp["has_audio"]:
                            actual_file = muxed
            except Exception:
                pass
            # 2. Still silent and the source lists audio formats?
            # Retry once with the single muxed "best" format.
            _pr2 = _probe_streams(actual_file)
            if _pr2 is not None and not _pr2["has_audio"] and _source_has_audio(info):
                retry_opts = {
                    "outtmpl": os.path.join(temp_dir, f"retry_{uid}.%(ext)s"),
                    "format": "best",
                }
                try:
                    _extract_info_with_fallback(
                        url, cookie_path, download=True, extra_opts=retry_opts
                    )
                    for fname in sorted(os.listdir(temp_dir)):
                        if fname.startswith(f"retry_{uid}") and not re.search(r"\.f\d+\.", fname):
                            cand = os.path.join(temp_dir, fname)
                            _cp = _probe_streams(cand)
                            if _cp and _cp["has_audio"]:
                                actual_file = cand
                            break
                except Exception:
                    pass
            # 3. Still silent — fail loudly instead of delivering a silent video.
            _pr3 = _probe_streams(actual_file)
            if _pr3 is not None and not _pr3["has_audio"]:
                raise ValueError(
                    "This video downloaded without sound — the platform only gave a silent file from this server. "
                    "If the video has sound, paste your cookies for this platform in the app's cookie box and try again, "
                    "or try a different video."
                )

    # Background-job progress: the source file is downloaded (guard and
    # its retries are done too) — post-processing is next.
    if progress_cb is not None:
        try:
            progress_cb(70)
        except Exception:
            pass

    safe_title = re.sub(r'[\\/*?:"<>|]', "", info.get("title") or "Save2Offline")[:60].strip()
    if not safe_title:
        safe_title = "Save2Offline_Media"

    if mode == "photo":
        file_ext = actual_file.rsplit(".", 1)[-1].lower() if "." in actual_file else ""
        if file_ext not in IMAGE_EXTS:
            raise ValueError("No photo found in this post.")
        final_path = os.path.join(temp_dir, f"{safe_title}.{file_ext}")
        shutil.copyfile(actual_file, final_path)
        return final_path

    ext = "mp3" if mode == "audio" else ("gif" if mode == "gif" else "mp4")
    suffix = "_trimmed" if has_trim else ""
    final_path = os.path.join(temp_dir, f"{safe_title}{suffix}.{ext}")

    # No-trim video: copy/remux only when the file is already phone-safe
    # (H.264 + AAC/MP3). Anything else is re-encoded below, so a VP9/AV1
    # or Opus file can never reach the user mislabeled as .mp4 (black
    # video / no sound on phones).
    if not has_trim and mode == "video":
        if _is_phone_safe_mp4(actual_file):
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

    # Trim: try the fast stream-copy trim first when the source is
    # phone-safe, otherwise fall through to the accurate re-encode.
    if has_trim and mode in ("video", "audio"):
        safe_for_copy = (
            _is_phone_safe_mp4(actual_file)
            if mode == "video"
            else actual_file.lower().endswith(".mp3")
        )
        if safe_for_copy:
            try:
                return _trim_copy(actual_file, final_path, start_sec, end_sec, mode)
            except RuntimeError:
                pass  # fall through to the full re-encode below

    return _process_with_ffmpeg(actual_file, final_path, start_sec, end_sec, mode, progress_cb=progress_cb)
