"""Adapter for WordPress moviestream-dramabox sites (e.g. v2.dramafren.org)."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from ..browser import BrowserSession
from .base import Episode, SeriesInfo, SiteAdapter


def _clean_series_title(raw: str) -> str:
    # Strip trailing site branding like " — DramaFren" or " | DramaFren"
    cleaned = re.split(r"\s+[—–|\-]\s+", raw.strip())[0]
    return cleaned.strip() or raw.strip()


def _extract_sources_dict(ep_obj: dict[str, Any]) -> dict[str, str]:
    sources: dict[str, str] = {}
    raw_sources = ep_obj.get("sources")
    if isinstance(raw_sources, dict):
        for k, v in raw_sources.items():
            if isinstance(v, str) and v.startswith("http"):
                sources[str(k)] = v
            elif isinstance(v, dict) and isinstance(v.get("url"), str):
                sources[str(k)] = v["url"]
    elif isinstance(raw_sources, list):
        for item in raw_sources:
            if isinstance(item, dict):
                q = str(item.get("quality") or item.get("label") or item.get("res") or "auto")
                u = item.get("url") or item.get("src") or item.get("file")
                if isinstance(u, str) and u.startswith("http"):
                    sources[q] = u
    # Also check direct top-level url/src fields
    for key in ("url", "src", "videoUrl", "video_url"):
        val = ep_obj.get(key)
        if isinstance(val, str) and val.startswith("http") and not sources:
            sources["auto"] = val
    return sources


class DramafrenAdapter(SiteAdapter):
    name = "dramafren"

    async def fetch_series(
        self, url: str, session: BrowserSession, preferred_quality: str = "1080"
    ) -> SeriesInfo:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        origin = f"{parsed.scheme}://{parsed.netloc}"

        page = await session.new_clean_page(allowed_host=host)
        captured_payload: dict[str, Any] = {}
        payload_event = asyncio.Event()

        async def _on_response(resp) -> None:
            if "admin-ajax.php" not in resp.url or resp.status != 200:
                return
            try:
                text = await resp.text()
                data = json.loads(text)
                if isinstance(data, dict) and data.get("success"):
                    inner = data.get("data")
                    if isinstance(inner, dict) and isinstance(inner.get("episodes"), list):
                        captured_payload["data"] = inner
                        payload_event.set()
            except Exception:
                pass

        page.on("response", _on_response)

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            await session.strip_overlays(page)
            await session.wait_for_human_if_needed(page, host)

            # Wait up to 12 seconds for the site's own admin-ajax.php call
            try:
                await asyncio.wait_for(payload_event.wait(), timeout=12.0)
            except asyncio.TimeoutError:
                pass

            # Extract series title
            title = ""
            for sel in ("h1", ".msdb-title", ".entry-title", "title"):
                try:
                    el = page.locator(sel).first
                    if await el.count() > 0:
                        txt = (await el.inner_text()).strip() if sel != "title" else (await page.title()).strip()
                        if txt:
                            title = _clean_series_title(txt)
                            break
                except Exception:
                    continue
            if not title:
                qs = parse_qs(parsed.query)
                title = f"Drama_{qs.get('msdb_book', ['unknown'])[0]}"

            episodes: list[Episode] = []
            qualities: set[str] = set()

            raw_episodes = captured_payload.get("data", {}).get("episodes", [])
            if raw_episodes:
                base_qs = parse_qs(parsed.query)
                for idx, ep_obj in enumerate(raw_episodes, start=1):
                    ep_id = str(ep_obj.get("id") or ep_obj.get("chapterId") or idx)
                    ep_name = str(ep_obj.get("name") or ep_obj.get("title") or f"Episode {idx}").strip()
                    sources = _extract_sources_dict(ep_obj)
                    qualities.update(sources.keys())

                    ep_qs = {k: v[0] for k, v in base_qs.items()}
                    ep_qs["msdb_episode"] = ep_id
                    ep_url = urlunparse(
                        (parsed.scheme, parsed.netloc, parsed.path, "", urlencode(ep_qs), "msdb-player")
                    )
                    ep = Episode(
                        index=idx,
                        title=ep_name,
                        page_url=ep_url,
                        sources=sources,
                        headers={"Referer": f"{origin}/", "Origin": origin},
                    )
                    ep.stream_url = ep.pick_source(preferred_quality)
                    episodes.append(ep)
            else:
                # DOM fallback: read a.msdb-episode links and resolve streams per page later
                links = await page.eval_on_selector_all(
                    "a.msdb-episode",
                    """els => els.map((a, i) => ({
                        index: i + 1,
                        href: a.href,
                        title: (a.textContent || '').trim() || ('Episode ' + (i + 1))
                    }))""",
                )
                for item in links:
                    episodes.append(
                        Episode(
                            index=int(item["index"]),
                            title=str(item["title"]),
                            page_url=str(item["href"]),
                            headers={"Referer": f"{origin}/", "Origin": origin},
                        )
                    )

            if not episodes:
                raise RuntimeError(
                    "Could not discover any episodes on this dramafren page. "
                    "The page may have changed layout or returned an empty list."
                )

            sorted_qualities = sorted(
                qualities,
                key=lambda q: int(re.sub(r"\D", "", q) or 0),
                reverse=True,
            )
            return SeriesInfo(
                title=title,
                source_url=url,
                template=self.name,
                episodes=episodes,
                available_qualities=sorted_qualities,
            )
        finally:
            await page.close()

    async def resolve_episode_stream(
        self, episode: Episode, session: BrowserSession, preferred_quality: str = "1080"
    ) -> tuple[str, dict[str, str]]:
        chosen = episode.pick_source(preferred_quality)
        if chosen:
            return chosen, episode.headers

        # Fallback: open episode page and read <video src>
        parsed = urlparse(episode.page_url)
        host = (parsed.hostname or "").lower()
        origin = f"{parsed.scheme}://{parsed.netloc}"
        page = await session.new_clean_page(allowed_host=host)
        try:
            await page.goto(episode.page_url, wait_until="domcontentloaded", timeout=30_000)
            await session.strip_overlays(page)
            await page.wait_for_selector("video[src]", timeout=15_000)
            src = await page.eval_on_selector("video", "v => v.currentSrc || v.src || ''")
            if not src or src.startswith("blob:"):
                raise RuntimeError(f"Could not find direct video src for {episode.title}")
            return src, {"Referer": f"{origin}/", "Origin": origin}
        finally:
            await page.close()
