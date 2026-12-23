"""Lossless FFmpeg video stitcher with dual quality audit & MP4 chapter markers."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


def resolution_label(width: int, height: int) -> str:
    """Return standard resolution tier (e.g. '1080p', '720p', '540p') for vertical or horizontal video."""
    short_side = min(width, height) if width and height else max(width, height)
    if short_side <= 0:
        return "unknown"
    standard_tiers = [2160, 1440, 1080, 720, 540, 480, 360, 240]
    for tier in standard_tiers:
        if abs(short_side - tier) <= 24:
            return f"{tier}p"
    return f"{short_side}p"


@dataclass
class ClipInfo:
    path: Path
    title: str
    duration: float
    video_codec: str
    width: int
    height: int
    audio_codec: str
    sample_rate: str
    bit_rate: int = 0

    @property
    def quality_label(self) -> str:
        return resolution_label(self.width, self.height)

    @property
    def dimensions(self) -> str:
        return f"{self.width}x{self.height}" if self.width and self.height else "unknown"


@dataclass
class StitchReport:
    output_path: Path
    mode: str
    duration: float
    source_uniform: bool
    source_quality_summary: str
    final_quality: str
    final_dimensions: str
    final_codec: str
    final_bitrate_kbps: int


def probe_clip(path: Path, title: str) -> ClipInfo:
    raw = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=20,
    )
    data = json.loads(raw)
    v_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    fmt = data.get("format", {})
    duration = float(fmt.get("duration") or 0.0)
    bit_rate = int(fmt.get("bit_rate") or v_stream.get("bit_rate") or 0)
    return ClipInfo(
        path=path,
        title=title,
        duration=duration,
        video_codec=str(v_stream.get("codec_name") or ""),
        width=int(v_stream.get("width") or 0),
        height=int(v_stream.get("height") or 0),
        audio_codec=str(a_stream.get("codec_name") or ""),
        sample_rate=str(a_stream.get("sample_rate") or ""),
        bit_rate=bit_rate,
    )


def summarize_source_qualities(clips: Sequence[ClipInfo]) -> tuple[bool, str]:
    """Audit all downloaded source episodes and return (all_same_quality, summary_text)."""
    if not clips:
        return True, "none"
    counts = Counter((c.quality_label, c.dimensions) for c in clips)
    if len(counts) == 1:
        (q_label, dims), n = next(iter(counts.items()))
        return True, f"All {n} eps @ {q_label} ({dims})"
    parts = [f"{n} @ {q_label} ({dims})" for (q_label, dims), n in counts.most_common()]
    return False, "Mixed: " + ", ".join(parts)


def _escape_ffmetadata(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("=", "\\=")
        .replace(";", "\\;")
        .replace("#", "\\#")
        .replace("\n", " ")
    )


def _write_chapters_file(clips: Sequence[ClipInfo], dest: Path, series_title: str) -> None:
    lines = [
        ";FFMETADATA1",
        f"title={_escape_ffmetadata(series_title)}",
        "",
    ]
    cursor_ms = 0
    for clip in clips:
        dur_ms = max(1, int(round(clip.duration * 1000)))
        end_ms = cursor_ms + dur_ms
        lines.extend(
            [
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                f"START={cursor_ms}",
                f"END={end_ms}",
                f"title={_escape_ffmetadata(clip.title)}",
                "",
            ]
        )
        cursor_ms = end_ms
    dest.write_text("\n".join(lines), encoding="utf-8")


def _can_stream_copy(clips: Sequence[ClipInfo]) -> bool:
    if not clips:
        return False
    first = clips[0]
    return all(
        c.video_codec == first.video_codec
        and c.width == first.width
        and c.height == first.height
        and c.audio_codec == first.audio_codec
        and c.sample_rate == first.sample_rate
        for c in clips[1:]
    )


def stitch_episodes(
    episode_files: Sequence[tuple[Path, str]],
    output_file: Path,
    series_title: str,
    add_chapters: bool = True,
) -> StitchReport:
    """Stitch ordered (path, label) clips into `output_file`.

    If `output_file.name` contains `{quality}`, it is replaced with the verified
    resolution label of the final stitched file (e.g. `720p`, `1080p`) after
    probing the final output with ffprobe.
    """
    if not episode_files:
        raise ValueError("No episode files provided for stitching.")

    clips = [probe_clip(p, label) for p, label in episode_files]
    source_uniform, source_summary = summarize_source_qualities(clips)

    work_dir = output_file.parent
    work_dir.mkdir(parents=True, exist_ok=True)

    concat_list = work_dir / "_concat_list.txt"
    chapters_file = work_dir / "_chapters.txt"
    norm_dir = work_dir / "_norm_clips"
    tmp_out = work_dir / "_stitching_output.tmp.mp4"

    if add_chapters:
        _write_chapters_file(clips, chapters_file, series_title)

    stream_copy = _can_stream_copy(clips)

    try:
        if stream_copy:
            concat_lines = [
                f"file '{c.path.resolve().as_posix().replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'"
                for c in clips
            ]
            concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

            cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat_list)]
            if add_chapters:
                cmd.extend(["-i", str(chapters_file), "-map", "0", "-map_metadata", "1"])
            cmd.extend(["-c", "copy", "-movflags", "+faststart", str(tmp_out)])
            mode = "lossless (stream copy)"
        else:
            # Normalize each clip independently into uniform MPEG-TS before concat so mismatched
            # resolutions / H.264 extradata (e.g. 1078x1920 vs 1080x1920) never cause NAL corruption.
            dim_counts = Counter((c.width, c.height) for c in clips if c.width and c.height)
            target_w, target_h = dim_counts.most_common(1)[0][0] if dim_counts else (720, 1280)
            # Ensure even dimensions for yuv420p H.264
            target_w = target_w + (target_w % 2)
            target_h = target_h + (target_h % 2)

            norm_dir.mkdir(parents=True, exist_ok=True)
            norm_paths: list[Path] = []
            for idx, c in enumerate(clips, start=1):
                norm_path = norm_dir / f"clip_{idx:04d}.ts"
                norm_cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(c.path)]
                if not c.audio_codec:
                    norm_cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-shortest"])
                norm_cmd.extend(
                    [
                        "-vf",
                        f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                        f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1",
                        "-r",
                        "30",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "veryfast",
                        "-crf",
                        "20",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "128k",
                        "-ar",
                        "44100",
                        "-ac",
                        "2",
                        "-f",
                        "mpegts",
                        str(norm_path),
                    ]
                )
                nres = subprocess.run(norm_cmd, capture_output=True, text=True)
                if nres.returncode != 0:
                    raise RuntimeError(
                        f"FFmpeg normalization failed on {c.path.name}: {nres.stderr[:400]}"
                    )
                norm_paths.append(norm_path)

            concat_lines = [
                f"file '{p.resolve().as_posix().replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'"
                for p in norm_paths
            ]
            concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

            cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat_list)]
            if add_chapters:
                cmd.extend(["-i", str(chapters_file), "-map", "0", "-map_metadata", "1"])
            cmd.extend(["-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(tmp_out)])
            mode = f"re-encoded (normalized to {target_w}x{target_h})"

        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg stitching failed ({mode}): {res.stderr[:500]}")

        # Audit the ACTUAL final stitched output file
        final_info = probe_clip(tmp_out, series_title)
        if final_info.duration <= 1.0:
            raise RuntimeError("Stitched video appears empty or corrupt.")

        final_quality = final_info.quality_label
        final_name = output_file.name.replace("{quality}", final_quality)
        final_path = work_dir / final_name
        tmp_out.replace(final_path)

        codec_str = "/".join(p for p in (final_info.video_codec, final_info.audio_codec) if p) or "unknown"
        bitrate_kbps = int(round(final_info.bit_rate / 1000)) if final_info.bit_rate else 0

        return StitchReport(
            output_path=final_path,
            mode=mode,
            duration=final_info.duration,
            source_uniform=source_uniform,
            source_quality_summary=source_summary,
            final_quality=final_quality,
            final_dimensions=final_info.dimensions,
            final_codec=codec_str,
            final_bitrate_kbps=bitrate_kbps,
        )
    finally:
        concat_list.unlink(missing_ok=True)
        chapters_file.unlink(missing_ok=True)
        shutil.rmtree(norm_dir, ignore_errors=True)
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
