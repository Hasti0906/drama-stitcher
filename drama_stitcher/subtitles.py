"""Soft subtitle fetching, WebVTT/SRT parsing, and timestamp-synced merging (zero hard-burning)."""

from __future__ import annotations

import html as html_lib
import re
from pathlib import Path
from typing import Optional, Sequence

import httpx

from .browser import DEFAULT_USER_AGENT

_TS_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{1,3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{1,3})"
)

_RTL_LANGS = {"fa", "fas", "per", "ar", "ara", "he", "heb", "ur", "urd", "ps", "pus", "ku", "kur"}
_BIDI_CONTROLS_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_HAS_RTL_CHAR_RE = re.compile(r"[\u0590-\u08ff\ufb50-\ufdff\ufe70-\ufeff]")

# Unicode BiDi control characters for universal RTL subtitle rendering (VLC, PotPlayer, MPV, mov_text)
_RLE = "\u202b"  # Right-to-Left Embedding
_PDF = "\u202c"  # Pop Directional Formatting
_RLM = "\u200f"  # Right-to-Left Mark


def is_rtl_lang(lang: str) -> bool:
    """Return True if `lang` is a right-to-left language (Persian, Arabic, Hebrew, Urdu, etc.)."""
    low = (lang or "").strip().lower().split("-")[0].split("_")[0]
    return low in _RTL_LANGS


def fix_rtl_subtitle_text(text: str, lang: str = "fa") -> str:
    """Normalize Persian/RTL punctuation and anchor BiDi direction per line.

    Wraps each RTL line with U+202B (RLE) + U+200F (RLM) ... U+200F (RLM) + U+202C (PDF)
    so trailing periods, question marks, exclamation marks, and ellipses stay at the
    visual left (end of sentence) instead of jumping to the right in LTR-default players.
    Idempotent: strips existing BiDi controls before re-applying.
    """
    if not text or not is_rtl_lang(lang):
        return text

    low = (lang or "").strip().lower().split("-")[0].split("_")[0]
    is_persian_or_arabic = low in ("fa", "fas", "per", "ar", "ara", "ur", "urd", "ps", "pus", "ku", "kur")

    fixed_lines: list[str] = []
    for raw_line in text.split("\n"):
        line = _BIDI_CONTROLS_RE.sub("", raw_line).strip()
        if not line:
            continue
        if is_persian_or_arabic and _HAS_RTL_CHAR_RE.search(line):
            # Convert ASCII question mark / comma / semicolon to native Persian/Arabic marks
            line = line.replace("?", "؟").replace(";", "؛")
            # Replace ASCII comma with Persian comma when adjacent to Persian/Arabic characters
            line = re.sub(r"(?<=[\u0600-\u06ff]),", "،", line)
            line = re.sub(r",(?=\s*[\u0600-\u06ff])", "،", line)
            # Clean stray whitespace before terminal punctuation
            line = re.sub(r"\s+([.!؟،؛:])", r"\1", line)
            # Normalize spaced ellipsis ("..." / ". . .")
            line = re.sub(r"\s*\.\s*\.\s*\.", "...", line)

        if _HAS_RTL_CHAR_RE.search(line):
            line = f"{_RLE}{_RLM}{line}{_RLM}{_PDF}"
        fixed_lines.append(line)

    return "\n".join(fixed_lines)


def _to_seconds(h: Optional[str], m: str, s: str, ms: str) -> float:
    hours = int(h) if h else 0
    mins = int(m)
    secs = int(s)
    millis = int(ms.ljust(3, "0")[:3])
    return hours * 3600.0 + mins * 60.0 + secs + millis / 1000.0


def _format_srt_time(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _clean_cue_text(lines: list[str]) -> str:
    cleaned: list[str] = []
    for ln in lines:
        # Strip WebVTT styling tags like <c.color>, <v Speaker>, <b>, etc., keep plain readable text
        t = re.sub(r"</?(?:c|v|lang|ruby|rt)[^>]*>", "", ln)
        t = re.sub(r"</?(?:b|i|u|font)[^>]*>", "", t, flags=re.I)
        t = html_lib.unescape(t).strip()
        if t:
            cleaned.append(t)
    return "\n".join(cleaned)


def parse_subtitles(raw_text: str) -> list[tuple[float, float, str]]:
    """Parse WebVTT (.vtt) or SubRip (.srt) text into ordered (start_sec, end_sec, text) cues."""
    if not raw_text:
        return []
    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")

    cues: list[tuple[float, float, str]] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()
        m = _TS_RE.search(line)
        if not m:
            i += 1
            continue
        start = _to_seconds(m.group(1), m.group(2), m.group(3), m.group(4))
        end = _to_seconds(m.group(5), m.group(6), m.group(7), m.group(8))
        i += 1
        cue_lines: list[str] = []
        while i < n and lines[i].strip() != "":
            cue_lines.append(lines[i])
            i += 1
        body = _clean_cue_text(cue_lines)
        if body and end > start:
            cues.append((start, end, body))
    return cues


def normalize_lang_iso639_2(lang: str) -> tuple[str, str]:
    """Map a short language tag (e.g. 'en', 'zh', 'id') to (ISO-639-2 code, display title)."""
    low = (lang or "en").strip().lower().split("-")[0].split("_")[0]
    mapping = {
        "en": ("eng", "English"),
        "eng": ("eng", "English"),
        "zh": ("zho", "Chinese"),
        "cn": ("zho", "Chinese"),
        "zho": ("zho", "Chinese"),
        "ja": ("jpn", "Japanese"),
        "jp": ("jpn", "Japanese"),
        "ko": ("kor", "Korean"),
        "kr": ("kor", "Korean"),
        "es": ("spa", "Spanish"),
        "fr": ("fra", "French"),
        "de": ("deu", "German"),
        "pt": ("por", "Portuguese"),
        "id": ("ind", "Indonesian"),
        "th": ("tha", "Thai"),
        "vi": ("vie", "Vietnamese"),
        "ar": ("ara", "Arabic"),
        "fa": ("fas", "Persian"),
        "ru": ("rus", "Russian"),
        "tr": ("tur", "Turkish"),
    }
    return mapping.get(low, ("eng", "English"))


def pick_preferred_subtitle(subtitles: Sequence[dict]) -> tuple[str, str] | None:
    """Choose the best subtitle entry (preferring English, then default, then first available).

    Returns (url, lang_code) or None.
    """
    candidates: list[tuple[int, str, str]] = []
    for idx, item in enumerate(subtitles):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or item.get("src") or item.get("file") or "").strip()
        if not url:
            continue
        lang = str(item.get("lang") or item.get("language") or item.get("srclang") or "").strip().lower()
        label = str(item.get("label") or item.get("name") or "").strip().lower()
        is_def = bool(item.get("isDefault") or item.get("default"))

        if lang.startswith("en") or "english" in label or "ingilizce" in label or "İngilizce".lower() in label:
            prio = 0
        elif is_def:
            prio = 1
        else:
            prio = 2 + idx
        candidates.append((prio, url, lang or "en"))

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    _, best_url, best_lang = candidates[0]
    return best_url, best_lang


async def download_subtitle_file(
    url: str,
    dest: Path,
    headers: Optional[dict[str, str]] = None,
) -> Path | None:
    """Download a .vtt/.srt subtitle URL to `dest` and validate it has at least one cue."""
    if dest.exists() and dest.stat().st_size > 20:
        try:
            if parse_subtitles(dest.read_text(encoding="utf-8", errors="ignore")):
                return dest
        except Exception:
            pass

    req_headers = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        req_headers.update(headers)

    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
            resp = await client.get(url, headers=req_headers)
            if resp.status_code == 403 and ("Referer" in req_headers or "Origin" in req_headers):
                no_ref = {k: v for k, v in req_headers.items() if k.lower() not in ("referer", "origin")}
                resp = await client.get(url, headers=no_ref)
            if resp.status_code != 200:
                return None
            text = resp.text
    except Exception:
        return None

    cues = parse_subtitles(text)
    if not cues:
        return None

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    return dest


def save_subtitle_text(text: str, dest: Path) -> Path | None:
    """Validate and save raw VTT/SRT subtitle text directly to `dest`."""
    if not text or not parse_subtitles(text):
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    return dest


def merge_episode_subtitles(
    clip_durations: Sequence[float],
    subtitle_files: Sequence[Optional[Path]],
    dest_srt: Path,
    lang: str = "",
) -> tuple[Optional[Path], int]:
    """Merge per-episode .vtt/.srt files into a single timeline-synced UTF-8 .srt file.

    Uses the exact `clip_durations` (from ffprobe) so subtitle cues stay synced across
    all episodes, matching the MP4 chapter markers.

    Returns (dest_srt_or_None, episodes_with_subs_count).
    """
    merged_blocks: list[str] = []
    cue_num = 1
    offset_sec = 0.0
    eps_with_subs = 0
    rtl = is_rtl_lang(lang)

    for dur, sub_path in zip(clip_durations, subtitle_files):
        ep_dur = max(0.0, float(dur))
        if sub_path and sub_path.exists():
            try:
                raw = sub_path.read_text(encoding="utf-8", errors="ignore")
                cues = parse_subtitles(raw)
            except Exception:
                cues = []
            if cues:
                eps_with_subs += 1
                for st, en, body in cues:
                    # Clamp cue times so a trailing cue never bleeds into the next episode
                    c_start = min(st, max(0.0, ep_dur - 0.05)) if ep_dur > 0.1 else st
                    c_end = min(en, ep_dur) if ep_dur > 0.1 else en
                    if c_end <= c_start:
                        continue
                    abs_start = offset_sec + c_start
                    abs_end = offset_sec + c_end
                    out_body = fix_rtl_subtitle_text(body, lang) if rtl else body
                    merged_blocks.append(
                        f"{cue_num}\n"
                        f"{_format_srt_time(abs_start)} --> {_format_srt_time(abs_end)}\n"
                        f"{out_body}\n"
                    )
                    cue_num += 1
        offset_sec += ep_dur

    if not merged_blocks:
        return None, 0

    dest_srt.parent.mkdir(parents=True, exist_ok=True)
    # UTF-8 with BOM for RTL subtitles ensures Windows players (PotPlayer/VLC/MPC) auto-detect UTF-8
    encoding = "utf-8-sig" if rtl else "utf-8"
    dest_srt.write_text("\n".join(merged_blocks) + "\n", encoding=encoding)
    return dest_srt, eps_with_subs


def retime_srt_for_episode_durations(
    source_srt: Path,
    source_durations: Sequence[float],
    actual_durations: Sequence[float],
    dest_srt: Path,
    lang: str = "",
) -> Path:
    """Re-time an already-merged SRT from pre-normalization to post-normalization episode durations.

    Eliminates cumulative AAC/MPEG-TS padding drift across long GPU-normalized dramas (e.g. 100-200 eps).
    """
    raw = source_srt.read_text(encoding="utf-8-sig", errors="ignore")
    cues = parse_subtitles(raw)
    if not cues or len(source_durations) != len(actual_durations) or not source_durations:
        dest_srt.parent.mkdir(parents=True, exist_ok=True)
        dest_srt.write_text(raw, encoding="utf-8-sig" if is_rtl_lang(lang) else "utf-8")
        return dest_srt

    src_starts = [0.0]
    for d in source_durations:
        src_starts.append(src_starts[-1] + max(0.0, float(d)))

    act_starts = [0.0]
    for d in actual_durations:
        act_starts.append(act_starts[-1] + max(0.0, float(d)))

    n_eps = len(source_durations)
    rtl = is_rtl_lang(lang)
    ep_ptr = 0
    blocks: list[str] = []

    for idx, (st, en, body) in enumerate(cues, start=1):
        while ep_ptr < n_eps - 1 and st >= src_starts[ep_ptr + 1] - 0.005:
            ep_ptr += 1
        shift = act_starts[ep_ptr] - src_starts[ep_ptr]
        ep_cap = act_starts[ep_ptr + 1]
        new_st = min(st + shift, max(act_starts[ep_ptr], ep_cap - 0.05))
        new_en = min(en + shift, ep_cap)
        if new_en <= new_st:
            new_en = new_st + 0.25
        out_body = fix_rtl_subtitle_text(body, lang) if rtl else body
        blocks.append(f"{idx}\n{_format_srt_time(new_st)} --> {_format_srt_time(new_en)}\n{out_body}\n")

    dest_srt.parent.mkdir(parents=True, exist_ok=True)
    encoding = "utf-8-sig" if rtl else "utf-8"
    dest_srt.write_text("\n".join(blocks) + "\n", encoding=encoding)
    return dest_srt
