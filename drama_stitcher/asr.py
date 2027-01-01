"""Local GPU episode-by-episode Speech-to-Text (STT) for Drama Stitcher.

Runs completely locally ($0) on NVIDIA CUDA GPUs (or CPU fallback) BEFORE episodes are
stitched or deleted, so every episode has clean boundaries with zero mid-sentence slicing
and zero timestamp drift across long 60-80 episode dramas.

Supported local engines:
  - `paraformer-zh` (default for Chinese): Alibaba FunASR Paraformer-Large + FSMN-VAD + ct-punc
    with native sentence & character-level millisecond timestamps.
  - `sensevoice` (fast multilingual CJK: zh/yue/ja/ko/en): FunASR SenseVoiceSmall + FSMN-VAD.
  - `faster-whisper` (any language, e.g. en/es/fr/ar/fa/ko/ja/zh): CTranslate2 Whisper large-v3-turbo + Silero VAD.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Optional, Sequence

from .logger import ProcessLogger
from .subtitles import _format_srt_time, parse_subtitles

# Callback signature: (done_episodes, total_episodes, status_message)
ASRProgressCallback = Callable[[int, int, str], None]

_SENSEVOICE_TAG_RE = re.compile(r"<\|[^|]+\|>")

# Maximum single subtitle cue length before splitting long utterances using char timestamps
_MAX_CJK_CHARS_PER_CUE = 26
_MAX_LATIN_CHARS_PER_CUE = 64
_MAX_CUE_DURATION_SEC = 5.5
_MIN_CUE_DURATION_SEC = 0.25
_MAX_INTERNAL_SILENCE_MS = 1200  # Split Paraformer cues across >1.2s silent pauses!

_SOFT_SPLIT_CHARS = set("，,、；;：:！？!?。.")


@dataclass
class ASREpisodeResult:
    episode_index: int
    srt_path: Path
    cue_count: int
    char_count: int
    audio_duration: float
    elapsed_sec: float
    resumed: bool = False


@dataclass
class ASRSeriesReport:
    engine: str
    device: str
    source_lang: str
    total_episodes: int
    transcribed_episodes: int
    resumed_episodes: int
    total_cues: int
    total_audio_sec: float
    total_elapsed_sec: float
    episode_srts: list[Optional[Path]]


def _detect_cuda_device() -> tuple[str, str]:
    """Return (device_str, display_name) for PyTorch/CTranslate2."""
    try:
        import torch

        if torch.cuda.is_available():
            name = torch.cuda.get_device_name(0)
            return "cuda:0", f"GPU: {name}"
    except Exception:
        pass
    return "cpu", "CPU"


def extract_wav_16k(video_path: Path, wav_path: Path) -> float:
    """Extract 16 kHz mono 16-bit PCM WAV from `video_path` using FFmpeg. Returns duration in sec."""
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(wav_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size < 100:
        raise RuntimeError(f"FFmpeg audio extraction failed for {video_path.name}: {res.stderr[:300]}")

    # Compute exact duration from PCM byte size (16000 samples/sec * 2 bytes/sample = 32000 bytes/sec)
    pcm_bytes = max(0, wav_path.stat().st_size - 44)
    return pcm_bytes / 32000.0


def _write_srt_cues(cues: Sequence[tuple[float, float, str]], dest: Path) -> int:
    """Write normalized (start_sec, end_sec, text) cues to UTF-8 SRT. Returns cue count."""
    blocks: list[str] = []
    num = 1
    prev_end = 0.0
    for st, en, raw_text in cues:
        text = re.sub(r"\s+", " ", (raw_text or "").strip())
        if not text:
            continue
        start = max(0.0, float(st))
        end = max(start + _MIN_CUE_DURATION_SEC, float(en))
        # Prevent tiny timestamp overlaps between consecutive cues
        if start < prev_end and prev_end - start < 0.35:
            start = prev_end
            if end <= start + 0.05:
                end = start + _MIN_CUE_DURATION_SEC
        blocks.append(
            f"{num}\n{_format_srt_time(start)} --> {_format_srt_time(end)}\n{text}\n"
        )
        prev_end = end
        num += 1

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(blocks) + ("\n" if blocks else ""), encoding="utf-8")
    return len(blocks)


def _split_paraformer_sentence(
    text: str,
    timestamps: list[list[int]],
    fallback_start_ms: int,
    fallback_end_ms: int,
) -> list[tuple[float, float, str]]:
    """Split a Paraformer sentence into clean subtitle cues using char-level timestamps.

    First splits across any internal silence gap > 1.2s (so pauses never stretch a single cue
    for 6-8 seconds), then splits long phrases naturally on punctuation.
    """
    clean = text.strip()
    if not clean:
        return []

    # Step 1: Split across internal silence gaps (> 1.2s) using FunASR's token timestamps!
    if timestamps and len(timestamps) >= 2:
        gap_splits: list[int] = []
        for ti in range(1, len(timestamps)):
            if timestamps[ti][0] - timestamps[ti - 1][1] >= _MAX_INTERNAL_SILENCE_MS:
                gap_splits.append(ti)
        if gap_splits:
            # Map token indices onto characters of `clean` (ignoring punctuation when counting tokens)
            char_positions: list[int] = [
                ci for ci, ch in enumerate(clean) if re.match(r"[\w\u4e00-\u9fff]", ch)
            ]
            if len(char_positions) >= len(gap_splits) + 1:
                n_ts = len(timestamps)
                n_ch = len(char_positions)
                sub_results: list[tuple[float, float, str]] = []
                prev_ti = 0
                prev_ci = 0
                for g_ti in gap_splits + [n_ts]:
                    if g_ti >= n_ts:
                        cut_ci = len(clean)
                    else:
                        mapped_idx = min(n_ch - 1, max(0, int(round((g_ti / n_ts) * n_ch))))
                        cut_ci = char_positions[mapped_idx]
                        # Keep any immediately preceding punctuation attached to the previous chunk
                        while cut_ci > prev_ci and clean[cut_ci - 1] in " \t":
                            cut_ci -= 1
                    sub_txt = clean[prev_ci:cut_ci].strip()
                    sub_ts = timestamps[prev_ti:g_ti]
                    if sub_txt and sub_ts:
                        sub_results.extend(
                            _split_paraformer_sentence(sub_txt, sub_ts, sub_ts[0][0], sub_ts[-1][1])
                        )
                    prev_ti = g_ti
                    prev_ci = cut_ci
                if sub_results:
                    return sub_results

    # Detect whether this segment is predominantly Latin/English vs CJK
    cjk_chars = len(re.findall(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", clean))
    latin_chars = len(re.findall(r"[A-Za-z]", clean))
    is_latin_dominant = latin_chars > cjk_chars
    max_chars = _MAX_LATIN_CHARS_PER_CUE if is_latin_dominant else _MAX_CJK_CHARS_PER_CUE

    dur_sec = max(0.0, (fallback_end_ms - fallback_start_ms) / 1000.0)
    if len(clean) <= max_chars and dur_sec <= _MAX_CUE_DURATION_SEC:
        return [(fallback_start_ms / 1000.0, fallback_end_ms / 1000.0, clean)]

    # Split on natural Chinese/English punctuation first
    parts = [p.strip() for p in re.split(r"(?<=[，,、；;：:！？!?。\.])\s*", clean) if p.strip()]
    # Merge tiny fragments so we don't emit 2-character flicker cues
    merged: list[str] = []
    sep = " " if is_latin_dominant else ""
    for p in parts:
        if merged and len(merged[-1]) + len(sep) + len(p) <= max_chars:
            merged[-1] = merged[-1] + sep + p
        else:
            merged.append(p)

    # Hard-wrap any remaining very long chunk (respecting word spaces for Latin text!)
    final_parts: list[str] = []
    for seg in merged:
        while len(seg) > max_chars + 4:
            cut = max_chars
            if is_latin_dominant:
                space_pos = seg.rfind(" ", 0, max_chars + 1)
                if space_pos > max_chars // 3:
                    cut = space_pos
            final_parts.append(seg[:cut].strip())
            seg = seg[cut:].strip()
        if seg:
            final_parts.append(seg)

    if len(final_parts) <= 1:
        return [(fallback_start_ms / 1000.0, fallback_end_ms / 1000.0, clean)]

    # Map each sub-part onto FunASR's per-token timestamp list (or proportional fallback)
    total_non_punct = sum(len(re.sub(r"[^\w\u4e00-\u9fff]", "", p)) for p in final_parts)
    cues: list[tuple[float, float, str]] = []

    if timestamps and total_non_punct > 0:
        n_ts = len(timestamps)
        cursor = 0
        for idx, part in enumerate(final_parts):
            tok_len = max(1, len(re.sub(r"[^\w\u4e00-\u9fff]", "", part)))
            # Scale token span proportionally onto available timestamps
            if idx == len(final_parts) - 1:
                end_i = n_ts - 1
            else:
                share = max(1, int(round((tok_len / total_non_punct) * n_ts)))
                end_i = min(n_ts - 1, cursor + share - 1)
            start_i = min(cursor, n_ts - 1)
            st_ms = timestamps[start_i][0]
            en_ms = timestamps[end_i][1]
            cues.append((st_ms / 1000.0, max(st_ms + 250, en_ms) / 1000.0, part))
            cursor = min(n_ts - 1, end_i + 1)
        return cues

    # Proportional time split fallback
    total_chars = max(1, sum(len(p) for p in final_parts))
    cur_t = fallback_start_ms / 1000.0
    span_t = max(0.3, (fallback_end_ms - fallback_start_ms) / 1000.0)
    for part in final_parts:
        frac = len(part) / total_chars
        nxt_t = cur_t + span_t * frac
        cues.append((cur_t, nxt_t, part))
        cur_t = nxt_t
    return cues


def _split_long_segment_proportional(
    text: str, start_sec: float, end_sec: float, is_cjk: bool = True
) -> list[tuple[float, float, str]]:
    """Split a long VAD segment cleanly by punctuation & character proportion."""
    clean = re.sub(r"\s+", " ", text.strip())
    if not clean:
        return []
    limit = _MAX_CJK_CHARS_PER_CUE if is_cjk else _MAX_LATIN_CHARS_PER_CUE
    if len(clean) <= limit and (end_sec - start_sec) <= _MAX_CUE_DURATION_SEC:
        return [(start_sec, end_sec, clean)]

    parts = [p.strip() for p in re.split(r"(?<=[，,；;！？!?。\.])\s*", clean) if p.strip()]
    merged: list[str] = []
    for p in parts:
        sep = "" if is_cjk else " "
        if merged and len(merged[-1]) + len(sep) + len(p) <= limit:
            merged[-1] = merged[-1] + sep + p
        else:
            merged.append(p)

    if len(merged) <= 1:
        return [(start_sec, end_sec, clean)]

    total_len = max(1, sum(len(m) for m in merged))
    span = max(0.3, end_sec - start_sec)
    cur = start_sec
    cues: list[tuple[float, float, str]] = []
    for seg in merged:
        nxt = cur + span * (len(seg) / total_len)
        cues.append((cur, nxt, seg))
        cur = nxt
    return cues


class LocalASREngine:
    """Reusable GPU STT runner — loads the model ONCE and transcribes every episode fast."""

    def __init__(
        self,
        engine: str = "paraformer-zh",
        source_lang: str = "zh",
        whisper_model_size: str = "large-v3-turbo",
        proc_log: Optional[ProcessLogger] = None,
    ) -> None:
        self.engine = engine.strip().lower()
        self.source_lang = source_lang.strip().lower()
        self.whisper_model_size = whisper_model_size
        self.proc_log = proc_log
        self.device, self.device_label = _detect_cuda_device()
        self._model: Any = None
        self._vad_model: Any = None

    def load(self) -> None:
        if self._model is not None:
            return
        t0 = time.perf_counter()
        if self.proc_log:
            self.proc_log.log(
                f"ASR_LOAD_START | engine={self.engine} | lang={self.source_lang} | device={self.device_label}"
            )

        if self.engine == "paraformer-zh":
            from funasr import AutoModel

            self._model = AutoModel(
                model="paraformer-zh",
                vad_model="fsmn-vad",
                vad_kwargs={"max_single_segment_time": 10000},
                punc_model="ct-punc",
                device=self.device,
                disable_update=True,
                disable_pbar=True,
            )
        elif self.engine == "sensevoice":
            from funasr import AutoModel

            self._vad_model = AutoModel(
                model="fsmn-vad",
                max_single_segment_time=7000,
                device=self.device,
                disable_update=True,
                disable_pbar=True,
            )
            self._model = AutoModel(
                model="iic/SenseVoiceSmall",
                device=self.device,
                disable_update=True,
                disable_pbar=True,
            )
        elif self.engine == "faster-whisper":
            from faster_whisper import WhisperModel

            fw_device = "cuda" if self.device.startswith("cuda") else "cpu"
            compute_type = "float16" if fw_device == "cuda" else "int8"
            self._model = WhisperModel(
                self.whisper_model_size,
                device=fw_device,
                compute_type=compute_type,
            )
        else:
            raise ValueError(f"Unsupported ASR engine: {self.engine}")

        elapsed = time.perf_counter() - t0
        if self.proc_log:
            self.proc_log.log(
                f"ASR_LOAD_DONE | engine={self.engine} | device={self.device_label} | elapsed={elapsed:.1f}s"
            )

    def transcribe_wav(self, wav_path: Path, audio_duration: float) -> list[tuple[float, float, str]]:
        self.load()
        if self.engine == "paraformer-zh":
            return self._transcribe_paraformer(wav_path, audio_duration)
        if self.engine == "sensevoice":
            return self._transcribe_sensevoice(wav_path, audio_duration)
        return self._transcribe_faster_whisper(wav_path)

    def _transcribe_paraformer(self, wav_path: Path, audio_duration: float) -> list[tuple[float, float, str]]:
        res = self._model.generate(
            input=str(wav_path),
            batch_size_s=300,
            sentence_timestamp=True,
        )
        if not res:
            return []
        item = res[0] if isinstance(res, list) else res
        cues: list[tuple[float, float, str]] = []
        sentence_info = item.get("sentence_info") or []
        if sentence_info:
            for sent in sentence_info:
                txt = str(sent.get("text") or "").strip()
                if not txt:
                    continue
                st_ms = int(sent.get("start") or 0)
                en_ms = int(sent.get("end") or (st_ms + 1000))
                ts = sent.get("timestamp") or []
                cues.extend(_split_paraformer_sentence(txt, ts, st_ms, en_ms))
            return cues

        # Fallback if sentence_info wasn't populated
        full_text = str(item.get("text") or "").strip()
        ts = item.get("timestamp") or []
        if full_text:
            st_ms = ts[0][0] if ts else 0
            en_ms = ts[-1][1] if ts else int(audio_duration * 1000)
            cues.extend(_split_paraformer_sentence(full_text, ts, st_ms, en_ms))
        return cues

    def _transcribe_sensevoice(self, wav_path: Path, audio_duration: float) -> list[tuple[float, float, str]]:
        import soundfile as sf

        audio, sr = sf.read(str(wav_path), dtype="float32")
        vad_res = self._vad_model.generate(input=str(wav_path))
        segments: list[list[int]] = []
        if vad_res and isinstance(vad_res, list):
            segments = vad_res[0].get("value") or []
        if not segments:
            segments = [[0, int(audio_duration * 1000)]]

        lang_map = {"zh": "zh", "cn": "zh", "yue": "yue", "ja": "ja", "ko": "ko", "en": "en"}
        sv_lang = lang_map.get(self.source_lang, "auto")
        is_cjk = sv_lang in ("zh", "yue", "ja", "ko", "auto")

        cues: list[tuple[float, float, str]] = []
        for seg_start_ms, seg_end_ms in segments:
            s_idx = max(0, int((seg_start_ms / 1000.0) * sr))
            e_idx = min(len(audio), int((seg_end_ms / 1000.0) * sr))
            if e_idx - s_idx < int(0.15 * sr):
                continue
            chunk = audio[s_idx:e_idx]
            out = self._model.generate(
                input=chunk,
                language=sv_lang,
                use_itn=True,
                disable_pbar=True,
            )
            if not out:
                continue
            raw_txt = str(out[0].get("text") or "")
            clean_txt = _SENSEVOICE_TAG_RE.sub("", raw_txt).strip()
            if not clean_txt:
                continue
            cues.extend(
                _split_long_segment_proportional(
                    clean_txt,
                    seg_start_ms / 1000.0,
                    seg_end_ms / 1000.0,
                    is_cjk=is_cjk,
                )
            )
        return cues

    def _transcribe_faster_whisper(self, wav_path: Path) -> list[tuple[float, float, str]]:
        import soundfile as sf

        # Pass float32 numpy array directly (avoids faster-whisper's av.open metadata_errors kwarg bug on PyAV >=16)
        audio, _sr = sf.read(str(wav_path), dtype="float32")
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        lang = None if self.source_lang in ("", "auto") else self.source_lang
        segments, _info = self._model.transcribe(
            audio,
            language=lang,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
            beam_size=5,
            condition_on_previous_text=False,
        )
        is_cjk = self.source_lang in ("zh", "ja", "ko")
        cues: list[tuple[float, float, str]] = []
        for seg in segments:
            txt = (seg.text or "").strip()
            if not txt:
                continue
            cues.extend(_split_long_segment_proportional(txt, seg.start, seg.end, is_cjk=is_cjk))
        return cues

    def unload(self) -> None:
        self._model = None
        self._vad_model = None
        try:
            import gc
            import torch

            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass


def _load_asr_manifest(manifest_path: Path) -> dict[str, Any]:
    if not manifest_path.exists():
        return {"episodes": {}}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("episodes"), dict):
            return data
    except Exception:
        pass
    return {"episodes": {}}


def _save_asr_manifest(manifest_path: Path, data: dict[str, Any]) -> None:
    manifest_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def transcribe_episodes(
    episode_items: Sequence[tuple[int, Path, str]],
    ep_dir: Path,
    *,
    source_lang: str = "zh",
    engine: str = "paraformer-zh",
    whisper_model_size: str = "large-v3-turbo",
    proc_log: Optional[ProcessLogger] = None,
    progress_cb: Optional[ASRProgressCallback] = None,
) -> ASRSeriesReport:
    """Run local GPU STT episode-by-episode with per-episode checkpoint resume.

    Saves `ep_001.<source_lang>.srt` into `ep_dir` and tracks progress in
    `ep_dir/_asr_progress.json` so interrupted runs resume seamlessly.
    """
    src_lang = (source_lang or "zh").strip().lower()
    manifest_path = ep_dir / "_asr_progress.json"
    manifest = _load_asr_manifest(manifest_path)
    manifest["engine"] = engine
    manifest["source_lang"] = src_lang

    runner = LocalASREngine(
        engine=engine,
        source_lang=src_lang,
        whisper_model_size=whisper_model_size,
        proc_log=proc_log,
    )

    total = len(episode_items)
    episode_srts: list[Optional[Path]] = []
    transcribed_count = 0
    resumed_count = 0
    total_cues = 0
    total_audio_sec = 0.0
    t_all = time.perf_counter()

    if proc_log:
        proc_log.log(
            f"ASR_SERIES_START | episodes={total} | engine={engine} | lang={src_lang} | device={runner.device_label}"
        )

    tmp_wav = ep_dir / "_asr_tmp_16k.wav"
    try:
        for pos, (ep_idx, video_path, ep_label) in enumerate(episode_items, start=1):
            srt_path = ep_dir / f"ep_{ep_idx:03d}.{src_lang}.srt"
            ep_key = str(ep_idx)
            prev_rec = manifest.get("episodes", {}).get(ep_key)

            # Resume if already transcribed by the same engine+lang and SRT file is intact
            if (
                prev_rec
                and prev_rec.get("engine") == engine
                and prev_rec.get("source_lang") == src_lang
                and srt_path.exists()
            ):
                existing_cues = parse_subtitles(srt_path.read_text(encoding="utf-8", errors="ignore"))
                expected_cues = int(prev_rec.get("cues", 0))
                if len(existing_cues) == expected_cues:
                    resumed_count += 1
                    total_cues += expected_cues
                    total_audio_sec += float(prev_rec.get("audio_sec") or 0.0)
                    episode_srts.append(srt_path if expected_cues > 0 else None)
                    if proc_log:
                        proc_log.log(
                            f"ASR_EP {ep_idx:03d} | RESUMED | cues={expected_cues} | file={srt_path.name}"
                        )
                    if progress_cb:
                        progress_cb(pos, total, f"Ep {ep_idx} resumed ({expected_cues} lines)")
                    continue

            if progress_cb:
                progress_cb(pos - 1, total, f"Transcribing Ep {ep_idx}/{total} ({engine})...")

            ep_t0 = time.perf_counter()
            audio_dur = extract_wav_16k(video_path, tmp_wav)
            cues = runner.transcribe_wav(tmp_wav, audio_dur)
            cue_count = _write_srt_cues(cues, srt_path)
            char_count = sum(len(c[2]) for c in cues)
            ep_elapsed = time.perf_counter() - ep_t0
            rtf = (audio_dur / ep_elapsed) if ep_elapsed > 0 else 0.0

            manifest.setdefault("episodes", {})[ep_key] = {
                "engine": engine,
                "source_lang": src_lang,
                "srt_file": srt_path.name,
                "cues": cue_count,
                "chars": char_count,
                "audio_sec": round(audio_dur, 2),
                "elapsed_sec": round(ep_elapsed, 2),
            }
            _save_asr_manifest(manifest_path, manifest)

            transcribed_count += 1
            total_cues += cue_count
            total_audio_sec += audio_dur
            episode_srts.append(srt_path if cue_count > 0 else None)

            if proc_log:
                proc_log.log(
                    f"ASR_EP {ep_idx:03d} | OK | cues={cue_count} | chars={char_count} | "
                    f"audio={audio_dur:.1f}s | time={ep_elapsed:.2f}s ({rtf:.1f}x RT)"
                )
            if progress_cb:
                progress_cb(pos, total, f"Ep {ep_idx} done ({cue_count} lines, {rtf:.0f}x RT)")
    finally:
        tmp_wav.unlink(missing_ok=True)
        runner.unload()

    total_elapsed = time.perf_counter() - t_all
    if proc_log:
        proc_log.log(
            f"ASR_SERIES_DONE | total_eps={total} | new={transcribed_count} | resumed={resumed_count} | "
            f"cues={total_cues} | audio={total_audio_sec:.1f}s | elapsed={total_elapsed:.1f}s"
        )

    return ASRSeriesReport(
        engine=engine,
        device=runner.device_label,
        source_lang=src_lang,
        total_episodes=total,
        transcribed_episodes=transcribed_count,
        resumed_episodes=resumed_count,
        total_cues=total_cues,
        total_audio_sec=total_audio_sec,
        total_elapsed_sec=total_elapsed,
        episode_srts=episode_srts,
    )
