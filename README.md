# Drama Stitcher

A fast, future-proof Python CLI tool that crawls short-form micro-drama websites, downloads all episodes concurrently (with resume support), and losslessly stitches them into a single full-length `.mp4` movie with episode chapter markers.

## Features

- **Simple Interactive CLI** — Paste a drama URL and let it handle discovery, downloading, and stitching.
- **Lossless FFmpeg Stitching** — Uses stream copy (`-c copy`) when codecs match (stitches 50–60 episodes in seconds), and automatically normalizes/re-encodes if any clip differs.
- **MP4 Chapter Markers** — Embeds `Episode 1`, `Episode 2`, ... chapters so you can still jump between episodes in VLC or mobile players.
- **Future-Proof Domain & Mirror Management** — Separates site **templates** (`dramafren`, `dramatip`, `generic`) from **domains** in `sites.json`. If a site moves to a new domain (e.g., `v2.dramafren.org` → `v5.dramafren.su`), URL-structure auto-detection still recognizes it, and you can add/replace domains right from the CLI menu.
- **Auto-Cleanup Option** — Automatically deletes temporary `ep_001.mp4` clips after verifying the stitched movie (toggleable in Settings).
- **Ad & Overlay Protection** — Blocks ad/scareware networks and strips transparent click-jacking overlays during crawling.

## Supported Site Templates

| Template | Example URL | Delivery |
| :--- | :--- | :--- |
| `dramafren` | `https://v2.dramafren.org/?msdb_book=...&msdb_lang=en` | Direct MP4 (`1080p` / `720p` / `540p`) |
| `dramatip` | `https://dramatip.net/series/<slug>` | HLS (`.m3u8`) / Stream interception |
| `generic` | Any compatible streaming page | Automatic `.m3u8` / `.mp4` sniffer |

## Requirements

- Python 3.10+
- [FFmpeg](https://ffmpeg.org/) (`ffmpeg` and `ffprobe` on `PATH`)

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\playwright.exe install chromium
```

## Usage

### Interactive Mode (or double-click `run.bat` / Desktop shortcut)
```powershell
.\.venv\Scripts\python.exe -m drama_stitcher
```

### Direct CLI Mode
```powershell
# Download and stitch all episodes
.\.venv\Scripts\python.exe -m drama_stitcher "https://v2.dramafren.org/?msdb_book=42000031548&msdb_lang=en"

# Download only episodes 1-5 in 720p and keep individual episode files
.\.venv\Scripts\python.exe -m drama_stitcher "https://v2.dramafren.org/?msdb_book=42000031548&msdb_lang=en" --episodes 1-5 --quality 720 --keep-episodes
```

## Managing Mirror / Blocked Domains

Choose **[2] Manage Site Domains** in the interactive menu, or edit `sites.json` directly:

```json
{
  "templates": {
    "dramafren": {
      "domains": ["v2.dramafren.org", "dramafren.org"],
      "url_patterns": ["msdb_book="]
    },
    "dramatip": {
      "domains": ["dramatip.net"],
      "url_patterns": ["/series/"]
    }
  }
}
```
