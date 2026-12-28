"""Concurrent episode downloader supporting direct MP4 and HLS (.m3u8) streams."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urljoin

import httpx

from .browser import DEFAULT_USER_AGENT


class DRMProtectedError(RuntimeError):
    """Raised when a downloaded video file or source uses DRM / proprietary frame encryption."""

    def __init__(self, message: str, series_title: str = "") -> None:
        super().__init__(message)
        self.series_title = series_title


def detect_drm(file_path: Path) -> str | None:
    """Inspect container tags/codec tags via ffprobe and return DRM label if encrypted, else None."""
    if not file_path.exists() or file_path.stat().st_size < 10_000:
        return None
    try:
        raw = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format_tags:stream=codec_tag_string",
                "-of",
                "json",
                str(file_path),
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        )
        data = json.loads(raw)
        tags = data.get("format", {}).get("tags", {}) or {}
        for k in tags:
            kl = str(k).lower()
            if "aliyunprivatekey" in kl:
                return "Aliyun Private Encryption DRM"
            if "drm" in kl or "privatekeyuri" in kl:
                return f"Encrypted DRM ({k})"
        for s in data.get("streams", []):
            tag = str(s.get("codec_tag_string") or "").lower()
            if tag in ("encv", "enca", "cenc", "cbcs"):
                return f"CENC/Widevine DRM ({tag})"
    except Exception:
        pass
    return None


def probe_media_health(file_path: Path) -> tuple[float, bool, bool]:
    """Return (duration_sec, has_valid_video_stream, has_audio_stream) via a single ffprobe call."""
    if not file_path.exists() or file_path.stat().st_size < 10_000:
        return 0.0, False, False
    try:
        raw = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,width,height",
                "-of",
                "json",
                str(file_path),
            ],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        )
        data = json.loads(raw)
        dur = float((data.get("format") or {}).get("duration") or 0.0)
        has_video = False
        has_audio = False
        for s in data.get("streams") or []:
            ctype = str(s.get("codec_type") or "").lower()
            if ctype == "video":
                w = int(s.get("width") or 0)
                h = int(s.get("height") or 0)
                if w > 0 and h > 0:
                    has_video = True
            elif ctype == "audio":
                has_audio = True
        return dur, has_video, has_audio
    except Exception:
        return 0.0, False, False


def get_media_duration(file_path: Path) -> float:
    """Return video duration in seconds via ffprobe, or 0.0 if invalid."""
    dur, _, _ = probe_media_health(file_path)
    return dur


def is_valid_video(file_path: Path) -> bool:
    """Return True only when the file has duration > 1s AND a real decodable video stream."""
    dur, has_video, _ = probe_media_health(file_path)
    return dur > 1.0 and has_video


async def download_direct_mp4(
    url: str,
    dest: Path,
    headers: Optional[dict[str, str]] = None,
    retries: int = 3,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """Download a direct MP4 stream with atomic .part write, byte-length check, and retries."""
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
            # On retry after a 403, also try without Referer/Origin (some CDNs enforce no-referrer)
            attempt_headers = dict(req_headers)
            if attempt >= 2 and isinstance(last_err, httpx.HTTPStatusError) and last_err.response.status_code == 403:
                attempt_headers.pop("Referer", None)
                attempt_headers.pop("Origin", None)

            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(connect=20.0, read=60.0, write=30.0, pool=20.0),
                headers=attempt_headers,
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

            if total > 0 and downloaded < total:
                raise RuntimeError(
                    f"Incomplete MP4 download: received {downloaded:,} of {total:,} bytes"
                )

            drm = detect_drm(part)
            if drm:
                part.unlink(missing_ok=True)
                raise DRMProtectedError(
                    f"This drama uses {drm} and cannot be downloaded or stitched."
                )

            dur, has_video, has_audio = probe_media_health(part)
            if dur > 1.0 and not has_video and has_audio:
                part.unlink(missing_ok=True)
                raise DRMProtectedError(
                    "Downloaded episode has audio only (video track is encrypted or unreadable). "
                    "Try searching DramArchive, DramaKizz, ChartDrama, or DramaFren!"
                )
            if dur > 1.0 and has_video:
                part.replace(dest)
                return dest
            raise RuntimeError(f"Downloaded file failed ffprobe video validation: {part}")
        except DRMProtectedError:
            raise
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


def _check_playlist_encryption(playlist_text: str) -> None:
    """Raise DRMProtectedError if an HLS playlist uses proprietary/non-HTTP key schemes."""
    for line in playlist_text.splitlines():
        s = line.strip()
        if not s.startswith("#EXT-X-KEY:"):
            continue
        upper = s.upper()
        if "METHOD=SAMPLE-AES" in upper or "WIDEVINE" in upper or "FAIRPLAY" in upper or "PLAYREADY" in upper:
            raise DRMProtectedError(
                "This episode uses HLS DRM (SAMPLE-AES / Widevine / FairPlay) and cannot be downloaded "
                "from this site. Try searching DramArchive, DramaKizz, ChartDrama, or DramaFren!"
            )
        uri_m = re.search(r'URI="([^"]+)"', s, re.I)
        if uri_m:
            uri = uri_m.group(1).strip()
            has_scheme = re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", uri)
            is_http = uri.lower().startswith(("http://", "https://"))
            if (has_scheme and not is_http) or "offline-key" in uri.lower():
                raise DRMProtectedError(
                    f"This episode uses proprietary HLS encryption ({uri[:48]}) and cannot be downloaded "
                    "from this site. Try searching DramArchive, DramaKizz, ChartDrama, or DramaFren!"
                )


async def _inspect_hls_playlist(url: str, req_headers: dict[str, str]) -> float | None:
    """Pre-check an HLS playlist for proprietary encryption and compute expected #EXTINF duration.

    Returns expected duration in seconds (or None if playlist couldn't be pre-inspected).
    Raises DRMProtectedError immediately if proprietary encryption (e.g. local://offline-key) is found.
    """
    async def _fetch_text(target: str) -> str:
        async with httpx.AsyncClient(follow_redirects=True, timeout=12.0) as client:
            resp = await client.get(target, headers=req_headers)
            if resp.status_code == 403 and ("Referer" in req_headers or "Origin" in req_headers):
                no_ref = {k: v for k, v in req_headers.items() if k.lower() not in ("referer", "origin")}
                resp = await client.get(target, headers=no_ref)
            if resp.status_code == 200 and "#EXTM3U" in resp.text[:256]:
                return resp.text
        return ""

    try:
        text = await _fetch_text(url)
    except Exception:
        return None
    if not text:
        return None

    _check_playlist_encryption(text)

    # If master playlist, inspect the first variant playlist for encryption & duration
    if "#EXT-X-STREAM-INF" in text:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        variant_url = ""
        for idx, ln in enumerate(lines):
            if ln.startswith("#EXT-X-STREAM-INF") and idx + 1 < len(lines) and not lines[idx + 1].startswith("#"):
                variant_url = urljoin(url, lines[idx + 1])
                break
        if variant_url:
            try:
                vtext = await _fetch_text(variant_url)
            except Exception:
                return None
            if vtext:
                _check_playlist_encryption(vtext)
                text = vtext

    extinf_vals = [float(v) for v in re.findall(r"#EXTINF:\s*([\d.]+)", text)]
    return sum(extinf_vals) if extinf_vals else None


def _validate_hls_output(tmp_out: Path, expected_duration: float | None) -> tuple[bool, str]:
    """Validate a downloaded HLS file for DRM, video stream presence, and expected duration.

    Raises DRMProtectedError immediately if DRM or audio-only encrypted video is detected.
    Returns (ok, error_reason) for transient/truncation failures.
    """
    if not tmp_out.exists() or tmp_out.stat().st_size < 10_000:
        tmp_out.unlink(missing_ok=True)
        return False, "Downloaded HLS output file is missing or empty"

    drm = detect_drm(tmp_out)
    if drm:
        tmp_out.unlink(missing_ok=True)
        raise DRMProtectedError(f"This drama uses {drm} and cannot be downloaded or stitched.")

    dur, has_video, has_audio = probe_media_health(tmp_out)
    if dur > 1.0 and not has_video and has_audio:
        tmp_out.unlink(missing_ok=True)
        raise DRMProtectedError(
            "Downloaded episode has audio only (video track is custom-encrypted or unreadable). "
            "Try searching DramArchive, DramaKizz, ChartDrama, or DramaFren!"
        )
    if not (dur > 1.0 and has_video):
        tmp_out.unlink(missing_ok=True)
        return False, f"No valid video stream in downloaded HLS output (dur={dur:.1f}s)"

    if expected_duration and expected_duration >= 15.0 and dur < expected_duration * 0.85:
        tmp_out.unlink(missing_ok=True)
        return (
            False,
            f"Truncated HLS download: got {dur:.1f}s of expected {expected_duration:.1f}s playlist duration",
        )
    return True, ""


async def _run_ytdlp_once(url: str, tmp_out: Path, req_headers: dict[str, str], retries: int) -> tuple[bool, str]:
    cmd = [
        *_ytdlp_executable(),
        "--no-warnings",
        "--quiet",
        "--abort-on-unavailable-fragment",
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
    for k, v in req_headers.items():
        cmd.extend(["--add-header", f"{k}:{v}"])
    cmd.append(url)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size >= 10_000:
        return True, ""
    if tmp_out.exists():
        tmp_out.unlink(missing_ok=True)
    return False, stderr.decode(errors="ignore")[:300]


async def download_hls_stream(
    url: str,
    dest: Path,
    headers: Optional[dict[str, str]] = None,
    retries: int = 3,
) -> Path:
    """Download an HLS (.m3u8) or DASH stream to MP4 using yt-dlp (with pre-check, no-referer & ffmpeg fallback)."""
    if is_valid_video(dest):
        return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = dest.with_name(dest.stem + ".tmp.mp4")

    req_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)

    # Pre-check playlist for proprietary encryption (e.g. local://offline-key) and expected duration
    expected_duration = await _inspect_hls_playlist(url, req_headers)

    ok, err1 = await _run_ytdlp_once(url, tmp_out, req_headers, retries)
    if ok:
        valid, v_err = _validate_hls_output(tmp_out, expected_duration)
        if valid:
            tmp_out.replace(dest)
            return dest
        err1 = v_err

    # Retry without Referer/Origin if CDN rejects cross-origin Referer (e.g. GoodShort no-referrer)
    if "Referer" in req_headers or "Origin" in req_headers:
        no_ref_headers = {k: v for k, v in req_headers.items() if k.lower() not in ("referer", "origin")}
        ok2, err_noref = await _run_ytdlp_once(url, tmp_out, no_ref_headers, retries)
        if ok2:
            valid2, v_err2 = _validate_hls_output(tmp_out, expected_duration)
            if valid2:
                tmp_out.replace(dest)
                return dest
            err_noref = v_err2
        if err_noref:
            err1 = f"{err1} | no-ref: {err_noref}"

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

    if proc2.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size >= 10_000:
        valid3, v_err3 = _validate_hls_output(tmp_out, expected_duration)
        if valid3:
            tmp_out.replace(dest)
            return dest
        stderr2_txt = v_err3
    else:
        stderr2_txt = stderr2.decode(errors="ignore")[:240]

    if tmp_out.exists():
        tmp_out.unlink(missing_ok=True)

    raise RuntimeError(
        f"HLS download failed for {url}.\nyt-dlp: {err1[:240]}\n"
        f"ffmpeg: {stderr2_txt[:240]}"
    )


async def download_episode(
    stream_url: str,
    dest: Path,
    headers: Optional[dict[str, str]] = None,
    stream_type: str = "auto",
) -> Path:
    """Auto-dispatch between HLS (.m3u8) and direct MP4 download."""
    st = (stream_type or "auto").lower()
    lower = stream_url.lower()
    if st == "hls" or (st == "auto" and (".m3u8" in lower or ".mpd" in lower or "manifest" in lower)):
        return await download_hls_stream(stream_url, dest, headers=headers)
    return await download_direct_mp4(stream_url, dest, headers=headers)
