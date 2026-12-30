"""Lossless & GPU-accelerated FFmpeg video stitcher with dual quality audit & MP4 chapters."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
from typing import Callable, Optional, Sequence

from .subtitles import merge_episode_subtitles, normalize_lang_iso639_2

# Callback signature: (stage_id, label, completed, total)
ProgressCallback = Callable[[str, str, int, int], None]

_CACHED_ENCODER: tuple[str, str, list[str]] | None = None


def detect_video_encoder(use_gpu: bool = True) -> tuple[str, str, list[str]]:
    """Probe the fastest working H.264 encoder on this machine (cached once per run).

    Returns (ffmpeg_codec, display_label, quality_args).
    Priority: NVIDIA NVENC -> Intel QuickSync -> AMD AMF -> Windows MediaFoundation -> CPU libx264.
    """
    global _CACHED_ENCODER
    if not use_gpu:
        return ("libx264", "CPU: libx264", ["-preset", "veryfast", "-crf", "20"])
    if _CACHED_ENCODER is not None:
        return _CACHED_ENCODER

    candidates: list[tuple[str, str, list[str]]] = [
        ("h264_nvenc", "GPU: NVIDIA NVENC", ["-preset", "p4", "-cq", "21", "-b:v", "0"]),
        ("h264_qsv", "GPU: Intel QuickSync", ["-preset", "veryfast", "-global_quality", "22"]),
        ("h264_amf", "GPU: AMD AMF", ["-quality", "balanced", "-rc", "cqp", "-qp_i", "21", "-qp_p", "22"]),
        ("h264_mf", "GPU: Windows MF", ["-rate_control", "quality", "-quality", "78"]),
    ]
    for codec, label, args in candidates:
        try:
            res = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=640x360:d=0.2",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:v",
                    codec,
                    *args,
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if res.returncode == 0:
                _CACHED_ENCODER = (codec, label, args)
                return _CACHED_ENCODER
        except Exception:
            continue

    _CACHED_ENCODER = ("libx264", "CPU: libx264", ["-preset", "veryfast", "-crf", "20"])
    return _CACHED_ENCODER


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
    subtitles_embedded: bool = False
    subtitles_episodes: int = 0
    subtitle_sidecar: Optional[Path] = None
    subtitle_sidecars: tuple[Path, ...] = ()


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


def _concat_file_line(path: Path) -> str:
    """Format a path safely for FFmpeg's concat demuxer (escapes apostrophes as '\\'')."""
    escaped = path.resolve().as_posix().replace("'", "'\\''")
    return f"file '{escaped}'"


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


def _normalize_single_clip(
    clip: ClipInfo,
    norm_path: Path,
    target_w: int,
    target_h: int,
    codec: str,
    codec_args: list[str],
) -> None:
    vf = (
        f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
        f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )

    def _build_cmd(v_codec: str, v_args: list[str]) -> list[str]:
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(clip.path)]
        if not clip.audio_codec:
            cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-shortest"])
        cmd.extend(
            [
                "-vf",
                vf,
                "-r",
                "30",
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                v_codec,
                *v_args,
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
        return cmd

    res = subprocess.run(_build_cmd(codec, codec_args), capture_output=True, text=True)
    if res.returncode != 0 and codec != "libx264":
        # Safe per-clip fallback to CPU libx264 if GPU encoder rejects an unusual clip
        res = subprocess.run(
            _build_cmd("libx264", ["-preset", "veryfast", "-crf", "20"]),
            capture_output=True,
            text=True,
        )
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg normalization failed on {clip.path.name}: {res.stderr[:400]}")


def stitch_episodes(
    episode_files: Sequence[tuple[Path, str]],
    output_file: Path,
    series_title: str,
    add_chapters: bool = True,
    use_gpu: bool = True,
    progress_cb: Optional[ProgressCallback] = None,
    subtitle_files: Optional[Sequence[Optional[Path]]] = None,
    subtitle_lang: str = "en",
    premerged_subtitles: Optional[Sequence[tuple[Path, str, int]]] = None,
) -> StitchReport:
    """Stitch ordered (path, label) clips into `output_file`.

    Reports live stage progress via `progress_cb(stage_id, label, done, total)` so the CLI
    can show exact progress during probing, GPU normalization, and final MP4 muxing.
    """
    if not episode_files:
        raise ValueError("No episode files provided for stitching.")

    total_eps = len(episode_files)

    # Stage 1: Parallel ffprobe audit of all downloaded episodes
    if progress_cb:
        progress_cb("probe", f"Probing {total_eps} episodes...", 0, total_eps)
    clips: list[ClipInfo | None] = [None] * total_eps
    probed = 0
    with ThreadPoolExecutor(max_workers=min(6, total_eps)) as pool:
        fut_map = {
            pool.submit(probe_clip, p, label): idx
            for idx, (p, label) in enumerate(episode_files)
        }
        for fut in as_completed(fut_map):
            idx = fut_map[fut]
            clips[idx] = fut.result()
            probed += 1
            if progress_cb:
                progress_cb("probe", f"Probing {total_eps} episodes...", probed, total_eps)

    ordered_clips = [c for c in clips if c is not None]
    source_uniform, source_summary = summarize_source_qualities(ordered_clips)

    work_dir = output_file.parent
    work_dir.mkdir(parents=True, exist_ok=True)

    concat_list = work_dir / "_concat_list.txt"
    chapters_file = work_dir / "_chapters.txt"
    merged_srt_tmp = work_dir / "_merged_subs.srt"
    norm_dir = work_dir / "_norm_clips"
    tmp_out = work_dir / "_stitching_output.tmp.mp4"

    if add_chapters:
        _write_chapters_file(ordered_clips, chapters_file, series_title)

    # Collect soft subtitle tracks (zero hard-burning!):
    # Either pre-merged tracks (e.g. AI-generated translated + original SRTs) OR per-episode site subs.
    sub_tracks: list[tuple[Path, str, str, str]] = []  # (srt_path, short_lang, iso_lang, lang_title)
    subs_ep_count = 0
    if premerged_subtitles:
        for p_srt, lang_code, ep_cnt in premerged_subtitles:
            if p_srt and p_srt.exists() and p_srt.stat().st_size > 10:
                iso_l, title_l = normalize_lang_iso639_2(lang_code)
                short_l = (lang_code or "en").strip().lower().split("-")[0].split("_")[0] or "en"
                sub_tracks.append((p_srt, short_l, iso_l, title_l))
                subs_ep_count = max(subs_ep_count, int(ep_cnt or 0))
    elif subtitle_files and any(p is not None and p.exists() for p in subtitle_files):
        merged_srt, subs_ep_count = merge_episode_subtitles(
            [c.duration for c in ordered_clips],
            subtitle_files,
            merged_srt_tmp,
            lang=subtitle_lang,
        )
        if merged_srt is not None:
            iso_l, title_l = normalize_lang_iso639_2(subtitle_lang)
            short_l = (subtitle_lang or "en").strip().lower().split("-")[0].split("_")[0] or "en"
            sub_tracks.append((merged_srt, short_l, iso_l, title_l))

    stream_copy = _can_stream_copy(ordered_clips)

    try:
        if stream_copy:
            if progress_cb:
                progress_cb("mux", f"Stitching {total_eps} episodes (lossless stream copy)...", 0, 1)
            concat_lines = [_concat_file_line(c.path) for c in ordered_clips]
            concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

            cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat_list)]
            next_in = 1
            chap_idx: Optional[int] = None
            sub_input_indices: list[tuple[int, str, str]] = []
            if add_chapters:
                cmd.extend(["-i", str(chapters_file)])
                chap_idx = next_in
                next_in += 1
            for srt_p, _short_l, iso_l, title_l in sub_tracks:
                cmd.extend(["-sub_charenc", "UTF-8", "-i", str(srt_p)])
                sub_input_indices.append((next_in, iso_l, title_l))
                next_in += 1

            cmd.extend(["-map", "0:v", "-map", "0:a?"])
            for s_in_idx, _, _ in sub_input_indices:
                cmd.extend(["-map", f"{s_in_idx}:0"])
            if chap_idx is not None:
                cmd.extend(["-map_metadata", str(chap_idx)])

            cmd.extend(["-c:v", "copy", "-c:a", "copy"])
            if sub_input_indices:
                cmd.extend(["-c:s", "mov_text"])
                for s_out_idx, (_in_i, iso_l, title_l) in enumerate(sub_input_indices):
                    cmd.extend(
                        [
                            f"-metadata:s:s:{s_out_idx}",
                            f"language={iso_l}",
                            f"-metadata:s:s:{s_out_idx}",
                            f"title={title_l}",
                            f"-disposition:s:{s_out_idx}",
                            "default" if s_out_idx == 0 else "0",
                        ]
                    )
            cmd.extend(["-movflags", "+faststart", str(tmp_out)])
            mode = "lossless (stream copy)"
        else:
            # Stage 2: Normalize mismatched clips independently (GPU-accelerated when available!)
            dim_counts = Counter((c.width, c.height) for c in ordered_clips if c.width and c.height)
            target_w, target_h = dim_counts.most_common(1)[0][0] if dim_counts else (720, 1280)
            target_w = target_w + (target_w % 2)
            target_h = target_h + (target_h % 2)

            codec, enc_label, enc_args = detect_video_encoder(use_gpu=use_gpu)
            norm_workers = 2 if codec != "libx264" else 1
            norm_label = f"Normalizing [{enc_label} -> {target_w}x{target_h}]..."

            if progress_cb:
                progress_cb("normalize", norm_label, 0, total_eps)

            norm_dir.mkdir(parents=True, exist_ok=True)
            norm_paths: list[Path] = [norm_dir / f"clip_{i:04d}.ts" for i in range(1, total_eps + 1)]

            done_norm = 0
            with ThreadPoolExecutor(max_workers=norm_workers) as pool:
                futs = [
                    pool.submit(
                        _normalize_single_clip,
                        ordered_clips[i],
                        norm_paths[i],
                        target_w,
                        target_h,
                        codec,
                        enc_args,
                    )
                    for i in range(total_eps)
                ]
                for fut in as_completed(futs):
                    fut.result()
                    done_norm += 1
                    if progress_cb:
                        progress_cb("normalize", norm_label, done_norm, total_eps)

            if progress_cb:
                progress_cb("mux", "Muxing final MP4 + chapters...", 0, 1)

            concat_lines = [_concat_file_line(p) for p in norm_paths]
            concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

            cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat_list)]
            next_in = 1
            chap_idx = None
            sub_input_indices = []
            if add_chapters:
                cmd.extend(["-i", str(chapters_file)])
                chap_idx = next_in
                next_in += 1
            for srt_p, _short_l, iso_l, title_l in sub_tracks:
                cmd.extend(["-sub_charenc", "UTF-8", "-i", str(srt_p)])
                sub_input_indices.append((next_in, iso_l, title_l))
                next_in += 1

            cmd.extend(["-map", "0:v", "-map", "0:a?"])
            for s_in_idx, _, _ in sub_input_indices:
                cmd.extend(["-map", f"{s_in_idx}:0"])
            if chap_idx is not None:
                cmd.extend(["-map_metadata", str(chap_idx)])

            cmd.extend(["-c:v", "copy", "-c:a", "copy", "-bsf:a", "aac_adtstoasc"])
            if sub_input_indices:
                cmd.extend(["-c:s", "mov_text"])
                for s_out_idx, (_in_i, iso_l, title_l) in enumerate(sub_input_indices):
                    cmd.extend(
                        [
                            f"-metadata:s:s:{s_out_idx}",
                            f"language={iso_l}",
                            f"-metadata:s:s:{s_out_idx}",
                            f"title={title_l}",
                            f"-disposition:s:{s_out_idx}",
                            "default" if s_out_idx == 0 else "0",
                        ]
                    )
            cmd.extend(["-movflags", "+faststart", str(tmp_out)])
            mode = f"re-encoded via {enc_label} ({target_w}x{target_h})"

        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg stitching failed ({mode}): {res.stderr[:500]}")

        if progress_cb:
            progress_cb("mux", "Verifying final MP4 output...", 1, 1)

        # Audit the ACTUAL final stitched output file
        final_info = probe_clip(tmp_out, series_title)
        if final_info.duration <= 1.0:
            raise RuntimeError("Stitched video appears empty or corrupt.")

        final_quality = final_info.quality_label
        final_name = output_file.name.replace("{quality}", final_quality)
        final_path = work_dir / final_name
        tmp_out.replace(final_path)

        sidecar_paths: list[Path] = []
        if len(sub_tracks) == 1 and not premerged_subtitles:
            srt_p = sub_tracks[0][0]
            if srt_p.exists():
                sc = final_path.with_suffix(".srt")
                shutil.copy2(srt_p, sc)
                sidecar_paths.append(sc)
        elif sub_tracks:
            for srt_p, short_l, _iso_l, _title_l in sub_tracks:
                if srt_p.exists():
                    sc = final_path.with_name(f"{final_path.stem}.{short_l}.srt")
                    shutil.copy2(srt_p, sc)
                    sidecar_paths.append(sc)

        sidecar_path: Optional[Path] = sidecar_paths[0] if sidecar_paths else None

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
            subtitles_embedded=bool(sub_tracks),
            subtitles_episodes=subs_ep_count,
            subtitle_sidecar=sidecar_path,
            subtitle_sidecars=tuple(sidecar_paths),
        )
    finally:
        concat_list.unlink(missing_ok=True)
        chapters_file.unlink(missing_ok=True)
        merged_srt_tmp.unlink(missing_ok=True)
        shutil.rmtree(norm_dir, ignore_errors=True)
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
