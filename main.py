import os
import re
import glob
import base64
import shutil
import tempfile
import subprocess
from typing import Optional, List
from urllib.parse import urlparse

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
    format_type: str = "auto"
    quality: Optional[str] = "best"
    selected_indices: Optional[List[int]] = None  # 1-based indices from previews


def detect_platform(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if "tiktok.com" in host:
        return "TikTok"
    if "instagram.com" in host:
        return "Instagram"
    if "pinterest." in host or "pin.it" in host:
        return "Pinterest"
    if "twitter.com" in host or "x.com" in host:
        return "X / Twitter"
    return "Web"


def format_duration(seconds: Optional[float]) -> Optional[str]:
    if not seconds:
        return None
    total = int(seconds)
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def extract_quality_options(info: dict) -> tuple[List[dict], List[dict]]:
    formats = info.get("formats") or []
    heights = set()
    for f in formats:
        h = f.get("height")
        vcodec = f.get("vcodec")
        if h and vcodec and vcodec != "none" and h >= 144:
            heights.add(int(h))

    standard_tiers = [2160, 1440, 1280, 1080, 960, 720, 640, 480, 416, 360, 240]
    available_heights = sorted(
        [h for h in heights if h in standard_tiers] or list(heights),
        reverse=True,
    )

    video_options = [{"value": "best", "label": "Best Available HD (MP4)"}]
    for h in available_heights:
        if h >= 2160:
            tag = "4K MP4"
        elif h >= 1440:
            tag = "2K MP4"
        elif h >= 1080:
            tag = "HD MP4"
        else:
            tag = "SD MP4"
        video_options.append({"value": f"{h}p", "label": f"{h}p ({tag})"})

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


def build_all_previews(files: List[str], max_items: int = 40) -> List[dict]:
    image_exts = (".jpg", ".jpeg", ".png", ".webp")
    video_exts = (".mp4", ".mov", ".webm", ".mkv")
    previews = []

    for idx, f in enumerate(files[:max_items]):
        lower = f.lower()
        name = os.path.basename(f)
        if lower.endswith(image_exts):
            thumb_path = f"{f}_thumb.jpg"
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-i", f, "-vf", "scale=360:-1", "-q:v", "6", thumb_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
                target = thumb_path if os.path.exists(thumb_path) else f
            except Exception:
                target = f

            if os.path.getsize(target) <= 1_500_000:
                with open(target, "rb") as img_file:
                    encoded = base64.b64encode(img_file.read()).decode("ascii")
                previews.append({
                    "index": idx + 1,
                    "type": "image",
                    "filename": name,
                    "src": f"data:image/jpeg;base64,{encoded}",
                })
        elif lower.endswith(video_exts):
            thumb_path = f"{f}_vthumb.jpg"
            src_data = None
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-i", f, "-ss", "00:00:00.5", "-vframes", "1", "-vf", "scale=360:-1", "-q:v", "6", thumb_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
                if os.path.exists(thumb_path):
                    with open(thumb_path, "rb") as img_file:
                        encoded = base64.b64encode(img_file.read()).decode("ascii")
                    src_data = f"data:image/jpeg;base64,{encoded}"
            except Exception:
                pass
            previews.append({
                "index": idx + 1,
                "type": "video",
                "filename": name,
                "src": src_data,
            })

    return previews


@app.get("/")
def health_check():
    return {"status": "online", "service": "Grabit API"}


@app.post("/api/inspect")
def inspect_media(req: MediaRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Please provide a valid URL.")

    platform = detect_platform(url)
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            entries = info.get("entries") if "entries" in info else None
            if entries:
                first = entries[0]
                video_options, audio_options = extract_quality_options(first)
                previews = [
                    {
                        "index": i + 1,
                        "type": "video",
                        "filename": e.get("title") or f"Video {i + 1}",
                        "src": e.get("thumbnail"),
                    }
                    for i, e in enumerate(entries)
                ]
                return {
                    "platform": platform,
                    "media_type": "mixed",
                    "has_video": True,
                    "item_count": len(entries),
                    "title": info.get("title") or first.get("title") or f"{platform} Post",
                    "thumbnail": first.get("thumbnail"),
                    "previews": previews,
                    "duration": format_duration(first.get("duration")),
                    "video_options": video_options,
                    "audio_options": audio_options,
                }

            video_options, audio_options = extract_quality_options(info)
            thumb = info.get("thumbnail")
            return {
                "platform": platform,
                "media_type": "video",
                "has_video": True,
                "item_count": 1,
                "title": info.get("title") or f"{platform} Video",
                "thumbnail": thumb,
                "previews": [{"index": 1, "type": "video", "filename": info.get("title") or "Video", "src": thumb}],
                "duration": format_duration(info.get("duration")),
                "video_options": video_options,
                "audio_options": audio_options,
            }
    except Exception as ydl_err:
        temp_dir = tempfile.mkdtemp(prefix="grabit_inspect_")
        try:
            files = run_gallery_dl(url, temp_dir)
            if not files:
                raise HTTPException(status_code=404, detail="No downloadable media found at this link.")
            video_exts = (".mp4", ".mov", ".webm", ".mkv")
            has_video = any(f.lower().endswith(video_exts) for f in files)
            previews = build_all_previews(files)
            first_thumb = next((p["src"] for p in previews if p.get("src")), None)
            return {
                "platform": platform,
                "media_type": "mixed" if len(files) > 1 else ("video" if has_video else "image"),
                "has_video": has_video,
                "item_count": len(files),
                "title": f"{platform} Media ({len(files)} item{'s' if len(files) > 1 else ''})",
                "thumbnail": first_thumb,
                "previews": previews,
                "duration": None,
                "video_options": [{"value": "best", "label": "Best Available HD (MP4)"}] if has_video else [],
                "audio_options": [
                    {"value": "mp3-320", "label": "Audio MP3 • High (320 kbps)"},
                    {"value": "mp3-128", "label": "Audio MP3 • Standard (128 kbps)"},
                    {"value": "m4a", "label": "Audio M4A • Original Stream"},
                ] if has_video else [],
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

    try:
        with yt_dlp.YoutubeDL(base_opts) as ydl:
            ydl.download([url])
    except Exception as ydl_err:
        if wants_audio:
            raise HTTPException(status_code=400, detail=f"Audio extraction error: {str(ydl_err)}")

    files = sorted([f for f in glob.glob(f"{temp_dir}/**/*", recursive=True) if os.path.isfile(f)])

    if not files:
        try:
            files = run_gallery_dl(url, temp_dir)
        except Exception as gal_err:
            raise HTTPException(status_code=400, detail=f"Could not download media: {str(gal_err)}")

    # Filter to user-selected media items if specific indices were chosen
    if req.selected_indices and len(req.selected_indices) > 0 and len(files) > 1:
        picked = []
        for idx in req.selected_indices:
            pos = idx - 1
            if 0 <= pos < len(files) and files[pos] not in picked:
                picked.append(files[pos])
        if picked:
            files = picked

    if not files:
        raise HTTPException(status_code=404, detail="No downloadable files found for this link.")

    if len(files) == 1:
        return FileResponse(
            files[0],
            filename=os.path.basename(files[0]),
            media_type="application/octet-stream",
        )

    zip_stage = tempfile.mkdtemp(prefix="grabit_zip_")
    background_tasks.add_task(shutil.rmtree, zip_stage, True)
    for f in files:
        shutil.copy2(f, os.path.join(zip_stage, os.path.basename(f)))

    zip_base = os.path.join(temp_dir, "grabit_selected")
    zip_path = shutil.make_archive(zip_base, "zip", zip_stage)
    return FileResponse(
        zip_path,
        filename="grabit_selected.zip",
        media_type="application/zip",
    )
