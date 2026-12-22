"""Gentle Windows completion sound alerts (zero external dependencies)."""

from __future__ import annotations


def _play_tones(tones: list[tuple[int, int]]) -> None:
    try:
        import winsound

        for freq, dur_ms in tones:
            winsound.Beep(freq, dur_ms)
    except Exception:
        # Silently ignore on systems without audio / non-Windows
        pass


def play_drama_done(enabled: bool = True) -> None:
    """Pleasant rising chime when a single drama finishes stitching."""
    if not enabled:
        return
    _play_tones([(523, 100), (659, 100), (784, 170)])


def play_batch_done(enabled: bool = True) -> None:
    """Celebratory 4-note chime when a full batch queue finishes."""
    if not enabled:
        return
    _play_tones([(523, 95), (659, 95), (784, 95), (1047, 240)])


def play_error_tone(enabled: bool = True) -> None:
    """Short soft low tone when a run stops with errors."""
    if not enabled:
        return
    _play_tones([(330, 130), (262, 180)])
