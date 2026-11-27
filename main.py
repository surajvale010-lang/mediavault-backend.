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
    format_type: str = "best"        # "best" | "images" | "audio"
    quality: Optional[str] = "best"  # e.g., "1080p", "720p", "480p", "360p", "mp3-320", "mp3-128", "m4a"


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
        {"
    
