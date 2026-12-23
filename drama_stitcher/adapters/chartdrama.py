"""Adapter for ChartDrama / FindDrama (chartdrama.com) — pure JSON API, zero browser needed."""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import quote, urlparse

import httpx

from ..browser import DEFAULT_USER_AGENT, BrowserSession
from .base import Episode, SeriesInfo, SiteAdapter


def _extract_chartdrama_slug(url: str) -> str:
    """Extract '<id>/<slug>' from /d/<id>/<slug> or /p/<id>/<slug>?ep=N."""
    parsed = urlparse(url.strip())
    m = re.search(r"/(?:d|p)/([^/?#]+/[^/?#]+)", parsed.path)
    if m:
        return m.group(1).strip("/")
    raise ValueError(
        f"Could not parse ChartDrama series path from URL: {url} "
        "(expected /d/<id>/<slug> or /p/<id>/<slug>)"
    )


class ChartdramaAdapter(SiteAdapter):
    name = "chartdrama"
    requires_browser = False

    async def fetch_series(
        self, url: str, session: Optional[BrowserSession], preferred_quality: str = "1080"
    ) -> SeriesInfo:
        parsed = urlparse(url.strip())
        origin = f"{parsed.scheme}://{parsed.netloc}"
        slug_path = _extract_chartdrama_slug(url)
        encoded_slug = quote(slug_path, safe="")

        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": f"{origin}/",
            "Origin": origin,
        }

        async with httpx.AsyncClient(follow_redirects=True, timeout=25.0, headers=headers) as client:
            watch_resp = await client.get(f"{origin}/api/watch/{encoded_slug}")
            watch_resp.raise_for_status()
            watch_data = watch_resp.json()

            title = str(watch_data.get("title") or slug_path.split("/")[-1].replace("-", " ").title()).strip()
            drama_id = str(watch_data.get("dramaId") or watch_data.get("dramaID") or "").strip()
            if not drama_id:
                raise RuntimeError(f"ChartDrama watch API did not return a dramaId for {url}")

            eps_resp = await client.get(f"{origin}/api/drama/{drama_id}/episodes")
            eps_resp.raise_for_status()
            eps_data = eps_resp.json()

        raw_items = eps_data.get("items") or []
        if not raw_items:
            raise RuntimeError(f"No episodes returned by ChartDrama for '{title}' (dramaId={drama_id}).")

        episodes: list[Episode] = []
        for idx, item in enumerate(
            sorted(raw_items, key=lambda x: int(x.get("ep") or 0)), start=1
        ):
            ep_num = int(item.get("ep") or idx)
            stream_url = str(item.get("url") or "").strip()
            if not stream_url:
                continue
            stype = "hls" if ".m3u8" in stream_url.lower() else "mp4"
            episodes.append(
                Episode(
                    index=ep_num,
                    title=f"Episode {ep_num}",
                    page_url=f"{origin}/p/{slug_path}?ep={ep_num}",
                    stream_url=stream_url,
                    stream_type=stype,
                    headers={"Referer": f"{origin}/", "Origin": origin},
                )
            )

        if not episodes:
            raise RuntimeError(f"All episode entries were empty for '{title}' on ChartDrama.")

        return SeriesInfo(
            title=title,
            source_url=f"{origin}/d/{slug_path}",
            template=self.name,
            episodes=episodes,
            available_qualities=["auto"],
        )

    async def resolve_episode_stream(
        self, episode: Episode, session: Optional[BrowserSession], preferred_quality: str = "1080"
    ) -> tuple[str, dict[str, str]]:
        if not episode.stream_url:
            raise RuntimeError(f"Missing stream URL for {episode.title}")
        return episode.stream_url, episode.headers
