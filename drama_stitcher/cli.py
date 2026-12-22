"""Interactive & flag-driven CLI for Drama Stitcher."""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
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
from .downloader import download_episode, is_valid_video
from .stitcher import stitch_episodes

console = Console()


def _format_duration(seconds: float) -> str:
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m {s:02d}s" if h else f"{m}m {s:02d}s"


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
            if domain and Confirm.ask(f"Save [bold]{domain}[/bold] to '{tpl}' in sites.json for future runs?", default=True):
                add_domain_to_template(config, tpl, domain)
                console.print(f"[green]Saved[/green] {domain} -> {tpl}")
            return tpl

    console.print(f"\n[yellow]Unknown domain:[/yellow] [bold]{domain or url}[/bold]")
    choices = list(ADAPTERS.keys())
    for idx, name in enumerate(choices, start=1):
        desc = config.get("templates", {}).get(name, {}).get("description", "Generic fallback sniffer")
        console.print(f"  [cyan][{idx}][/cyan] [bold]{name}[/bold] — {desc}")
    pick = IntPrompt.ask("Choose a site template", choices=[str(i) for i in range(1, len(choices) + 1)], default=1)
    chosen = choices[pick - 1]
    if domain and chosen in config.get("templates", {}):
        if Confirm.ask(f"Save [bold]{domain}[/bold] under '{chosen}' for future runs?", default=True):
            add_domain_to_template(config, chosen, domain)
            console.print(f"[green]Saved[/green] {domain} -> {chosen}")
    return chosen


async def run_drama_pipeline(
    url: str,
    config: dict[str, Any],
    template_override: str | None = None,
    episode_spec: str | None = None,
    quality_override: str | None = None,
    delete_episodes_override: bool | None = None,
    visible_browser_override: bool | None = None,
    interactive: bool = True,
) -> Path | None:
    settings = config["settings"]
    preferred_quality = quality_override or settings.get("preferred_quality", "1080")
    delete_after = (
        delete_episodes_override
        if delete_episodes_override is not None
        else bool(settings.get("delete_episodes_after_stitch", True))
    )
    add_chapters = bool(settings.get("add_chapters", True))
    concurrency = max(1, int(settings.get("max_concurrent_downloads", 3)))
    visible_browser = (
        visible_browser_override
        if visible_browser_override is not None
        else bool(settings.get("visible_browser", False))
    )

    if template_override:
        template_name = template_override
    elif interactive:
        template_name = _choose_template_interactive(url, config)
    else:
        tpl, _ = resolve_template(url, config)
        template_name = tpl or "generic"

    adapter = get_adapter(template_name)

    async with BrowserSession(headless=not visible_browser) as session:
        if visible_browser:
            console.print(f"[bold cyan]Opening visible browser with '{template_name}' adapter...[/bold cyan]")
            series = await adapter.fetch_series(url, session, preferred_quality=preferred_quality)
        else:
            with console.status(f"[bold cyan]Crawling series info using '{template_name}' adapter...[/bold cyan]"):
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
        if interactive and len(series.available_qualities) > 1 and not quality_override:
            default_q = preferred_quality if preferred_quality in series.available_qualities else series.available_qualities[0]
            preferred_quality = Prompt.ask(
                "Select quality",
                choices=series.available_qualities,
                default=default_q,
            )

        if episode_spec:
            selected_indices = _parse_episode_range(episode_spec, len(series.episodes))
        elif interactive:
            ep_input = Prompt.ask(
                f"Episodes to download [dim](all, or e.g. 1-10)[/dim]",
                default="all",
            )
            selected_indices = _parse_episode_range(ep_input, len(series.episodes))
        else:
            selected_indices = list(range(1, len(series.episodes) + 1))

        selected_episodes = [ep for ep in series.episodes if ep.index in selected_indices]
        if not selected_episodes:
            console.print("[red]No episodes selected.[/red]")
            return None

        out_root = get_output_dir(config)
        safe_title = sanitize_filename(series.title)
        series_dir = out_root / safe_title
        ep_dir = series_dir / "episodes"
        ep_dir.mkdir(parents=True, exist_ok=True)

        # Download episodes (resolve stream right before downloading to avoid token expiry)
        downloaded_files: dict[int, tuple[Path, str]] = {}
        failed: dict[int, tuple[Episode, str]] = {}

        async def _download_batch(episodes_to_get: list[Episode], max_workers: int, label: str) -> bool:
            sem = asyncio.Semaphore(max_workers)
            batch_ok = 0
            batch_fail = 0
            consecutive_fails = 0
            aborted_early = False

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
                nonlocal batch_ok, batch_fail, consecutive_fails, aborted_early
                if aborted_early:
                    return
                dest = ep_dir / f"ep_{ep.index:03d}.mp4"
                async with sem:
                    if aborted_early:
                        return
                    try:
                        if is_valid_video(dest):
                            downloaded_files[ep.index] = (dest, ep.title)
                            failed.pop(ep.index, None)
                            batch_ok += 1
                            consecutive_fails = 0
                            return

                        # Clear any stale failed stream URL before retrying
                        if ep.index in failed and not ep.sources:
                            ep.stream_url = None

                        stream_url, headers = await adapter.resolve_episode_stream(
                            ep, session, preferred_quality=preferred_quality
                        )
                        await download_episode(stream_url, dest, headers=headers)
                        downloaded_files[ep.index] = (dest, ep.title)
                        failed.pop(ep.index, None)
                        batch_ok += 1
                        consecutive_fails = 0
                    except Exception as exc:
                        err_msg = str(exc)
                        failed[ep.index] = (ep, err_msg)
                        batch_fail += 1
                        consecutive_fails += 1
                        progress.console.print(f"[red]x Ep {ep.index} failed:[/red] {err_msg[:220]}")
                        if batch_ok == 0 and consecutive_fails >= 5 and len(episodes_to_get) > 5:
                            aborted_early = True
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
                for ep in episodes_to_get:
                    if ep.index not in downloaded_files and ep.index not in failed:
                        failed[ep.index] = (ep, "Skipped after 5 consecutive failures")
            return aborted_early

        stopped_early = await _download_batch(
            selected_episodes,
            max_workers=concurrency,
            label=f"Downloading {len(selected_episodes)} episodes...",
        )

        # Automatic sequential retry pass for any failed episodes (skip if batch stopped early with 0 successes)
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

            if not interactive:
                console.print(
                    "[red]Aborting stitch because episodes are missing.[/red] "
                    "Re-run the same command to resume only the missing episodes."
                )
                return None

            console.print(
                "\n  [cyan][1][/cyan] Retry missing episodes now\n"
                "  [cyan][2][/cyan] Abort without stitching (keep downloaded episodes to resume later)\n"
                "  [cyan][3][/cyan] Stitch partial video anyway (will be marked INCOMPLETE)\n"
            )
            action = Prompt.ask("What would you like to do?", choices=["1", "2", "3"], default="1")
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
                return None
            else:
                allow_partial = True
                break

    ordered_files = [downloaded_files[ep.index] for ep in selected_episodes if ep.index in downloaded_files]
    if not ordered_files:
        console.print("[red]No episodes were downloaded successfully. Aborting stitch.[/red]")
        return None

    is_incomplete = bool(failed) and allow_partial
    final_name = f"{safe_title}.mp4"
    if len(selected_episodes) < len(series.episodes):
        final_name = f"{safe_title} (Ep {selected_indices[0]}-{selected_indices[-1]}).mp4"
    if is_incomplete:
        final_name = final_name.replace(".mp4", f" (INCOMPLETE - missing {len(failed)} eps).mp4")
    final_path = series_dir / final_name

    with console.status(f"[bold green]Stitching {len(ordered_files)} episodes with FFmpeg...[/bold green]"):
        out_path, mode, total_dur = stitch_episodes(
            ordered_files,
            final_path,
            series_title=series.title,
            add_chapters=add_chapters,
        )

    size_mb = out_path.stat().st_size / (1024 * 1024)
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
    console.print(
        Panel.fit(
            f"{header_line}\n"
            f"File: [bold]{out_path}[/bold]\n"
            f"Size: [cyan]{size_mb:.1f} MB[/cyan]   "
            f"Duration: [cyan]{_format_duration(total_dur)}[/cyan]\n"
            f"Mode: [magenta]{mode}[/magenta]   "
            f"Chapters: [cyan]{'Yes' if add_chapters else 'No'}[/cyan]",
            title=panel_title,
            border_style=panel_border,
        )
    )

    if delete_after and not failed:
        shutil.rmtree(ep_dir, ignore_errors=True)
        console.print("[dim]Cleaned up temporary episode files.[/dim]")
    elif delete_after and failed:
        console.print("[yellow]Kept temporary episode files because some episodes failed (re-run to resume).[/yellow]")

    if interactive and Confirm.ask("Open output folder in File Explorer?", default=True):
        try:
            os.startfile(str(series_dir))  # type: ignore[attr-defined]
        except Exception:
            pass

    return out_path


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
        console.print()
        console.print(table)
        choice = Prompt.ask("Choose setting to edit (or 'b' to go back)", choices=["1", "2", "3", "4", "5", "6", "b"], default="b")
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
            s["max_concurrent_downloads"] = IntPrompt.ask("Max concurrent downloads (1-6)", default=int(s.get("max_concurrent_downloads", 3)))
        elif choice == "6":
            s["visible_browser"] = not bool(s.get("visible_browser", False))
        save_config(config)
        console.print("[green]Settings saved.[/green]")


def interactive_loop() -> None:
    config = load_config()
    console.print(
        Panel.fit(
            f"[bold cyan]Drama Stitcher[/bold cyan] [dim]v{__version__}[/dim]\n"
            "[white]Paste a micro-drama URL → Download all episodes → Stitch into one full movie[/white]",
            border_style="cyan",
        )
    )

    while True:
        console.print(
            "\n  [cyan][1][/cyan] Download & Stitch a Drama\n"
            "  [cyan][2][/cyan] Manage Site Domains (mirrors / blocked URLs)\n"
            "  [cyan][3][/cyan] Settings\n"
            "  [cyan][4][/cyan] Exit\n"
        )
        choice = Prompt.ask("Select option", choices=["1", "2", "3", "4"], default="1")
        if choice == "4":
            console.print("[dim]Goodbye![/dim]")
            return
        elif choice == "2":
            manage_sites_menu(config)
        elif choice == "3":
            settings_menu(config)
        elif choice == "1":
            url = Prompt.ask("\nPaste the drama URL").strip()
            if not url:
                continue
            try:
                asyncio.run(run_drama_pipeline(url, config, interactive=True))
            except KeyboardInterrupt:
                console.print("\n[yellow]Cancelled by user.[/yellow]")
            except Exception as exc:
                console.print(f"\n[bold red]Error:[/bold red] {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="drama-stitcher",
        description="Crawl, download, and losslessly stitch micro-drama episodes into one MP4.",
    )
    parser.add_argument("url", nargs="?", help="Drama series URL to download & stitch")
    parser.add_argument("--template", choices=list(ADAPTERS.keys()), help="Force a specific site template")
    parser.add_argument("--episodes", help="Episode range (e.g. 'all', '1-5', '1,2,3')")
    parser.add_argument("--quality", help="Preferred quality (e.g. '1080', '720', '540')")
    parser.add_argument("--keep-episodes", action="store_true", help="Keep individual episode files after stitching")
    parser.add_argument("--delete-episodes", action="store_true", help="Delete individual episode files after stitching")
    parser.add_argument("--visible", action="store_true", help="Open a visible browser window instead of headless mode")
    args = parser.parse_args()

    if not args.url:
        interactive_loop()
        return

    config = load_config()
    del_override = False if args.keep_episodes else (True if args.delete_episodes else None)
    asyncio.run(
        run_drama_pipeline(
            args.url,
            config,
            template_override=args.template,
            episode_spec=args.episodes or "all",
            quality_override=args.quality,
            delete_episodes_override=del_override,
            visible_browser_override=True if args.visible else None,
            interactive=False,
        )
    )


if __name__ == "__main__":
    main()
