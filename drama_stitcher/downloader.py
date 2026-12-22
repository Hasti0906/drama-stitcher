"""Concurrent episode downloader supporting direct MP4 and HLS (.m3u8) streams."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

import httpx

from .browser import DEFAULT_USER_AGENT


def get_media_duration(file_path: Path) -> float:
    """Return video duration in seconds via ffprobe, or 0.0 if invalid."""
    if not file_path.exists() or file_path.stat().st_size < 10_000:
        return 0.0
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(file_path),
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        ).strip()
        return float(out) if out else 0.0
    except Exception:
        return 0.0


def is_valid_video(file_path: Path) -> bool:
    return get_media_duration(file_path) > 1.0


async def download_direct_mp4(
    url: str,
    dest: Path,
    headers: Optional[dict[str, str]] = None,
    retries: int = 3,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """Download a direct MP4 stream with atomic .part write and retries."""
    if is_valid_video(dest):
        return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")

    req_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)

    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(connect=20.0, read=60.0, write=30.0, pool=20.0),
                headers=req_headers,
            ) as client:
                async with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    total = int(resp.headers.get("content-length") or 0)
                    downloaded = 0
                    with part.open("wb") as f:
                        async for chunk in resp.aiter_bytes(chunk_size=128 * 1024):
                            if chunk:
                                f.write(chunk)
                                downloaded += len(chunk)
                                if progress_cb:
                                    progress_cb(downloaded, total)

            if is_valid_video(part):
                part.replace(dest)
                return dest
            raise RuntimeError(f"Downloaded file failed ffprobe validation: {part}")
        except Exception as exc:
            last_err = exc
            if part.exists():
                part.unlink(missing_ok=True)
            if attempt < retries:
                await asyncio.sleep(1.5 * attempt)

    raise RuntimeError(f"Failed to download {url} after {retries} attempts: {last_err}")


def _ytdlp_executable() -> list[str]:
    """Locate yt-dlp in current venv or PATH."""
    venv_ytdlp = Path(sys.executable).parent / "yt-dlp.exe"
    if venv_ytdlp.exists():
        return [str(venv_ytdlp)]
    found = shutil.which("yt-dlp")
    if found:
        return [found]
    return [sys.executable, "-m", "yt_dlp"]


async def download_hls_stream(
    url: str,
    dest: Path,
    headers: Optional[dict[str, str]] = None,
    retries: int = 3,
) -> Path:
    """Download an HLS (.m3u8) or DASH stream to MP4 using yt-dlp (with ffmpeg fallback)."""
    if is_valid_video(dest):
        return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = dest.with_name(dest.stem + ".tmp.mp4")

    cmd = [
        *_ytdlp_executable(),
        "--no-warnings",
        "--quiet",
        "--concurrent-fragments",
        "4",
        "--retries",
        str(retries),
        "--fragment-retries",
        "5",
        "--merge-output-format",
        "mp4",
        "-o",
        str(tmp_out),
    ]
    req_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)
    for k, v in req_headers.items():
        cmd.extend(["--add-header", f"{k}:{v}"])
    cmd.append(url)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()

    if proc.returncode == 0 and is_valid_video(tmp_out):
        tmp_out.replace(dest)
        return dest

    if tmp_out.exists():
        tmp_out.unlink(missing_ok=True)

    # Fallback: direct ffmpeg HLS remux
    ff_cmd = ["ffmpeg", "-y", "-v", "error"]
    if req_headers:
        hdr_str = "".join(f"{k}: {v}\r\n" for k, v in req_headers.items())
        ff_cmd.extend(["-headers", hdr_str])
    ff_cmd.extend(["-i", url, "-c", "copy", "-bsf:a", "aac_adtstoasc", str(tmp_out)])

    proc2 = await asyncio.create_subprocess_exec(
        *ff_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr2 = await proc2.communicate()

    if proc2.returncode == 0 and is_valid_video(tmp_out):
        tmp_out.replace(dest)
        return dest

    if tmp_out.exists():
        tmp_out.unlink(missing_ok=True)

    raise RuntimeError(
        f"HLS download failed for {url}.\nyt-dlp: {stderr.decode(errors='ignore')[:300]}\n"
        f"ffmpeg: {stderr2.decode(errors='ignore')[:300]}"
    )


async def download_episode(
    stream_url: str,
    dest: Path,
    headers: Optional[dict[str, str]] = None,
) -> Path:
    """Auto-dispatch between HLS (.m3u8) and direct MP4 download."""
    lower = stream_url.lower()
    if ".m3u8" in lower or ".mpd" in lower or "manifest" in lower:
        return await download_hls_stream(stream_url, dest, headers=headers)
    return await download_direct_mp4(stream_url, dest, headers=headers)
