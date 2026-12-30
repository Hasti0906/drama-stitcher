"""Context-aware Gemini API subtitle translator with checkpoint resume & usage tracking.

Design choices (strictly aligned with user requirements):
  - Uses the official current `google-genai` Interactions API (`client.interactions.create`).
  - NO automatic model fallback — retries transient/429 errors with backoff on the selected model,
    saves progress after EVERY batch to a checkpoint JSON file, and logs every call so interrupted
    runs can always be inspected and resumed cleanly.
  - Strict JSON schema (`response_format`) maps every translated line 1-to-1 by cue ID so
    original timestamps are preserved untouched.
  - Supports English (`en`) and natural conversational Persian (`fa`), keeping BOTH the original
    source `.srt` and the translated `.srt` on disk.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Optional

from dotenv import load_dotenv
from pydantic import BaseModel, Field

from .config import PROJECT_ROOT
from .logger import ProcessLogger
from .subtitles import _format_srt_time, fix_rtl_subtitle_text, is_rtl_lang, parse_subtitles
from .usage_log import record_api_call

# Callback signature: (done_batches, total_batches, status_message)
TranslateProgressCallback = Callable[[int, int, str], None]

DEFAULT_GEMINI_MODEL = "gemini-helium"
DEFAULT_BATCH_SIZE = 90
DEFAULT_CONTEXT_OVERLAP = 5
DEFAULT_MIN_REQUEST_INTERVAL_SEC = 4.5
DEFAULT_REQUEST_TIMEOUT_SEC = 120.0  # 2-minute hard HTTP socket timeout (passed to client_args!)
DEFAULT_REQUEST_TIMEOUT_MS = int(DEFAULT_REQUEST_TIMEOUT_SEC * 1000)
DEFAULT_MAX_RETRIES = 5

LANGUAGE_LABELS: dict[str, tuple[str, str]] = {
    "en": ("English", "natural, idiomatic romantic micro-drama English subtitles"),
    "fa": (
        "Persian (Farsi)",
        "natural, fluent conversational Iranian Persian (فارسی محاوره‌ای و روان نمایشی) subtitles, "
        "avoiding stiff/literal word-for-word phrasing",
    ),
}


class GlossaryEntry(BaseModel):
    source: str = Field(description="Original source-language name, title, or recurring term.")
    target: str = Field(description="Consistent target-language translation or transliteration.")
    note: str = Field(default="", description="Brief role/gender/relationship note if helpful.")


class DramaGlossary(BaseModel):
    synopsis: str = Field(description="2-3 sentence summary of the drama's premise and tone.")
    terms: list[GlossaryEntry] = Field(
        default_factory=list,
        description="Important recurring character names, honorifics, titles, and terms.",
    )


class TranslatedLine(BaseModel):
    id: int = Field(description="Exact integer cue ID from the input list.")
    text: str = Field(description="Translated subtitle line (concise, natural, no extra numbering).")


class TranslationBatchOutput(BaseModel):
    translations: list[TranslatedLine] = Field(
        description="One translated entry for EVERY requested cue ID, in order."
    )


@dataclass
class TranslationReport:
    model: str
    source_lang: str
    target_lang: str
    output_srt: Path
    total_cues: int
    total_batches: int
    resumed_batches: int
    api_calls: int
    input_tokens: int
    output_tokens: int
    thought_tokens: int
    total_tokens: int
    elapsed_sec: float


def load_gemini_api_key() -> str:
    """Read GEMINI_API_KEY from environment or local `.env` file (never logs the key)."""
    env_file = PROJECT_ROOT / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)
    key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    return key


def save_gemini_api_key(api_key: str) -> Path:
    """Persist GEMINI_API_KEY into local `.env` (which is gitignored)."""
    clean = api_key.strip()
    env_file = PROJECT_ROOT / ".env"
    lines: list[str] = []
    replaced = False
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("GEMINI_API_KEY="):
                lines.append(f"GEMINI_API_KEY={clean}")
                replaced = True
            else:
                lines.append(line)
    if not replaced:
        if not lines:
            lines.append("# Local API keys (ignored by git — never commit!)")
        lines.append(f"GEMINI_API_KEY={clean}")
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ["GEMINI_API_KEY"] = clean
    return env_file


def _extract_usage_counts(resp: Any) -> tuple[int, int, int, int]:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return 0, 0, 0, 0
    in_tok = int(getattr(usage, "total_input_tokens", 0) or 0)
    out_tok = int(getattr(usage, "total_output_tokens", 0) or 0)
    think_tok = int(getattr(usage, "total_thought_tokens", 0) or 0)
    tot_tok = int(getattr(usage, "total_tokens", 0) or (in_tok + out_tok + think_tok))
    return in_tok, out_tok, think_tok, tot_tok


def _parse_retry_delay(err_text: str) -> Optional[float]:
    m = re.search(r"retry\s*(?:in|after|delay)[^0-9]*(\d+(?:\.\d+)?)\s*s", err_text, flags=re.I)
    if m:
        try:
            return max(2.0, min(120.0, float(m.group(1)) + 1.0))
        except Exception:
            pass
    return None


def _is_rate_limit_error(exc: Exception) -> bool:
    txt = str(exc).lower()
    return "429" in txt or "resource_exhausted" in txt or "quota" in txt or "rate limit" in txt


def _is_daily_quota_exhausted(exc: Exception) -> bool:
    """Return True if a 429 error explicitly indicates the daily (RPD) quota is exhausted."""
    txt = str(exc).lower()
    if not _is_rate_limit_error(exc):
        return False
    return (
        "per day" in txt
        or "daily" in txt
        or bool(re.search(r"retry\s+in\s+\d+\s*h", txt))
    )


def _is_retryable_error(exc: Exception) -> bool:
    if _is_daily_quota_exhausted(exc):
        return False  # Daily quota won't recover in 60s — pause cleanly and preserve checkpoint!
    if _is_rate_limit_error(exc):
        return True
    cls_name = type(exc).__name__.lower()
    if any(k in cls_name for k in ("timeout", "connect", "protocol", "network", "readerror")):
        return True
    txt = str(exc).lower()
    return any(
        k in txt
        for k in (
            "500",
            "502",
            "503",
            "504",
            "unavailable",
            "deadline",
            "timeout",
            "timed out",
            "connection",
            "reset",
            "eof",
            "broken pipe",
            "remoteprotocol",
        )
    )


class GeminiSubtitleTranslator:
    """Calls Gemini Interactions API with retries, pacing, structured JSON, and usage logging."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        model: str = DEFAULT_GEMINI_MODEL,
        min_interval_sec: float = DEFAULT_MIN_REQUEST_INTERVAL_SEC,
        max_retries: int = DEFAULT_MAX_RETRIES,
        proc_log: Optional[ProcessLogger] = None,
    ) -> None:
        from google import genai

        key = (api_key or load_gemini_api_key()).strip()
        if not key:
            raise RuntimeError(
                "GEMINI_API_KEY is not set. Add your free Google AI Studio key in Settings -> API Key "
                "or in the local .env file."
            )
        self.model = model
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self.max_retries = max(1, int(max_retries))
        self.proc_log = proc_log
        self._client = genai.Client(
            api_key=key,
            http_options={
                "timeout": DEFAULT_REQUEST_TIMEOUT_MS,
                "client_args": {"timeout": DEFAULT_REQUEST_TIMEOUT_SEC},
                "retry_options": {"attempts": 1},
            },
        )
        self._last_call_ts = 0.0

        self.api_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.thought_tokens = 0
        self.total_tokens = 0

    def _pace(self) -> None:
        if self._last_call_ts > 0 and self.min_interval_sec > 0:
            elapsed = time.monotonic() - self._last_call_ts
            wait = self.min_interval_sec - elapsed
            if wait > 0:
                time.sleep(wait)

    def _call_structured(
        self,
        *,
        prompt: str,
        system_instruction: str,
        schema_cls: type[BaseModel],
        operation: str,
        series_title: str,
        thinking_level: str = "low",
        status_cb: Optional[Callable[[str], None]] = None,
    ) -> BaseModel:
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            self._pace()
            t0 = time.perf_counter()
            self._last_call_ts = time.monotonic()
            try:
                resp = self._client.interactions.create(
                    model=self.model,
                    system_instruction=system_instruction,
                    input=prompt,
                    store=False,
                    generation_config={
                        "temperature": 0.2,
                        "thinking_level": thinking_level,
                    },
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": schema_cls.model_json_schema(),
                    },
                )
                latency_ms = int((time.perf_counter() - t0) * 1000)
                in_tok, out_tok, think_tok, tot_tok = _extract_usage_counts(resp)

                self.api_calls += 1
                self.input_tokens += in_tok
                self.output_tokens += out_tok
                self.thought_tokens += think_tok
                self.total_tokens += tot_tok

                record_api_call(
                    provider="gemini",
                    model=self.model,
                    operation=operation,
                    series_title=series_title,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    thought_tokens=think_tok,
                    total_tokens=tot_tok,
                    status="ok",
                    latency_ms=latency_ms,
                )
                if self.proc_log:
                    self.proc_log.log(
                        f"API_CALL | {operation} | model={self.model} | ok | "
                        f"in={in_tok} out={out_tok} think={think_tok} | {latency_ms}ms"
                    )

                raw_json = (resp.output_text or "").strip()
                return schema_cls.model_validate_json(raw_json)

            except Exception as exc:
                latency_ms = int((time.perf_counter() - t0) * 1000)
                last_exc = exc
                is_rl = _is_rate_limit_error(exc)
                status = "rate_limited" if is_rl else "error"
                record_api_call(
                    provider="gemini",
                    model=self.model,
                    operation=operation,
                    series_title=series_title,
                    status=status,
                    latency_ms=latency_ms,
                    error=str(exc),
                )
                if self.proc_log:
                    self.proc_log.log(
                        f"API_RETRY | {operation} | attempt={attempt}/{self.max_retries} | "
                        f"status={status} | err={str(exc)[:220]}"
                    )

                if attempt >= self.max_retries or not _is_retryable_error(exc):
                    break

                suggested = _parse_retry_delay(str(exc))
                backoff = suggested if suggested is not None else min(90.0, 10.0 * (2 ** (attempt - 1)))
                if status_cb:
                    status_cb(
                        f"Retry {attempt}/{self.max_retries} for {operation} after {status} (waiting {backoff:.0f}s)..."
                    )
                time.sleep(backoff)

        raise RuntimeError(
            f"Gemini API call '{operation}' failed after {self.max_retries} attempt(s) on {self.model}: {last_exc}"
        )


def test_gemini_connection(
    api_key: Optional[str] = None,
    model: str = DEFAULT_GEMINI_MODEL,
) -> dict[str, Any]:
    """Run a tiny 5-token connectivity check and record it in the usage log."""
    from google import genai

    key = (api_key or load_gemini_api_key()).strip()
    if not key:
        return {"ok": False, "error": "No GEMINI_API_KEY configured."}

    t0 = time.perf_counter()
    try:
        client = genai.Client(
            api_key=key,
            http_options={
                "timeout": 20_000,
                "client_args": {"timeout": 20.0},
                "retry_options": {"attempts": 1},
            },
        )
        resp = client.interactions.create(
            model=model,
            input="Reply with exactly: OK",
            store=False,
            generation_config={"thinking_level": "low"},
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)
        in_tok, out_tok, think_tok, tot_tok = _extract_usage_counts(resp)
        record_api_call(
            provider="gemini",
            model=model,
            operation="api_test",
            series_title="connection_test",
            input_tokens=in_tok,
            output_tokens=out_tok,
            thought_tokens=think_tok,
            total_tokens=tot_tok,
            status="ok",
            latency_ms=latency_ms,
        )
        return {
            "ok": True,
            "model": model,
            "reply": (resp.output_text or "").strip(),
            "latency_ms": latency_ms,
            "total_tokens": tot_tok,
        }
    except Exception as exc:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        record_api_call(
            provider="gemini",
            model=model,
            operation="api_test",
            series_title="connection_test",
            status="rate_limited" if _is_rate_limit_error(exc) else "error",
            latency_ms=latency_ms,
            error=str(exc),
        )
        return {"ok": False, "model": model, "error": str(exc)}


def _load_checkpoint(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_checkpoint(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _sample_lines_for_glossary(cues: list[tuple[float, float, str]], max_lines: int = 350) -> list[str]:
    """Select an evenly distributed sample across the whole drama for glossary extraction."""
    n = len(cues)
    if n <= max_lines:
        return [c[2] for c in cues]
    # Keep the first 120 lines (main cast intro!) + evenly spaced samples through the finale
    head = [c[2] for c in cues[:120]]
    remaining_budget = max_lines - len(head)
    tail_cues = cues[120:]
    step = max(1.0, len(tail_cues) / remaining_budget)
    sampled = [tail_cues[int(i * step)][2] for i in range(remaining_budget) if int(i * step) < len(tail_cues)]
    return head + sampled


def translate_srt_file(
    source_srt: Path,
    dest_srt: Path,
    *,
    series_title: str,
    source_lang: str = "zh",
    target_lang: str = "en",
    model: str = DEFAULT_GEMINI_MODEL,
    batch_size: int = DEFAULT_BATCH_SIZE,
    context_overlap: int = DEFAULT_CONTEXT_OVERLAP,
    min_interval_sec: float = DEFAULT_MIN_REQUEST_INTERVAL_SEC,
    max_retries: int = DEFAULT_MAX_RETRIES,
    checkpoint_path: Optional[Path] = None,
    proc_log: Optional[ProcessLogger] = None,
    progress_cb: Optional[TranslateProgressCallback] = None,
) -> TranslationReport:
    """Translate a merged source `.srt` into `dest_srt` using Gemini with full checkpoint resume."""
    raw = source_srt.read_text(encoding="utf-8", errors="ignore")
    cues = parse_subtitles(raw)
    if not cues:
        raise RuntimeError(f"Source subtitle file has no cues: {source_srt}")

    tgt_code = (target_lang or "en").strip().lower()
    tgt_name, tgt_style = LANGUAGE_LABELS.get(
        tgt_code, (tgt_code, f"natural, idiomatic {tgt_code} drama subtitles")
    )

    ckpt_file = checkpoint_path or (dest_srt.parent / f"_translate_{tgt_code}_checkpoint.json")
    ckpt = _load_checkpoint(ckpt_file)

    # Reset checkpoint only if cue count or target language changed
    if ckpt.get("total_cues") != len(cues) or ckpt.get("target_lang") != tgt_code:
        ckpt = {
            "series_title": series_title,
            "source_lang": source_lang,
            "target_lang": tgt_code,
            "model": model,
            "total_cues": len(cues),
            "glossary": None,
            "translated": {},
        }
        _save_checkpoint(ckpt_file, ckpt)

    translated_map: dict[str, str] = dict(ckpt.get("translated") or {})
    translator = GeminiSubtitleTranslator(
        model=model,
        min_interval_sec=min_interval_sec,
        max_retries=max_retries,
        proc_log=proc_log,
    )

    t0 = time.perf_counter()
    total_cues = len(cues)
    batch_ranges = [
        (start, min(total_cues, start + batch_size)) for start in range(0, total_cues, batch_size)
    ]
    total_batches = len(batch_ranges)

    if proc_log:
        proc_log.log(
            f"TRANSLATE_START | series={series_title} | {source_lang}->{tgt_code} | "
            f"cues={total_cues} | batches={total_batches} | model={model} | "
            f"already_done={len(translated_map)}"
        )

    # Pass 1: Shared Glossary (1 API call, cached in checkpoint)
    glossary_data = ckpt.get("glossary")
    if glossary_data is None:
        if progress_cb:
            progress_cb(0, total_batches, f"Building character & term glossary ({tgt_name})...")
        sample_lines = _sample_lines_for_glossary(cues)
        glossary_sys = (
            "You are a professional East Asian drama subtitle editor. "
            f"Analyze raw ASR transcript lines from a drama titled '{series_title}' and build a compact "
            f"translation glossary for consistent {tgt_name} subtitles. "
            "Fix obvious homophone ASR typos in character names if clear from context."
        )
        glossary_prompt = (
            f"Drama title: {series_title}\n"
            f"Source language: {source_lang}\n"
            f"Target language: {tgt_name}\n\n"
            "Sample dialogue lines across the drama:\n"
            + "\n".join(f"- {ln}" for ln in sample_lines)
        )
        glossary_obj = translator._call_structured(
            prompt=glossary_prompt,
            system_instruction=glossary_sys,
            schema_cls=DramaGlossary,
            operation="glossary",
            series_title=series_title,
            thinking_level="low",
        )
        glossary_data = glossary_obj.model_dump()
        ckpt["glossary"] = glossary_data
        _save_checkpoint(ckpt_file, ckpt)

    # Format compact glossary block for batch prompts
    glossary_lines: list[str] = []
    if isinstance(glossary_data, dict):
        syn = str(glossary_data.get("synopsis") or "").strip()
        if syn:
            glossary_lines.append(f"Synopsis: {syn}")
        terms = glossary_data.get("terms") or []
        if terms:
            glossary_lines.append("Glossary (keep names & titles 100% consistent):")
            for t in terms[:40]:
                src_t = t.get("source", "")
                tgt_t = t.get("target", "")
                note_t = f" ({t.get('note')})" if t.get("note") else ""
                if src_t and tgt_t:
                    glossary_lines.append(f"  - {src_t} -> {tgt_t}{note_t}")
    glossary_block = "\n".join(glossary_lines)

    batch_sys = (
        f"You are an expert drama subtitle translator producing {tgt_style}.\n"
        "Rules:\n"
        "1. Translate EVERY cue in `lines_to_translate` and return the exact same integer `id` for each.\n"
        "2. Do NOT merge, skip, or reorder IDs. Never translate `previous_context` (read-only context).\n"
        "3. Because the source text comes from speech-to-text (ASR), silently correct obvious homophone "
        "or punctuation errors based on story context.\n"
        "4. Keep each subtitle concise, natural, and readable on screen.\n"
        "5. Strictly follow the Glossary for character names, relationships, and titles."
    )

    resumed_batches = 0
    for b_idx, (start_i, end_i) in enumerate(batch_ranges, start=1):
        # IDs are 1-indexed matching SRT cue numbers
        batch_ids = list(range(start_i + 1, end_i + 1))
        missing_ids = [cid for cid in batch_ids if str(cid) not in translated_map]

        if not missing_ids:
            resumed_batches += 1
            if progress_cb:
                progress_cb(b_idx, total_batches, f"Batch {b_idx}/{total_batches} resumed from checkpoint")
            continue

        if progress_cb:
            progress_cb(
                b_idx - 1,
                total_batches,
                f"Translating batch {b_idx}/{total_batches} ({len(missing_ids)} lines -> {tgt_name})...",
            )

        ctx_start = max(0, start_i - context_overlap)
        prev_context = [
            {
                "id": i + 1,
                "source": cues[i][2],
                "translated": translated_map.get(str(i + 1), ""),
            }
            for i in range(ctx_start, start_i)
        ]

        # Translate missing lines (and if a few IDs get skipped, run one targeted pass for remaining)
        for sub_pass in range(2):
            cur_missing = [cid for cid in batch_ids if str(cid) not in translated_map]
            if not cur_missing:
                break

            payload = {
                "drama_title": series_title,
                "target_language": tgt_name,
                "previous_context_readonly": prev_context if sub_pass == 0 else [],
                "lines_to_translate": [
                    {"id": cid, "text": cues[cid - 1][2]} for cid in cur_missing
                ],
            }
            prompt = (
                (glossary_block + "\n\n" if glossary_block else "")
                + json.dumps(payload, ensure_ascii=False)
            )
            out_obj = translator._call_structured(
                prompt=prompt,
                system_instruction=batch_sys,
                schema_cls=TranslationBatchOutput,
                operation=f"translate_batch_{b_idx}" + ("_fill" if sub_pass > 0 else ""),
                series_title=series_title,
                thinking_level="low",
                status_cb=(lambda msg, _b=b_idx: progress_cb(_b - 1, total_batches, msg)) if progress_cb else None,
            )
            expected_set = set(cur_missing)
            for item in out_obj.translations:
                if item.id in expected_set and item.text.strip():
                    translated_map[str(item.id)] = item.text.strip()

            # Persist checkpoint after every API call!
            ckpt["translated"] = translated_map
            _save_checkpoint(ckpt_file, ckpt)

        # Verify completeness of this batch; never silently lose lines
        still_missing = [cid for cid in batch_ids if str(cid) not in translated_map]
        if still_missing:
            if proc_log:
                proc_log.log(
                    f"TRANSLATE_WARN | batch={b_idx} | {len(still_missing)} cue(s) fell back to source text: {still_missing[:10]}"
                )
            for cid in still_missing:
                translated_map[str(cid)] = cues[cid - 1][2]
            ckpt["translated"] = translated_map
            _save_checkpoint(ckpt_file, ckpt)

        if progress_cb:
            progress_cb(b_idx, total_batches, f"Batch {b_idx}/{total_batches} saved")

    # Assemble final UTF-8 translated SRT preserving exact original timestamps
    # For RTL languages (Persian/Arabic/etc.), apply Unicode BiDi RTL anchoring + UTF-8 BOM
    # so punctuation (., ؟, !, ...) always renders cleanly at the visual left end of each line.
    rtl = is_rtl_lang(tgt_code)
    srt_blocks: list[str] = []
    for idx, (st, en, orig_text) in enumerate(cues, start=1):
        txt = translated_map.get(str(idx), orig_text).strip() or orig_text
        if rtl:
            txt = fix_rtl_subtitle_text(txt, tgt_code)
        srt_blocks.append(
            f"{idx}\n{_format_srt_time(st)} --> {_format_srt_time(en)}\n{txt}\n"
        )
    dest_srt.parent.mkdir(parents=True, exist_ok=True)
    encoding = "utf-8-sig" if rtl else "utf-8"
    dest_srt.write_text("\n".join(srt_blocks) + "\n", encoding=encoding)

    elapsed = time.perf_counter() - t0
    if proc_log:
        proc_log.log(
            f"TRANSLATE_DONE | file={dest_srt.name} | cues={total_cues} | "
            f"api_calls={translator.api_calls} | in={translator.input_tokens} "
            f"out={translator.output_tokens} think={translator.thought_tokens} "
            f"total={translator.total_tokens} | elapsed={elapsed:.1f}s"
        )

    return TranslationReport(
        model=model,
        source_lang=source_lang,
        target_lang=tgt_code,
        output_srt=dest_srt,
        total_cues=total_cues,
        total_batches=total_batches,
        resumed_batches=resumed_batches,
        api_calls=translator.api_calls,
        input_tokens=translator.input_tokens,
        output_tokens=translator.output_tokens,
        thought_tokens=translator.thought_tokens,
        total_tokens=translator.total_tokens,
        elapsed_sec=elapsed,
    )
