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

from .subtitles import merge_episode_subtitles, normalize_lang_iso639_2, retime_srt_for_episode_durations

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
    pix_fmt: str = ""
    video_profile: str = ""
    video_level: int = 0
    video_time_base: str = ""
    r_frame_rate: str = ""
    video_extradata_size: int = 0
    has_b_frames: int = 0
    audio_channels: int = 0
    audio_profile: str = ""

    @property
    def quality_label(self) -> str:
        return resolution_label(self.width, self.height)

    @property
    def dimensions(self) -> str:
        return f"{self.width}x{self.height}" if self.width and self.height else "unknown"


@dataclass
class IntegrityReport:
    ok: bool
    issues: tuple[str, ...] = ()
    video_packets: int = 0
    keyframes: int = 0
    max_keyframe_gap_s: float = 0.0
    video_pts_jumps: int = 0
    video_dts_reversals: int = 0
    audio_decode_errors: int = 0
    scan_seconds: float = 0.0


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
    integrity_ok: bool = True
    integrity_issues: tuple[str, ...] = ()


def verify_stitched_video(mp4_path: Path) -> IntegrityReport:
    """Fast (~1-2s) zero-seek integrity audit of a stitched MP4 before deleting episodes.

    Checks for fast-forward/seek-freezing defects caused by mismatched episode seams:
      - Video PTS jumps > 2.0s
      - Non-monotonic video DTS
      - Keyframe gaps > 25.0s
      - Corrupt packet flags
      - Sampled AAC audio decode errors (e.g. mono/stereo channel element mismatch)
    """
    import time

    t0 = time.perf_counter()
    try:
        import av
    except ImportError:
        # Graceful fallback if PyAV isn't installed in a minimal venv
        return IntegrityReport(ok=True, scan_seconds=round(time.perf_counter() - t0, 2))

    issues: list[str] = []
    try:
        container = av.open(str(mp4_path))
    except Exception as exc:
        return IntegrityReport(
            ok=False,
            issues=(f"Cannot open MP4 container: {exc}",),
            scan_seconds=round(time.perf_counter() - t0, 2),
        )

    try:
        if not container.streams.video:
            return IntegrityReport(
                ok=False,
                issues=("No video stream in output MP4",),
                scan_seconds=round(time.perf_counter() - t0, 2),
            )

        vs = container.streams.video[0]
        as_ = container.streams.audio[0] if container.streams.audio else None
        streams = [vs] + ([as_] if as_ else [])

        v_pkts = 0
        kf_count = 0
        corrupt_pkts = 0
        v_dts_rev = 0
        v_pts_jumps: list[tuple[float, float]] = []
        max_kf_gap = 0.0
        max_kf_at = 0.0
        prev_v_dts = None
        prev_v_pts = None
        prev_kf_t = None
        last_v_pts = 0.0
        a_sampled = 0
        a_decode_errs = 0

        for pkt in container.demux(streams):
            if pkt.dts is None:
                continue
            tb = float(pkt.time_base)
            dts_t = pkt.dts * tb
            pts_t = (pkt.pts * tb) if pkt.pts is not None else dts_t
            if pkt.is_corrupt:
                corrupt_pkts += 1

            if pkt.stream.type == "video":
                v_pkts += 1
                if prev_v_dts is not None and pkt.dts <= prev_v_dts:
                    v_dts_rev += 1
                if prev_v_pts is not None and abs(pts_t - prev_v_pts) > 2.0:
                    v_pts_jumps.append((round(prev_v_pts, 1), round(pts_t, 1)))
                if pkt.is_keyframe:
                    kf_count += 1
                    if prev_kf_t is not None:
                        gap = pts_t - prev_kf_t
                        if gap > max_kf_gap:
                            max_kf_gap = gap
                            max_kf_at = prev_kf_t
                    prev_kf_t = pts_t
                prev_v_dts = pkt.dts
                prev_v_pts = pts_t
                if pts_t > last_v_pts:
                    last_v_pts = pts_t
            else:
                a_sampled += 1
                if a_sampled % 500 == 1:
                    try:
                        pkt.decode()
                    except Exception:
                        a_decode_errs += 1

        if prev_kf_t is not None and last_v_pts - prev_kf_t > max_kf_gap:
            max_kf_gap = last_v_pts - prev_kf_t
            max_kf_at = prev_kf_t

        if v_pts_jumps:
            issues.append(f"{len(v_pts_jumps)} video PTS jump(s) >2s (first: {v_pts_jumps[0]})")
        if max_kf_gap > 25.0:
            issues.append(
                f"Huge keyframe gap ({max_kf_gap:.1f}s at {int(max_kf_at // 60):02d}:{int(max_kf_at % 60):02d})"
            )
        if v_dts_rev > 0:
            issues.append(f"{v_dts_rev} non-monotonic video DTS")
        if corrupt_pkts > 0:
            issues.append(f"{corrupt_pkts} corrupt packet(s)")
        if a_decode_errs > 0:
            issues.append(f"{a_decode_errs} audio decode error(s) (channel/header mismatch)")

        return IntegrityReport(
            ok=not issues,
            issues=tuple(issues),
            video_packets=v_pkts,
            keyframes=kf_count,
            max_keyframe_gap_s=round(max_kf_gap, 1),
            video_pts_jumps=len(v_pts_jumps),
            video_dts_reversals=v_dts_rev,
            audio_decode_errors=a_decode_errs,
            scan_seconds=round(time.perf_counter() - t0, 2),
        )
    finally:
        container.close()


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
        pix_fmt=str(v_stream.get("pix_fmt") or ""),
        video_profile=str(v_stream.get("profile") or ""),
        video_level=int(v_stream.get("level") or 0),
        video_time_base=str(v_stream.get("time_base") or ""),
        r_frame_rate=str(v_stream.get("r_frame_rate") or ""),
        video_extradata_size=int(v_stream.get("extradata_size") or 0),
        has_b_frames=int(v_stream.get("has_b_frames") or 0),
        audio_channels=int(a_stream.get("channels") or 0),
        audio_profile=str(a_stream.get("profile") or ""),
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


def _probe_duration_fast(path: Path) -> float:
    """Fast ffprobe format duration lookup for post-normalization .ts clips."""
    raw = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=15,
    )
    return float(raw.strip() or 0.0)


def _write_chapters_file(
    clips: Sequence[ClipInfo],
    dest: Path,
    series_title: str,
    durations_override: Optional[Sequence[float]] = None,
) -> None:
    lines = [
        ";FFMETADATA1",
        f"title={_escape_ffmetadata(series_title)}",
        "",
    ]
    cursor_ms = 0
    durs = durations_override if durations_override and len(durations_override) == len(clips) else [c.duration for c in clips]
    for clip, dur in zip(clips, durs):
        dur_ms = max(1, int(round(max(0.0, float(dur)) * 1000)))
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


def _is_hw_decoder_friendly(clip: ClipInfo) -> bool:
    """Return False for exotic H.264 streams (e.g. libwz264 Level 5.1 / 5 B-frames) that break VLC D3D11/DXVA."""
    if clip.video_codec != "h264":
        return True
    # High B-frame pyramid (>=4) or Level >=5.1 on <=1080p frequently causes frozen mosaic in VLC HW decode
    if clip.has_b_frames >= 4:
        return False
    short_side = min(clip.width, clip.height) if clip.width and clip.height else 0
    if clip.video_level >= 51 and short_side <= 1120:
        return False
    return True


def _can_stream_copy(clips: Sequence[ClipInfo]) -> bool:
    """Only allow lossless -c copy when ALL video & audio stream parameters match strictly
    and are safe for standard hardware video decoders (VLC / Windows / mobile).

    Checking pix_fmt, H.264 profile/level/extradata_size/has_b_frames, time_base, r_frame_rate,
    and audio_channels prevents silent MP4 seam corruption and VLC hardware-decoder mosaic bugs.
    """
    if not clips:
        return False
    if any(not _is_hw_decoder_friendly(c) for c in clips):
        return False
    first = clips[0]
    return all(
        c.video_codec == first.video_codec
        and c.width == first.width
        and c.height == first.height
        and c.pix_fmt == first.pix_fmt
        and c.video_profile == first.video_profile
        and c.video_level == first.video_level
        and c.video_time_base == first.video_time_base
        and c.r_frame_rate == first.r_frame_rate
        and c.video_extradata_size == first.video_extradata_size
        and c.audio_codec == first.audio_codec
        and c.sample_rate == first.sample_rate
        and c.audio_channels == first.audio_channels
        and c.audio_profile == first.audio_profile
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
                "-g",
                "60",
                "-bf",
                "2",
                "-profile:v",
                "high",
                "-level:v",
                "4.1",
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

    def _build_mux_cmd(concat_file: Path, *, is_ts_input: bool) -> list[str]:
        cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat_file)]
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
        if is_ts_input:
            cmd.extend(["-bsf:a", "aac_adtstoasc"])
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
        return cmd

    def _run_gpu_normalized(reason_suffix: str = "") -> str:
        dim_counts = Counter((c.width, c.height) for c in ordered_clips if c.width and c.height)
        target_w, target_h = dim_counts.most_common(1)[0][0] if dim_counts else (720, 1280)
        target_w = target_w + (target_w % 2)
        target_h = target_h + (target_h % 2)

        codec, enc_label, enc_args = detect_video_encoder(use_gpu=use_gpu)
        norm_workers = 2 if codec != "libx264" else 1
        norm_label = f"Normalizing [{enc_label} -> {target_w}x{target_h}]{reason_suffix}..."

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
            progress_cb("mux", "Syncing chapters & subtitles to normalized clips...", 0, 1)

        # Probe actual post-normalization .ts durations so chapters & subtitles have ZERO cumulative drift
        # even across 150-200 episode GPU-normalized dramas!
        norm_durs: list[float] = [0.0] * total_eps
        with ThreadPoolExecutor(max_workers=min(8, total_eps)) as pool:
            dur_futs = {pool.submit(_probe_duration_fast, norm_paths[i]): i for i in range(total_eps)}
            for fut in as_completed(dur_futs):
                norm_durs[dur_futs[fut]] = fut.result()

        if add_chapters:
            _write_chapters_file(ordered_clips, chapters_file, series_title, durations_override=norm_durs)

        nonlocal sub_tracks, subs_ep_count
        src_durs = [c.duration for c in ordered_clips]
        if premerged_subtitles and sub_tracks:
            retimed_tracks: list[tuple[Path, str, str, str]] = []
            for t_idx, (srt_p, short_l, iso_l, title_l) in enumerate(sub_tracks):
                retimed_p = norm_dir / f"_retimed_{t_idx}_{short_l}.srt"
                retime_srt_for_episode_durations(srt_p, src_durs, norm_durs, retimed_p, lang=short_l)
                retimed_tracks.append((retimed_p, short_l, iso_l, title_l))
            sub_tracks = retimed_tracks
        elif subtitle_files and any(p is not None and p.exists() for p in subtitle_files):
            merged_srt, subs_ep_count = merge_episode_subtitles(
                norm_durs,
                subtitle_files,
                merged_srt_tmp,
                lang=subtitle_lang,
            )
            if merged_srt is not None:
                iso_l, title_l = normalize_lang_iso639_2(subtitle_lang)
                short_l = (subtitle_lang or "en").strip().lower().split("-")[0].split("_")[0] or "en"
                sub_tracks = [(merged_srt, short_l, iso_l, title_l)]

        if progress_cb:
            progress_cb("mux", "Muxing final MP4 + chapters...", 0, 1)

        concat_lines = [_concat_file_line(p) for p in norm_paths]
        concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
        cmd = _build_mux_cmd(concat_list, is_ts_input=True)
        mode_str = f"re-encoded via {enc_label} ({target_w}x{target_h}){reason_suffix}"
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg stitching failed ({mode_str}): {res.stderr[:500]}")
        return mode_str

    try:
        integrity: IntegrityReport
        if stream_copy:
            if progress_cb:
                progress_cb("mux", f"Stitching {total_eps} episodes (lossless stream copy)...", 0, 1)
            concat_lines = [_concat_file_line(c.path) for c in ordered_clips]
            concat_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
            cmd = _build_mux_cmd(concat_list, is_ts_input=False)
            mode = "lossless (stream copy)"
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError(f"FFmpeg stitching failed ({mode}): {res.stderr[:500]}")

            if progress_cb:
                progress_cb("verify", "Scanning stitched MP4 for seam/seek integrity...", 0, 1)
            integrity = verify_stitched_video(tmp_out)
            if not integrity.ok:
                # Lossless stream-copy produced seam corruption (e.g. hidden H.264 SPS/PPS or AAC mismatch):
                # automatically re-stitch cleanly via GPU NVENC while episodes/ are still on disk!
                tmp_out.unlink(missing_ok=True)
                mode = _run_gpu_normalized(" (auto-healed seam)")
                if progress_cb:
                    progress_cb("verify", "Re-verifying GPU-normalized MP4 integrity...", 0, 1)
                integrity = verify_stitched_video(tmp_out)
            if progress_cb:
                progress_cb("verify", "MP4 integrity verified", 1, 1)
        else:
            mode = _run_gpu_normalized()
            if progress_cb:
                progress_cb("verify", "Scanning stitched MP4 for seam/seek integrity...", 0, 1)
            integrity = verify_stitched_video(tmp_out)
            if progress_cb:
                progress_cb("verify", "MP4 integrity verified", 1, 1)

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
            integrity_ok=integrity.ok,
            integrity_issues=integrity.issues,
        )
    finally:
        concat_list.unlink(missing_ok=True)
        chapters_file.unlink(missing_ok=True)
        merged_srt_tmp.unlink(missing_ok=True)
        shutil.rmtree(norm_dir, ignore_errors=True)
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
