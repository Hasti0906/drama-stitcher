"""Per-drama and global process logging + SHA-256 file integrity helpers."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path

from .config import PROJECT_ROOT

GLOBAL_LOG_DIR = PROJECT_ROOT / "logs"
GLOBAL_LOG_PATH = GLOBAL_LOG_DIR / "drama_stitcher.log"


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Return full SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class ProcessLogger:
    """Writes structured timestamped logs to both `output/<Drama>/process.log` and `logs/drama_stitcher.log`."""

    def __init__(self, series_dir: Path | None = None) -> None:
        GLOBAL_LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.series_log_path: Path | None = (series_dir / "process.log") if series_dir else None
        if self.series_log_path:
            self.series_log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, message: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {message}\n"
        try:
            with GLOBAL_LOG_PATH.open("a", encoding="utf-8") as gf:
                gf.write(line)
        except Exception:
            pass
        if self.series_log_path:
            try:
                with self.series_log_path.open("a", encoding="utf-8") as sf:
                    sf.write(line)
            except Exception:
                pass
