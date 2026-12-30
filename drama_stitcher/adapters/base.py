"""Base dataclasses and abstract interface for drama site adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional

from ..browser import BrowserSession


@dataclass
class Episode:
    index: int
    title: str
    page_url: str
    stream_url: Optional[str] = None
    stream_type: str = "auto"  # "auto", "mp4", or "hls"
    sources: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    subtitle_url: Optional[str] = None
    subtitle_lang: str = "en"
    subtitle_text: Optional[str] = None

    def pick_source(self, preferred_quality: str = "1080") -> Optional[str]:
        if self.sources:
            pref = preferred_quality.lower().replace("p", "").strip()
            order = [pref, "1080", "720", "540", "auto"]
            seen: set[str] = set()
            for q in order:
                if q in seen:
                    continue
                seen.add(q)
                for key, val in self.sources.items():
                    if key.lower().replace("p", "") == q and val:
                        return val
            for val in self.sources.values():
                if val:
                    return val
        return self.stream_url


@dataclass
class SeriesInfo:
    title: str
    source_url: str
    template: str
    episodes: list[Episode]
    available_qualities: list[str] = field(default_factory=list)


class SiteAdapter(ABC):
    name: str = "base"
    requires_browser: bool = True

    @abstractmethod
    async def fetch_series(
        self, url: str, session: Optional[BrowserSession], preferred_quality: str = "1080"
    ) -> SeriesInfo:
        """Discover series title and full ordered episode list."""

    @abstractmethod
    async def resolve_episode_stream(
        self, episode: Episode, session: Optional[BrowserSession], preferred_quality: str = "1080"
    ) -> tuple[str, dict[str, str]]:
        """Return (stream_url, http_headers) for a single episode."""
