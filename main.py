import re
import uuid
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yt_dlp
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI(title="MediaVault API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

TEMP_DIR = Path("/tmp/media_downloads")
TEMP_DIR.mkdir(parents=True, exist_ok=True)


class MediaRequest(BaseModel):
    url: str
    format_type: str = "best"


def detect_platform(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if "youtube.com" in host or "youtu.be" in host:
        return "youtube"
    if "instagram.com" in host:
        return "instagram"
    if "twitter.com" in host or "x.com" in host:
        return "twitter"
    if "tiktok.com" in host:
        return "tiktok"
    if "pinterest." in host or "pin.it" in host:
        return "pinterest"
    if "t.me" in host or "telegram." in host:
        return "telegram"
    return "unknown"


def cleanup_path(path: Path):
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    elif path.exists():
        path.unlink(missing_ok=True)


async def extract_telegram_public(url: str) -> dict:
    clean_url = url.split("?")[0]
    embed_url = f"{clean_url}?embed=1"
    async with httpx.AsyncClient(follow_redirects=True, timeout=15) as client:
        resp = await client.get(embed_url, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Ensure the Telegram channel is public.")

    soup = BeautifulSoup(resp.text, "html.parser")
    media_items = []

    for video in soup.find_all("video"):
        src = video.get("src")
        if src:
            media_items.append({"type": "video", "url": src})

    for photo in soup.select(".tgme_widget_message_photo_wrap"):
        style = photo.get("style", "")
        match = re.search(r"url\(['\"]?(.*?)['\"]?\)", style)
        if match:
            media_items.append({"type": "image", "url": match.group(1)})

    if not media_items:
        raise HTTPException(status_code=404, detail="No downloadable media found in this post.")

    return {"platform": "telegram", "items": media_items}


@app.get("/")
def health_check():
    return {"status": "online", "service": "MediaVault API"}


@app.post("/api/inspect")
async def inspect_url(req: MediaRequest):
    platform = detect_platform(req.url)
    if platform == "unknown":
        raise HTTPException(status_code=400, detail="Unsupported link.")

    if platform == "telegram":
        return await extract_telegram_public(req.url)

    ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(req.url, download=False)
            return {
                "platform": platform,
                "title": info.get("title", "Media File"),
                "thumbnail": info.get("thumbnail"),
                "duration": info.get("duration"),
                "has_video": True,
            }
    except Exception:
        return {
            "platform": platform,
            "title": f"{platform.capitalize()} Post Media",
            "thumbnail": None,
            "has_video": False,
        }


@app.post("/api/download")
async def download_media(req: MediaRequest, background_tasks: BackgroundTasks):
    platform = detect_platform(req.url)
    job_id = str(uuid.uuid4())
    job_dir = TEMP_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    if req.format_type == "images" or platform == "pinterest":
        cmd = ["gallery-dl", "-d", str(job_dir), req.url]
        subprocess.run(cmd, capture_output=True, text=True)
        files = [f for f in job_dir.rglob("*") if f.is_file()]

        if files:
            if len(files) == 1:
                background_tasks.add_task(cleanup_path, job_dir)
                return FileResponse(files[0], filename=files[0].name)
            zip_path = shutil.make_archive(str(TEMP_DIR / job_id), "zip", job_dir)
            background_tasks.add_task(cleanup_path, job_dir)
            background_tasks.add_task(cleanup_path, Path(zip_path))
            return FileResponse(zip_path, filename=f"{platform}_carousel.zip")

    out_template = str(job_dir / "%(title).60s.%(ext)s")
    ydl_opts = {"outtmpl": out_template, "quiet": True, "noplaylist": True}

    if req.format_type == "audio":
        ydl_opts.update({
            "format": "bestaudio/best",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        })
    else:
        ydl_opts.update({
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "merge_output_format": "mp4",
        })

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([req.url])

        files = [f for f in job_dir.iterdir() if f.is_file()]
        if not files:
            raise HTTPException(status_code=404, detail="No media extracted.")

        target_file = files[0]
        background_tasks.add_task(cleanup_path, job_dir)
        return FileResponse(target_file, filename=target_file.name)
    except Exception as e:
        cleanup_path(job_dir)
        raise HTTPException(status_code=500, detail=f"Extraction failed: {str(e)}")
                 
