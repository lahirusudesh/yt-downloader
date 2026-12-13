# YouTube Downloader

A small local web app for downloading a single YouTube video or a whole playlist.
It is built on [yt-dlp](https://github.com/yt-dlp/yt-dlp) and Flask.

![screenshot](screenshot.png)

## Features
- Single videos **and** playlists. Each playlist goes into its own folder, with numbered files.
- Video (MP4) with a maximum quality you choose (144p up to 4K or best), or **audio only** (MP3, M4A, Opus or WAV, with embedded cover art).
- A **Preview** of the title, thumbnail, length and the playlist's track list before you download.
- In a playlist preview, pick videos with **checkboxes** (with the total size) or download any one on its own,
  choosing its quality (or audio format) from a list that shows the **file size** of each choice.
  Sizes marked `~` are estimates.
- An optional playlist range, e.g. `1-5,8,10`.
- A **download queue**: only a set number run at once (Settings), the rest wait their turn.
- **Pause, resume and cancel.** Resume carries on from where it stopped; cancel deletes the unfinished part.
- The download list is **kept between visits and restarts**. Downloads that were running when the app
  stopped come back paused.
- **Duplicates are skipped**: a video you already have in the same form (video, or audio in the same format)
  isn't downloaded again. The preview marks these, and "Download again" makes a fresh copy.
- Live progress: percent, speed, time left, current item, and `3 / 25 done` for playlists.
- Private or removed videos in a playlist are skipped, so the rest still download.
- For each file: a download link, **Show in folder**, and **Delete files**. "Clear finished" tidies the list
  without deleting anything.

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

Files are saved to `./downloads/` (playlists in a subfolder named after the playlist). Change the folder,
the file-name style and how many downloads run at once under **Settings** on the page.

The download list and settings are kept in `./data/`. Environment variables: `PORT` (default 5000),
`HOST` (default 127.0.0.1), `DOWNLOAD_DIR` (the default save folder) and `DATA_DIR`.

The app has no password. Keep `HOST` at 127.0.0.1 unless you trust everyone on your network.

## Troubleshooting
YouTube changes often. If downloads start failing, update yt-dlp first:
```bash
pip install -U yt-dlp
```

Please only download content you have the rights to, or that YouTube's terms allow.
