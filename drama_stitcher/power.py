"""Live [H] hotkey watcher and safe cancellable Windows Hibernate helper."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.panel import Panel

from .config import PROJECT_ROOT

HIBERNATE_FLAG_FILE: Path = PROJECT_ROOT / "HIBERNATE_WHEN_DONE"

# Global active watcher reference so interactive prompts (like Cloudflare wait) can pause/resume it
_ACTIVE_WATCHER: Optional["HibernateWatcher"] = None


def pause_active_watcher() -> None:
    if _ACTIVE_WATCHER is not None:
        _ACTIVE_WATCHER.pause()


def resume_active_watcher() -> None:
    if _ACTIVE_WATCHER is not None:
        _ACTIVE_WATCHER.resume()


def is_hibernate_supported() -> tuple[bool, str]:
    """Check via `powercfg /a` whether Windows Hibernate is currently enabled."""
    if sys.platform != "win32":
        return False, "Hibernate hotkey is only supported on Windows."
    try:
        out = subprocess.check_output(["powercfg", "/a"], text=True, stderr=subprocess.STDOUT, timeout=8)
        # powercfg /a lists available states first, then "The following sleep states are not available..."
        lower = out.lower()
        split_idx = lower.find("not available")
        avail_section = lower[:split_idx] if split_idx != -1 else lower
        if "hibernate" in avail_section:
            return True, "Hibernate is enabled on this PC."
        return False, "Hibernate is currently disabled in Windows (run 'powercfg /h on' as Administrator to enable)."
    except Exception as exc:
        return True, f"Could not verify powercfg ({exc}); will attempt 'shutdown /h'."


def _drain_console_keys() -> None:
    if sys.platform != "win32":
        return
    try:
        import msvcrt

        while msvcrt.kbhit():
            msvcrt.getwch()
    except Exception:
        pass


class HibernateWatcher:
    """Context manager that listens for the [H] key in the background during downloads/batches.

    Pressing [H] at any time toggles Hibernate-when-done ON or OFF without interrupting downloads.
    """

    def __init__(self, console: Console, initial_armed: bool = False, enabled: bool = True) -> None:
        self.console = console
        self.armed = initial_armed
        self.enabled = enabled and sys.platform == "win32" and sys.stdin.isatty()
        self._stop_event = threading.Event()
        self._paused_event = threading.Event()  # set => paused
        self._thread: Optional[threading.Thread] = None
        self._prev_watcher: Optional["HibernateWatcher"] = None

    def pause(self) -> None:
        self._paused_event.set()

    def resume(self) -> None:
        _drain_console_keys()
        self._paused_event.clear()

    def _run_loop(self) -> None:
        try:
            import msvcrt
        except Exception:
            return

        while not self._stop_event.is_set():
            if self._paused_event.is_set():
                time.sleep(0.1)
                continue
            try:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    # Special keys (arrows/F-keys) emit '\x00' or '\xe0' followed by a second code
                    if ch in ("\x00", "\xe0"):
                        if msvcrt.kbhit():
                            msvcrt.getwch()
                        continue
                    if ch.lower() == "h":
                        self.armed = not self.armed
                        if self.armed:
                            ok, msg = is_hibernate_supported()
                            warn = f"\n[red]Warning: {msg}[/red]" if not ok else ""
                            self.console.print(
                                f"\n[bold yellow][HIBERNATE ARMED][/bold yellow] "
                                f"PC will hibernate when finished (press [bold]H[/bold] again to cancel).{warn}"
                            )
                        else:
                            self.console.print(
                                "\n[bold green][HIBERNATE CANCELLED][/bold green] "
                                "PC will stay awake (press [bold]H[/bold] anytime to re-arm)."
                            )
            except Exception:
                pass
            time.sleep(0.1)

    def __enter__(self) -> "HibernateWatcher":
        global _ACTIVE_WATCHER
        self._prev_watcher = _ACTIVE_WATCHER
        _ACTIVE_WATCHER = self
        if self.enabled:
            _drain_console_keys()
            self._thread = threading.Thread(target=self._run_loop, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        global _ACTIVE_WATCHER
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.5)
        _ACTIVE_WATCHER = self._prev_watcher

    def should_hibernate(self) -> bool:
        """Check both the live [H] toggle and the optional HIBERNATE_WHEN_DONE flag file."""
        if HIBERNATE_FLAG_FILE.exists():
            try:
                HIBERNATE_FLAG_FILE.unlink(missing_ok=True)
            except Exception:
                pass
            return True
        return self.armed


def run_hibernate_countdown(
    console: Console,
    seconds: int = 60,
    dry_run: bool = False,
) -> bool:
    """Show a live cancellable countdown and hibernate Windows via `shutdown /h`.

    Returns True if hibernate was triggered, False if cancelled by the user.
    """
    ok, msg = is_hibernate_supported()
    if not ok and not dry_run:
        console.print(f"[bold red]Cannot hibernate:[/bold red] {msg}")
        return False

    console.print(
        Panel.fit(
            f"[bold yellow]Hibernate Scheduled[/bold yellow]\n"
            f"Your PC will hibernate in [bold cyan]{seconds} seconds[/bold cyan].\n"
            f"Press [bold green]ANY KEY[/bold green] (or Ctrl+C) to cancel!",
            border_style="yellow",
        )
    )
    _drain_console_keys()

    try:
        import msvcrt
    except Exception:
        msvcrt = None  # type: ignore[assignment]

    try:
        for remaining in range(seconds, 0, -1):
            console.print(
                f"  Hibernating in [bold yellow]{remaining:2d}s[/bold yellow]... (press any key to cancel)   ",
                end="\r",
            )
            step_end = time.monotonic() + 1.0
            while time.monotonic() < step_end:
                if msvcrt is not None and sys.stdin.isatty() and msvcrt.kbhit():
                    msvcrt.getwch()
                    console.print("\n[bold green]Hibernate cancelled — PC will stay awake.[/bold green]")
                    return False
                time.sleep(0.08)
    except KeyboardInterrupt:
        console.print("\n[bold green]Hibernate cancelled — PC will stay awake.[/bold green]")
        return False

    console.print("\n[bold yellow]Hibernating PC now...[/bold yellow]")
    if dry_run:
        return True

    res = subprocess.run(["shutdown", "/h"], capture_output=True, text=True)
    if res.returncode != 0:
        console.print(f"[bold red]Hibernate command failed:[/bold red] {res.stderr or res.stdout}")
        return False
    return True
