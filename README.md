# Drama Stitcher

A fast, future-proof Python CLI tool that crawls short-form micro-drama websites, downloads all episodes concurrently (with resume support), and losslessly stitches them into a single full-length `.mp4` movie with episode chapter markers.

## Features

- **Simple Interactive CLI** — Paste one drama URL or a whole batch of URLs and let it handle discovery, downloading, and stitching.
- **Multi-Site Title Search & Auto-Backup** — Search a drama title across `dramarchive.com`, `v2.dramafren.org`, and `chartdrama.com` simultaneously from the CLI (`[3] Search Dramas Across All Sites` or `--search "title"`), and automatically offer backup searches when a drama fails or is DRM-protected.
- **Batch Queue Mode** — Paste multiple links directly or load from `queue.txt` to process dramas one by one, automatically removing completed URLs from `queue.txt` and printing a final summary table.
- **Dual Quality Audit & Smart Filenames** — Audits every downloaded episode AND the final stitched `.mp4` with `ffprobe`, naming outputs like `Drama Title [Ep 1-60] [720p].mp4`.
- **Download History & Duplicate Protection** — Saves completed runs in `history.json` and warns before re-downloading a drama (even if the website changed to a mirror domain).
- **Completion Sound** — Plays a warm acoustic guitar or felt piano chime when a drama or full batch queue finishes (selectable & previewable in Settings).
- **Live Hibernate-When-Done (`[H]` Hotkey)** — Press **`H`** at any time during a running batch or single download to toggle Windows Hibernate ON/OFF without interrupting anything (includes a 60-second cancellable countdown before running `shutdown /h`, plus `--hibernate` CLI flag).
- **GPU-Accelerated & Lossless FFmpeg Stitching** — Uses stream copy (`-c copy`) when codecs match (stitches 50–60 episodes in seconds), and automatically normalizes mixed-resolution clips using GPU hardware encoding (`NVIDIA NVENC` / `Intel QuickSync` / `AMD AMF` / `Windows MF`, with CPU fallback) and live progress bars.
- **MP4 Chapter Markers** — Embeds `Episode 1`, `Episode 2`, ... chapters so you can still jump between episodes in VLC or mobile players.
- **Future-Proof Domain & Mirror Management** — Separates site **templates** (`dramafren`, `dramatip`, `generic`) from **domains** in `sites.json`. If a site moves to a new domain (e.g., `v2.dramafren.org` → `v5.dramafren.su`), URL-structure auto-detection still recognizes it, and you can add/replace domains right from the CLI menu.
- **Auto-Cleanup Option** — Automatically deletes temporary `ep_001.mp4` clips after verifying the stitched movie (toggleable in Settings).
- **Ad & Overlay Protection** — Blocks ad/scareware networks and strips transparent click-jacking overlays during crawling.

## Supported Site Templates

| Template | Example URL | Delivery |
| :--- | :--- | :--- |
| `dramafren` | `https://v2.dramafren.org/?msdb_book=...&msdb_lang=en` | Direct MP4 (`1080p` / `720p` / `540p`) |
| `dramatip` | `https://dramatip.net/series/<slug>` | HLS (`.m3u8`) / MP4 via Playwright (with 503 backoff & upfront DRM check) |
| `dramarchive` | `https://dramarchive.com/series/<slug>` | Pure HTTP/JSON API (zero browser!) — MP4 & HLS |
| `chartdrama` | `https://chartdrama.com/d/<id>/<slug>` | Pure HTTP/JSON API (zero browser!) — HLS `.m3u8` |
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

# Process a batch queue from a text file (one URL per line)
.\.venv\Scripts\python.exe -m drama_stitcher --queue queue.txt

# Search for a drama title across all supported websites
.\.venv\Scripts\python.exe -m drama_stitcher --search "Husky"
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
