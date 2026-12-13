"""YouTube video / playlist downloader — a small local web app built on yt-dlp.

Every download is a job in a queue: a few run at once, each can be paused, resumed or
cancelled, and the job list is saved to disk so it survives a page refresh or a restart.
Videos that were already downloaded (in the same form) are skipped unless asked again.
"""

import glob
import json
import os
import platform
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

import yt_dlp
from flask import Flask, abort, jsonify, render_template, request, send_file
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.utils import DownloadCancelled

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
JOBS_FILE = DATA_DIR / "jobs.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
DEFAULT_DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", BASE_DIR / "downloads")).resolve()

app = Flask(__name__)

QUALITY_LADDER = ["best", "2160", "1440", "1080", "720", "480", "360", "240", "144"]
QUALITIES = set(QUALITY_LADDER)
AUDIO_LABELS = {"mp3": "MP3", "m4a": "M4A", "opus": "Opus", "wav": "WAV"}
AUDIO_FORMATS = set(AUDIO_LABELS)
AUDIO_KBPS = 192  # bitrate used when audio has to be re-encoded (see build_options)
MAX_CONCURRENT_LIMIT = 5

# File-name styles offered in Settings: key -> (label, yt-dlp template).
# Playlist downloads also get "<playlist title>/NNN - " in front.
NAME_PATTERNS = {
    "title_id": ("Title [video id]", "%(title).150B [%(id)s].%(ext)s"),
    "title": ("Title", "%(title).150B.%(ext)s"),
    "channel_title": ("Channel - Title", "%(uploader,channel|Unknown).60B - %(title).150B.%(ext)s"),
    "date_title": ("Upload date - Title", "%(upload_date>%Y-%m-%d)s - %(title).150B.%(ext)s"),
}

SETTINGS = {"save_dir": str(DEFAULT_DOWNLOAD_DIR), "name_pattern": "title_id", "max_concurrent": 2}

# job_id -> job dict (see new_job). LOCK guards JOBS, RUNTIME, SETTINGS and REV.
# Never call save_jobs() while holding LOCK (save_jobs takes SAVE_LOCK, then LOCK).
JOBS: dict[str, dict] = {}
RUNTIME: dict[str, dict] = {}  # job_id -> {"stop": None | "pause" | "cancel"} while a job runs
LOCK = threading.RLock()
SAVE_LOCK = threading.Lock()
REV = 0  # bumped on every job change, so the page only fetches what changed

ACTIVE = {"queued", "starting", "downloading", "processing"}
RUNNING = {"starting", "downloading", "processing"}
FINISHED = {"done", "error", "cancelled"}
# Live-only fields: not written to disk. Keys starting with "_" are also never sent to the page.
TRANSIENT = {"speed", "eta", "current_title", "current_index", "stopping"}

# url -> (time fetched, /api/formats result). Format lists go stale, so entries expire.
FORMATS_CACHE: dict[str, tuple[float, dict]] = {}
FORMATS_CACHE_LOCK = threading.Lock()
FORMATS_TTL = 30 * 60


class JobStopped(DownloadCancelled):
    """Raised from yt-dlp hooks to stop a job that was paused or cancelled."""
    msg = "Stopped by the user"


class SetFields(PostProcessor):
    """Sets info fields before the file name is made: a video picked from a playlist
    gets the playlist's folder and number, like a whole-playlist download would."""

    def __init__(self, fields: dict):
        super().__init__(None)
        self._fields = fields

    def run(self, info):
        info.update(self._fields)
        return [], info


class JobLogger:
    """Collects yt-dlp's error messages for a job, so the page can say why something failed."""

    def __init__(self, job_id: str):
        self.job_id = job_id

    def debug(self, msg):
        pass

    info = warning = debug

    def error(self, msg):
        msg = str(msg).removeprefix("ERROR: ").strip()
        with LOCK:
            job = JOBS.get(self.job_id)
            if job is not None:
                job["errors"] = (job.get("errors") or [])[-19:] + [msg]


# ---------------------------------------------------------------- state & persistence

def _touch(job: dict) -> None:
    """Mark a job as changed. Call with LOCK held."""
    global REV
    REV += 1
    job["rev"] = REV


def _update(job_id: str, **fields) -> None:
    with LOCK:
        job = JOBS.get(job_id)
        if job is not None:
            job.update(fields)
            _touch(job)


def save_jobs() -> None:
    with SAVE_LOCK:
        with LOCK:
            data = json.dumps([{k: v for k, v in job.items() if k not in TRANSIENT}
                               for job in JOBS.values()], indent=1)
        tmp = JOBS_FILE.with_suffix(".tmp")
        tmp.write_text(data, encoding="utf-8")
        os.replace(tmp, JOBS_FILE)


def save_settings() -> None:
    with LOCK:
        data = json.dumps(SETTINGS, indent=1)
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, SETTINGS_FILE)


def load_state() -> None:
    global REV
    if SETTINGS_FILE.exists():
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(saved.get("save_dir"), str) and os.path.isabs(saved["save_dir"]):
                SETTINGS["save_dir"] = saved["save_dir"]
            if saved.get("name_pattern") in NAME_PATTERNS:
                SETTINGS["name_pattern"] = saved["name_pattern"]
            if isinstance(saved.get("max_concurrent"), int):
                SETTINGS["max_concurrent"] = min(max(saved["max_concurrent"], 1), MAX_CONCURRENT_LIMIT)
        except (OSError, ValueError) as exc:
            print(f"Ignoring unreadable {SETTINGS_FILE}: {exc}")
    try:
        Path(SETTINGS["save_dir"]).mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # e.g. a drive that is no longer there
        print(f"Can't use save folder {SETTINGS['save_dir']} ({exc}); using {DEFAULT_DOWNLOAD_DIR}")
        SETTINGS["save_dir"] = str(DEFAULT_DOWNLOAD_DIR)
        DEFAULT_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    if JOBS_FILE.exists():
        try:
            jobs = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"Ignoring unreadable {JOBS_FILE} (kept as .bad): {exc}")
            JOBS_FILE.replace(JOBS_FILE.with_suffix(".bad"))
            jobs = []
        for job in jobs:
            # Hidden jobs only remember files for duplicate checks; drop them once those are gone.
            if job.get("hidden") and not any(os.path.exists(f["path"]) for f in job["files"]):
                continue
            if job["status"] in ACTIVE:  # the app stopped while this was queued or running
                job["status"], job["interrupted"] = "paused", True
            REV += 1
            job["rev"] = REV
            JOBS[job["id"]] = job


def public(job: dict) -> dict:
    """The job as the page sees it: no internal fields, plus whether each file still exists."""
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    out["files"] = [{**f, "missing": not os.path.exists(f["path"])} for f in job["files"]]
    out["existing"] = [{**f, "missing": not os.path.exists(f["path"])} for f in job["existing"]]
    return out


def find_file(fid: str) -> dict | None:
    with LOCK:
        for job in JOBS.values():
            for f in job["files"] + job["existing"]:
                if f["fid"] == fid:
                    return dict(f)
    return None


def kind_of(params: dict) -> str:
    """What a download produces, for duplicate checks: 'video' or 'audio:<format>'."""
    return "video" if params["mode"] == "video" else f"audio:{params['audio_format']}"


def find_existing(video_id: str, kind: str) -> dict | None:
    """The newest downloaded file of this video in this form that is still on disk."""
    best, best_time = None, -1.0
    with LOCK:
        for job in JOBS.values():
            for f in job["files"]:
                if (f["video_id"] == video_id and f["kind"] == kind and job["created"] > best_time
                        and os.path.exists(f["path"])):
                    best, best_time = f, job["created"]
    return best


def have_map() -> dict[str, dict[str, str]]:
    """video_id -> {kind: quality label} for every downloaded file still on disk."""
    have: dict[str, dict[str, str]] = {}
    with LOCK:
        files = [f for job in sorted(JOBS.values(), key=lambda j: j["created"]) for f in job["files"]]
    for f in files:
        if f["video_id"] and os.path.exists(f["path"]):
            have.setdefault(f["video_id"], {})[f["kind"]] = f["label"]
    return have


# ---------------------------------------------------------------- formats & sizes

def video_format(quality: str) -> str:
    """yt-dlp format spec for 'best video up to <quality>p, merged with best audio'."""
    height = "" if quality == "best" else f"[height<={quality}]"
    return f"bv*{height}+ba/b{height}/best"


def _size_of(fmt: dict) -> tuple[int | None, bool]:
    """(bytes, is_estimate) for a selected format, summing video+audio when merged."""
    total, approx = 0, False
    for part in fmt.get("requested_formats") or [fmt]:
        size = part.get("filesize")
        if size is None:
            size, approx = part.get("filesize_approx"), True
        if size is None:
            return None, True
        total += size
    return total, approx


def _quality_label(height, fps) -> str:
    return f"{height}p{round(fps) if fps and fps > 30 else ''}" if height else "Best"


def describe_formats(ydl: yt_dlp.YoutubeDL, info: dict) -> dict:
    """The video qualities this video really has, and the output size of each choice.

    Uses yt-dlp's own format selector with the same specs as a real download, so the
    sizes match what gets downloaded.
    """
    formats = info.get("formats") or []
    ctx = {
        "formats": formats,
        "has_merged_format": any("none" not in (f.get("acodec"), f.get("vcodec")) for f in formats),
        "incomplete_formats": (all(f.get("vcodec") == "none" for f in formats)
                               or all(f.get("acodec") == "none" for f in formats)),
    }

    def select(spec: str) -> dict | None:
        return next(iter(ydl.build_format_selector(spec)(ctx)), None)

    # Several ladder steps often pick the same format (a 1080p video gives the same
    # result for "best", 2160 and 1440): list each distinct choice once, best first.
    options, resolve, seen = [], {}, {}
    for quality in QUALITY_LADDER:
        fmt = select(video_format(quality))
        if not fmt:
            continue
        key = fmt.get("format_id")
        if key not in seen:
            seen[key] = quality
            size, approx = _size_of(fmt)
            options.append({"quality": quality, "label": _quality_label(fmt.get("height"), fmt.get("fps")),
                            "size": size, "approx": approx})
        resolve[quality] = seen[key]

    # Audio only: m4a / opus are copied when the source already has that codec;
    # anything else is re-encoded, so its size is estimated from the bitrate.
    audio = {}
    duration = info.get("duration")
    src = select("bestaudio/best")
    if src:
        src_size, _ = _size_of(src)
        acodec = (src.get("acodec") or "").lower()
        encoded = round(duration * AUDIO_KBPS * 1000 / 8) if duration else None
        copied = {"mp3": acodec == "mp3", "m4a": acodec.startswith("mp4a"), "opus": acodec == "opus"}
        # Always "approx": the embedded cover art adds to the file (a few hundred KB).
        for fmt_name, is_copy in copied.items():
            audio[fmt_name] = {"size": src_size if is_copy else encoded, "approx": True}
        rate = (src.get("asr") or 48000) * (src.get("audio_channels") or 2) * 2  # 16-bit PCM
        audio["wav"] = {"size": round(duration * rate) if duration else None, "approx": True}

    return {"duration": duration, "video": options, "resolve": resolve, "audio": audio}


# ---------------------------------------------------------------- running jobs

def _check_stop(job_id: str) -> None:
    with LOCK:
        if (RUNTIME.get(job_id) or {}).get("stop"):
            raise JobStopped()


def build_options(job: dict) -> dict:
    job_id, params = job["id"], job["params"]
    kind = kind_of(params)

    def progress_hook(d):
        _check_stop(job_id)  # pause / cancel take effect here
        info = d.get("info_dict") or {}
        with LOCK:
            job = JOBS[job_id]
            partials = job.setdefault("_partials", [])
            for p in (d.get("tmpfilename"), d.get("filename")):
                if p and os.path.normpath(p) not in partials:
                    partials.append(os.path.normpath(p))
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                job.update(status="downloading", current_title=info.get("title"),
                           current_index=info.get("playlist_index"),
                           percent=round(done / total * 100, 1) if total else None,
                           speed=d.get("speed"), eta=d.get("eta"))
            elif d["status"] == "finished":
                job.update(status="processing", percent=100.0, current_title=info.get("title"))
            _touch(job)

    def postprocessor_hook(d):
        if d["status"] != "finished" or d.get("postprocessor") != "MoveFiles":
            return
        info = d["info_dict"]
        path = info.get("filepath")
        if not path:
            return
        path = str(Path(path).resolve())
        label = (_quality_label(info.get("height"), info.get("fps")) if kind == "video"
                 else AUDIO_LABELS[params["audio_format"]])
        with LOCK:
            job = JOBS[job_id]
            record = next((f for f in job["files"] if f["path"] == path), None)
            if record is None:
                record = {"fid": uuid.uuid4().hex[:12], "path": path, "name": Path(path).name,
                          "video_id": info.get("id"), "kind": kind, "label": label, "job_id": job_id}
                job["files"].append(record)
            record["size"] = os.path.getsize(path) if os.path.exists(path) else None
            job["_partials"] = [p for p in job.get("_partials", []) if p != path]
            job["completed"] = len(job["files"]) + len(job["existing"])
            _touch(job)
        save_jobs()

    def match_filter(info, *, incomplete=False):
        """Skip videos already downloaded in this form (unless 'download again')."""
        _check_stop(job_id)
        video_id = info.get("id")
        if params.get("force") or not video_id:
            return None
        found = find_existing(video_id, kind)
        if found is None:
            return None
        if found["job_id"] == job_id:  # finished earlier in this same job (resumed)
            return "already downloaded by this job"
        with LOCK:
            job = JOBS[job_id]
            if not any(f["fid"] == found["fid"] for f in job["existing"]):
                job["existing"].append(dict(found))
                job["completed"] = len(job["files"]) + len(job["existing"])
                _touch(job)
        return "already downloaded"

    # Escape % in the folder path, since outtmpl treats it as a template.
    save_dir = params["save_dir"].replace("%", "%%")
    opts = {
        # Playlist entries go into a "<playlist title>/" subfolder, numbered.
        # (single videos get an empty folder name, i.e. saved directly in the save folder).
        "outtmpl": save_dir + "/%(playlist_title|)s/%(playlist_index&{:03d} - |)s"
                   + NAME_PATTERNS[params["name_pattern"]][1],
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
        "match_filter": match_filter,
        "logger": JobLogger(job_id),
        "ignoreerrors": True,      # skip private/removed videos in playlists
        "noprogress": True,
        "quiet": True,
        "no_warnings": True,
        "windowsfilenames": True,
        "concurrent_fragment_downloads": 4,
    }
    if params.get("force"):
        opts["overwrites"] = True
    if params["single"]:
        opts["noplaylist"] = True  # only this video, even if the URL also names a playlist
    elif params.get("playlist_items"):
        opts["playlist_items"] = params["playlist_items"]

    if params["mode"] == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": params["audio_format"],
             "preferredquality": str(AUDIO_KBPS)},
            {"key": "FFmpegMetadata"},
        ]
        if params["audio_format"] != "wav":  # WAV can't hold cover art
            opts["postprocessors"].append({"key": "EmbedThumbnail"})  # opus needs mutagen
            opts["writethumbnail"] = True
    else:
        opts["format"] = video_format(params["quality"])
        opts["merge_output_format"] = "mp4"
        opts["postprocessors"] = [{"key": "FFmpegMetadata"}]
    return opts


def _delete_partials(job_id: str) -> None:
    """Remove a stopped job's unfinished files (.part, fragments, not-yet-merged streams)."""
    with LOCK:
        job = JOBS[job_id]
        partials = list(job.get("_partials", []))
        finished = {os.path.realpath(f["path"]) for j in JOBS.values() for f in j["files"]}
        job["_partials"] = []
    for p in partials:
        for candidate in [p, p + ".part", p + ".ytdl", *glob.glob(glob.escape(p) + ".part-Frag*"),
                          *glob.glob(glob.escape(p) + "-Frag*")]:
            # Never touch a finished download, even one this job's names happen to match.
            if os.path.realpath(candidate) not in finished and os.path.isfile(candidate):
                try:
                    os.remove(candidate)
                except OSError:
                    pass


def run_job(job_id: str) -> None:
    try:
        with LOCK:
            job = JOBS[job_id]
            params = dict(job["params"])
            need_lookup = job.get("total") is None
        if need_lookup:
            # Quick flat lookup so the page can show the title and "3 / 25" for playlists.
            flat = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist"}
            if params["single"]:
                flat["noplaylist"] = True
            elif params.get("playlist_items"):
                flat["playlist_items"] = params["playlist_items"]
            with yt_dlp.YoutubeDL(flat) as ydl:
                info = ydl.extract_info(params["url"], download=False)
            is_playlist = info.get("_type") == "playlist"
            with LOCK:
                job["title"] = job.get("title") or info.get("title")
                job["is_playlist"] = is_playlist
                job["total"] = len([e for e in info.get("entries") or [] if e]) if is_playlist else 1
                _touch(job)
            save_jobs()
        _check_stop(job_id)

        with LOCK:
            opts = build_options(job)
        with yt_dlp.YoutubeDL(opts) as ydl:
            if params["single"] and params.get("playlist_title"):
                ydl.add_post_processor(SetFields({"playlist_title": params["playlist_title"],
                                                  "playlist_index": params.get("playlist_index")}),
                                       when="pre_process")
            ydl.download([params["url"]])

        with LOCK:
            stop = (RUNTIME.get(job_id) or {}).get("stop")
            if stop == "cancel":
                job["status"] = "cancelled"
            elif job["files"] or job["existing"]:
                job["status"] = "done"
            else:
                job["status"] = "error"
                job["error"] = (job.get("errors") or ["Nothing was downloaded (video unavailable or blocked?)"])[-1]
    except JobStopped:
        with LOCK:
            stop = (RUNTIME.get(job_id) or {}).get("stop")
            job["status"] = "cancelled" if stop == "cancel" else "paused"
        if stop == "cancel":
            _delete_partials(job_id)
    except Exception as exc:  # noqa: BLE001 — report any failure to the page
        with LOCK:
            job["status"], job["error"] = "error", str(exc).removeprefix("ERROR: ")
    finally:
        with LOCK:
            RUNTIME.pop(job_id, None)
            for key in TRANSIENT:
                job.pop(key, None)
            if job["status"] in FINISHED:
                job["finished"] = time.time()
            _touch(job)
        save_jobs()
        schedule()


def schedule() -> None:
    """Start queued jobs, oldest first, while fewer than max_concurrent are running."""
    starts = []
    with LOCK:
        running = sum(1 for j in JOBS.values() if j["status"] in RUNNING)
        queued = sorted((j for j in JOBS.values() if j["status"] == "queued"), key=lambda j: j["queued_at"])
        for job in queued[:max(0, SETTINGS["max_concurrent"] - running)]:
            job["status"] = "starting"
            job.pop("interrupted", None)
            RUNTIME[job["id"]] = {"stop": None}
            _touch(job)
            starts.append(job["id"])
    for job_id in starts:
        threading.Thread(target=run_job, args=(job_id,), daemon=True).start()
    if starts:
        save_jobs()


def new_job(params: dict, title: str | None = None) -> dict:
    now = time.time()
    job = {"id": uuid.uuid4().hex[:12], "params": params, "title": title, "status": "queued",
           "created": now, "queued_at": now, "finished": None, "files": [], "existing": [],
           "completed": 0, "total": None, "is_playlist": None, "percent": None, "error": None}
    with LOCK:
        JOBS[job["id"]] = job
        _touch(job)
    save_jobs()
    schedule()
    with LOCK:
        return public(job)


# ---------------------------------------------------------------- pages & API

@app.get("/")
def index():
    return render_template("index.html")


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

    have = have_map()
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        thumbs = info.get("thumbnails") or []
        return jsonify(
            type="playlist",
            title=info.get("title"),
            uploader=info.get("uploader") or info.get("channel"),
            thumbnail=thumbs[-1]["url"] if thumbs else None,
            count=len(entries),
            entries=[{"index": i + 1, "id": e.get("id"), "title": e.get("title"),
                      "duration": e.get("duration"),
                      "url": e.get("url") or e.get("webpage_url"),
                      "have": have.get(e.get("id"), {})}
                     for i, e in enumerate(entries)],
        )
    return jsonify(
        type="video",
        id=info.get("id"),
        title=info.get("title"),
        uploader=info.get("uploader") or info.get("channel"),
        thumbnail=info.get("thumbnail"),
        duration=info.get("duration"),
        have=have.get(info.get("id"), {}),
    )


@app.post("/api/formats")
def api_formats():
    """Qualities and file sizes for one video (a playlist entry)."""
    url = (request.json or {}).get("url", "").strip()
    if not url:
        return jsonify(error="Please enter a URL"), 400
    now = time.monotonic()
    with FORMATS_CACHE_LOCK:
        hit = FORMATS_CACHE.get(url)
        if hit and now - hit[0] < FORMATS_TTL:
            return jsonify(hit[1])
    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)
            if info.get("_type") == "playlist":
                return jsonify(error="Not a single video"), 400
            result = describe_formats(ydl, info)
    except Exception as exc:  # noqa: BLE001
        return jsonify(error=str(exc)), 400
    with FORMATS_CACHE_LOCK:
        for key in [k for k, (t, _) in FORMATS_CACHE.items() if now - t >= FORMATS_TTL]:
            del FORMATS_CACHE[key]
        FORMATS_CACHE[url] = (now, result)
    return jsonify(result)


@app.post("/api/download")
def api_download():
    data = request.json or {}
    url = str(data.get("url") or "").strip()
    mode = data.get("mode", "video")
    quality = str(data.get("quality", "best"))
    audio_format = data.get("audio_format", "mp3")
    # single: download just this one video (a playlist entry), never a whole playlist.
    single = bool(data.get("single"))
    playlist_items = None if single else str(data.get("playlist_items") or "").strip() or None

    if not url:
        return jsonify(error="Please enter a URL"), 400
    if mode not in ("video", "audio") or quality not in QUALITIES \
            or audio_format not in AUDIO_FORMATS:
        return jsonify(error="Invalid options"), 400
    if playlist_items and not all(c in "0123456789,-: " for c in playlist_items):
        return jsonify(error="Playlist items must look like 1-5,8,10"), 400

    # A video picked from a playlist is saved in that playlist's folder, with its number.
    playlist_title = str(data.get("playlist_title") or "").strip()[:200] or None if single else None
    playlist_index = data.get("playlist_index") if playlist_title else None
    if playlist_index is not None and not (isinstance(playlist_index, int) and 0 < playlist_index < 100000):
        return jsonify(error="Invalid playlist index"), 400

    with LOCK:
        params = {"url": url, "mode": mode, "quality": quality, "audio_format": audio_format,
                  "single": single, "playlist_items": playlist_items,
                  "playlist_title": playlist_title, "playlist_index": playlist_index,
                  "force": bool(data.get("force")), "note": str(data.get("note") or "")[:120],
                  "save_dir": SETTINGS["save_dir"], "name_pattern": SETTINGS["name_pattern"]}
    title = str(data.get("title") or "").strip()[:300] or None
    return jsonify(new_job(params, title))


@app.get("/api/jobs")
def api_jobs():
    """Jobs changed since revision `since` (all of them for 0), and the ids of all listed jobs."""
    since = request.args.get("since", 0, type=int)
    with LOCK:
        listed = [j for j in JOBS.values() if not j.get("hidden")]
        return jsonify(rev=REV, ids=[j["id"] for j in listed],
                       jobs=[public(j) for j in listed if j["rev"] > since])


@app.post("/api/jobs/<job_id>/<action>")
def api_job_action(job_id, action):
    result, cleanup, delete = {}, False, []
    with LOCK:
        job = JOBS.get(job_id)
        if job is None or job.get("hidden"):
            abort(404)
        status = job["status"]
        if action in ("pause", "cancel"):
            if status in RUNNING:
                RUNTIME[job_id]["stop"] = action
                job["stopping"] = action
            elif status in ("queued", "paused") and action == "cancel":
                job["status"], job["finished"] = "cancelled", time.time()
                cleanup = True
            elif status == "queued":
                job["status"] = "paused"
            else:
                return jsonify(error=f"Can't {action} a download that is {status}"), 409
        elif action in ("resume", "retry"):
            if status not in ("paused", "error", "cancelled"):
                return jsonify(error=f"Can't resume a download that is {status}"), 409
            job.update(status="queued", queued_at=time.time(), error=None, errors=[], finished=None)
            job.pop("interrupted", None)
        elif action == "again":  # a fresh copy of this download that ignores earlier ones
            result["new_job"] = {**job["params"], "force": True}
        elif action in ("remove", "delete_files"):
            if status not in FINISHED:  # paused ones still have partial files: cancel cleans those up
                return jsonify(error="Cancel it first"), 409
            if action == "remove":
                job["hidden"] = True  # kept on disk only so duplicate checks still know its files
            else:
                delete = [f["path"] for f in job["files"]]
                cleanup = True
        else:
            abort(404)
        _touch(job)

    if cleanup:
        _delete_partials(job_id)
    if action == "delete_files":
        save_dir = os.path.normpath(job["params"]["save_dir"])
        for path in delete:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                return jsonify(error=f"Could not delete {Path(path).name}: {exc}"), 500
            folder = os.path.dirname(path)
            if os.path.normpath(folder) != save_dir:  # a playlist folder: remove it once empty
                try:
                    os.rmdir(folder)
                except OSError:
                    pass
        with LOCK:
            JOBS.pop(job_id, None)
    if "new_job" in result:
        result["new_job"] = new_job(result["new_job"], job.get("title"))
    save_jobs()
    schedule()
    with LOCK:
        if job_id in JOBS and not JOBS[job_id].get("hidden"):
            result["job"] = public(JOBS[job_id])
    return jsonify(result)


@app.post("/api/jobs/clear")
def api_jobs_clear():
    """Take finished downloads off the list (their files stay on disk)."""
    with LOCK:
        for job in JOBS.values():
            if job["status"] in FINISHED and not job.get("hidden"):
                job["hidden"] = True
                _touch(job)
    save_jobs()
    return jsonify(ok=True)


@app.get("/api/settings")
def api_settings():
    with LOCK:
        return jsonify(**SETTINGS, max_limit=MAX_CONCURRENT_LIMIT,
                       patterns=[{"key": k, "label": v[0]} for k, v in NAME_PATTERNS.items()])


@app.post("/api/settings")
def api_settings_save():
    data = request.json or {}
    save_dir = os.path.expanduser(str(data.get("save_dir") or "").strip())
    if not os.path.isabs(save_dir):
        return jsonify(error="The save folder must be a full path, like /home/you/Videos"), 400
    path = Path(save_dir).resolve()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return jsonify(error=f"Can't create that folder: {exc.strerror}"), 400
    if not path.is_dir() or not os.access(path, os.W_OK):
        return jsonify(error="Can't write to that folder"), 400
    if data.get("name_pattern") not in NAME_PATTERNS:
        return jsonify(error="Unknown file name style"), 400
    max_concurrent = data.get("max_concurrent")
    if not isinstance(max_concurrent, int) or not 1 <= max_concurrent <= MAX_CONCURRENT_LIMIT:
        return jsonify(error=f"Downloads at once must be 1 to {MAX_CONCURRENT_LIMIT}"), 400
    with LOCK:
        SETTINGS.update(save_dir=str(path), name_pattern=data["name_pattern"],
                        max_concurrent=max_concurrent)
    save_settings()
    schedule()  # a higher limit can start queued downloads now
    return api_settings()


@app.post("/api/open")
def api_open():
    """Show a downloaded file (or the save folder) in the file manager of this computer."""
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return jsonify(error="Opening folders only works on the computer running the app"), 403
    fid = (request.json or {}).get("fid")
    if fid:
        record = find_file(str(fid))
        if record is None:
            abort(404)
        target = Path(record["path"])
        if not target.exists():
            return jsonify(error="That file is no longer on disk"), 404
    else:
        with LOCK:
            target = Path(SETTINGS["save_dir"])
    try:
        system = platform.system()
        if system == "Windows":
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                os.startfile(target)  # noqa: S606 — a folder the app itself manages
        elif system == "Darwin":
            subprocess.Popen(["open", "-R", str(target)] if target.is_file() else ["open", str(target)])
        else:
            opener = shutil.which("xdg-open")
            if not opener:
                return jsonify(error="No file manager found (xdg-open is missing)"), 500
            folder = target.parent if target.is_file() else target
            subprocess.Popen([opener, str(folder)], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        return jsonify(error=f"Could not open the folder: {exc}"), 500
    return jsonify(ok=True)


@app.get("/files/<fid>")
def files(fid):
    record = find_file(fid)
    if record is None or not os.path.isfile(record["path"]):
        abort(404)
    return send_file(record["path"], as_attachment=True, download_name=record["name"])


load_state()

if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    print(f"YouTube Downloader running at http://{host}:{port}")
    print(f"Files are saved to {SETTINGS['save_dir']}")
    app.run(host=host, port=port, debug=False, threaded=True)
