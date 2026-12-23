"""Warm acoustic guitar & felt piano completion chimes using Windows PlaySound (.wav)."""

from __future__ import annotations

from pathlib import Path

from .config import PROJECT_ROOT

SOUNDS_DIR: Path = PROJECT_ROOT / "assets" / "sounds"
VALID_SOUND_STYLES = ("guitar", "piano", "off")


def _play_wav(filename: str) -> None:
    wav_path = SOUNDS_DIR / filename
    if not wav_path.exists():
        return
    try:
        import winsound

        winsound.PlaySound(str(wav_path), winsound.SND_FILENAME)
    except Exception:
        pass


def resolve_sound_style(config_or_flag: bool | str) -> str:
    """Support both legacy boolean `completion_sound` and new style strings ('guitar', 'piano', 'off')."""
    if isinstance(config_or_flag, bool):
        return "guitar" if config_or_flag else "off"
    s = str(config_or_flag or "guitar").strip().lower()
    if s in ("false", "0", "no", "none", "off"):
        return "off"
    if s in ("piano", "guitar"):
        return s
    return "guitar"


def play_drama_done(style: bool | str = "guitar") -> None:
    chosen = resolve_sound_style(style)
    if chosen == "off":
        return
    _play_wav(f"{chosen}_drama_done.wav")


def play_batch_done(style: bool | str = "guitar") -> None:
    chosen = resolve_sound_style(style)
    if chosen == "off":
        return
    _play_wav(f"{chosen}_batch_done.wav")


def play_error_tone(style: bool | str = "guitar") -> None:
    chosen = resolve_sound_style(style)
    if chosen == "off":
        return
    _play_wav(f"{chosen}_error.wav")
