<p align="center">
  <img src="assets/app.png" alt="Drama Stitcher Icon" width="110" />
</p>

<h1 align="center">Drama Stitcher</h1>

<p align="center">
  <strong>A modular Python CLI media pipeline for short-form episodic web series</strong><br />
  Crawls, concurrently downloads (with resume), audits with <code>ffprobe</code>, and losslessly stitches dozens of 1–2 minute clips into a single chaptered <code>.mp4</code> movie.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/FFmpeg-Lossless%20%26%20GPU-007808?style=flat-square&logo=ffmpeg&logoColor=white" alt="FFmpeg" />
  <img src="https://img.shields.io/badge/Playwright-Headless%20%2B%20API-2EAD33?style=flat-square" alt="Playwright" />
  <img src="https://img.shields.io/badge/CLI-Rich%20TUI-06B6D4?style=flat-square" alt="Rich CLI" />
  <img src="https://img.shields.io/badge/GPU-NVENC%20%C2%B7%20QSV%20%C2%B7%20AMF-76B900?style=flat-square" alt="GPU Accelerated" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square" alt="MIT License" /></a>
</p>

<p align="center">
  <a href="#why-i-built-this">Why I Built This</a> &middot;
  <a href="#key-features">Features</a> &middot;
  <a href="#architecture">Architecture</a> &middot;
  <a href="#supported-site-adapters">Site Adapters</a> &middot;
  <a href="#quick-start">Quick Start</a> &middot;
  <a href="#usage">Usage</a> &middot;
  <a href="#project-layout">Project Layout</a>
</p>

---

## Why I Built This

Short-form web series and AI micro-dramas tell a full story across 50–80 tiny 1–2 minute episodes. Watching them back-to-back in ad-heavy browser players means constant buffering, repetitive clicks, and broken playback continuity.

I built **Drama Stitcher** as a personal-use local media pipeline to turn fragmented short episodes into a single, seamless `.mp4` with native episode chapter markers—while engineering it to stay clean and resilient over time through decoupled site adapters, zero-browser HTTP/JSON extraction wherever possible, dual `ffprobe` quality auditing, and lossless FFmpeg stitching with automatic GPU fallback.

---

## Key Features

### Discovery & Resilience
- **Decoupled Adapter & Mirror Architecture (`sites.json`):** Separates scraping **templates** (`dramarchive`, `dramatip`, `chartdrama`, `dramakizz`, `dramafren`, `generic`) from mutable **domains**. If a site moves to a new mirror (e.g., `v2.dramafren.org` → `v5.dramafren.su`), URL-structure auto-detection still recognizes it, and domains can be added or swapped directly from the CLI.
- **Multi-Site Async Title Search & Backup Recovery:** Search a title across **all 5 supported sites** in priority order (`dramarchive` > `dramatip` > `chartdrama` > `dramakizz` > `dramafren`, customizable in Settings → 9) simultaneously (`[3]` in the menu or `--search "title"`), with per-site result counts, upfront `StoreEl (DRM!)` tagging, and automatic backup search suggestions if a source fails or is DRM-protected.
- **Ad & Overlay Protection:** Blocks ad/scareware network requests and strips transparent click-jacking overlays during Playwright crawling.

### High-Speed Video & Audio Pipeline
- **Concurrent Downloads with Resume & Recovery:** Downloads episodes concurrently via `httpx` / `yt-dlp` with resume support, missing-episode retry prompts, and optional partial stitching (clearly tagged `INCOMPLETE`).
- **Dual `ffprobe` Quality Audit & Smart Naming:** Inspects every downloaded episode *and* the final stitched movie with `ffprobe`, naming files cleanly like `Drama Title [Ep 1-60] [720p].mp4`.
- **Lossless Stitching with GPU Hardware Fallback:** Uses FFmpeg stream copy (`-c copy`) when codecs match—stitching 50–60 episodes in seconds—and automatically normalizes mixed-resolution clips using GPU hardware encoding (`NVIDIA NVENC`, `Intel QuickSync`, `AMD AMF`, or `Windows MF`, with CPU fallback) and live progress bars.
- **Native MP4 Chapter Markers & Soft Subtitles:** Embeds `Episode 1`, `Episode 2`, … chapter metadata AND automatically merges any per-episode `.vtt`/`.srt` subtitles into a synced **soft subtitle track** (`mov_text` inside the `.mp4` + matching `.srt` sidecar — zero hard-burning, toggleable ON/OFF in any player).
- **Optional AI Subtitle Pipeline (`[3]` Single Drama — Local GPU STT + Gemini Free Tier):** For unsubtitled non-English (e.g. Chinese) dramas, runs local GPU Speech-to-Text (`FunASR Paraformer-Zh` / `SenseVoiceSmall` / `faster-whisper`) **episode-by-episode** before stitching—avoiding mid-sentence slicing—then translates the merged series with Gemini API (`google-genai`) into **English**, **Persian / فارسی**, or both, with character-glossary locking, retries, per-batch checkpoint resume, and a persistent daily/weekly API usage log (`[7]`).

### Interactive UX & Automation
- **Rich Interactive TUI + Direct CLI:** Use the guided menu (or double-click `run.bat`) for everyday runs, or pass flags directly for scripted workflows.
- **Batch Queue Mode (`queue.txt`):** Paste multiple links or load from a queue file to process dramas sequentially, auto-removing completed URLs and printing a final Rich summary table.
- **Duplicate-Protected History (`history.json`):** Tracks completed runs and warns before re-downloading a series—even if the source moved to a mirror domain.
- **Live Hibernate-When-Done (`[H]` Hotkey):** Press **`H`** at any time during a download or batch queue to toggle Windows Hibernation ON/OFF without interrupting progress (includes a 60-second cancellable countdown before `shutdown /h`, plus `--hibernate`).
- **Auto-Cleanup & Synthesized Completion Chimes:** Optionally removes temporary `ep_001.mp4` clips after verifying the stitched movie, and plays a warm synthesized acoustic guitar or felt piano chime when a drama or batch completes (selectable and previewable in Settings).

---

## Architecture

<p align="center">
  <img src="assets/architecture.svg" alt="Drama Stitcher Architecture Pipeline: CLI & Queue -> Site Adapters -> Concurrent Downloader -> Dual ffprobe Audit -> FFmpeg Stitcher" width="100%" />
</p>

1. **CLI & Queue (`cli.py`):** Drives the `Rich` interactive menu, multi-site search (`search.py`), batch queue processing, duplicate checks (`history.py`), and live `[H]` hibernate toggle (`power.py`).
2. **Site Adapters (`adapters/` + `sites.json`):** Matches URLs to modular templates—preferring fast, zero-browser HTTP/JSON APIs (`dramarchive`, `chartdrama`) and falling back to Playwright (`browser.py`) only when dynamic rendering or stream sniffing is required.
3. **Concurrent Downloader (`downloader.py`):** Fetches direct MP4 or HLS (`.m3u8`) streams in parallel with resume support and interactive retry handling for missing episodes.
4. **Dual Quality Audit (`stitcher.py`):** Runs `ffprobe` across individual clips to detect resolution/codec mismatches before stitching, and audits the final `.mp4` afterward.
5. **Lossless / GPU Stitcher (`stitcher.py`):** Concatenates matching streams via `-c copy` in seconds—or transcodes mismatched clips via NVENC / QSV / AMF / MF—while embedding MP4 episode chapter markers and firing completion chimes (`notify.py`).

---

## Supported Site Adapters

| Template | Example URL | Delivery Mechanism |
| :--- | :--- | :--- |
| `dramarchive` | `https://dramarchive.com/series/<slug>` | Pure HTTP/JSON API *(zero browser)* — MP4 & HLS |
| `dramatip` | `https://dramatip.net/series/<slug>` | HLS (`.m3u8`) / MP4 via Playwright *(with 503 backoff & upfront DRM check)* |
| `chartdrama` | `https://chartdrama.com/d/<id>/<slug>` | Pure HTTP/JSON API *(zero browser)* — HLS `.m3u8` |
| `dramakizz` | `https://dramakizz.online/drama/<slug>?provider=...` | Pure HTTP/JSON API *(zero browser, zero ads)* — 6 free providers (DramaBox, NetShort, ReelShort, DramaWave, ShortMax, StardustTV) |
| `dramafren` | `https://v2.dramafren.org/?msdb_book=...&msdb_lang=en` | Direct MP4 (`1080p` / `720p` / `540p`) |
| `generic` | Any compatible streaming page | Automatic `.m3u8` / `.mp4` network sniffer |

---

## Quick Start

### Prerequisites

- **Python 3.10+**
- **[FFmpeg](https://ffmpeg.org/)** with both `ffmpeg` and `ffprobe` on `PATH`

### Install

```powershell
git clone https://github.com/Hasti0906/drama-stitcher.git
cd drama-stitcher

python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\playwright.exe install chromium
```

> [!NOTE]
> On Windows, you can launch the interactive menu anytime by double-clicking `run.bat` (or pinning it as a Desktop shortcut with `assets/app.ico`).

---

## Usage

### 1. Interactive Mode

```powershell
.\.venv\Scripts\python.exe -m drama_stitcher
```

| Menu Option | Action |
| :---: | :--- |
| `[1]` | Download & stitch a single drama URL |
| `[2]` | Batch Queue — paste multiple URLs or load `queue.txt` |
| `[3]` | Download, Generate AI Subtitles & Stitch *(Single Drama — Local GPU STT + Gemini)* |
| `[4]` | Search drama titles across all supported sites |
| `[5]` | Manage Site Domains (add/update mirrors or URL patterns) |
| `[6]` | View Download History |
| `[7]` | View Gemini API Usage & Quota Log |
| `[8]` | Settings (quality, cleanup, chimes, Gemini API key & AI subtitle options) |
| `[9]` | Exit |

> [!TIP]
> While any single download or overnight batch queue is running, press **`H`** to toggle **Hibernate When Done** on or off live—no need to restart the job.

### 2. Direct CLI Mode

```powershell
# Download and stitch all episodes
.\.venv\Scripts\python.exe -m drama_stitcher "https://v2.dramafren.org/?msdb_book=42000031548&msdb_lang=en"

# Download episodes 1-5 in 720p and keep individual episode files
.\.venv\Scripts\python.exe -m drama_stitcher "https://v2.dramafren.org/?msdb_book=42000031548&msdb_lang=en" --episodes 1-5 --quality 720 --keep-episodes

# Process a batch queue from a text file (one URL per line) and hibernate when done
.\.venv\Scripts\python.exe -m drama_stitcher --queue queue.txt --hibernate

# Search for a drama title across all supported sites
.\.venv\Scripts\python.exe -m drama_stitcher --search "Husky"
```

<details>
<summary><strong>All CLI Flags</strong></summary>

| Flag | Description |
| :--- | :--- |
| `url` *(positional)* | Drama series URL to download & stitch *(omit to launch interactive menu)* |
| `--search "<title>"` | Search a drama title across all supported sites |
| `--queue <file>` | Path to a text file containing one drama URL per line |
| `--template <name>` | Force a specific adapter (`dramarchive`, `dramatip`, `chartdrama`, `dramakizz`, `dramafren`, `generic`) |
| `--episodes <spec>` | Episode selection (e.g., `all`, `1-5`, `1,2,3`) |
| `--quality <res>` | Preferred video resolution (e.g., `1080`, `720`, `540`) |
| `--keep-episodes` | Keep individual `ep_XXX.mp4` clips after stitching |
| `--delete-episodes` | Delete temporary episode clips after verifying the stitched output |
| `--visible` | Open a visible Playwright browser window instead of headless mode |
| `--headless` | Force headless browser mode |
| `--no-sound` | Disable completion chime for this run |
| `--hibernate` | Hibernate Windows automatically (60s countdown) when finished |
| `--ai-subs` | Enable local GPU STT + Gemini translation (single drama only) |
| `--src-lang <lang>` | Source audio language for `--ai-subs` (default: `zh`) |
| `--target-lang <lang>` | Translation target (`en`, `fa`, `en+fa`, `none`) |
| `--asr-engine <name>` | Local GPU STT engine (`paraformer-zh`, `sensevoice`, `faster-whisper`) |
| `--usage` | Print persistent Gemini API usage & free-tier quota summary |

</details>

### 3. Managing Mirror / Blocked Domains

Choose **`[4] Manage Site Domains`** in the interactive menu, or edit `sites.json` directly:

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

---

## Project Layout

```text
drama-stitcher/
├── drama_stitcher/
│   ├── __init__.py          # Package metadata & version
│   ├── __main__.py          # Module entry point (python -m drama_stitcher)
│   ├── cli.py               # Rich interactive TUI, batch queue & argparse CLI
│   ├── config.py            # Settings & sites.json domain/template loader
│   ├── search.py            # Async multi-site title search
│   ├── browser.py           # Playwright browser helper with ad/overlay blocking
│   ├── downloader.py        # Concurrent MP4 / HLS downloader with resume
│   ├── stitcher.py          # Dual ffprobe audit, lossless/GPU FFmpeg stitcher & chapters
│   ├── subtitles.py         # WebVTT/SRT fetcher & timeline-synced soft subtitle merger
│   ├── asr.py               # Local GPU episode-by-episode STT (FunASR / faster-whisper)
│   ├── translator.py        # Gemini API subtitle translator with glossary & checkpoint resume
│   ├── usage_log.py         # Persistent daily/weekly Gemini API usage & quota tracker
│   ├── history.py           # Duplicate-aware download history
│   ├── notify.py            # Synthesized acoustic guitar & felt piano chimes
│   ├── power.py             # Live [H] hotkey Windows hibernate controller
│   ├── logger.py            # Structured run logging
│   └── adapters/
│       ├── base.py          # Shared adapter interface & data models
│       ├── dramarchive.py   # Zero-browser HTTP/JSON adapter
│       ├── chartdrama.py    # Zero-browser HTTP/JSON adapter
│       ├── dramakizz.py     # Zero-browser HTTP/JSON adapter (6 free providers)
│       ├── dramafren.py     # Direct MP4 adapter
│       ├── dramatip.py      # Playwright HLS/MP4 adapter with DRM & 503 handling
│       └── generic.py       # Fallback .m3u8 / .mp4 stream sniffer
├── assets/
│   ├── app.ico              # Windows shortcut icon
│   ├── app.png              # Application logo
│   ├── architecture.svg     # Processing pipeline diagram
│   └── sounds/              # Guitar & felt piano completion/error chimes
├── scripts/
│   ├── make_icon.py         # Icon generator utility
│   └── make_sounds.py       # Chime synthesizer utility
├── sites.json               # Decoupled domain & URL-pattern registry
├── requirements.txt         # Python dependencies
├── run.bat                  # Windows quick launcher
├── LICENSE                  # MIT License
└── README.md                # Project documentation
```

---

## Disclaimer & License

- Built for **personal, offline hobby viewing** only. Please respect the terms of service and copyright policies of any website you access.
- Released under the **[MIT License](LICENSE)**.
