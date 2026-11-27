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

app = FastAPI(title="MediaVault API")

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
    format_type: str = "best"
    quality: Optional[str] = "best"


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
    if platform == "YouTube":
        opts["extractor_args"] = {
            "youtube": {
                "player_client": ["tv_embedded", "android", "web_safari"]
            }
        }
        opts["remote_components"] = ["ejs:github"]
        opts["http_headers"] = {
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 13; Pixel 7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Mobile Safari/537.36"
            )
        }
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

    return {
        "platform": "Telegram",
        "title": title,
        "thumbnail": items[0]["url"],
        "duration": None,
        "is_telegram": True,
        "items": items,
        "video_options": [],
        "audio_options": [],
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
        video_options.append({
            "value": f"{h}p",
            "label": f"{h}p ({tag} MP4)",
        })

    audio_options = [
        {"value": "mp3-320", "label": "Audio MP3 • High (320 kbps)"},
        {"value": "mp3-128", "label": "Audio MP3 • Standard (128 kbps)"},
        {"value": "m4a", "label": "Audio M4A • Original Stream"},
    ]
    return video_options, audio_options


@app.get("/")
def health_check():
    return {"status": "online", "service": "MediaVault API"}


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
            if "entries" in info and info["entries"]:
                info = info["entries"][0]

            video_options, audio_options = extract_quality_options(info)
            return {
                "platform": platform,
                "title": info.get("title") or f"{platform} Media",
                "thumbnail": info.get("thumbnail"),
                "duration": format_duration(info.get("duration")),
                "is_telegram": False,
                "items": [],
                "video_options": video_options,
                "audio_options": audio_options,
            }
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not inspect link: {str(e)}")


@app.post("/api/download")
def download_media(req: MediaRequest, background_tasks: BackgroundTasks):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Please provide a valid URL.")

    platform = detect_platform(url)
    temp_dir = tempfile.mkdtemp(prefix="mediavault_")
    background_tasks.add_task(shutil.rmtree, temp_dir, True)

    try:
        if req.format_type == "images":
            subprocess.run(
                ["gallery-dl", "--dest", temp_dir, "--no-mtime", url],
                check=True,
                timeout=90,
            )
            files = [f for f in glob.glob(f"{temp_dir}/**/*", recursive=True) if os.path.isfile(f)]
            if not files:
                raise HTTPException(status_code=404, detail="No images found for this link.")
            if len(files) == 1:
                return FileResponse(files[0], filename=os.path.basename(files[0]))
            zip_base = os.path.join(temp_dir, "mediavault_photos")
            zip_path = shutil.make_archive(zip_base, "zip", temp_dir)
            return FileResponse(zip_path, filename="mediavault_photos.zip", media_type="application/zip")

        quality = (req.quality or "best").lower()
        out_tmpl = os.path.join(temp_dir, "%(title).80s.%(ext)s")

        if req.format_type == "audio" or quality.startswith("mp3") or quality == "m4a":
            if quality == "m4a":
                base_opts = {
                    "format": "bestaudio[ext=m4a]/bestaudio/best",
                    "outtmpl": out_tmpl,
                    "noplaylist": True,
                    "quiet": True,
                }
            else:
                bitrate = "128" if "128" in quality else "320"
                base_opts = {
                    "format": "bestaudio/best",
                    "outtmpl": out_tmpl,
                    "noplaylist": True,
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
                "noplaylist": True,
                "quiet": True,
            }

        ydl_opts = apply_platform_opts(base_opts, platform)

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])

        files = [f for f in glob.glob(f"{temp_dir}/*") if os.path.isfile(f)]
        if not files:
            raise HTTPException(status_code=500, detail="Download failed to produce an output file.")

        target_file = files[0]
        return FileResponse(
            target_file,
            filename=os.path.basename(target_file),
            media_type="application/octet-stream",
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Download error: {str(e)}")
