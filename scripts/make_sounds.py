"""Generate warm, soft Acoustic Guitar and Felt Piano completion chimes (.wav, 44.1kHz 16-bit)."""

from __future__ import annotations

import math
import random
import struct
import wave
from pathlib import Path

SAMPLE_RATE = 44100
SOUNDS_DIR = Path(__file__).resolve().parent.parent / "assets" / "sounds"


def _write_wav(path: Path, samples: list[float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Soft-normalize peak to comfortable volume (0.42 max amplitude — never harsh or loud)
    peak = max((abs(s) for s in samples), default=1.0) or 1.0
    scale = min(0.42 / peak, 1.0)
    pcm = bytearray()
    for s in samples:
        val = max(-1.0, min(1.0, s * scale))
        pcm.extend(struct.pack("<h", int(val * 32767)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(pcm))


def _piano_note(freq: float, dur_sec: float, amp: float = 0.7) -> list[float]:
    """Synthesize a warm, mellow felt-piano / Rhodes tone."""
    n = int(SAMPLE_RATE * dur_sec)
    out = [0.0] * n
    attack = int(SAMPLE_RATE * 0.012)  # 12ms soft felt-hammer attack
    two_pi_f = 2.0 * math.pi * freq
    for i in range(n):
        t = i / SAMPLE_RATE
        env_a = 0.5 * (1.0 - math.cos(math.pi * i / attack)) if i < attack else 1.0
        # Warm harmonics that decay faster than fundamental (classic warm piano timbre)
        val = (
            1.00 * math.sin(two_pi_f * t) * math.exp(-2.6 * t)
            + 0.34 * math.sin(2.0 * two_pi_f * t) * math.exp(-4.5 * t)
            + 0.11 * math.sin(3.0 * two_pi_f * t) * math.exp(-7.5 * t)
            + 0.03 * math.sin(4.0 * two_pi_f * t) * math.exp(-11.0 * t)
        )
        # Smooth tail fade-out over final 60ms to prevent any click
        tail = n - i
        fade = tail / (SAMPLE_RATE * 0.06) if tail < SAMPLE_RATE * 0.06 else 1.0
        out[i] = val * env_a * fade * amp
    return out


def _guitar_note(freq: float, dur_sec: float, amp: float = 0.75, seed: int = 42) -> list[float]:
    """Synthesize a warm plucked nylon-string acoustic guitar tone (Karplus-Strong)."""
    rng = random.Random(seed)
    n = int(SAMPLE_RATE * dur_sec)
    period = max(2, int(round(SAMPLE_RATE / freq)))

    # Warm initial pluck excitation: low-pass smoothed burst (nylon string character)
    raw = [rng.uniform(-1.0, 1.0) for _ in range(period)]
    buf = [0.0] * period
    # Apply 3 passes of 3-tap smoothing so pluck sounds warm & woody, never metallic
    for _ in range(3):
        for k in range(period):
            buf[k] = 0.25 * raw[(k - 1) % period] + 0.5 * raw[k] + 0.25 * raw[(k + 1) % period]
        raw = list(buf)

    out = [0.0] * n
    decay = 0.9968
    attack = int(SAMPLE_RATE * 0.006)
    prev = 0.0
    for i in range(n):
        idx = i % period
        curr = buf[idx]
        nxt = buf[(idx + 1) % period]
        # Low-pass string damping
        filtered = decay * 0.5 * (curr + nxt)
        buf[idx] = filtered
        # Gentle body-resonance one-pole warmth filter
        body = 0.65 * curr + 0.35 * prev
        prev = body
        env_a = (i / attack) if i < attack else 1.0
        tail = n - i
        fade = tail / (SAMPLE_RATE * 0.08) if tail < SAMPLE_RATE * 0.08 else 1.0
        out[i] = body * env_a * fade * amp
    return out


def _mix_arpeggio(
    notes: list[tuple[float, float, float]],  # (freq_hz, start_sec, dur_sec)
    synth_fn,
) -> list[float]:
    total_sec = max(start + dur for _, start, dur in notes) + 0.05
    mix = [0.0] * int(SAMPLE_RATE * total_sec)
    for idx, (freq, start_sec, dur_sec) in enumerate(notes):
        tone = (
            synth_fn(freq, dur_sec, seed=100 + idx)
            if synth_fn is _guitar_note
            else synth_fn(freq, dur_sec)
        )
        offset = int(SAMPLE_RATE * start_sec)
        for i, s in enumerate(tone):
            pos = offset + i
            if pos < len(mix):
                mix[pos] += s
    return mix


def generate_all_sounds() -> None:
    # Gentle warm Cmaj9 / G-major inspired voicings (pleasant, calm, never shrill)
    # Note frequencies: C4=261.63, D4=293.66, E4=329.63, G4=392.00, A4=440.00, B4=493.88, C5=523.25, E5=659.25
    drama_notes = [
        (261.63, 0.00, 1.05),  # C4
        (329.63, 0.11, 1.00),  # E4
        (392.00, 0.22, 1.05),  # G4
        (493.88, 0.34, 1.15),  # B4 (warm Cmaj7 resolution)
    ]
    batch_notes = [
        (261.63, 0.00, 1.35),  # C4
        (329.63, 0.10, 1.30),  # E4
        (392.00, 0.20, 1.25),  # G4
        (493.88, 0.31, 1.25),  # B4
        (523.25, 0.44, 1.45),  # C5
    ]
    error_notes = [
        (246.94, 0.00, 0.55),  # B3
        (196.00, 0.18, 0.70),  # G3 (gentle soft downward interval)
    ]

    for style, fn in (("guitar", _guitar_note), ("piano", _piano_note)):
        _write_wav(SOUNDS_DIR / f"{style}_drama_done.wav", _mix_arpeggio(drama_notes, fn))
        _write_wav(SOUNDS_DIR / f"{style}_batch_done.wav", _mix_arpeggio(batch_notes, fn))
        _write_wav(SOUNDS_DIR / f"{style}_error.wav", _mix_arpeggio(error_notes, fn))

    print(f"Generated 6 warm guitar & piano WAV chimes in: {SOUNDS_DIR}")


if __name__ == "__main__":
    generate_all_sounds()
