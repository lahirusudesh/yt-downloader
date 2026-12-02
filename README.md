# YouTube Downloader

A small local web app for downloading a single YouTube video or a whole playlist.
It is built on [yt-dlp](https://github.com/yt-dlp/yt-dlp) and Flask.

![screenshot](screenshot.png)

## Features
- Single videos **and** playlists. Each playlist goes into its own folder, with numbered files.
- Video (MP4) with a maximum quality you choose (360p up to 4K or best), or **audio only** (MP3, M4A, Opus or WAV, with embedded cover art).
- A **Preview** of the title, thumbnail, length and the playlist's track list before you download.
- An optional playlist range, e.g. `1-5,8,10`.
- Live progress: percent, speed, current item, and `3 / 25 done` for playlists.
- Private or removed videos in a playlist are skipped, so the rest still download.
- A download link for each finished file.

## Requirements
- Python 3.10+
- **ffmpeg** on your PATH. yt-dlp needs it to merge HD video and audio, and to convert audio.
  - Windows: `winget install ffmpeg` · macOS: `brew install ffmpeg` · Linux: `sudo apt install ffmpeg`

## Run it
```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python app.py
```
Then open http://127.0.0.1:5000.

Files are saved to `./downloads/<job-id>/`. To change where they go, set `DOWNLOAD_DIR`; to change the port, set `PORT`.

## Troubleshooting
YouTube changes often. If downloads start failing, update yt-dlp first:
```bash
pip install -U yt-dlp
```

Please only download content you have the rights to, or that YouTube's terms allow.
