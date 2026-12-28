"""Persistent download history & mirror-aware duplicate detection."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import PROJECT_ROOT

HISTORY_PATH: Path = PROJECT_ROOT / "history.json"


def canonical_series_key(url: str) -> str:
    """Produce a domain-independent series key so duplicates are caught even across mirror URLs."""
    raw = url.strip()
    parsed = urlparse(raw)
    qs = parse_qs(parsed.query)

    # dramafren / moviestream-dramabox: keyed by msdb_book (+ lang)
    if "msdb_book" in qs and qs["msdb_book"]:
        book = qs["msdb_book"][0].strip()
        lang = qs.get("msdb_lang", ["en"])[0].strip().lower()
        return f"msdb_book:{book}:{lang}"

    # chartdrama: /d/<id>/<slug> or /p/<id>/<slug>?ep=N
    m_cd = re.search(r"/(?:d|p)/([^/?#]+/[^/?#]+)", parsed.path, re.IGNORECASE)
    if m_cd:
        return f"chartdrama:{m_cd.group(1).strip().lower()}"

    # dramakizz: /drama/<slug>?provider=<prov> or /watch/<slug>?provider=<prov>&episode=N
    if "provider" in qs and qs["provider"]:
        m_dk = re.search(r"/(?:drama|watch)/([^/?#]+)", parsed.path, re.IGNORECASE)
        if m_dk:
            prov = qs["provider"][0].strip().lower()
            return f"dramakizz:{prov}:{m_dk.group(1).strip().lower()}"

    # dramarchive: /watch/<slug>/<ep>
    m_da = re.search(r"/watch/([^/?#]+)", parsed.path, re.IGNORECASE)
    if m_da:
        return f"series:{m_da.group(1).strip().lower()}"

    # dramatip / dramarchive / Next.js /series/<slug>(/episode-N)
    m = re.search(r"/series/([^/?#]+)", parsed.path, re.IGNORECASE)
    if m:
        return f"series:{m.group(1).strip().lower()}"

    # Generic fallback: normalized host + path + query
    clean_path = re.sub(r"/episode-\d+/?$", "", parsed.path.rstrip("/"))
    return f"url:{(parsed.hostname or '').lower()}{clean_path}?{parsed.query}".rstrip("?")


def load_history() -> list[dict[str, Any]]:
    if not HISTORY_PATH.exists():
        return []
    try:
        with HISTORY_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_history(entries: list[dict[str, Any]]) -> None:
    with HISTORY_PATH.open("w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2, ensure_ascii=False)
        f.write("\n")


def find_in_history(url: str) -> dict[str, Any] | None:
    """Return the most recent history entry matching `url` (domain-independent), or None."""
    key = canonical_series_key(url)
    entries = load_history()
    for entry in reversed(entries):
        if entry.get("canonical_key") == key or entry.get("url", "").strip() == url.strip():
            return entry
    return None


def record_download(
    *,
    url: str,
    title: str,
    template: str,
    episode_range: str,
    episode_count: int,
    total_episodes: int,
    final_quality: str,
    source_quality_summary: str,
    output_path: Path,
    duration_sec: float,
    size_mb: float,
    complete: bool,
) -> dict[str, Any]:
    entries = load_history()
    record = {
        "canonical_key": canonical_series_key(url),
        "url": url.strip(),
        "title": title,
        "template": template,
        "episode_range": episode_range,
        "episode_count": episode_count,
        "total_episodes": total_episodes,
        "quality": final_quality,
        "source_quality": source_quality_summary,
        "output_path": str(output_path),
        "duration_sec": round(duration_sec, 1),
        "size_mb": round(size_mb, 1),
        "complete": complete,
        "completed_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    entries.append(record)
    save_history(entries)
    return record
