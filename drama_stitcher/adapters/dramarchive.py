"""Adapter for DramArchive (dramarchive.com) — pure HTTP/JSON API, zero browser needed."""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Optional
from urllib.parse import urlparse

import httpx

from ..browser import DEFAULT_USER_AGENT, BrowserSession
from ..subtitles import pick_preferred_subtitle
from .base import Episode, SeriesInfo, SiteAdapter


def _extract_dramarchive_slug(url: str) -> str:
    """Extract <slug> from /series/<slug> or /watch/<slug>/<ep>."""
    parsed = urlparse(url.strip())
    m = re.search(r"/(?:series|watch)/([^/?#]+)", parsed.path)
    if m:
        return m.group(1).strip("/")
    raise ValueError(
        f"Could not parse DramArchive slug from URL: {url} "
        "(expected /series/<slug> or /watch/<slug>/<ep>)"
    )


def _extract_episode_uuids(html_text: str) -> dict[int, str]:
    """Extract {episode_number: uuid} map from Next.js SSR/RSC flight data."""
    cleaned = html_text.replace('\\"', '"')
    ep_map: dict[int, str] = {}

    for uid, num_str in re.findall(r'"id":"([0-9a-f-]{36})","number":(\d+)', cleaned):
        num = int(num_str)
        if num > 0 and num not in ep_map:
            ep_map[num] = uid

    if not ep_map:
        for num_str, uid in re.findall(r'"number":(\d+),"id":"([0-9a-f-]{36})"', cleaned):
            num = int(num_str)
            if num > 0 and num not in ep_map:
                ep_map[num] = uid

    return ep_map


def _extract_title_from_html(html_text: str, slug: str) -> str:
    # 1. Try JSON-LD TVSeries name
    for block in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html_text, re.S):
        try:
            data = json.loads(block)
            items = data if isinstance(data, list) else [data]
            for obj in items:
                if isinstance(obj, dict) and obj.get("@type") in ("TVSeries", "CreativeWorkSeries"):
                    name = str(obj.get("name") or "").strip()
                    if name:
                        return html_lib.unescape(name)
        except Exception:
            continue

    # 2. Try <h1> or <title>
    m_h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html_text, re.S)
    if m_h1:
        txt = re.sub(r"<[^>]+>", "", m_h1.group(1)).strip()
        txt = re.sub(r"^Watch\s+", "", txt, flags=re.I)
        txt = re.sub(r"\s+Episode\s+\d+.*$", "", txt, flags=re.I)
        if txt:
            return html_lib.unescape(txt)

    return slug.replace("-", " ").title()


class DramarchiveAdapter(SiteAdapter):
    name = "dramarchive"
    requires_browser = False

    def __init__(self) -> None:
        self._ep_uuids: dict[int, str] = {}
        self._origin: str = "https://dramarchive.com"

    async def fetch_series(
        self, url: str, session: Optional[BrowserSession], preferred_quality: str = "1080"
    ) -> SeriesInfo:
        parsed = urlparse(url.strip())
        origin = f"{parsed.scheme}://{parsed.netloc}"
        self._origin = origin
        slug = _extract_dramarchive_slug(url)

        headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": f"{origin}/"}
        async with httpx.AsyncClient(follow_redirects=True, timeout=25.0, headers=headers) as client:
            # /watch/<slug>/1 always embeds the full episode UUID list in RSC payload
            watch_resp = await client.get(f"{origin}/watch/{slug}/1")
            watch_resp.raise_for_status()
            watch_html = watch_resp.text

            ep_map = _extract_episode_uuids(watch_html)

            # Also fetch /series/<slug> for cleanest JSON-LD title (and fallback UUIDs if needed)
            series_resp = await client.get(f"{origin}/series/{slug}")
            series_html = series_resp.text if series_resp.status_code == 200 else watch_html
            if not ep_map:
                ep_map = _extract_episode_uuids(series_html)

        title = _extract_title_from_html(series_html, slug)
        if not ep_map:
            raise RuntimeError(
                f"Could not find episode UUIDs for '{title}' on {origin}. "
                "The drama may have no episodes yet or the page structure changed."
            )

        self._ep_uuids = ep_map
        episodes: list[Episode] = []
        for num in sorted(ep_map):
            episodes.append(
                Episode(
                    index=num,
                    title=f"Episode {num}",
                    page_url=f"{origin}/watch/{slug}/{num}",
                    headers={"Referer": f"{origin}/watch/{slug}/{num}", "Origin": origin},
                )
            )

        return SeriesInfo(
            title=title,
            source_url=f"{origin}/series/{slug}",
            template=self.name,
            episodes=episodes,
            available_qualities=["auto"],
        )

    async def resolve_episode_stream(
        self, episode: Episode, session: Optional[BrowserSession], preferred_quality: str = "1080"
    ) -> tuple[str, dict[str, str]]:
        uid = self._ep_uuids.get(episode.index)
        if not uid:
            raise RuntimeError(f"Missing episode UUID for {episode.title}")

        origin = self._origin
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": episode.page_url,
            "Origin": origin,
        }

        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0, headers=headers) as client:
            resp = await client.get(f"{origin}/api/play/{uid}")
            resp.raise_for_status()
            data = resp.json()

        access = data.get("access") or {}
        if access.get("status") and str(access.get("status")).upper() != "OPEN":
            raise RuntimeError(f"{episode.title} is not open/free (status={access.get('status')}).")

        sources = data.get("sources") or []
        if not sources:
            raise RuntimeError(f"No video sources returned by /api/play/{uid} for {episode.title}.")

        # Prefer ORIGINAL variant if present, otherwise first available
        chosen = next(
            (s for s in sources if str(s.get("variant") or "").upper() == "ORIGINAL" and s.get("url")),
            sources[0],
        )
        raw_url = str(chosen.get("url") or "").strip()
        if not raw_url:
            raise RuntimeError(f"Empty stream URL for {episode.title}.")

        full_url = raw_url if raw_url.startswith("http") else f"{origin}{raw_url}"
        src_type = str(chosen.get("type") or "").upper()
        episode.stream_type = "hls" if src_type == "HLS" or ".m3u8" in full_url.lower() else "mp4"
        episode.stream_url = full_url
        episode.headers = {"Referer": episode.page_url, "Origin": origin}

        # Capture soft subtitle track if the API provides one (e.g. /api/subtitle/<uuid>?lang=en)
        picked_sub = pick_preferred_subtitle(data.get("subtitles") or [])
        if picked_sub:
            raw_sub, sub_lang = picked_sub
            episode.subtitle_url = raw_sub if raw_sub.startswith("http") else f"{origin}{raw_sub}"
            episode.subtitle_lang = sub_lang

        return full_url, episode.headers
