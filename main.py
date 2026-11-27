import os
import re
import glob
import shutil
import tempfile
import subprocess
from typing import Optional, List
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
import yt_dlp

app = FastAPI(title="Grabit API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)


class MediaRequest(BaseModel):
    url: str
    format_type: str = "auto"        # "auto" | "audio"
    quality: Optional[str] = "best"  # "best", "1080p", "720p", "mp3-320", "m4a"


def detect_platform(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if "youtube.com" in host or "youtu.be" in host:
        return "YouTube"
    if "tiktok.com" in host:
        return "TikTok"
    if "instagram.com" in host:
        return "Instagram"
    if "pinterest." in host or "pin.it" in host:
        return "Pinterest"
    if "twitter.com" in host or "x.com" in host:
        return "X / Twitter"
    if "t.me" in host or "telegram.me" in host:
        return "Telegram"
    return "Web"


def apply_platform_opts(ydl_opts: dict, platform: str) -> dict:
    opts = dict(ydl_opts)
    proxy_url = os.getenv("YT_PROXY_URL", "").strip()
    if platform == "YouTube" and proxy_url:
        opts["proxy"] = proxy_url
    return opts


def format_duration(seconds: Optional[float]) -> Optional[str]:
    if not seconds:
        return None
    total = int(seconds)
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def scrape_telegram_post(url: str) -> dict:
    parsed = urlparse(url)
    embed_url = f"https://t.me{parsed.path}?embed=1&mode=tme"
    headers = {"User-Agent": "Mozilla/5.0"}
    resp = httpx.get(embed_url, headers=headers, timeout=15.0, follow_redirects=True)
    if resp.status_code != 200:
        raise HTTPException(status_code=400, detail="Could not load public Telegram post.")

    soup = BeautifulSoup(resp.text, "html.parser")
    text_el = soup.select_one(".tgme_widget_message_text")
    title = text_el.get_text(" ", strip=True)[:120] if text_el else "Telegram Post"

    items = []
    for idx, video in enumerate(soup.select("video")):
        src = video.get("src")
        if src:
            items.append({
                "id": f"tg-vid-{idx}",
                "type": "video",
                "url": src,
                "label": f"Video {idx + 1} (MP4)",
                "filename": f"telegram_video_{idx + 1}.mp4",
            })

    for idx, photo in enumerate(soup.select(".tgme_widget_message_photo_wrap")):
        style = photo.get("style", "")
        match = re.search(r"url\(['\"]?(https?://[^'\")]+)['\"]?\)", style)
        if match:
            items.append({
                "id": f"tg-img-{idx}",
                "type": "image",
                "url": match.group(1),
                "label": f"Photo {idx + 1} (JPG)",
                "filename": f"telegram_photo_{idx + 1}.jpg",
            })

    if not items:
        raise HTTPException(status_code=404, detail="No public media found in this Telegram post.")

    has_video = any(i["type"] == "video" for i in items)
    return {
        "platform": "Telegram",
        "media_type": "mixed" if len(items) > 1 else items[0]["type"],
        "has_video": has_video,
        "title": title,
        "thumbnail": items[0]["url"],
        "duration": None,
        "items": items,
        "video_options": [{"value": "best", "label": "Best Available (MP4)"}] if has_video else [],
        "audio_options": [{"value": "mp3-320", "label": "Audio MP3 (320 kbps)"}] if has_video else [],
    }


def extract_quality_options(info: dict) -> tuple[List[dict], List[dict]]:
    formats = info.get("formats") or []
    heights = set()
    for f in formats:
        h = f.get("height")
        vcodec = f.get("vcodec")
        if h and vcodec and vcodec != "none" and h >= 144:
            heights.add(int(h))

    standard_tiers = [2160, 1440, 1080, 720, 480, 360, 240]
    available_heights = sorted(
        [h for h in heights if h in standard_tiers] or list(heights),
        reverse=True,
    )

    video_options = [{"value": "best", "label": "Best Available HD (MP4)"}]
    for h in available_heights:
        tag = "4K" if h >= 2160 else ("2K" if h >= 1440 else ("Full HD" if h == 1080 else ("HD" if h == 720 else "SD")))
        video_options.append({"value": f"{h}p", "label": f"{h}p ({tag} MP4)"})

    audio_options = [
        {"value": "mp3-320", "label": "Audio MP3 • High (320 kbps)"},
        {"value": "mp3-128", "label": "Audio MP3 • Standard (128 kbps)"},
        {"value": "m4a", "label": "Audio M4A • Original Stream"},
    ]
    return video_options, audio_options


def run_gallery_dl(url: str, dest_dir: str) -> List[str]:
    subprocess.run(
        ["gallery-dl", "--dest", dest_dir, "--no-mtime", url],
        check=True,
        timeout=90,
    )
    return sorted([f for f in glob.glob(f"{dest_dir}/**/*", recursive=True) if os.path.isfile(f)])


@app.get("/")
def health_check():
    return {"status": "online", "service": "Grabit API"}


@app.post("/api/inspect")
def inspect_media(req: MediaRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Please provide a valid URL.")

    platform = detect_platform(url)
    if platform == "Telegram":
        return scrape_telegram_post(url)

    ydl_opts = apply_platform_opts({
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
    }, platform)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            entries = info.get("entries") if "entries" in info else None
            if entries:
                first = entries[0]
                video_options, audio_options = extract_quality_options(first)
                return {
                    "platform": platform,
                    "media_type": "mixed",
                    "has_video": True,
                    "title": info.get("title") or first.get("title") or f"{platform} Post",
                    "thumbnail": first.get("thumbnail"),
                    "duration": None,
                    "items": [],
                    "video_options": video_options,
                    "audio_options": audio_options,
                }

            video_options, audio_options = extract_quality_options(info)
            return {
                "platform": platform,
                "media_type": "video",
                "has_video": True,
                "title": info.get("title") or f"{platform} Video",
                "thumbnail": info.get("thumbnail"),
                "duration": format_duration(info.get("duration")),
                "items": [],
                "video_options": video_options,
                "audio_options": audio_options,
            }
    except Exception as ydl_err:
        if platform == "YouTube":
            raise HTTPException(
                status_code=400,
                detail="YouTube temporarily restricted this server request. Try another platform or retry later.",
            )
        # Fallback for image / carousel posts (Pinterest, Instagram photos, X images)
        temp_dir = tempfile.mkdtemp(prefix="grabit_inspect_")
        try:
            files = run_gallery_dl(url, temp_dir)
            if not files:
                raise HTTPException(status_code=404, detail="No downloadable media found at this link.")
            video_exts = (".mp4", ".mov", ".webm", ".mkv")
            has_video = any(f.lower().endswith(video_exts) for f in files)
            return {
                "platform": platform,
                "media_type": "mixed" if len(files) > 1 else ("video" if has_video else "image"),
                "has_video": has_video,
                "title": f"{platform} Media ({len(files)} item{'s' if len(files) > 1 else ''})",
                "thumbnail": None,
                "duration": None,
                "items": [],
                "video_options": [],
                "audio_options": [{"value": "mp3-320", "label": "Audio MP3 • High (320 kbps)"}] if has_video else [],
            }
        except Exception:
            raise HTTPException(status_code=400, detail=f"Could not process link: {str(ydl_err)}")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


@app.post("/api/download")
def download_media(req: MediaRequest, background_tasks: BackgroundTasks):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Please provide a valid URL.")

    platform = detect_platform(url)
    temp_dir = tempfile.mkdtemp(prefix="grabit_")
    background_tasks.add_task(shutil.rmtree, temp_dir, True)

    quality = (req.quality or "best").lower()
    wants_audio = req.format_type == "audio" or quality.startswith("mp3") or quality == "m4a"
    out_tmpl = os.path.join(temp_dir, "%(title).80s_%(autonumber)s.%(ext)s")

    if wants_audio:
        if quality == "m4a":
            base_opts = {
                "format": "bestaudio[ext=m4a]/bestaudio/best",
                "outtmpl": out_tmpl,
                "quiet": True,
            }
        else:
            bitrate = "128" if "128" in quality else "320"
            base_opts = {
                "format": "bestaudio/best",
                "outtmpl": out_tmpl,
                "quiet": True,
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": bitrate,
                }],
            }
    else:
        height_match = re.match(r"^(\d+)p$", quality)
        if height_match:
            max_h = int(height_match.group(1))
            fmt_selector = (
                f"bestvideo[height<={max_h}][ext=mp4]+bestaudio[ext=m4a]/"
                f"bestvideo[height<={max_h}]+bestaudio/"
                f"best[height<={max_h}]/best"
            )
        else:
            fmt_selector = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"

        base_opts = {
            "format": fmt_selector,
            "merge_output_format": "mp4",
            "outtmpl": out_tmpl,
            "quiet": True,
        }

    ydl_opts = apply_platform_opts(base_opts, platform)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])
    except Exception as ydl_err:
        if platform == "YouTube" or wants_audio:
            raise HTTPException(status_code=400, detail=f"Download error: {str(ydl_err)}")

    files = sorted([f for f in glob.glob(f"{temp_dir}/**/*", recursive=True) if os.path.isfile(f)])

    # If yt-dlp didn't extract anything (e.g. image post or mixed photo/video carousel), use gallery-dl
    if not files and platform != "YouTube":
        try:
            files = run_gallery_dl(url, temp_dir)
        except Exception as gal_err:
            raise HTTPException(status_code=400, detail=f"Could not download media: {str(gal_err)}")

    if not files:
        raise HTTPException(status_code=404, detail="No downloadable files found for this link.")

    if len(files) == 1:
        return FileResponse(
            files[0],
            filename=os.path.basename(files[0]),
            media_type="application/octet-stream",
        )

    zip_base = os.path.join(temp_dir, "grabit_bundle")
    zip_path = shutil.make_archive(zip_base, "zip", temp_dir)
    return FileResponse(
        zip_path,
        filename="grabit_bundle.zip",
        media_type="application/zip",
    )
