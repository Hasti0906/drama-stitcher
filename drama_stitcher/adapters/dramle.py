"""Adapter for Dramle (dramle.com) — 82+ micro-drama sources (including PineDrama, DramaWave, etc.)."""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import re
from typing import Optional
from urllib.parse import parse_qs, urlparse

import httpx
from playwright.async_api import Page

from ..browser import DEFAULT_USER_AGENT, BrowserSession
from ..downloader import DRMProtectedError
from .base import Episode, SeriesInfo, SiteAdapter


def _normalize_series_url(url: str) -> str:
    """Strip trailing /episode-N if user pasted an episode URL instead of the series root."""
    parsed = urlparse(url.strip())
    clean_path = re.sub(r"/episode-\d+/?$", "", parsed.path.rstrip("/"))
    return f"{parsed.scheme}://{parsed.netloc}{clean_path}"


def _extract_slug(series_url: str) -> str:
    m = re.search(r"/series/([^/?#]+)", urlparse(series_url).path, re.I)
    if m:
        return m.group(1).strip("/")
    raise ValueError(f"Could not parse Dramle series slug from URL: {series_url}")


def _extract_title_from_html(html_text: str, slug: str) -> str:
    # 1. JSON-LD (@graph or top-level TVSeries)
    for block in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html_text, re.S):
        try:
            data = json.loads(block)
            candidates: list[dict] = []
            if isinstance(data, dict):
                if isinstance(data.get("@graph"), list):
                    candidates.extend(x for x in data["@graph"] if isinstance(x, dict))
                else:
                    candidates.append(data)
            elif isinstance(data, list):
                candidates.extend(x for x in data if isinstance(x, dict))
            for obj in candidates:
                if obj.get("@type") in ("TVSeries", "CreativeWorkSeries"):
                    name = str(obj.get("name") or "").strip()
                    if name:
                        return html_lib.unescape(name)
        except Exception:
            continue

    # 2. <h1>
    m_h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html_text, re.S)
    if m_h1:
        txt = re.sub(r"<[^>]+>", "", m_h1.group(1)).strip()
        if txt:
            return html_lib.unescape(txt)

    return slug.replace("-", " ").title()


def _stream_identity(url: str) -> str:
    p = urlparse(url.strip())
    return f"{(p.hostname or '').lower()}{p.path}"


class DramleAdapter(SiteAdapter):
    name = "dramle"
    requires_browser = True

    def __init__(self) -> None:
        self._page_lock = asyncio.Lock()
        self._shared_page: Optional[Page] = None
        self._series_id: Optional[str] = None
        self._used_streams: dict[str, int] = {}

    async def _get_page(self, session: BrowserSession, host: str) -> Page:
        if self._shared_page is None or self._shared_page.is_closed():
            self._shared_page = await session.new_clean_page(allowed_host=host)
        return self._shared_page

    async def _reset_page_playback(self, page: Page) -> None:
        """Stop any playing <video> / MSE stream and unload to about:blank between episodes."""
        try:
            await page.evaluate(
                """() => {
                    document.querySelectorAll('video').forEach(v => {
                        try { v.pause(); v.removeAttribute('src'); v.load(); v.remove(); } catch {}
                    });
                }"""
            )
        except Exception:
            pass
        try:
            await page.goto("about:blank", wait_until="load", timeout=10_000)
        except Exception:
            pass

    def forget_episode_stream(self, episode_index: int) -> None:
        """Remove a previously recorded stream identity if an episode is being re-fetched."""
        to_del = [k for k, ep_i in self._used_streams.items() if ep_i == episode_index]
        for k in to_del:
            del self._used_streams[k]

    async def fetch_series(
        self, url: str, session: Optional[BrowserSession], preferred_quality: str = "1080"
    ) -> SeriesInfo:
        series_url = _normalize_series_url(url)
        parsed = urlparse(series_url)
        host = (parsed.hostname or "").lower()
        origin = f"{parsed.scheme}://{parsed.netloc}"
        slug = _extract_slug(series_url)

        self._used_streams.clear()
        self._series_id = None

        # Fast SSR HTTP fetch first (dramle.com serves full episode list in SSR HTML)
        html_text = ""
        try:
            headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": f"{origin}/"}
            async with httpx.AsyncClient(follow_redirects=True, timeout=20.0, headers=headers) as client:
                resp = await client.get(series_url)
                if resp.status_code == 200 and f"/series/{slug}" in resp.text:
                    html_text = resp.text
        except Exception:
            pass

        # Fallback to browser page if HTTP was blocked or empty
        if not html_text and session is not None:
            async with self._page_lock:
                page = await self._get_page(session, host)
                await page.goto(series_url, wait_until="load", timeout=45_000)
                await session.strip_overlays(page)
                await session.wait_for_human_if_needed(page, host)
                html_text = await page.content()
                await self._reset_page_playback(page)

        if not html_text:
            raise RuntimeError(f"Could not load series page for {series_url}")

        title = _extract_title_from_html(html_text, slug)

        # Upfront StoreEl DRM safeguard (in case dramle ever adds StoreEl)
        if re.search(r'href="/source/storeel"', html_text, re.I):
            raise DRMProtectedError(
                f"'{title}' is sourced from StoreEl on {host} (Aliyun Private Encryption DRM) "
                "and cannot be downloaded from this site.",
                series_title=title,
            )

        # Upfront Telegram/VIP lock detection: Dramle frequently locks Ep 11+ behind t.me/DramleBot
        # (`data-noads="lock"` / `_wlock`), leaving only Ep 1-10 playable on the web.
        ep_tags = re.findall(r'<a[^>]*data-episode="true"[^>]*>', html_text, re.I)
        locked_nums: list[int] = []
        unlocked_nums: list[int] = []
        for tag in ep_tags:
            num_m = re.search(r'aria-label="Episode\s+(\d+)"', tag, re.I)
            if not num_m:
                num_m = re.search(r'/episode-(\d+)"', tag, re.I)
            if not num_m:
                num_m = re.search(r's\d+e(\d+)_wlock', tag, re.I)
            if not num_m:
                continue
            ep_num = int(num_m.group(1))
            if 'data-noads="lock"' in tag.lower() or "_wlock" in tag.lower() or "t.me/dramlebot" in tag.lower():
                locked_nums.append(ep_num)
            else:
                unlocked_nums.append(ep_num)

        if locked_nums:
            locked_sorted = sorted(set(locked_nums))
            total_found = len(set(locked_nums) | set(unlocked_nums))
            lock_range = (
                f"Ep {locked_sorted[0]}-{locked_sorted[-1]}"
                if len(locked_sorted) > 1
                else f"Ep {locked_sorted[0]}"
            )
            raise DRMProtectedError(
                f"'{title}' on {host} has {len(locked_sorted)} of {total_found} episodes locked "
                f"({lock_range} require Telegram Premium). Try DramArchive, DramaTip, ChartDrama, or DramaFren!",
                series_title=title,
            )

        m_sid = re.search(r"premium-play_s(\d+)e\d+", html_text)
        if m_sid:
            self._series_id = m_sid.group(1)

        ep_nums = sorted(
            set(unlocked_nums)
            | {
                int(n)
                for n in re.findall(
                    rf'/series/{re.escape(slug)}/episode-(\d+)',
                    html_text,
                    re.I,
                )
            }
        )
        if not ep_nums:
            # Generic fallback for any episode-N links on the page
            ep_nums = sorted({int(n) for n in re.findall(r'/episode-(\d+)"', html_text)})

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

    async def resolve_episode_stream(
        self, episode: Episode, session: Optional[BrowserSession], preferred_quality: str = "1080"
    ) -> tuple[str, dict[str, str]]:
        assert session is not None
        if episode.stream_url:
            return episode.stream_url, episode.headers

        parsed = urlparse(episode.page_url)
        host = (parsed.hostname or "").lower()
        origin = f"{parsed.scheme}://{parsed.netloc}"
        expected_suffix = f"/episode-{episode.index}"

        async with self._page_lock:
            page = await self._get_page(session, host)
            await self._reset_page_playback(page)

            captured_url: str = ""
            stream_event = asyncio.Event()
            nav_ready = False

            def _is_used_by_other(u: str) -> bool:
                owner = self._used_streams.get(_stream_identity(u))
                return owner is not None and owner != episode.index

            async def _on_response(resp) -> None:
                nonlocal captured_url
                if not nav_ready or captured_url:
                    return
                if "/api/play" not in resp.url:
                    return
                # CRITICAL: Verify query parameter `e` matches THIS exact episode index!
                # Dramle prefetches Episode N+1 in the background — checking `e=` guarantees
                # zero +1 prefetch shifting!
                qs = parse_qs(urlparse(resp.url).query)
                e_vals = qs.get("e") or []
                if e_vals and e_vals[0] != str(episode.index):
                    return
                if self._series_id:
                    s_vals = qs.get("s") or []
                    if s_vals and s_vals[0] != self._series_id:
                        return
                if resp.status != 200:
                    return
                try:
                    data = await resp.json()
                except Exception:
                    return
                sources = data.get("sources") or []
                for src in sources:
                    s_url = str(src or "").strip()
                    if s_url.startswith(("http://", "https://")) and not _is_used_by_other(s_url):
                        captured_url = s_url
                        stream_event.set()
                        return

            page.on("response", _on_response)
            try:
                nav_ready = True
                resp = await page.goto(episode.page_url, wait_until="load", timeout=45_000)
                if resp and resp.status in (429, 503):
                    await asyncio.sleep(8)
                    await page.goto(episode.page_url, wait_until="load", timeout=45_000)

                await session.strip_overlays(page)
                await session.wait_for_human_if_needed(page, host)

                cur_url = page.url.rstrip("/")
                if "/episode-" in cur_url and not cur_url.endswith(expected_suffix):
                    raise RuntimeError(
                        f"Page navigated to {cur_url} instead of expected {expected_suffix}."
                    )

                # Click Dramle's dedicated play button (`button[data-play="true"]`) to fire /api/play
                for attempt in range(3):
                    if captured_url:
                        break
                    if attempt > 0:
                        await asyncio.sleep(1.0)
                    try:
                        play_btn = page.locator('button[data-play="true"]').first
                        if await play_btn.count() > 0:
                            await play_btn.click(timeout=4000)
                        else:
                            await page.evaluate(
                                """() => {
                                    const b = document.querySelector('button[data-play="true"], button[aria-label^="Play" i]');
                                    if (b) { b.click(); return; }
                                    const v = document.querySelector('video');
                                    if (v) { v.muted = true; v.play().catch(() => {}); }
                                }"""
                            )
                    except Exception:
                        try:
                            await page.evaluate(
                                """() => {
                                    const b = document.querySelector('button[data-play="true"], button[aria-label^="Play" i]');
                                    if (b) b.click();
                                }"""
                            )
                        except Exception:
                            pass

                    try:
                        await asyncio.wait_for(stream_event.wait(), timeout=5.0)
                        break
                    except asyncio.TimeoutError:
                        pass

                # Fallback: check direct <video src="https://..."> if /api/play already hydrated
                if not captured_url:
                    try:
                        vsrc = await page.eval_on_selector("video", "v => v.currentSrc || v.src || ''")
                        if vsrc and vsrc.startswith("http") and not _is_used_by_other(vsrc):
                            captured_url = vsrc
                    except Exception:
                        pass

                if not captured_url:
                    raise RuntimeError(
                        f"Could not capture stream URL from /api/play for {episode.title} ({episode.page_url})"
                    )

                chosen_headers = {
                    "Referer": f"{origin}/",
                    "Origin": origin,
                }
                self._used_streams[_stream_identity(captured_url)] = episode.index
                episode.stream_url = captured_url
                episode.stream_type = "hls" if ".m3u8" in captured_url.lower() else "mp4"
                episode.headers = chosen_headers
                return captured_url, chosen_headers
            finally:
                try:
                    page.remove_listener("response", _on_response)
                except Exception:
                    pass
                await self._reset_page_playback(page)
