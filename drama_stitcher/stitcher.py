"""Lossless FFmpeg video stitcher with automatic mismatch handling & MP4 chapter markers."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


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
    duration = float(data.get("format", {}).get("duration") or 0.0)
    return ClipInfo(
        path=path,
        title=title,
        duration=duration,
        video_codec=str(v_stream.get("codec_name") or ""),
        width=int(v_stream.get("width") or 0),
        height=int(v_stream.get("height") or 0),
        audio_codec=str(a_stream.get("codec_name") or ""),
        sample_rate=str(a_stream.get("sample_rate") or ""),
    )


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
) -> tuple[Path, str, float]:
    """Stitch ordered (path, label) clips into `output_file`.

    Returns (output_file, mode_used, total_duration_seconds).
    """
    if not episode_files:
        raise ValueError("No episode files provided for stitching.")

    clips = [probe_clip(p, label) for p, label in episode_files]
    work_dir = output_file.parent
    work_dir.mkdir(parents=True, exist_ok=True)

    concat_list = work_dir / "_concat_list.txt"
    chapters_file = work_dir / "_chapters.txt"
    tmp_out = output_file.with_name(output_file.stem + ".stitching.mp4")

    # Write concat demuxer list (escaped forward slashes work cleanly on Windows ffmpeg)
    concat_lines = []
    for c in clips:
        escaped_path = c.path.resolve().as_posix().replace("'", "'\\''")
        concat_lines.append(f"file '{escaped_path}'")
    concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

    if add_chapters:
        _write_chapters_file(clips, chapters_file, series_title)

    stream_copy = _can_stream_copy(clips)

    try:
        if stream_copy:
            cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat_list)]
            if add_chapters:
                cmd.extend(["-i", str(chapters_file), "-map", "0", "-map_metadata", "1"])
            cmd.extend(["-c", "copy", "-movflags", "+faststart", str(tmp_out)])
            mode = "lossless (stream copy)"
        else:
            # Normalize mismatched clips to the dominant resolution/codec
            target_w = clips[0].width or 720
            target_h = clips[0].height or 1280
            cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat_list)]
            if add_chapters:
                cmd.extend(["-i", str(chapters_file), "-map", "0:v", "-map", "0:a?", "-map_metadata", "1"])
            cmd.extend(
                [
                    "-vf",
                    f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                    f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1",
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
                    "-movflags",
                    "+faststart",
                    str(tmp_out),
                ]
            )
            mode = "re-encoded (normalized mismatched clips)"

        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg stitching failed ({mode}): {res.stderr[:500]}")

        final_info = probe_clip(tmp_out, series_title)
        if final_info.duration <= 1.0:
            raise RuntimeError("Stitched video appears empty or corrupt.")

        tmp_out.replace(output_file)
        return output_file, mode, final_info.duration
    finally:
        concat_list.unlink(missing_ok=True)
        chapters_file.unlink(missing_ok=True)
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
