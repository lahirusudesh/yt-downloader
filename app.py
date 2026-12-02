"""YouTube video / playlist downloader — a small local web app built on yt-dlp."""

import os
import threading
import uuid
from pathlib import Path

import yt_dlp
from flask import Flask, abort, jsonify, render_template, request, send_from_directory

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", BASE_DIR / "downloads")).resolve()
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)

# job_id -> dict with status/progress info. Guarded by JOBS_LOCK.
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()

QUALITIES = {"best", "2160", "1440", "1080", "720", "480", "360"}
AUDIO_FORMATS = {"mp3", "m4a", "opus", "wav"}


def _update(job_id: str, **fields) -> None:
    with JOBS_LOCK:
        JOBS[job_id].update(fields)


def build_options(job_id: str, mode: str, quality: str, audio_format: str,
                  playlist_items: str | None, job_dir: Path) -> dict:
    def progress_hook(d):
        info = d.get("info_dict") or {}
        idx = info.get("playlist_index")
        title = info.get("title")
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            _update(
                job_id,
                status="downloading",
                current_title=title,
                current_index=idx,
                percent=round(done / total * 100, 1) if total else None,
                speed=d.get("speed"),
                eta=d.get("eta"),
            )
        elif d["status"] == "finished":
            _update(job_id, status="processing", percent=100.0, current_title=title)

    def postprocessor_hook(d):
        if d["status"] == "finished" and d.get("postprocessor") == "MoveFiles":
            path = d["info_dict"].get("filepath")
            if path:
                with JOBS_LOCK:
                    rel = Path(path).resolve().relative_to(DOWNLOAD_DIR).as_posix()
                    if rel not in JOBS[job_id]["files"]:
                        JOBS[job_id]["files"].append(rel)
                        JOBS[job_id]["completed"] = len(JOBS[job_id]["files"])

    opts = {
        # Playlist entries go into a "<playlist title>/" subfolder, numbered.
        # (single videos get an empty folder name, i.e. saved directly in job_dir).
        "outtmpl": str(job_dir) + "/%(playlist_title|)s/"
                   "%(playlist_index&{:03d} - |)s%(title).150B [%(id)s].%(ext)s",
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
        "ignoreerrors": True,      # skip private/removed videos in playlists
        "noprogress": True,
        "quiet": True,
        "no_warnings": True,
        "windowsfilenames": True,
        "concurrent_fragment_downloads": 4,
    }
    if playlist_items:
        opts["playlist_items"] = playlist_items

    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": audio_format,
             "preferredquality": "192"},
            {"key": "FFmpegMetadata"},
            {"key": "EmbedThumbnail"},
        ]
        opts["writethumbnail"] = True
    else:
        height = "" if quality == "best" else f"[height<={quality}]"
        opts["format"] = f"bv*{height}+ba/b{height}/best"
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [{"key": "FFmpegMetadata"}]
    return opts


def run_job(job_id: str, url: str, opts: dict) -> None:
    try:
        # Quick flat lookup so the UI can show "3 / 25" for playlists.
        flat = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist"}
        if opts.get("playlist_items"):
            flat["playlist_items"] = opts["playlist_items"]
        with yt_dlp.YoutubeDL(flat) as ydl:
            info = ydl.extract_info(url, download=False)
        is_playlist = info.get("_type") == "playlist"
        _update(job_id, title=info.get("title"), is_playlist=is_playlist,
                total=len([e for e in info.get("entries") or [] if e]) if is_playlist else 1)

        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        with JOBS_LOCK:
            job = JOBS[job_id]
            job["status"] = "done" if job["files"] else "error"
            if not job["files"]:
                job["error"] = "Nothing was downloaded (video unavailable or blocked?)"
    except Exception as exc:  # noqa: BLE001 — report any failure to the UI
        _update(job_id, status="error", error=str(exc))


@app.get("/")
def index():
    return render_template("index.html", download_dir=str(DOWNLOAD_DIR))


@app.post("/api/info")
def api_info():
    url = (request.json or {}).get("url", "").strip()
    if not url:
        return jsonify(error="Please enter a URL"), 400
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True,
                               "extract_flat": "in_playlist"}) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:  # noqa: BLE001
        return jsonify(error=str(exc)), 400

    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        thumbs = info.get("thumbnails") or []
        return jsonify(
            type="playlist",
            title=info.get("title"),
            uploader=info.get("uploader") or info.get("channel"),
            thumbnail=thumbs[-1]["url"] if thumbs else None,
            count=len(entries),
            entries=[{"index": i + 1, "title": e.get("title"),
                      "duration": e.get("duration")} for i, e in enumerate(entries)],
        )
    return jsonify(
        type="video",
        title=info.get("title"),
        uploader=info.get("uploader") or info.get("channel"),
        thumbnail=info.get("thumbnail"),
        duration=info.get("duration"),
    )


@app.post("/api/download")
def api_download():
    data = request.json or {}
    url = data.get("url", "").strip()
    mode = data.get("mode", "video")
    quality = str(data.get("quality", "best"))
    audio_format = data.get("audio_format", "mp3")
    playlist_items = (data.get("playlist_items") or "").strip() or None

    if not url:
        return jsonify(error="Please enter a URL"), 400
    if mode not in ("video", "audio") or quality not in QUALITIES \
            or audio_format not in AUDIO_FORMATS:
        return jsonify(error="Invalid options"), 400
    if playlist_items and not all(c in "0123456789,-: " for c in playlist_items):
        return jsonify(error="Playlist items must look like 1-5,8,10"), 400

    job_id = uuid.uuid4().hex[:12]
    job_dir = DOWNLOAD_DIR / job_id
    with JOBS_LOCK:
        JOBS[job_id] = {"id": job_id, "url": url, "status": "starting", "files": [],
                        "completed": 0, "total": None, "percent": 0.0}
    opts = build_options(job_id, mode, quality, audio_format, playlist_items, job_dir)
    threading.Thread(target=run_job, args=(job_id, url, opts), daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/jobs/<job_id>")
def api_job(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            abort(404)
        return jsonify(job)


@app.get("/files/<path:relpath>")
def files(relpath):
    return send_from_directory(DOWNLOAD_DIR, relpath, as_attachment=True)


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    print(f"YouTube Downloader running at http://{host}:{port}")
    print(f"Files are saved to {DOWNLOAD_DIR}")
    app.run(host=host, port=port, debug=False, threaded=True)
