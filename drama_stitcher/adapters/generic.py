"""Generic fallback adapter for unknown drama sites (sniffs episode links + .m3u8/.mp4)."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urlparse

from ..browser import BrowserSession
from .base import Episode, SeriesInfo, SiteAdapter


class GenericAdapter(SiteAdapter):
    name = "generic"

    async def fetch_series(
        self, url: str, session: BrowserSession, preferred_quality: str = "1080"
    ) -> SeriesInfo:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        origin = f"{parsed.scheme}://{parsed.netloc}"
        page = await session.new_clean_page(allowed_host=host)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            await session.strip_overlays(page)
            await asyncio.sleep(2.0)
            await session.wait_for_human_if_needed(page, host)

            title = (await page.title()).split("|")[0].split("—")[0].strip() or "Drama"
            links = await page.eval_on_selector_all(
                "a[href]",
                """els => els.map(a => ({
                    href: a.href,
                    text: (a.textContent || '').trim()
                }))""",
            )
            seen: set[str] = set()
            episodes: list[Episode] = []
            for item in links:
                href = str(item["href"])
                txt = str(item["text"])
                if host not in href or href in seen:
                    continue
                if re.search(r"(episode|ep[-_/= ]?\d+|chapter)", href + " " + txt, re.I):
                    seen.add(href)
                    episodes.append(
                        Episode(
                            index=len(episodes) + 1,
                            title=txt or f"Episode {len(episodes) + 1}",
                            page_url=href,
                            headers={"Referer": f"{origin}/", "Origin": origin},
                        )
                    )
            if not episodes:
                episodes.append(
                    Episode(
                        index=1,
                        title="Episode 1",
                        page_url=url,
                        headers={"Referer": f"{origin}/", "Origin": origin},
                    )
                )
            return SeriesInfo(
                title=title,
                source_url=url,
                template=self.name,
                episodes=episodes,
                available_qualities=["auto"],
            )
        finally:
            await page.close()

    async def resolve_episode_stream(
        self, episode: Episode, session: BrowserSession, preferred_quality: str = "1080"
    ) -> tuple[str, dict[str, str]]:
        parsed = urlparse(episode.page_url)
        host = (parsed.hostname or "").lower()
        origin = f"{parsed.scheme}://{parsed.netloc}"
        page = await session.new_clean_page(allowed_host=host)
        found: list[str] = []
        ev = asyncio.Event()

        def _check(u: str) -> None:
            if any(ext in u.lower() for ext in (".m3u8", ".mp4", ".mpd")) and u not in found:
                found.append(u)
                ev.set()

        page.on("request", lambda r: _check(r.url))
        try:
            await page.goto(episode.page_url, wait_until="domcontentloaded", timeout=45_000)
            await session.strip_overlays(page)
            try:
                await asyncio.wait_for(ev.wait(), timeout=12.0)
            except asyncio.TimeoutError:
                pass
            if not found:
                src = await page.eval_on_selector("video", "v => v.currentSrc || v.src || ''")
                if src and src.startswith("http"):
                    found.append(src)
            if not found:
                raise RuntimeError(f"No stream URL detected on {episode.page_url}")
            return found[0], {"Referer": f"{origin}/", "Origin": origin}
        finally:
            await page.close()
