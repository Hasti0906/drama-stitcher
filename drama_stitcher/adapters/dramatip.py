"""Adapter for Next.js /series/<slug> micro-drama sites (e.g. dramatip.net)."""

from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import urlparse

from ..browser import BrowserSession
from .base import Episode, SeriesInfo, SiteAdapter


def _normalize_series_url(url: str) -> str:
    """Strip trailing /episode-N if user pasted an episode URL instead of series root."""
    parsed = urlparse(url.strip())
    clean_path = re.sub(r"/episode-\d+/?$", "", parsed.path.rstrip("/"))
    return f"{parsed.scheme}://{parsed.netloc}{clean_path}"


class DramatipAdapter(SiteAdapter):
    name = "dramatip"

    async def fetch_series(
        self, url: str, session: BrowserSession, preferred_quality: str = "1080"
    ) -> SeriesInfo:
        series_url = _normalize_series_url(url)
        parsed = urlparse(series_url)
        host = (parsed.hostname or "").lower()
        origin = f"{parsed.scheme}://{parsed.netloc}"

        page = await session.new_clean_page(allowed_host=host)
        try:
            await page.goto(series_url, wait_until="domcontentloaded", timeout=45_000)
            await session.strip_overlays(page)
            await asyncio.sleep(1.5)

            page_title = (await page.title()).strip()
            if "just a moment" in page_title.lower() or page_title.lower() == host:
                raise RuntimeError(
                    f"{host} presented a Cloudflare / anti-bot verification page in headless mode. "
                    "Re-run with Visible Browser mode enabled (Settings -> Visible Browser, or --visible) "
                    "so you can complete any verification directly in the browser window."
                )

            # Extract JSON-LD TVSeries metadata
            ld_data = await page.eval_on_selector_all(
                'script[type="application/ld+json"]',
                "els => els.map(e => e.textContent || '')",
            )
            title = ""
            total_episodes = 0
            for raw in ld_data:
                try:
                    parsed_ld = json.loads(raw)
                    items = parsed_ld if isinstance(parsed_ld, list) else [parsed_ld]
                    for obj in items:
                        if isinstance(obj, dict) and obj.get("@type") in ("TVSeries", "CreativeWorkSeries"):
                            if obj.get("name"):
                                title = str(obj["name"]).strip()
                            if obj.get("numberOfEpisodes"):
                                total_episodes = int(obj["numberOfEpisodes"])
                except Exception:
                    continue

            if not title:
                try:
                    h1 = page.locator("h1").first
                    if await h1.count() > 0:
                        title = (await h1.inner_text()).strip()
                except Exception:
                    pass
            if not title:
                title = (await page.title()).split("|")[0].split("—")[0].strip() or "Drama"

            # Fallback episode count from DOM links
            if total_episodes <= 0:
                hrefs = await page.eval_on_selector_all(
                    'a[href*="/episode-"]',
                    "els => els.map(a => a.getAttribute('href') || '')",
                )
                ep_nums = []
                for h in hrefs:
                    m = re.search(r"/episode-(\d+)", h)
                    if m:
                        ep_nums.append(int(m.group(1)))
                total_episodes = max(ep_nums) if ep_nums else 1

            episodes = [
                Episode(
                    index=i,
                    title=f"Episode {i}",
                    page_url=f"{series_url}/episode-{i}",
                    headers={"Referer": f"{origin}/", "Origin": origin},
                )
                for i in range(1, total_episodes + 1)
            ]

            return SeriesInfo(
                title=title,
                source_url=series_url,
                template=self.name,
                episodes=episodes,
                available_qualities=["auto"],
            )
        finally:
            await page.close()

    async def resolve_episode_stream(
        self, episode: Episode, session: BrowserSession, preferred_quality: str = "1080"
    ) -> tuple[str, dict[str, str]]:
        if episode.stream_url:
            return episode.stream_url, episode.headers

        parsed = urlparse(episode.page_url)
        host = (parsed.hostname or "").lower()
        origin = f"{parsed.scheme}://{parsed.netloc}"
        page = await session.new_clean_page(allowed_host=host)

        found_urls: list[str] = []
        stream_event = asyncio.Event()

        def _check_url(u: str) -> None:
            lower = u.lower()
            if any(ext in lower for ext in (".m3u8", ".mp4", ".mpd")) and not any(
                skip in lower for skip in ("doubleclick", "googlesyndication", "ads")
            ):
                if u not in found_urls:
                    found_urls.append(u)
                    stream_event.set()

        page.on("request", lambda req: _check_url(req.url))

        async def _on_response(resp) -> None:
            ct = (resp.headers.get("content-type") or "").lower()
            if "mpegurl" in ct or "video/mp4" in ct or "dash+xml" in ct:
                _check_url(resp.url)
            elif "application/json" in ct and host in resp.url:
                try:
                    txt = await resp.text()
                    for m in re.findall(r'https?://[^\s"\'\\]+?\.(?:m3u8|mp4)(?:\?[^\s"\'\\]*)?', txt):
                        _check_url(m.replace("\\/", "/"))
                except Exception:
                    pass

        page.on("response", _on_response)

        try:
            await page.goto(episode.page_url, wait_until="domcontentloaded", timeout=45_000)
            await session.strip_overlays(page)

            # Give hydration a moment to request the manifest automatically
            try:
                await asyncio.wait_for(stream_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

            # Check HTML/RSC payload for embedded m3u8/mp4 URLs if not yet triggered
            if not found_urls:
                html = await page.content()
                for m in re.findall(r'https?://[^\s"\'\\<>]+?\.(?:m3u8|mp4)(?:\?[^\s"\'\\<>]*)?', html):
                    _check_url(m.replace("\\/", "/"))

            # If still waiting, try triggering the <video> play cleanly via JS (never clicking ad overlays)
            if not found_urls:
                try:
                    await page.evaluate(
                        """() => {
                            const v = document.querySelector('video');
                            if (v) { v.muted = true; v.play().catch(() => {}); }
                        }"""
                    )
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(stream_event.wait(), timeout=10.0)
                except asyncio.TimeoutError:
                    pass

            if not found_urls:
                # Check if <video> has a direct non-blob src
                try:
                    src = await page.eval_on_selector("video", "v => v.currentSrc || v.src || ''")
                    if src and src.startswith("http"):
                        found_urls.append(src)
                except Exception:
                    pass

            if not found_urls:
                raise RuntimeError(
                    f"Could not capture video stream (.m3u8/.mp4) for {episode.title} ({episode.page_url})."
                )

            # Prefer master/m3u8 or mp4
            m3u8s = [u for u in found_urls if ".m3u8" in u.lower()]
            chosen = m3u8s[0] if m3u8s else found_urls[0]
            headers = {"Referer": f"{origin}/", "Origin": origin}
            episode.stream_url = chosen
            episode.headers = headers
            return chosen, headers
        finally:
            await page.close()
