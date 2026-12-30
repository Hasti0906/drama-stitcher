"""Interactive & flag-driven CLI for Drama Stitcher."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table

from . import __version__
from .adapters import ADAPTERS, Episode, get_adapter
from .browser import BrowserSession
from .config import (
    PROJECT_ROOT,
    add_domain_to_template,
    extract_domain,
    get_output_dir,
    load_config,
    remove_domain_from_template,
    replace_domain_in_template,
    resolve_template,
    sanitize_filename,
    save_config,
)
from .downloader import DRMProtectedError, detect_drm, download_episode, get_media_duration, is_valid_video
from .history import canonical_series_key, find_in_history, load_history, record_download, save_history
from .logger import ProcessLogger, sha256_file
from .notify import play_batch_done, play_drama_done, play_error_tone, resolve_sound_style
from .power import HibernateWatcher, run_hibernate_countdown
from .search import (
    SearchHit,
    SearchSummary,
    _relevance_score,
    get_site_priority,
    order_site_counts,
    search_all_sites,
    search_dramatip_site,
    search_http_sites,
)
from .stitcher import StitchReport, probe_clip, stitch_episodes
from .subtitles import download_subtitle_file, merge_episode_subtitles, save_subtitle_text
from .translator import (
    DEFAULT_GEMINI_MODEL,
    load_gemini_api_key,
    save_gemini_api_key,
    test_gemini_connection,
    translate_srt_file,
)
from .usage_log import get_usage_summary

console = Console()
DEFAULT_QUEUE_FILE = PROJECT_ROOT / "queue.txt"


@dataclass
class PipelineResult:
    url: str
    title: str
    status: str  # "completed", "partial", "incomplete", "failed", "skipped"
    episode_range: str = ""
    quality: str = ""
    output_path: Path | None = None
    error: str = ""


def _format_duration(seconds: float) -> str:
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m {s:02d}s" if h else f"{m}m {s:02d}s"


def _format_episode_range(indices: list[int]) -> str:
    if not indices:
        return "Ep 0"
    if len(indices) == 1:
        return f"Ep {indices[0]}"
    return f"Ep {indices[0]}-{indices[-1]}"


def _parse_episode_range(spec: str, total: int) -> list[int]:
    spec = spec.strip().lower()
    if not spec or spec == "all":
        return list(range(1, total + 1))
    result: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            start = max(1, int(a.strip()))
            end = min(total, int(b.strip()))
            result.update(range(start, end + 1))
        else:
            num = int(part)
            if 1 <= num <= total:
                result.add(num)
    return sorted(result)


def _choose_template_interactive(url: str, config: dict[str, Any]) -> str:
    tpl, reason = resolve_template(url, config)
    domain = extract_domain(url)

    if tpl and reason == "domain":
        console.print(f"[green]Matched site template:[/green] [bold]{tpl}[/bold] ({domain})")
        return tpl

    if tpl and reason == "pattern":
        console.print(
            f"[yellow]New/mirror domain detected:[/yellow] [bold]{domain}[/bold]\n"
            f"URL structure matches template [bold cyan]{tpl}[/bold cyan]."
        )
        if Confirm.ask(f"Use [bold]{tpl}[/bold] template?", default=True):
            if domain and Confirm.ask(
                f"Save [bold]{domain}[/bold] to '{tpl}' in sites.json for future runs?", default=True
            ):
                add_domain_to_template(config, tpl, domain)
                console.print(f"[green]Saved[/green] {domain} -> {tpl}")
            return tpl

    console.print(f"\n[yellow]Unknown domain:[/yellow] [bold]{domain or url}[/bold]")
    choices = list(ADAPTERS.keys())
    for idx, name in enumerate(choices, start=1):
        desc = config.get("templates", {}).get(name, {}).get("description", "Generic fallback sniffer")
        console.print(f"  [cyan][{idx}][/cyan] [bold]{name}[/bold] — {desc}")
    pick = IntPrompt.ask(
        "Choose a site template",
        choices=[str(i) for i in range(1, len(choices) + 1)],
        default=1,
    )
    chosen = choices[pick - 1]
    if domain and chosen in config.get("templates", {}):
        if Confirm.ask(f"Save [bold]{domain}[/bold] under '{chosen}' for future runs?", default=True):
            add_domain_to_template(config, chosen, domain)
            console.print(f"[green]Saved[/green] {domain} -> {chosen}")
    return chosen


def _load_urls_from_file(path: Path) -> list[str]:
    urls: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        if cleaned.startswith(("http://", "https://")):
            urls.append(cleaned)
    return urls


def _remove_url_from_queue_file(path: Path, url: str) -> bool:
    """Remove `url` (exact or canonical match) from `path`, preserving comments & other lines."""
    if not path or not path.exists():
        return False
    target_raw = url.strip()
    target_key = canonical_series_key(target_raw)
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    kept: list[str] = []
    removed = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("http://", "https://")) and (
            stripped == target_raw or canonical_series_key(stripped) == target_key
        ):
            removed = True
            continue
        kept.append(line)
    if removed:
        path.write_text("".join(kept), encoding="utf-8")
    return removed


def _dedupe_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for u in urls:
        key = canonical_series_key(u)
        if key not in seen:
            seen.add(key)
            unique.append(u)
    return unique


def _mask_api_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return "Not configured"
    if len(k) <= 12:
        return "*" * len(k)
    return f"{k[:7]}...{k[-5:]}"


def _render_api_usage_summary(config: dict[str, Any], *, show_recent: bool = False) -> None:
    s = config.get("settings", {})
    model = str(s.get("gemini_model") or DEFAULT_GEMINI_MODEL)
    budget = int(s.get("gemini_daily_rpd_budget") or 250)
    summary = get_usage_summary(model=model, daily_limit_override=budget)

    t_all = summary["today"]
    t_mod = summary["today_model"]
    w_all = summary["last_7_days"]
    a_all = summary["all_time"]

    table = Table(
        title=f"Gemini API Usage & Free-Tier Quota ({model} | Quota Day PT: {summary['quota_day_pt']})",
        border_style="cyan",
    )
    table.add_column("Window", style="bold white")
    table.add_column("Requests", style="cyan", justify="right")
    table.add_column("429 / Err", style="yellow", justify="right")
    table.add_column("Input Tok", style="green", justify="right")
    table.add_column("Output Tok", style="green", justify="right")
    table.add_column("Thought Tok", style="dim", justify="right")
    table.add_column("Total Tok", style="bold magenta", justify="right")

    table.add_row(
        f"Today ({model})",
        f"{t_mod['requests_ok']}/{t_mod['requests_total']}",
        f"{t_mod['rate_limited']}/{t_mod['errors']}",
        f"{t_mod['input_tokens']:,}",
        f"{t_mod['output_tokens']:,}",
        f"{t_mod['thought_tokens']:,}",
        f"{t_mod['total_tokens']:,}",
    )
    table.add_row(
        "Today (All Models)",
        f"{t_all['requests_ok']}/{t_all['requests_total']}",
        f"{t_all['rate_limited']}/{t_all['errors']}",
        f"{t_all['input_tokens']:,}",
        f"{t_all['output_tokens']:,}",
        f"{t_all['thought_tokens']:,}",
        f"{t_all['total_tokens']:,}",
    )
    table.add_row(
        "Last 7 Days",
        f"{w_all['requests_ok']}/{w_all['requests_total']}",
        f"{w_all['rate_limited']}/{w_all['errors']}",
        f"{w_all['input_tokens']:,}",
        f"{w_all['output_tokens']:,}",
        f"{w_all['thought_tokens']:,}",
        f"{w_all['total_tokens']:,}",
    )
    table.add_row(
        "All Time",
        f"{a_all['requests_ok']}/{a_all['requests_total']}",
        f"{a_all['rate_limited']}/{a_all['errors']}",
        f"{a_all['input_tokens']:,}",
        f"{a_all['output_tokens']:,}",
        f"{a_all['thought_tokens']:,}",
        f"{a_all['total_tokens']:,}",
    )

    console.print()
    console.print(table)
    console.print(
        f"  [bold]Estimated remaining today ({model}):[/bold] "
        f"[bold green]~{summary['estimated_remaining_today']}[/bold green] / {summary['estimated_daily_rpd']} reqs "
        f"[dim](daily reset ~midnight PT; exact live limits: https://aistudio.google.com/rate-limit)[/dim]\n"
        f"  [dim]Usage log: {summary['usage_log_path']}[/dim]"
    )

    if show_recent and summary["recent_events"]:
        rec = Table(title="Recent 10 API Calls", border_style="dim")
        rec.add_column("Time", style="dim")
        rec.add_column("Model", style="cyan")
        rec.add_column("Operation", style="white")
        rec.add_column("Series", style="magenta")
        rec.add_column("Tokens", justify="right", style="green")
        rec.add_column("Status", style="bold")
        for ev in reversed(summary["recent_events"]):
            st = str(ev.get("status") or "")
            st_fmt = f"[green]{st}[/green]" if st == "ok" else f"[red]{st}[/red]"
            rec.add_row(
                str(ev.get("local_time") or "")[-8:],
                str(ev.get("model") or ""),
                str(ev.get("operation") or ""),
                str(ev.get("series_title") or "-")[:28],
                f"{int(ev.get('total_tokens') or 0):,}",
                st_fmt,
            )
        console.print(rec)


def _run_ai_subtitles_stage(
    episode_items: list[tuple[int, Path, str]],
    ep_dir: Path,
    series_dir: Path,
    series_title: str,
    ai_cfg: dict[str, Any],
    config: dict[str, Any],
    proc_log: ProcessLogger,
) -> list[tuple[Path, str, int]]:
    """Run Stage 1 (Local GPU Episode-by-Episode STT) + Stage 2 (Gemini API Translation).

    Returns ordered list of `(srt_path, lang_code, eps_with_subs)` for soft-sub muxing:
    translated track(s) first (default), followed by the original source-language track.
    """
    from .asr import transcribe_episodes

    settings = config["settings"]
    src_lang = str(ai_cfg.get("source_lang") or settings.get("asr_source_lang") or "zh").strip().lower()
    engine = str(ai_cfg.get("asr_engine") or settings.get("asr_engine") or "paraformer-zh").strip().lower()
    target_mode = str(ai_cfg.get("target_lang") or settings.get("ai_target_lang") or "en").strip().lower()
    gemini_model = str(ai_cfg.get("gemini_model") or settings.get("gemini_model") or DEFAULT_GEMINI_MODEL)
    min_interval = float(settings.get("gemini_min_interval_sec") or 4.5)

    console.print(
        Panel.fit(
            f"[bold cyan]Stage 1: Local GPU Speech-to-Text (Episode-by-Episode)[/bold cyan]\n"
            f"Episodes: [green]{len(episode_items)}[/green]   "
            f"Engine: [magenta]{engine}[/magenta]   "
            f"Source Audio: [cyan]{src_lang}[/cyan]\n"
            f"[dim]Per-episode .srt checkpoints saved in: {ep_dir}[/dim]",
            border_style="cyan",
        )
    )

    asr_progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold cyan]{task.description}[/bold cyan]"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    )
    with asr_progress:
        asr_task = asr_progress.add_task(f"Loading {engine} on GPU...", total=len(episode_items))

        def _on_asr(done: int, total: int, msg: str) -> None:
            asr_progress.update(asr_task, description=msg, completed=done, total=max(1, total))

        asr_report = transcribe_episodes(
            episode_items,
            ep_dir,
            source_lang=src_lang,
            engine=engine,
            proc_log=proc_log,
            progress_cb=_on_asr,
        )

    console.print(
        f"[green]Local STT complete:[/green] {asr_report.total_cues:,} lines across "
        f"{asr_report.total_episodes} episodes ({asr_report.resumed_episodes} resumed) "
        f"in [cyan]{asr_report.total_elapsed_sec:.1f}s[/cyan] on [magenta]{asr_report.device}[/magenta]."
    )

    # Probe exact episode durations so merged source SRT aligns identically with MP4 chapters
    durations: list[float] = []
    for _idx, ep_path, ep_label in episode_items:
        durations.append(probe_clip(ep_path, ep_label).duration)

    merged_src_srt = series_dir / f"_ai_source.{src_lang}.srt"
    merged_path, eps_with_subs = merge_episode_subtitles(durations, asr_report.episode_srts, merged_src_srt)
    if merged_path is None:
        raise RuntimeError(
            "Local STT produced 0 subtitle cues across all episodes. Check audio track and process.log."
        )

    proc_log.log(
        f"ASR_MERGED | file={merged_path.name} | eps_with_subs={eps_with_subs}/{len(episode_items)} | "
        f"cues={asr_report.total_cues}"
    )

    # Determine target translation language(s)
    target_langs: list[str] = []
    if target_mode in ("none", "off", "stt", "skip", ""):
        target_langs = []
    elif target_mode == "en+fa":
        target_langs = ["en", "fa"]
    elif target_mode == "fa+en":
        target_langs = ["fa", "en"]
    else:
        target_langs = [target_mode]

    tracks: list[tuple[Path, str, int]] = []

    for tgt_lang in target_langs:
        if tgt_lang == src_lang:
            continue
        console.print(
            Panel.fit(
                f"[bold magenta]Stage 2: Gemini API Translation ({src_lang} -> {tgt_lang})[/bold magenta]\n"
                f"Model: [cyan]{gemini_model}[/cyan]   "
                f"Lines: [green]{asr_report.total_cues:,}[/green]   "
                f"[dim](No model fallback; retries + per-batch checkpoint resume enabled)[/dim]",
                border_style="magenta",
            )
        )
        dest_tgt_srt = series_dir / f"_ai_translated.{tgt_lang}.srt"
        tr_progress = Progress(
            SpinnerColumn(),
            TextColumn("[bold magenta]{task.description}[/bold magenta]"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=console,
        )
        with tr_progress:
            tr_task = tr_progress.add_task(f"Preparing Gemini translation ({tgt_lang})...", total=1)

            def _on_tr(done: int, total: int, msg: str) -> None:
                tr_progress.update(tr_task, description=msg, completed=done, total=max(1, total))

            tr_report = translate_srt_file(
                merged_path,
                dest_tgt_srt,
                series_title=series_title,
                source_lang=src_lang,
                target_lang=tgt_lang,
                model=gemini_model,
                min_interval_sec=min_interval,
                checkpoint_path=series_dir / f"_translate_{tgt_lang}_checkpoint.json",
                proc_log=proc_log,
                progress_cb=_on_tr,
            )

        console.print(
            f"[green]Translation ({tgt_lang}) complete:[/green] {tr_report.total_cues:,} lines | "
            f"{tr_report.api_calls} API calls ({tr_report.resumed_batches}/{tr_report.total_batches} batches resumed) | "
            f"[cyan]{tr_report.total_tokens:,} tokens[/cyan] in {tr_report.elapsed_sec:.1f}s."
        )
        tracks.append((dest_tgt_srt, tgt_lang, eps_with_subs))

    # Always keep the original source-language track too (user keeps BOTH files!)
    tracks.append((merged_path, src_lang, eps_with_subs))
    if target_langs:
        _render_api_usage_summary(config, show_recent=False)
    return tracks


async def run_drama_pipeline(
    url: str,
    config: dict[str, Any],
    template_override: str | None = None,
    episode_spec: str | None = None,
    quality_override: str | None = None,
    delete_episodes_override: bool | None = None,
    visible_browser_override: bool | None = None,
    interactive: bool = True,
    batch_mode: bool = False,
    play_sound: bool = True,
    hibernate_after: bool = False,
    ai_subtitles: dict[str, Any] | None = None,
) -> PipelineResult:
    if ai_subtitles and batch_mode:
        raise ValueError("AI subtitle generation is single-drama only and cannot run in batch mode.")
    settings = config["settings"]
    preferred_quality = quality_override or settings.get("preferred_quality", "1080")
    delete_after = (
        delete_episodes_override
        if delete_episodes_override is not None
        else bool(settings.get("delete_episodes_after_stitch", True))
    )
    add_chapters = bool(settings.get("add_chapters", True))
    use_gpu = bool(settings.get("use_gpu_encoding", True))
    soft_subtitles = bool(settings.get("soft_subtitles", True))
    concurrency = max(1, int(settings.get("max_concurrent_downloads", 3)))
    visible_browser = (
        visible_browser_override
        if visible_browser_override is not None
        else bool(settings.get("visible_browser", False))
    )
    sound_style = (
        resolve_sound_style(settings.get("completion_sound", "guitar"))
        if play_sound
        else "off"
    )

    if template_override:
        template_name = template_override
    elif interactive and not batch_mode:
        template_name = _choose_template_interactive(url, config)
    else:
        tpl, _ = resolve_template(url, config)
        template_name = tpl or "generic"

    adapter = get_adapter(template_name)

    async with AsyncExitStack() as stack:
        session: BrowserSession | None = None
        if adapter.requires_browser:
            session = await stack.enter_async_context(BrowserSession(headless=not visible_browser))

        if adapter.requires_browser and visible_browser:
            console.print(f"[bold cyan]Opening visible browser with '{template_name}' adapter...[/bold cyan]")
            series = await adapter.fetch_series(url, session, preferred_quality=preferred_quality)
        else:
            with console.status(f"[bold cyan]Fetching series info using '{template_name}' adapter...[/bold cyan]"):
                series = await adapter.fetch_series(url, session, preferred_quality=preferred_quality)

        console.print(
            Panel.fit(
                f"[bold white]{series.title}[/bold white]\n"
                f"Template: [cyan]{series.template}[/cyan]   "
                f"Episodes: [green]{len(series.episodes)}[/green]   "
                f"Qualities: [magenta]{', '.join(series.available_qualities) or 'auto'}[/magenta]",
                title="Series Discovered",
                border_style="cyan",
            )
        )

        # Quality & episode selection
        if interactive and not batch_mode and len(series.available_qualities) > 1 and not quality_override:
            default_q = (
                preferred_quality
                if preferred_quality in series.available_qualities
                else series.available_qualities[0]
            )
            preferred_quality = Prompt.ask(
                "Select quality",
                choices=series.available_qualities,
                default=default_q,
            )

        if episode_spec:
            selected_indices = _parse_episode_range(episode_spec, len(series.episodes))
        elif interactive and not batch_mode:
            ep_input = Prompt.ask(
                "Episodes to download [dim](all, or e.g. 1-10)[/dim]",
                default="all",
            )
            selected_indices = _parse_episode_range(ep_input, len(series.episodes))
        else:
            selected_indices = list(range(1, len(series.episodes) + 1))

        selected_episodes = [ep for ep in series.episodes if ep.index in selected_indices]
        if not selected_episodes:
            console.print("[red]No episodes selected.[/red]")
            return PipelineResult(url=url, title=series.title, status="skipped", error="No episodes selected")

        ep_range_label = _format_episode_range(selected_indices)
        out_root = get_output_dir(config)
        safe_title = sanitize_filename(series.title)
        series_dir = out_root / safe_title
        ep_dir = series_dir / "episodes"
        ep_dir.mkdir(parents=True, exist_ok=True)

        proc_log = ProcessLogger(series_dir)
        proc_log.log(
            f"START | title={series.title} | template={series.template} | "
            f"range={ep_range_label} ({len(selected_episodes)} eps) | url={url}"
        )

        # In single-drama mode, allow pressing [H] anytime during download/stitching to hibernate when done
        single_hib: HibernateWatcher | None = None
        if not batch_mode:
            single_hib = stack.enter_context(
                HibernateWatcher(console, initial_armed=hibernate_after, enabled=True)
            )
            if single_hib.enabled:
                status_txt = "[yellow]ARMED[/yellow]" if single_hib.armed else "[dim]OFF[/dim]"
                console.print(
                    f"[dim]Tip: Press [bold]H[/bold] anytime during download/stitch to toggle Hibernate-when-done (currently {status_txt}).[/dim]"
                )

        # Download episodes (resolve stream right before downloading to avoid token expiry)
        downloaded_files: dict[int, tuple[Path, str]] = {}
        downloaded_subs: dict[int, Path] = {}
        subtitle_lang_detected = "en"
        failed: dict[int, tuple[Episode, str]] = {}

        async def _download_batch(
            episodes_to_get: list[Episode], max_workers: int, label: str
        ) -> tuple[bool, DRMProtectedError | None]:
            sem = asyncio.Semaphore(max_workers)
            batch_ok = 0
            batch_fail = 0
            consecutive_fails = 0
            aborted_early = False
            drm_detected: DRMProtectedError | None = None

            progress = Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                console=console,
            )

            def _status_label() -> str:
                return f"{label} [green]OK:{batch_ok}[/green] [red]Fail:{batch_fail}[/red]"

            async def _worker(ep: Episode, task_id) -> None:
                nonlocal batch_ok, batch_fail, consecutive_fails, aborted_early, drm_detected, subtitle_lang_detected
                if aborted_early:
                    return
                dest = ep_dir / f"ep_{ep.index:03d}.mp4"
                sub_dest = ep_dir / f"ep_{ep.index:03d}.vtt"
                async with sem:
                    if aborted_early:
                        return
                    try:
                        if is_valid_video(dest):
                            drm = detect_drm(dest)
                            if drm:
                                raise DRMProtectedError(
                                    f"This drama uses {drm} and cannot be downloaded or stitched."
                                )
                            downloaded_files[ep.index] = (dest, ep.title)
                            if soft_subtitles and sub_dest.exists() and sub_dest.stat().st_size > 20:
                                downloaded_subs[ep.index] = sub_dest
                            failed.pop(ep.index, None)
                            batch_ok += 1
                            consecutive_fails = 0
                            dur = get_media_duration(dest)
                            sz = dest.stat().st_size / (1024 * 1024)
                            proc_log.log(
                                f"Ep {ep.index:03d} | RESUMED | dur={dur:.2f}s | size={sz:.2f}MB | sha256={sha256_file(dest)[:12]}"
                            )
                            return

                        # Clear any stale failed stream URL before retrying
                        if ep.index in failed and not ep.sources:
                            ep.stream_url = None
                            ep.subtitle_url = None
                            ep.subtitle_text = None
                            if hasattr(adapter, "forget_episode_stream"):
                                adapter.forget_episode_stream(ep.index)  # type: ignore[attr-defined]

                        stream_url, headers = await adapter.resolve_episode_stream(
                            ep, session, preferred_quality=preferred_quality
                        )
                        await download_episode(
                            stream_url,
                            dest,
                            headers=headers,
                            stream_type=ep.stream_type,
                        )
                        # Fetch soft subtitle track if available (never hard-burned!)
                        sub_note = ""
                        if soft_subtitles:
                            saved_sub: Path | None = None
                            if ep.subtitle_text:
                                saved_sub = save_subtitle_text(ep.subtitle_text, sub_dest)
                            elif ep.subtitle_url:
                                saved_sub = await download_subtitle_file(
                                    ep.subtitle_url, sub_dest, headers=headers
                                )
                            if saved_sub:
                                downloaded_subs[ep.index] = saved_sub
                                if ep.subtitle_lang:
                                    subtitle_lang_detected = ep.subtitle_lang
                                sub_note = f" | sub={ep.subtitle_lang or 'en'}"

                        downloaded_files[ep.index] = (dest, ep.title)
                        failed.pop(ep.index, None)
                        batch_ok += 1
                        consecutive_fails = 0
                        dur = get_media_duration(dest)
                        sz = dest.stat().st_size / (1024 * 1024)
                        proc_log.log(
                            f"Ep {ep.index:03d} | OK | dur={dur:.2f}s | size={sz:.2f}MB | "
                            f"sha256={sha256_file(dest)[:12]}{sub_note} | stream={stream_url}"
                        )
                    except DRMProtectedError as drm_exc:
                        err_msg = str(drm_exc)
                        failed[ep.index] = (ep, err_msg)
                        batch_fail += 1
                        aborted_early = True
                        if drm_detected is None:
                            drm_detected = DRMProtectedError(err_msg, series_title=series.title)
                        proc_log.log(f"Ep {ep.index:03d} | DRM | {err_msg}")
                        progress.console.print(f"[bold red]DRM Detected on Ep {ep.index}:[/bold red] {err_msg}")
                    except Exception as exc:
                        err_msg = str(exc)
                        failed[ep.index] = (ep, err_msg)
                        batch_fail += 1
                        consecutive_fails += 1
                        proc_log.log(f"Ep {ep.index:03d} | FAIL | {err_msg}")
                        progress.console.print(f"[red]x Ep {ep.index} failed:[/red] {err_msg[:220]}")
                        if batch_ok == 0 and consecutive_fails >= 5 and len(episodes_to_get) > 5:
                            aborted_early = True
                            proc_log.log("ABORT_EARLY | First 5 episodes all failed.")
                            progress.console.print(
                                "[bold red]Stopped early: first 5 episodes all failed. "
                                "Check the error above instead of waiting for all episodes.[/bold red]"
                            )
                    finally:
                        progress.update(task_id, description=_status_label())
                        progress.advance(task_id)

            with progress:
                task_id = progress.add_task(_status_label(), total=len(episodes_to_get))
                if max_workers == 1:
                    for ep in episodes_to_get:
                        if aborted_early:
                            break
                        await _worker(ep, task_id)
                        if ep.index in failed:
                            await asyncio.sleep(1.0)
                else:
                    await asyncio.gather(*(_worker(ep, task_id) for ep in episodes_to_get))

            if aborted_early:
                skip_reason = (
                    "Skipped (DRM / encrypted stream detected)"
                    if drm_detected is not None
                    else "Skipped after 5 consecutive failures"
                )
                for ep in episodes_to_get:
                    if ep.index not in downloaded_files and ep.index not in failed:
                        failed[ep.index] = (ep, skip_reason)
            return aborted_early, drm_detected

        stopped_early, drm_error = await _download_batch(
            selected_episodes,
            max_workers=concurrency,
            label=f"Downloading {len(selected_episodes)} episodes...",
        )

        # If DRM / encrypted stream was detected on ANY episode (e.g. Ep 1 or Ep 9), stop cleanly:
        # - In single-drama interactive mode: raise DRMProtectedError so CLI immediately offers
        #   searching our other 4 sites (DramArchive, Dramle, ChartDrama, DramaFren) for a clean copy!
        # - In batch mode: return a clear failed result and move on to the next drama.
        if drm_error is not None:
            proc_log.log(f"ABORT_DRM | {drm_error}")
            if not batch_mode:
                raise drm_error
            console.print(
                f"[bold red]Skipping stitch:[/bold red] DRM / encrypted stream detected on '{series.title}'."
            )
            return PipelineResult(
                url=url,
                title=series.title,
                status="failed",
                episode_range=ep_range_label,
                error=f"DRM: {str(drm_error)[:100]}",
            )

        # Automatic sequential retry pass for any failed episodes
        if failed and not stopped_early:
            retry_eps = [failed[idx][0] for idx in sorted(failed)]
            console.print(
                f"\n[yellow]{len(retry_eps)} episode(s) failed — automatically retrying one-by-one...[/yellow]"
            )
            await _download_batch(
                retry_eps,
                max_workers=1,
                label=f"Retrying {len(retry_eps)} failed episode(s)...",
            )

        # Fast size-bucketed SHA-256 Duplicate Guard + Trailing Ep-1 Source Padding Auto-Trim
        # Two files can only be byte-for-byte identical if they share the exact same byte size,
        # so we only compute full SHA-256 on same-size candidates (100x faster on large 1080p dramas!).
        def _compute_episode_hashes() -> dict[int, str]:
            size_groups: dict[int, list[tuple[int, Path]]] = {}
            for ep in selected_episodes:
                if ep.index not in downloaded_files:
                    continue
                p, _ = downloaded_files[ep.index]
                if p.exists():
                    size_groups.setdefault(p.stat().st_size, []).append((ep.index, p))

            hashes: dict[int, str] = {}
            for sz, items in size_groups.items():
                if len(items) == 1:
                    ep_idx, _ = items[0]
                    hashes[ep_idx] = f"uniq:{sz}:{ep_idx}"
                else:
                    for ep_idx, p in items:
                        hashes[ep_idx] = sha256_file(p)
            return hashes

        def _find_duplicate_indices(hashes: dict[int, str]) -> list[tuple[int, int, str]]:
            hash_owner: dict[str, int] = {}
            dups: list[tuple[int, int, str]] = []
            for ep in selected_episodes:
                digest = hashes.get(ep.index)
                if not digest:
                    continue
                if digest in hash_owner:
                    dups.append((ep.index, hash_owner[digest], digest[:12]))
                else:
                    hash_owner[digest] = ep.index
            return dups

        def _find_trailing_ep1_padding(hashes: dict[int, str]) -> list[int]:
            """Detect contiguous trailing episodes at the end of the series that are exact copies of Ep 1.

            Sites like DramArchive frequently pad a 36-ep show to 50 eps by repeating Ep 1 on Ep 37..50.
            """
            if len(selected_episodes) < 3 or selected_episodes[0].index != 1:
                return []
            ep1_hash = hashes.get(1)
            if not ep1_hash:
                return []
            trailing: list[int] = []
            for ep in reversed(selected_episodes[1:]):
                if hashes.get(ep.index) == ep1_hash:
                    trailing.append(ep.index)
                else:
                    break
            return sorted(trailing)

        if not failed and len(downloaded_files) > 1:
            ep_hashes = _compute_episode_hashes()
            dup_pairs = _find_duplicate_indices(ep_hashes)
            if dup_pairs:
                ep_lookup = {ep.index: ep for ep in selected_episodes}

                # Step A: Detect broken/corrupt trailing Ep-1 duplicates!
                # When a site repeats Episode 1 at the end (e.g. Ep 58-60 == Ep 1), the source itself
                # is broken/missing the real ending — verify once, then ABORT & discard all broken clips
                # instead of silently trimming and stitching an incomplete movie!
                trailing_ep1_dups = _find_trailing_ep1_padding(ep_hashes)
                if trailing_ep1_dups:
                    probe_idx = trailing_ep1_dups[0]
                    probe_path, _ = downloaded_files.pop(probe_idx)
                    probe_path.unlink(missing_ok=True)
                    probe_ep = ep_lookup[probe_idx]
                    probe_ep.stream_url = None
                    if hasattr(adapter, "forget_episode_stream"):
                        adapter.forget_episode_stream(probe_idx)  # type: ignore[attr-defined]
                    await _download_batch(
                        [probe_ep],
                        max_workers=1,
                        label=f"Verifying trailing Ep {probe_idx} (suspected broken Ep-1 duplicate)...",
                    )
                    ep_hashes = _compute_episode_hashes()
                    if ep_hashes.get(probe_idx) == ep_hashes.get(1):
                        bad_trailing = _find_trailing_ep1_padding(ep_hashes)
                        bad_range = _format_episode_range(bad_trailing)
                        proc_log.log(
                            f"SOURCE_CORRUPT | Trailing episode(s) {bad_range} on {series.template} "
                            f"are exact duplicates of Episode 1 — aborting stitch and discarding broken clips."
                        )
                        shutil.rmtree(ep_dir, ignore_errors=True)
                        console.print(
                            Panel.fit(
                                f"[bold red]Broken Source Detected — Stitch Aborted[/bold red]\n"
                                f"Trailing episode(s) [yellow]{bad_range}[/yellow] on [magenta]{series.template}[/magenta] "
                                f"are exact duplicates of Episode 1.\n"
                                f"This source's episode list is corrupt/incomplete, so all temporary clips were discarded.\n"
                                f"Try downloading [bold]{series.title}[/bold] from another supported site instead.",
                                border_style="red",
                            )
                        )
                        if not batch_mode:
                            play_error_tone(sound_style)
                        return PipelineResult(
                            url=url,
                            title=series.title,
                            status="failed",
                            episode_range=ep_range_label,
                            error=f"Broken source: {bad_range} duplicate Ep 1",
                        )
                    # Re-download produced a real distinct episode! Recompute duplicates normally.
                    dup_pairs = _find_duplicate_indices(ep_hashes)

                # Step B: Re-download BOTH episodes in any non-padding duplicate pair
                # (re-downloading both orig_idx and dup_idx heals stale RESUMED files on orig_idx!)
                if dup_pairs:
                    indices_to_redownload: list[int] = []
                    seen_redl: set[int] = set()
                    for dup_idx, orig_idx, short_hash in dup_pairs:
                        proc_log.log(
                            f"DUPLICATE_DETECTED | Ep {dup_idx:03d} identical to Ep {orig_idx:03d} "
                            f"(sha256={short_hash}) -> re-downloading BOTH Ep {orig_idx} & Ep {dup_idx}"
                        )
                        console.print(
                            f"[yellow]Duplicate detected:[/yellow] Ep {dup_idx} matched Ep {orig_idx} "
                            f"— re-downloading both Ep {orig_idx} & Ep {dup_idx}..."
                        )
                        for target_idx in (orig_idx, dup_idx):
                            if target_idx not in seen_redl and target_idx in downloaded_files:
                                seen_redl.add(target_idx)
                                indices_to_redownload.append(target_idx)

                    dup_eps: list[Episode] = []
                    for target_idx in sorted(indices_to_redownload):
                        dup_path, _ = downloaded_files.pop(target_idx)
                        dup_path.unlink(missing_ok=True)
                        ep_obj = ep_lookup[target_idx]
                        ep_obj.stream_url = None
                        if hasattr(adapter, "forget_episode_stream"):
                            adapter.forget_episode_stream(target_idx)  # type: ignore[attr-defined]
                        dup_eps.append(ep_obj)

                    if dup_eps:
                        await _download_batch(
                            dup_eps,
                            max_workers=1,
                            label=f"Re-downloading {len(dup_eps)} duplicate episode(s)...",
                        )

                    # Re-check after re-download; fail any episodes that are STILL identical!
                    ep_hashes = _compute_episode_hashes()
                    remaining_dups = _find_duplicate_indices(ep_hashes)
                    for dup_idx, orig_idx, short_hash in remaining_dups:
                        msg = f"Duplicate video file: Ep {dup_idx} is byte-for-byte identical to Ep {orig_idx} (sha256={short_hash})"
                        proc_log.log(f"DUPLICATE_PERSISTED | {msg}")
                        if dup_idx in downloaded_files:
                            dup_path, _ = downloaded_files.pop(dup_idx)
                            dup_path.unlink(missing_ok=True)
                        failed[dup_idx] = (ep_lookup[dup_idx], msg)

        # Strict completeness check before stitching
        allow_partial = False
        while failed:
            missing_nums = ", ".join(str(idx) for idx in sorted(failed))
            console.print(
                Panel.fit(
                    f"[bold red]{len(failed)} of {len(selected_episodes)} episode(s) failed to download![/bold red]\n"
                    f"Missing episode(s): [yellow]{missing_nums}[/yellow]\n"
                    f"Downloaded so far: [green]{len(downloaded_files)}[/green] (saved in {ep_dir})",
                    title="Incomplete Download — Stitch Paused",
                    border_style="red",
                )
            )
            for idx in sorted(failed)[:10]:
                ep, err = failed[idx]
                console.print(f"  [red]-[/red] Ep {ep.index} ({ep.title}): {err[:180]}")

            if not interactive or batch_mode:
                console.print(
                    "[red]Skipping stitch because episodes are missing.[/red] "
                    "Downloaded clips are kept so you can resume later."
                )
                if not batch_mode:
                    play_error_tone(sound_style)
                return PipelineResult(
                    url=url,
                    title=series.title,
                    status="incomplete",
                    episode_range=ep_range_label,
                    error=f"Missing {len(failed)} episode(s): {missing_nums[:60]}",
                )

            if single_hib:
                single_hib.pause()
            console.print(
                "\n  [cyan][1][/cyan] Retry missing episodes now\n"
                "  [cyan][2][/cyan] Abort without stitching (keep downloaded episodes to resume later)\n"
                "  [cyan][3][/cyan] Stitch partial video anyway (will be marked INCOMPLETE)\n"
            )
            action = Prompt.ask("What would you like to do?", choices=["1", "2", "3"], default="1")
            if single_hib:
                single_hib.resume()
            if action == "1":
                retry_eps = [failed[idx][0] for idx in sorted(failed)]
                await _download_batch(
                    retry_eps,
                    max_workers=1,
                    label=f"Retrying {len(retry_eps)} missing episode(s)...",
                )
            elif action == "2":
                console.print(
                    f"[yellow]Aborted without stitching.[/yellow] "
                    f"Your {len(downloaded_files)} downloaded episode(s) are safely kept in:\n  {ep_dir}"
                )
                play_error_tone(sound_style)
                return PipelineResult(
                    url=url,
                    title=series.title,
                    status="incomplete",
                    episode_range=ep_range_label,
                    error=f"Aborted with {len(failed)} missing episode(s)",
                )
            else:
                allow_partial = True
                break

    ordered_files = [downloaded_files[ep.index] for ep in selected_episodes if ep.index in downloaded_files]
    ordered_ep_items = [
        (ep.index, downloaded_files[ep.index][0], downloaded_files[ep.index][1])
        for ep in selected_episodes
        if ep.index in downloaded_files
    ]
    ordered_subs: list[Path | None] = [
        downloaded_subs.get(ep.index) for ep in selected_episodes if ep.index in downloaded_files
    ]
    if not ordered_files:
        console.print("[red]No episodes were downloaded successfully. Aborting stitch.[/red]")
        if not batch_mode:
            play_error_tone(sound_style)
        return PipelineResult(
            url=url,
            title=series.title,
            status="failed",
            episode_range=ep_range_label,
            error="0 episodes downloaded",
        )

    premerged_ai_tracks: list[tuple[Path, str, int]] | None = None
    if ai_subtitles:
        if single_hib:
            single_hib.pause()
        try:
            premerged_ai_tracks = _run_ai_subtitles_stage(
                ordered_ep_items,
                ep_dir,
                series_dir,
                series.title,
                ai_subtitles,
                config,
                proc_log,
            )
        except Exception as ai_exc:
            proc_log.log(f"AI_SUBTITLES_PAUSED | {ai_exc}")
            console.print(
                Panel.fit(
                    f"[bold red]AI Subtitle Generation Paused / Failed[/bold red]\n"
                    f"Reason: [yellow]{ai_exc}[/yellow]\n\n"
                    f"[green]All downloaded episodes, per-episode .srt files, and translation checkpoints were SAVED:[/green]\n"
                    f"  Episodes: [cyan]{ep_dir}[/cyan]\n"
                    f"  Logs: [cyan]{proc_log.series_log_path}[/cyan]\n"
                    f"Re-run Option [bold][3][/bold] later to resume right where it stopped!",
                    border_style="red",
                )
            )
            _render_api_usage_summary(config, show_recent=False)
            play_error_tone(sound_style)
            return PipelineResult(
                url=url,
                title=series.title,
                status="incomplete",
                episode_range=ep_range_label,
                error=f"AI subtitles paused: {str(ai_exc)[:120]}",
            )
        finally:
            if single_hib:
                single_hib.resume()

    is_incomplete = bool(failed) and allow_partial
    # Always include episode range and verified final output quality ({quality} resolved after probing output)
    name_parts = [safe_title, f"[{ep_range_label}]", "[{quality}]"]
    if is_incomplete:
        name_parts.append(f"[INCOMPLETE - missing {len(failed)} eps]")
    final_template_path = series_dir / (" ".join(name_parts) + ".mp4")

    stitch_progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold green]{task.description}[/bold green]"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    )
    stage_tasks: dict[str, Any] = {}

    def _on_stitch_progress(stage_id: str, label: str, done: int, total: int) -> None:
        if stage_id not in stage_tasks:
            stage_tasks[stage_id] = stitch_progress.add_task(label, total=max(1, total))
        stitch_progress.update(
            stage_tasks[stage_id],
            description=label,
            completed=done,
            total=max(1, total),
        )

    single_hib_armed = bool(single_hib and single_hib.should_hibernate())
    stitch_hib = (
        HibernateWatcher(console, initial_armed=single_hib_armed, enabled=True)
        if not batch_mode
        else None
    )

    if stitch_hib:
        stitch_hib.__enter__()
    try:
        with stitch_progress:
            report: StitchReport = stitch_episodes(
                ordered_files,
                final_template_path,
                series_title=series.title,
                add_chapters=add_chapters,
                use_gpu=use_gpu,
                progress_cb=_on_stitch_progress,
                subtitle_files=None if premerged_ai_tracks else (ordered_subs if soft_subtitles else None),
                subtitle_lang=subtitle_lang_detected,
                premerged_subtitles=premerged_ai_tracks,
            )
    except Exception as stitch_exc:
        proc_log.log(f"STITCH_FAIL | {stitch_exc}")
        raise
    finally:
        if stitch_hib:
            single_hib_armed = stitch_hib.should_hibernate()
            stitch_hib.__exit__(None, None, None)

    out_path = report.output_path
    size_mb = out_path.stat().st_size / (1024 * 1024)
    bitrate_str = f", {report.final_bitrate_kbps} kbps" if report.final_bitrate_kbps else ""

    panel_title = (
        f"Partial Drama Created (Missing {len(failed)} Episode(s))"
        if is_incomplete
        else "Full Drama Created"
    )
    panel_border = "yellow" if is_incomplete else "green"
    header_line = (
        f"[bold yellow]Partial stitch completed ({len(ordered_files)}/{len(selected_episodes)} episodes).[/bold yellow]"
        if is_incomplete
        else f"[bold green]Done! All {len(ordered_files)}/{len(selected_episodes)} episodes stitched.[/bold green]"
    )
    if report.subtitles_embedded and report.subtitle_sidecars:
        sidecar_names = ", ".join(p.name for p in report.subtitle_sidecars)
        sub_summary = f"Soft-embedded (mov_text) + {sidecar_names}"
    elif report.subtitles_embedded:
        sub_summary = f"Soft-embedded (mov_text) + .srt ({report.subtitles_episodes}/{len(ordered_files)} eps)"
    else:
        sub_summary = "None (burned-in or unavailable)"
    integrity_str = (
        "[bold green]Passed[/bold green]"
        if report.integrity_ok
        else "[bold red]WARNING: " + "; ".join(report.integrity_issues) + "[/bold red]"
    )
    proc_log.log(
        f"STITCH_DONE | file={out_path.name} | eps={len(ordered_files)}/{len(selected_episodes)} | "
        f"dur={report.duration:.1f}s | size={size_mb:.1f}MB | source={report.source_quality_summary} | "
        f"final={report.final_quality} ({report.final_dimensions}, {report.final_codec}) | "
        f"subs={sub_summary} | integrity={'OK' if report.integrity_ok else 'WARN:' + ';'.join(report.integrity_issues)} | mode={report.mode}"
    )

    console.print(
        Panel.fit(
            f"{header_line}\n"
            f"File: [bold]{out_path}[/bold]\n"
            f"Size: [cyan]{size_mb:.1f} MB[/cyan]   "
            f"Duration: [cyan]{_format_duration(report.duration)}[/cyan]   "
            f"Range: [cyan]{ep_range_label}[/cyan]\n"
            f"Source Audit: [magenta]{report.source_quality_summary}[/magenta]\n"
            f"Final Output: [bold green]{report.final_quality}[/bold green] "
            f"[dim]({report.final_dimensions}, {report.final_codec}{bitrate_str})[/dim]\n"
            f"Stitch Mode: [magenta]{report.mode}[/magenta]   "
            f"Chapters: [cyan]{'Yes' if add_chapters else 'No'}[/cyan]\n"
            f"Subtitles: [cyan]{sub_summary}[/cyan]   "
            f"Integrity Scan: {integrity_str}\n"
            f"Process Log: [dim]{proc_log.series_log_path}[/dim]",
            title=panel_title,
            border_style=panel_border,
        )
    )

    # Save to persistent download history
    record_download(
        url=url,
        title=series.title,
        template=series.template,
        episode_range=ep_range_label,
        episode_count=len(ordered_files),
        total_episodes=len(series.episodes),
        final_quality=report.final_quality,
        source_quality_summary=report.source_quality_summary,
        output_path=out_path,
        duration_sec=report.duration,
        size_mb=size_mb,
        complete=not is_incomplete,
    )

    if delete_after and not failed and not ai_subtitles and report.integrity_ok:
        shutil.rmtree(ep_dir, ignore_errors=True)
        console.print("[dim]Integrity scan passed — cleaned up temporary episode files.[/dim]")
    elif delete_after and not report.integrity_ok:
        console.print(
            f"[bold yellow]Integrity scan flagged an issue — KEPT episode files in {ep_dir} so nothing is lost![/bold yellow]"
        )
    elif ai_subtitles and delete_episodes_override is not True:
        console.print(
            f"[dim]Kept episodes & per-episode .srt files in {ep_dir} (for inspection / future re-translation).[/dim]"
        )
    elif delete_after and failed:
        console.print("[yellow]Kept temporary episode files because some episodes failed (re-run to resume).[/yellow]")

    play_drama_done(sound_style)

    if not batch_mode and single_hib_armed:
        run_hibernate_countdown(console, seconds=60)
    elif interactive and not batch_mode and Confirm.ask("Open output folder in File Explorer?", default=True):
        try:
            os.startfile(str(series_dir))  # type: ignore[attr-defined]
        except Exception:
            pass

    return PipelineResult(
        url=url,
        title=series.title,
        status="partial" if is_incomplete else "completed",
        episode_range=ep_range_label,
        quality=report.final_quality,
        output_path=out_path,
    )


async def run_batch_queue(
    urls: list[str],
    config: dict[str, Any],
    quality_override: str | None = None,
    delete_episodes_override: bool | None = None,
    visible_browser_override: bool | None = None,
    interactive: bool = True,
    queue_file: Path | None = None,
    hibernate_after: bool = False,
) -> list[PipelineResult]:
    unique_urls = _dedupe_urls(urls)
    if not unique_urls:
        console.print("[yellow]No valid URLs in the queue.[/yellow]")
        return []

    # Check history for duplicates upfront
    dup_map: dict[str, dict[str, Any]] = {}
    for u in unique_urls:
        hit = find_in_history(u)
        if hit:
            dup_map[u] = hit

    queue_table = Table(title=f"Batch Queue ({len(unique_urls)} drama(s))", border_style="cyan")
    queue_table.add_column("#", style="cyan", justify="right")
    queue_table.add_column("URL", style="white")
    queue_table.add_column("Template", style="magenta")
    queue_table.add_column("History", style="yellow")

    resolved_templates: dict[str, str] = {}
    for i, u in enumerate(unique_urls, start=1):
        tpl, _ = resolve_template(u, config)
        resolved_templates[u] = tpl or "unknown"
        hist_str = (
            f"Already done ({dup_map[u].get('quality', '?')}, {dup_map[u].get('completed_at', '')})"
            if u in dup_map
            else "New"
        )
        queue_table.add_row(str(i), u[:75] + ("..." if len(u) > 75 else ""), resolved_templates[u], hist_str)

    console.print()
    console.print(queue_table)

    # Ask whether to skip duplicates
    skip_dups = False
    if dup_map:
        if interactive:
            skip_dups = Confirm.ask(
                f"{len(dup_map)} drama(s) are already in Download History. Skip them?",
                default=True,
            )
        else:
            skip_dups = True

    active_urls = [u for u in unique_urls if not (skip_dups and u in dup_map)]
    skipped_results = [
        PipelineResult(
            url=u,
            title=str(dup_map[u].get("title") or u),
            status="skipped",
            episode_range=str(dup_map[u].get("episode_range") or ""),
            quality=str(dup_map[u].get("quality") or ""),
            error="Already in history",
        )
        for u in unique_urls
        if skip_dups and u in dup_map
    ]

    if not active_urls:
        console.print("[green]All queued dramas were already downloaded. Nothing to do![/green]")
        return skipped_results

    # Resolve any unknown/mirror domains upfront BEFORE starting unattended batch
    if interactive:
        for u in active_urls:
            tpl, reason = resolve_template(u, config)
            if reason != "domain":
                console.print(f"\n[cyan]Configuring template for:[/cyan] {u}")
                resolved_templates[u] = _choose_template_interactive(u, config)
            else:
                resolved_templates[u] = tpl or "generic"

        if not quality_override:
            default_q = str(config["settings"].get("preferred_quality", "1080"))
            quality_override = Prompt.ask(
                "Preferred quality for batch",
                choices=["1080", "720", "540", "auto"],
                default=default_q,
            )

        if not Confirm.ask(f"Start downloading {len(active_urls)} drama(s) one by one?", default=True):
            return skipped_results
    else:
        for u in active_urls:
            tpl, _ = resolve_template(u, config)
            resolved_templates[u] = tpl or "generic"

    results: list[PipelineResult] = list(skipped_results)
    interrupted = False

    with HibernateWatcher(console, initial_armed=hibernate_after, enabled=True) as hib:
        if hib.enabled:
            console.print(
                "[cyan]Tip:[/cyan] Press [bold yellow]H[/bold yellow] at any time while the batch runs "
                "to toggle [bold]Hibernate-when-done[/bold] ON/OFF!"
            )

        for idx, u in enumerate(active_urls, start=1):
            hib_badge = (
                "[bold yellow]Hibernate: ARMED (press H to cancel)[/bold yellow]"
                if hib.armed
                else "[dim]Hibernate: OFF (press H anytime to arm)[/dim]"
            )
            console.print(
                Panel.fit(
                    f"[bold cyan]Batch Item {idx} of {len(active_urls)}[/bold cyan]   {hib_badge}\n{u}",
                    border_style="cyan",
                )
            )
            try:
                res = await run_drama_pipeline(
                    u,
                    config,
                    template_override=resolved_templates[u],
                    episode_spec="all",
                    quality_override=quality_override,
                    delete_episodes_override=delete_episodes_override,
                    visible_browser_override=visible_browser_override,
                    interactive=False,
                    batch_mode=True,
                    play_sound=True,
                )
                results.append(res)
                if (
                    res.status == "completed"
                    and res.output_path is not None
                    and res.output_path.exists()
                ):
                    q_path = queue_file or (DEFAULT_QUEUE_FILE if DEFAULT_QUEUE_FILE.exists() else None)
                    if q_path and _remove_url_from_queue_file(q_path, u):
                        console.print(f"[dim]Removed completed URL from {q_path.name}.[/dim]")
            except KeyboardInterrupt:
                console.print("\n[yellow]Batch queue interrupted by user.[/yellow]")
                interrupted = True
                break
            except Exception as exc:
                console.print(f"[bold red]Batch item {idx} failed:[/bold red] {exc}")
                results.append(PipelineResult(url=u, title=u, status="failed", error=str(exc)[:120]))

        should_hib = (not interrupted) and hib.should_hibernate()

    # Final batch summary table
    summary = Table(title="Batch Queue Summary", border_style="green")
    summary.add_column("#", style="cyan", justify="right")
    summary.add_column("Drama", style="bold white")
    summary.add_column("Status")
    summary.add_column("Episodes", style="cyan")
    summary.add_column("Quality", style="magenta")
    summary.add_column("Details", style="dim")

    ok_count = 0
    for i, r in enumerate(results, start=1):
        if r.status == "completed":
            ok_count += 1
            st = "[bold green]Completed[/bold green]"
            detail = r.output_path.name if r.output_path else ""
        elif r.status == "skipped":
            st = "[yellow]Skipped[/yellow]"
            detail = r.error
        elif r.status == "incomplete":
            st = "[yellow]Incomplete[/yellow]"
            detail = r.error
        else:
            st = "[bold red]Failed[/bold red]"
            detail = r.error
        summary.add_row(str(i), r.title[:45], st, r.episode_range or "-", r.quality or "-", detail[:60])

    console.print()
    console.print(summary)

    sound_style = resolve_sound_style(config["settings"].get("completion_sound", "guitar"))
    if ok_count > 0:
        play_batch_done(sound_style)
    else:
        play_error_tone(sound_style)

    if should_hib:
        run_hibernate_countdown(console, seconds=60)

    return results


def batch_queue_menu(config: dict[str, Any]) -> None:
    console.print(
        "\n  [cyan][1][/cyan] Paste multiple drama links here (one per line)\n"
        f"  [cyan][2][/cyan] Load links from [bold]{DEFAULT_QUEUE_FILE.name}[/bold]\n"
        "  [cyan][3][/cyan] Back to main menu\n"
    )
    pick = Prompt.ask("Select option", choices=["1", "2", "3"], default="1")
    if pick == "3":
        return

    urls: list[str] = []
    selected_queue_file: Path | None = None
    if pick == "1":
        console.print(
            "\n[cyan]Paste drama URLs (one per line). Press ENTER on an empty line when finished:[/cyan]"
        )
        while True:
            try:
                line = input("  URL > ").strip()
            except EOFError:
                break
            if not line:
                break
            # Handle accidental space-separated multi-paste on one line
            for token in line.split():
                if token.startswith(("http://", "https://")):
                    urls.append(token.strip())
    else:
        if not DEFAULT_QUEUE_FILE.exists():
            DEFAULT_QUEUE_FILE.write_text(
                "# Paste one drama URL per line below (lines starting with # are ignored)\n"
                "# Example:\n"
                "# https://v2.dramafren.org/?msdb_book=42000031548&msdb_lang=en\n",
                encoding="utf-8",
            )
            console.print(
                f"[yellow]Created starter queue file:[/yellow] [bold]{DEFAULT_QUEUE_FILE}[/bold]\n"
                "Add your links there, save the file, and choose this option again."
            )
            try:
                os.startfile(str(DEFAULT_QUEUE_FILE))  # type: ignore[attr-defined]
            except Exception:
                pass
            return
        selected_queue_file = DEFAULT_QUEUE_FILE
        urls = _load_urls_from_file(DEFAULT_QUEUE_FILE)
        if not urls:
            console.print(f"[yellow]{DEFAULT_QUEUE_FILE} has no URLs yet.[/yellow]")
            return

    if not urls:
        console.print("[yellow]No valid URLs entered.[/yellow]")
        return

    asyncio.run(run_batch_queue(urls, config, interactive=True, queue_file=selected_queue_file))


def history_menu() -> None:
    entries = load_history()
    if not entries:
        console.print("\n[dim]Download history is empty.[/dim]")
        return

    table = Table(title=f"Download History ({len(entries)} item(s))", border_style="cyan")
    table.add_column("#", style="cyan", justify="right")
    table.add_column("Date", style="dim")
    table.add_column("Drama", style="bold white")
    table.add_column("Episodes", style="cyan")
    table.add_column("Quality", style="magenta")
    table.add_column("Size", style="green", justify="right")
    table.add_column("Status")

    for i, e in enumerate(reversed(entries), start=1):
        st = "[green]Full[/green]" if e.get("complete", True) else "[yellow]Partial[/yellow]"
        table.add_row(
            str(i),
            str(e.get("completed_at") or ""),
            str(e.get("title") or "")[:42],
            str(e.get("episode_range") or ""),
            str(e.get("quality") or ""),
            f"{e.get('size_mb', 0):.1f} MB",
            st,
        )
    console.print()
    console.print(table)
    if Confirm.ask("\nClear download history?", default=False):
        save_history([])
        console.print("[green]Download history cleared.[/green]")


def manage_sites_menu(config: dict[str, Any]) -> None:
    while True:
        table = Table(title="Registered Site Templates & Domains", border_style="cyan")
        table.add_column("Template", style="bold cyan")
        table.add_column("Domains", style="green")
        table.add_column("Auto-Detect Patterns", style="yellow")
        for tpl_name, tpl_cfg in config.get("templates", {}).items():
            table.add_row(
                tpl_name,
                ", ".join(tpl_cfg.get("domains", [])) or "(none)",
                ", ".join(tpl_cfg.get("url_patterns", [])) or "(none)",
            )
        console.print()
        console.print(table)
        console.print(
            "\n  [cyan][1][/cyan] Add a new mirror domain\n"
            "  [cyan][2][/cyan] Replace an old/blocked domain\n"
            "  [cyan][3][/cyan] Remove a domain\n"
            "  [cyan][4][/cyan] Back to main menu\n"
        )
        choice = Prompt.ask("Select option", choices=["1", "2", "3", "4"], default="4")
        if choice == "4":
            return

        tpl_names = list(config.get("templates", {}).keys())
        tpl = Prompt.ask("Template", choices=tpl_names, default=tpl_names[0])

        if choice == "1":
            raw = Prompt.ask("Enter new domain or URL (e.g. v5.dramafren.su)")
            dom = extract_domain(raw) if "://" in raw else raw.strip().lower()
            if add_domain_to_template(config, tpl, dom):
                console.print(f"[green]Added[/green] '{dom}' to '{tpl}'.")
            else:
                console.print(f"[yellow]'{dom}' is already in '{tpl}' or invalid.[/yellow]")
        elif choice == "2":
            existing = config["templates"][tpl].get("domains", [])
            if not existing:
                console.print("[yellow]No existing domains to replace.[/yellow]")
                continue
            old_d = Prompt.ask("Old domain to replace", choices=existing, default=existing[0])
            raw_new = Prompt.ask("New domain or URL")
            new_d = extract_domain(raw_new) if "://" in raw_new else raw_new.strip().lower()
            if replace_domain_in_template(config, tpl, old_d, new_d):
                console.print(f"[green]Replaced[/green] '{old_d}' -> '{new_d}' in '{tpl}'.")
        elif choice == "3":
            existing = config["templates"][tpl].get("domains", [])
            if not existing:
                console.print("[yellow]No domains to remove.[/yellow]")
                continue
            old_d = Prompt.ask("Domain to remove", choices=existing)
            if remove_domain_from_template(config, tpl, old_d):
                console.print(f"[green]Removed[/green] '{old_d}' from '{tpl}'.")


def settings_menu(config: dict[str, Any]) -> None:
    s = config["settings"]
    while True:
        table = Table(title="Settings", border_style="magenta")
        table.add_column("#", style="cyan")
        table.add_column("Setting", style="bold")
        table.add_column("Current Value", style="green")
        table.add_row("1", "Delete episode files after stitching", "Yes" if s.get("delete_episodes_after_stitch") else "No")
        table.add_row("2", "Add MP4 chapter markers", "Yes" if s.get("add_chapters") else "No")
        table.add_row("3", "Preferred quality", str(s.get("preferred_quality", "1080")))
        table.add_row("4", "Output folder", str(get_output_dir(config)))
        table.add_row("5", "Max concurrent downloads", str(s.get("max_concurrent_downloads", 3)))
        table.add_row("6", "Visible browser window (for sites with checks)", "Yes" if s.get("visible_browser") else "No")
        table.add_row(
            "7",
            "Completion sound (guitar / piano / off)",
            resolve_sound_style(s.get("completion_sound", "guitar")),
        )
        table.add_row(
            "8",
            "GPU hardware encoding (faster mixed-res stitching)",
            "Yes (auto)" if s.get("use_gpu_encoding", True) else "No (CPU only)",
        )
        cur_prio = get_site_priority(config)
        table.add_row(
            "9",
            "Search site priority order",
            " > ".join(cur_prio),
        )
        table.add_row(
            "10",
            "Soft subtitles (embed mov_text + .srt when available)",
            "Yes" if s.get("soft_subtitles", True) else "No",
        )
        table.add_row(
            "11",
            "Gemini API key (stored locally in .env)",
            _mask_api_key(load_gemini_api_key()),
        )
        table.add_row(
            "12",
            "Gemini translation model",
            str(s.get("gemini_model", DEFAULT_GEMINI_MODEL)),
        )
        table.add_row(
            "13",
            "AI subtitle target language (en / fa / en+fa / none)",
            str(s.get("ai_target_lang", "en")),
        )
        table.add_row(
            "14",
            "Local GPU STT engine (paraformer-zh / sensevoice / faster-whisper)",
            str(s.get("asr_engine", "paraformer-zh")),
        )
        table.add_row(
            "15",
            "Gemini daily free-tier RPD budget estimate",
            str(s.get("gemini_daily_rpd_budget", 250)),
        )
        console.print()
        console.print(table)
        choice = Prompt.ask(
            "Choose setting to edit (or 'b' to go back)",
            choices=["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12", "13", "14", "15", "b"],
            default="b",
        )
        if choice == "b":
            return
        if choice == "1":
            s["delete_episodes_after_stitch"] = not bool(s.get("delete_episodes_after_stitch", True))
        elif choice == "2":
            s["add_chapters"] = not bool(s.get("add_chapters", True))
        elif choice == "3":
            s["preferred_quality"] = Prompt.ask("Preferred quality", choices=["1080", "720", "540", "auto"], default="1080")
        elif choice == "4":
            s["output_dir"] = Prompt.ask("Output folder path", default=str(s.get("output_dir", "output")))
        elif choice == "5":
            s["max_concurrent_downloads"] = IntPrompt.ask(
                "Max concurrent downloads (1-6)",
                default=int(s.get("max_concurrent_downloads", 3)),
            )
        elif choice == "6":
            s["visible_browser"] = not bool(s.get("visible_browser", False))
        elif choice == "7":
            cur_sound = resolve_sound_style(s.get("completion_sound", "guitar"))
            picked = Prompt.ask("Completion sound style", choices=["guitar", "piano", "off"], default=cur_sound)
            s["completion_sound"] = picked
            if picked != "off":
                console.print(f"[dim]Playing '{picked}' preview...[/dim]")
                play_drama_done(picked)
        elif choice == "8":
            s["use_gpu_encoding"] = not bool(s.get("use_gpu_encoding", True))
        elif choice == "9":
            cur_prio = get_site_priority(config)
            console.print(
                f"\n[dim]Current priority:[/dim] [cyan]{', '.join(cur_prio)}[/cyan]\n"
                "[dim]Enter site names in your preferred order (comma-separated).[/dim]"
            )
            raw_prio = Prompt.ask("Site priority", default=", ".join(cur_prio)).strip()
            valid_sites = {"dramarchive", "dramatip", "chartdrama", "dramakizz", "dramafren"}
            picked_prio = [p.strip().lower() for p in raw_prio.split(",") if p.strip().lower() in valid_sites]
            # Deduplicate while preserving order and append any omitted sites at the end
            final_prio: list[str] = []
            for p in picked_prio + cur_prio:
                if p not in final_prio:
                    final_prio.append(p)
            s["site_priority"] = final_prio
        elif choice == "10":
            s["soft_subtitles"] = not bool(s.get("soft_subtitles", True))
        elif choice == "11":
            new_key = Prompt.ask("Paste Gemini API key (saved locally to .env, ignored by git)").strip()
            if new_key:
                save_gemini_api_key(new_key)
                console.print("[green]Saved GEMINI_API_KEY to local .env.[/green]")
                if Confirm.ask("Test API key connection now?", default=True):
                    res = test_gemini_connection(model=str(s.get("gemini_model", DEFAULT_GEMINI_MODEL)))
                    if res.get("ok"):
                        console.print(
                            f"[green]Connection OK![/green] Model={res['model']} | "
                            f"Latency={res['latency_ms']}ms | Tokens={res['total_tokens']}"
                        )
                    else:
                        console.print(f"[bold red]Connection failed:[/bold red] {res.get('error')}")
            continue
        elif choice == "12":
            s["gemini_model"] = Prompt.ask(
                "Gemini model",
                choices=["gemini-helium", "gemini-3.5-flash-lite", "gemini-4-hydrogen"],
                default=str(s.get("gemini_model", DEFAULT_GEMINI_MODEL)),
            )
        elif choice == "13":
            s["ai_target_lang"] = Prompt.ask(
                "Default AI subtitle target language",
                choices=["en", "fa", "en+fa", "none"],
                default=str(s.get("ai_target_lang", "en")),
            )
        elif choice == "14":
            s["asr_engine"] = Prompt.ask(
                "Local GPU STT engine",
                choices=["paraformer-zh", "sensevoice", "faster-whisper"],
                default=str(s.get("asr_engine", "paraformer-zh")),
            )
        elif choice == "15":
            s["gemini_daily_rpd_budget"] = IntPrompt.ask(
                "Estimated daily Free-Tier request budget (for usage display)",
                default=int(s.get("gemini_daily_rpd_budget", 250)),
            )
        save_config(config)
        console.print("[green]Settings saved.[/green]")


def _append_url_to_queue_file(path: Path, url: str) -> bool:
    """Append `url` to `queue.txt` if not already present."""
    clean = url.strip()
    if not clean:
        return False
    if path.exists():
        existing = _load_urls_from_file(path)
        existing_keys = {canonical_series_key(u) for u in existing}
        if canonical_series_key(clean) in existing_keys:
            return False
        with path.open("a", encoding="utf-8") as f:
            f.write(f"\n{clean}\n")
        return True
    path.write_text(
        "# Paste one drama URL per line below (lines starting with # are ignored)\n"
        f"{clean}\n",
        encoding="utf-8",
    )
    return True


def _guess_title_from_url(url: str) -> str:
    m = re.search(r"/(?:series|watch|drama|d|p)/(?:\d+/)?([^/?#]+)", url)
    if m:
        slug = re.sub(r"-\d{6,}$", "", m.group(1))
        return slug.replace("-", " ").replace("_", " ").strip().title()
    return ""


def _render_search_results(query: str, summary: SearchSummary) -> None:
    if summary.site_counts:
        breakdown = " · ".join(
            f"[bold magenta]{site}[/bold magenta] ([cyan]{cnt}[/cyan])"
            for site, cnt in summary.site_counts.items()
        )
        console.print(f"\n[dim]Searched {len(summary.site_counts)} site(s):[/dim] {breakdown}")

    if summary.warnings:
        for w in summary.warnings:
            console.print(f"[dim yellow]Search notice: {w}[/dim yellow]")
    if not summary.hits:
        console.print(f"\n[yellow]No matches found for '{query}' across supported sites.[/yellow]")
        return

    table = Table(title=f"Search Results for '{query}' ({len(summary.hits)} found)", border_style="cyan")
    table.add_column("#", style="cyan", justify="right")
    table.add_column("Site", style="bold magenta")
    table.add_column("Title", style="bold white")
    table.add_column("Episodes", style="green")
    table.add_column("Info", style="dim")

    for i, h in enumerate(summary.hits, start=1):
        extra_l = h.extra.lower()
        if "drm" in extra_l:
            info_txt = f"[bold red]{h.extra}[/bold red]"
        elif "lock" in extra_l:
            info_txt = f"[yellow]{h.extra[:24]}[/yellow]"
        else:
            info_txt = h.extra[:24]
        table.add_row(str(i), h.site, h.title[:52], h.episodes, info_txt)
    console.print()
    console.print(table)


async def _run_full_search_ui(
    query: str,
    config: dict[str, Any],
    *,
    exclude_sites: set[str] | None = None,
    visible_browser_override: bool | None = None,
) -> SearchSummary:
    exclude = exclude_sites or set()
    vis = (
        visible_browser_override
        if visible_browser_override is not None
        else bool(config.get("settings", {}).get("visible_browser", False))
    )

    with console.status(
        f"[bold cyan]Searching DramArchive, ChartDrama, DramaKizz & DramaFren for '{query}'...[/bold cyan]"
    ):
        summary = await search_http_sites(query, config, exclude_sites=exclude)

    if "dramatip" not in exclude:
        if vis:
            console.print(f"[bold cyan]Also searching DramaTip (browser) for '{query}'...[/bold cyan]")
            dt_hits, dt_warn = await search_dramatip_site(query, config, limit=10, visible_browser=True)
        else:
            with console.status(f"[bold cyan]Also searching DramaTip for '{query}'...[/bold cyan]"):
                dt_hits, dt_warn = await search_dramatip_site(query, config, limit=10, visible_browser=False)

        summary.site_counts["dramatip"] = len(dt_hits)
        summary.hits.extend(dt_hits)
        if dt_warn:
            summary.warnings.append(dt_warn)

    prio = get_site_priority(config)
    summary.site_counts = order_site_counts(summary.site_counts, config)
    summary.hits.sort(key=lambda h: _relevance_score(h, query, prio))
    return summary


def search_menu(
    config: dict[str, Any],
    initial_query: str | None = None,
    exclude_sites: set[str] | None = None,
) -> None:
    query = (initial_query or "").strip()
    if not query:
        query = Prompt.ask("\nEnter drama title to search across all 5 sites").strip()
    if not query:
        return

    summary = asyncio.run(_run_full_search_ui(query, config, exclude_sites=exclude_sites))

    _render_search_results(query, summary)
    hits = summary.hits
    if not hits:
        return

    console.print(
        "\nEnter a result [cyan]number[/cyan] to download/queue it, or press [bold]ENTER[/bold] to go back."
    )
    pick_raw = Prompt.ask("Select #", default="").strip()
    if not pick_raw or not pick_raw.isdigit():
        return
    idx = int(pick_raw)
    if not (1 <= idx <= len(hits)):
        console.print("[yellow]Invalid selection.[/yellow]")
        return

    chosen = hits[idx - 1]
    console.print(
        f"\n[bold]{chosen.title}[/bold] ([magenta]{chosen.site}[/magenta])\n[dim]{chosen.url}[/dim]\n"
        "  [cyan][1][/cyan] Download & Stitch now\n"
        f"  [cyan][2][/cyan] Add to [bold]{DEFAULT_QUEUE_FILE.name}[/bold]\n"
        "  [cyan][3][/cyan] Back\n"
    )
    action = Prompt.ask("Action", choices=["1", "2", "3"], default="1")
    if action == "1":
        try:
            asyncio.run(run_drama_pipeline(chosen.url, config, template_override=chosen.site, interactive=True))
        except KeyboardInterrupt:
            console.print("\n[yellow]Cancelled by user.[/yellow]")
        except Exception as exc:
            console.print(f"\n[bold red]Error:[/bold red] {exc}")
            play_error_tone(resolve_sound_style(config["settings"].get("completion_sound", "guitar")))
    elif action == "2":
        if _append_url_to_queue_file(DEFAULT_QUEUE_FILE, chosen.url):
            console.print(f"[green]Added to {DEFAULT_QUEUE_FILE.name}![/green]")
        else:
            console.print(f"[yellow]Already in {DEFAULT_QUEUE_FILE.name}.[/yellow]")


def api_usage_menu(config: dict[str, Any]) -> None:
    while True:
        _render_api_usage_summary(config, show_recent=True)
        console.print(
            "\n  [cyan][1][/cyan] Run 1-call Gemini connection test\n"
            "  [cyan][b][/cyan] Back\n"
        )
        pick = Prompt.ask("Action", choices=["1", "b"], default="b")
        if pick == "b":
            return
        model = str(config["settings"].get("gemini_model", DEFAULT_GEMINI_MODEL))
        with console.status(f"[cyan]Testing Gemini API ({model})...[/cyan]"):
            res = test_gemini_connection(model=model)
        if res.get("ok"):
            console.print(
                f"[green]Gemini API OK![/green] Model={res['model']} | Reply={res['reply']!r} | "
                f"Latency={res['latency_ms']}ms | Tokens={res['total_tokens']}"
            )
        else:
            console.print(f"[bold red]Gemini API test failed:[/bold red] {res.get('error')}")


def _prompt_ai_subtitle_options(config: dict[str, Any]) -> dict[str, Any]:
    s = config["settings"]
    src_lang = Prompt.ask(
        "Source audio language",
        choices=["zh", "ja", "ko", "en", "auto"],
        default=str(s.get("asr_source_lang", "zh")),
    )
    default_engine = "paraformer-zh" if src_lang == "zh" else ("sensevoice" if src_lang in ("ja", "ko") else "faster-whisper")
    engine = Prompt.ask(
        "Local GPU STT engine",
        choices=["paraformer-zh", "sensevoice", "faster-whisper"],
        default=default_engine,
    )
    console.print(
        "\n  [cyan][1][/cyan] English ([bold]en[/bold]) — keeps both source .srt + .en.srt\n"
        "  [cyan][2][/cyan] Persian / فارسی ([bold]fa[/bold]) — keeps both source .srt + .fa.srt\n"
        "  [cyan][3][/cyan] Both English & Persian ([bold]en+fa[/bold]) — keeps source + .en.srt + .fa.srt\n"
        "  [cyan][4][/cyan] Local STT only (no API translation — keeps source .srt only)\n"
    )
    tgt_map = {"1": "en", "2": "fa", "3": "en+fa", "4": "none"}
    cur_tgt = str(s.get("ai_target_lang", "en"))
    def_pick = {"en": "1", "fa": "2", "en+fa": "3", "none": "4"}.get(cur_tgt, "1")
    tgt_pick = Prompt.ask("Translation target", choices=["1", "2", "3", "4"], default=def_pick)
    target_lang = tgt_map[tgt_pick]
    model = str(s.get("gemini_model", DEFAULT_GEMINI_MODEL))

    if target_lang != "none" and not load_gemini_api_key():
        console.print("[yellow]No GEMINI_API_KEY found in .env.[/yellow]")
        entered = Prompt.ask("Paste your free Google AI Studio API key (or press ENTER for STT-only)").strip()
        if entered:
            save_gemini_api_key(entered)
            console.print("[green]Saved GEMINI_API_KEY to local .env.[/green]")
        else:
            target_lang = "none"

    return {
        "source_lang": src_lang,
        "asr_engine": engine,
        "target_lang": target_lang,
        "gemini_model": model,
    }


def _resume_ai_subtitles_local_folder(config: dict[str, Any]) -> None:
    out_root = get_output_dir(config)
    candidates: list[tuple[Path, list[Path]]] = []
    if out_root.exists():
        for d in sorted(out_root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            ep_dir = d / "episodes"
            if ep_dir.is_dir():
                eps = sorted(ep_dir.glob("ep_*.mp4"))
                if eps:
                    candidates.append((d, eps))

    if not candidates:
        console.print(f"[yellow]No saved episode folders found under {out_root}.[/yellow]")
        return

    table = Table(title="Saved Drama Episode Folders (Ready for AI Subtitles / Resume)", border_style="cyan")
    table.add_column("#", style="cyan", justify="right")
    table.add_column("Drama Folder", style="bold white")
    table.add_column("Episodes", style="green", justify="right")
    for i, (folder, eps) in enumerate(candidates[:20], start=1):
        table.add_row(str(i), folder.name, str(len(eps)))
    console.print()
    console.print(table)

    pick_raw = Prompt.ask("Select folder # (or press ENTER to cancel)", default="").strip()
    if not pick_raw.isdigit():
        return
    idx = int(pick_raw)
    if not (1 <= idx <= min(20, len(candidates))):
        return

    series_dir, eps = candidates[idx - 1]
    ep_dir = series_dir / "episodes"
    series_title = series_dir.name
    ai_cfg = _prompt_ai_subtitle_options(config)

    ep_items: list[tuple[int, Path, str]] = []
    for p in eps:
        m = re.search(r"ep_(\d+)", p.stem)
        ep_num = int(m.group(1)) if m else (len(ep_items) + 1)
        ep_items.append((ep_num, p, f"Episode {ep_num}"))
    ep_items.sort(key=lambda x: x[0])

    proc_log = ProcessLogger(series_dir)
    proc_log.log(f"LOCAL_AI_SUBS_START | series={series_title} | eps={len(ep_items)} | cfg={ai_cfg}")
    sound_style = resolve_sound_style(config["settings"].get("completion_sound", "guitar"))

    try:
        tracks = _run_ai_subtitles_stage(
            ep_items,
            ep_dir,
            series_dir,
            series_title,
            ai_cfg,
            config,
            proc_log,
        )
    except KeyboardInterrupt:
        console.print("\n[yellow]Paused by user. All progress & checkpoints were saved.[/yellow]")
        return
    except Exception as exc:
        proc_log.log(f"LOCAL_AI_SUBS_PAUSED | {exc}")
        console.print(
            Panel.fit(
                f"[bold red]AI Subtitle Generation Paused / Failed[/bold red]\n"
                f"Reason: [yellow]{exc}[/yellow]\n"
                f"Episodes & checkpoints are safely kept in [cyan]{series_dir}[/cyan].",
                border_style="red",
            )
        )
        _render_api_usage_summary(config, show_recent=False)
        play_error_tone(sound_style)
        return

    ep_indices = [x[0] for x in ep_items]
    ep_range_label = _format_episode_range(ep_indices)
    safe_title = sanitize_filename(series_title)
    final_template_path = series_dir / f"{safe_title} [{ep_range_label}] [{{quality}}].mp4"
    ordered_files = [(p, lbl) for _i, p, lbl in ep_items]

    stitch_progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold green]{task.description}[/bold green]"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
    )
    stage_tasks: dict[str, Any] = {}

    def _on_stitch(stage_id: str, label: str, done: int, total: int) -> None:
        if stage_id not in stage_tasks:
            stage_tasks[stage_id] = stitch_progress.add_task(label, total=max(1, total))
        stitch_progress.update(stage_tasks[stage_id], description=label, completed=done, total=max(1, total))

    with stitch_progress:
        report = stitch_episodes(
            ordered_files,
            final_template_path,
            series_title=series_title,
            add_chapters=bool(config["settings"].get("add_chapters", True)),
            use_gpu=bool(config["settings"].get("use_gpu_encoding", True)),
            progress_cb=_on_stitch,
            premerged_subtitles=tracks,
        )

    sidecar_names = ", ".join(p.name for p in report.subtitle_sidecars)
    console.print(
        Panel.fit(
            f"[bold green]Done! Stitched with soft subtitles.[/bold green]\n"
            f"Video: [bold]{report.output_path}[/bold]\n"
            f"Subtitles: [cyan]{sidecar_names}[/cyan]\n"
            f"[dim]Episodes & checkpoints kept in {ep_dir}[/dim]",
            title="AI Subtitled Drama Created",
            border_style="green",
        )
    )
    play_drama_done(sound_style)


def ai_subtitle_menu(config: dict[str, Any]) -> None:
    console.print(
        Panel.fit(
            "[bold magenta]Download, Generate AI Subtitles & Stitch (Single Drama Only)[/bold magenta]\n"
            "[white]1. Episode-by-episode local GPU Speech-to-Text (clean episode boundaries, $0)[/white]\n"
            "[white]2. Gemini API whole-series translation with glossary, retries & checkpoint resume[/white]\n"
            "[white]3. Lossless soft-subtitle mux (mov_text) + keeps source & translated .srt files[/white]",
            border_style="magenta",
        )
    )
    console.print(
        "  [cyan][1][/cyan] Download a drama URL + Generate AI Subtitles & Stitch\n"
        "  [cyan][2][/cyan] Resume / Generate AI Subtitles for an existing downloaded drama folder\n"
        "  [cyan][b][/cyan] Back\n"
    )
    mode = Prompt.ask("Choose mode", choices=["1", "2", "b"], default="1")
    if mode == "b":
        return
    if mode == "2":
        _resume_ai_subtitles_local_folder(config)
        return

    url = Prompt.ask("\nPaste the single drama URL").strip()
    if not url:
        return
    ai_cfg = _prompt_ai_subtitle_options(config)

    try:
        asyncio.run(
            run_drama_pipeline(
                url,
                config,
                interactive=True,
                delete_episodes_override=False,  # Always keep episodes for retry/inspection!
                ai_subtitles=ai_cfg,
            )
        )
    except KeyboardInterrupt:
        console.print("\n[yellow]Paused by user. Downloaded episodes & checkpoints are safely kept.[/yellow]")
    except DRMProtectedError as drm_exc:
        console.print(f"\n[bold red]DRM Protected:[/bold red] {drm_exc}")
        play_error_tone(resolve_sound_style(config["settings"].get("completion_sound", "guitar")))
    except Exception as exc:
        console.print(f"\n[bold red]Error:[/bold red] {exc}")
        play_error_tone(resolve_sound_style(config["settings"].get("completion_sound", "guitar")))


def interactive_loop() -> None:
    config = load_config()
    console.print(
        Panel.fit(
            f"[bold cyan]Drama Stitcher[/bold cyan] [dim]v{__version__}[/dim]\n"
            "[white]Paste URLs or search across DramArchive, DramaTip, ChartDrama, DramaKizz & DramaFren[/white]",
            border_style="cyan",
        )
    )

    while True:
        console.print(
            "\n  [cyan][1][/cyan] Download & Stitch a Drama\n"
            "  [cyan][2][/cyan] Batch Queue (multiple dramas one by one)\n"
            "  [cyan][3][/cyan] Download, Generate AI Subtitles & Stitch [dim](Single Drama — GPU STT + Gemini)[/dim]\n"
            "  [cyan][4][/cyan] Search Dramas Across All Sites\n"
            "  [cyan][5][/cyan] Manage Site Domains (mirrors / blocked URLs)\n"
            "  [cyan][6][/cyan] View Download History\n"
            "  [cyan][7][/cyan] View Gemini API Usage & Quota Log\n"
            "  [cyan][8][/cyan] Settings\n"
            "  [cyan][9][/cyan] Exit\n"
        )
        choice = Prompt.ask("Select option", choices=["1", "2", "3", "4", "5", "6", "7", "8", "9"], default="1")
        if choice == "9":
            console.print("[dim]Goodbye![/dim]")
            return
        elif choice == "2":
            batch_queue_menu(config)
        elif choice == "3":
            ai_subtitle_menu(config)
        elif choice == "4":
            search_menu(config)
        elif choice == "5":
            manage_sites_menu(config)
        elif choice == "6":
            history_menu()
        elif choice == "7":
            api_usage_menu(config)
        elif choice == "8":
            settings_menu(config)
        elif choice == "1":
            url = Prompt.ask("\nPaste the drama URL").strip()
            if not url:
                continue

            existing = find_in_history(url)
            if existing:
                console.print(
                    Panel.fit(
                        f"[bold yellow]Already in Download History![/bold yellow]\n"
                        f"Title: [bold]{existing.get('title')}[/bold]\n"
                        f"Range: [cyan]{existing.get('episode_range')}[/cyan]   "
                        f"Quality: [magenta]{existing.get('quality')}[/magenta]   "
                        f"Date: [dim]{existing.get('completed_at')}[/dim]\n"
                        f"File: {existing.get('output_path')}",
                        border_style="yellow",
                    )
                )
                if not Confirm.ask("Download again anyway?", default=False):
                    continue

            failed_title = ""
            failed_site, _ = resolve_template(url, config)
            try:
                res = asyncio.run(run_drama_pipeline(url, config, interactive=True))
                if res.status in ("failed", "incomplete"):
                    failed_title = res.title or _guess_title_from_url(url)
            except KeyboardInterrupt:
                console.print("\n[yellow]Cancelled by user.[/yellow]")
            except DRMProtectedError as drm_exc:
                console.print(f"\n[bold red]DRM Protected:[/bold red] {drm_exc}")
                play_error_tone(resolve_sound_style(config["settings"].get("completion_sound", "guitar")))
                failed_title = drm_exc.series_title or _guess_title_from_url(url)
            except Exception as exc:
                console.print(f"\n[bold red]Error:[/bold red] {exc}")
                play_error_tone(resolve_sound_style(config["settings"].get("completion_sound", "guitar")))
                failed_title = _guess_title_from_url(url)

            if failed_title and Confirm.ask(
                f"\nSearch other supported sites for [bold]{failed_title}[/bold]?",
                default=True,
            ):
                exclude = {failed_site} if failed_site else set()
                search_menu(config, initial_query=failed_title, exclude_sites=exclude)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="drama-stitcher",
        description="Crawl, download, and losslessly stitch micro-drama episodes into one MP4.",
    )
    parser.add_argument("url", nargs="?", help="Drama series URL to download & stitch")
    parser.add_argument("--search", help="Search drama title across all supported sites")
    parser.add_argument("--queue", type=Path, help="Path to text file with one drama URL per line")
    parser.add_argument("--template", choices=list(ADAPTERS.keys()), help="Force a specific site template")
    parser.add_argument("--episodes", help="Episode range (e.g. 'all', '1-5', '1,2,3')")
    parser.add_argument("--quality", help="Preferred quality (e.g. '1080', '720', '540')")
    parser.add_argument("--keep-episodes", action="store_true", help="Keep individual episode files after stitching")
    parser.add_argument("--delete-episodes", action="store_true", help="Delete individual episode files after stitching")
    parser.add_argument("--visible", action="store_true", help="Open a visible browser window instead of headless mode")
    parser.add_argument("--headless", action="store_true", help="Force headless browser mode")
    parser.add_argument("--no-sound", action="store_true", help="Disable completion sound for this run")
    parser.add_argument("--hibernate", action="store_true", help="Hibernate Windows automatically when finished")
    parser.add_argument("--ai-subs", action="store_true", help="Generate AI soft subtitles (single drama only: local GPU STT + Gemini)")
    parser.add_argument("--src-lang", help="Source audio language for --ai-subs (default: zh)")
    parser.add_argument("--target-lang", choices=["en", "fa", "en+fa", "none"], help="Translation target for --ai-subs")
    parser.add_argument("--asr-engine", choices=["paraformer-zh", "sensevoice", "faster-whisper"], help="Local GPU STT engine")
    parser.add_argument("--usage", action="store_true", help="Show Gemini API usage & free-tier quota summary")
    args = parser.parse_args()

    config = load_config()
    del_override = False if args.keep_episodes else (True if args.delete_episodes else None)
    vis_override = True if args.visible else (False if args.headless else None)

    if args.usage:
        _render_api_usage_summary(config, show_recent=True)
        return

    if args.search:
        summary = asyncio.run(
            _run_full_search_ui(args.search, config, visible_browser_override=vis_override)
        )
        _render_search_results(args.search, summary)
        for i, h in enumerate(summary.hits, start=1):
            console.print(f"  [dim][{i}][/dim] {h.url}")
        return

    if args.queue:
        if args.ai_subs:
            console.print("[bold red]--ai-subs is single-drama only and cannot be combined with --queue.[/bold red]")
            raise SystemExit(1)
        if not args.queue.exists():
            console.print(f"[red]Queue file not found:[/red] {args.queue}")
            raise SystemExit(1)
        urls = _load_urls_from_file(args.queue)
        if args.no_sound:
            config["settings"]["completion_sound"] = False
        asyncio.run(
            run_batch_queue(
                urls,
                config,
                quality_override=args.quality,
                delete_episodes_override=del_override,
                visible_browser_override=vis_override,
                interactive=False,
                queue_file=args.queue,
                hibernate_after=args.hibernate,
            )
        )
        return

    if not args.url:
        interactive_loop()
        return

    ai_sub_cfg: dict[str, Any] | None = None
    if args.ai_subs:
        s = config["settings"]
        ai_sub_cfg = {
            "source_lang": args.src_lang or s.get("asr_source_lang", "zh"),
            "asr_engine": args.asr_engine or s.get("asr_engine", "paraformer-zh"),
            "target_lang": args.target_lang or s.get("ai_target_lang", "en"),
            "gemini_model": s.get("gemini_model", DEFAULT_GEMINI_MODEL),
        }
        if del_override is None:
            del_override = False  # Keep episodes by default for retry/inspection

    asyncio.run(
        run_drama_pipeline(
            args.url,
            config,
            template_override=args.template,
            episode_spec=args.episodes or "all",
            quality_override=args.quality,
            delete_episodes_override=del_override,
            visible_browser_override=vis_override,
            interactive=False,
            play_sound=not args.no_sound,
            hibernate_after=args.hibernate,
            ai_subtitles=ai_sub_cfg,
        )
    )


if __name__ == "__main__":
    main()
