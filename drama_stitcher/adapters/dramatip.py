"""Adapter for Next.js /series/<slug> micro-drama sites (e.g. dramatip.net)."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Optional
from urllib.parse import parse_qs, urlparse

from playwright.async_api import Page

from ..browser import BrowserSession
from ..downloader import DRMProtectedError
from .base import Episode, SeriesInfo, SiteAdapter

_STREAM_RE = re.compile(
    r'https?://[^\s"\'<>\\]+?\.(?:m3u8|mp4|mpd)(?:\?[^\s"\'<>\\]*)?',
    re.IGNORECASE,
)


def _normalize_series_url(url: str) -> str:
    """Strip trailing /episode-N if user pasted an episode URL instead of series root."""
    parsed = urlparse(url.strip())
    clean_path = re.sub(r"/episode-\d+/?$", "", parsed.path.rstrip("/"))
    return f"{parsed.scheme}://{parsed.netloc}{clean_path}"


def _unescape_rsc(text: str) -> str:
    """Unescape Next.js RSC/JSON string escapes so signed query params stay intact."""
    return (
        text.replace("\\\\/", "/")
        .replace("\\/", "/")
        .replace("\\\\u0026", "&")
        .replace("\\u0026", "&")
        .replace("&amp;", "&")
    )


def _is_expired_signed_url(url: str) -> bool:
    """Detect expired Tencent VOD / cdreader hex `t=` or Unix `expires=` timestamps."""
    try:
        qs = parse_qs(urlparse(url).query)
        now = time.time()
        if "t" in qs and qs["t"]:
            raw_t = qs["t"][0].strip()
            if re.fullmatch(r"[0-9a-fA-F]{8}", raw_t):
                if int(raw_t, 16) < now + 15:
                    return True
        for key in ("expires", "Expires", "exp"):
            if key in qs and qs[key] and qs[key][0].isdigit():
                if int(qs[key][0]) < now + 15:
                    return True
    except Exception:
        pass
    return False


def _extract_stream_urls_from_text(text: str) -> list[str]:
    cleaned = _unescape_rsc(text)
    found: list[str] = []
    for m in _STREAM_RE.findall(cleaned):
        lower = m.lower()
        if any(skip in lower for skip in ("doubleclick", "googlesyndication", "adservice", "popads")):
            continue
        if _is_expired_signed_url(m):
            continue
        if m not in found:
            found.append(m)
    return found


class DramatipAdapter(SiteAdapter):
    name = "dramatip"

    def __init__(self) -> None:
        self._page_lock = asyncio.Lock()
        self._shared_page: Optional[Page] = None

    async def _get_page(self, session: BrowserSession, host: str) -> Page:
        if self._shared_page is None or self._shared_page.is_closed():
            self._shared_page = await session.new_clean_page(allowed_host=host)
        return self._shared_page

    async def _goto_with_503_retry(self, page: Page, target_url: str, max_retries: int = 3) -> None:
        """Navigate to `target_url` and automatically back off on dramatip HTTP 503 rate limits."""
        for attempt in range(max_retries + 1):
            resp = await page.goto(target_url, wait_until="load", timeout=45_000)
            status = resp.status if resp else 200
            if status == 503 or status == 429:
                wait_sec = 12
                try:
                    body_txt = await page.inner_text("body")
                    m = re.search(r"try again in\s+(\d+)\s+second", body_txt, re.I)
                    if m:
                        wait_sec = min(max(int(m.group(1)) + 2, 5), 30)
                except Exception:
                    pass
                if attempt < max_retries:
                    await asyncio.sleep(wait_sec)
                    continue
            return

    async def fetch_series(
        self, url: str, session: Optional[BrowserSession], preferred_quality: str = "1080"
    ) -> SeriesInfo:
        assert session is not None
        series_url = _normalize_series_url(url)
        parsed = urlparse(series_url)
        host = (parsed.hostname or "").lower()
        origin = f"{parsed.scheme}://{parsed.netloc}"

        async with self._page_lock:
            page = await self._get_page(session, host)
            await self._goto_with_503_retry(page, series_url)
            await session.strip_overlays(page)
            await asyncio.sleep(1.5)
            await session.wait_for_human_if_needed(page, host)

            # Wait briefly for hydrated JSON-LD or episode links if PPR is still streaming
            try:
                await page.wait_for_selector(
                    'script[type="application/ld+json"], a[href*="/episode-"]',
                    timeout=10_000,
                )
            except Exception:
                pass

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

            # Upfront StoreEl DRM check: StoreEl streams on dramatip.net use Aliyun Private Encryption DRM
            try:
                source_hrefs = await page.eval_on_selector_all(
                    'a[href*="/source/"]',
                    "els => els.map(a => (a.getAttribute('href') || '').toLowerCase())",
                )
                if any("/source/storeel" in h for h in source_hrefs):
                    raise DRMProtectedError(
                        f"'{title}' is sourced from StoreEl on {host} (Aliyun Private Encryption DRM) "
                        "and cannot be downloaded from this site. Try searching DramArchive or ChartDrama!",
                        series_title=title,
                    )
            except DRMProtectedError:
                raise
            except Exception:
                pass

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

    async def resolve_episode_stream(
        self, episode: Episode, session: BrowserSession, preferred_quality: str = "1080"
    ) -> tuple[str, dict[str, str]]:
        if episode.stream_url:
            return episode.stream_url, episode.headers

        parsed = urlparse(episode.page_url)
        host = (parsed.hostname or "").lower()
        origin = f"{parsed.scheme}://{parsed.netloc}"

        # Serialize browser navigation on ONE reusable tab: avoids tab spam, caches JS chunks,
        # prevents Cloudflare multi-tab throttling, and still allows concurrent downloads!
        async with self._page_lock:
            page = await self._get_page(session, host)

            found: list[tuple[str, dict[str, str]]] = []
            fallback_requests: list[tuple[str, dict[str, str]]] = []
            stream_event = asyncio.Event()

            def _extract_hdrs(req_headers: Optional[dict[str, str]]) -> dict[str, str]:
                hdrs: dict[str, str] = {}
                if req_headers:
                    for k in ("referer", "origin", "user-agent"):
                        if req_headers.get(k):
                            hdrs[k.title()] = req_headers[k]
                return hdrs

            def _record(u: str, req_headers: Optional[dict[str, str]] = None, verified: bool = True) -> None:
                lower = u.lower()
                if any(skip in lower for skip in ("doubleclick", "googlesyndication", "adservice", "popads")):
                    return
                if _is_expired_signed_url(u):
                    return
                target = found if verified else fallback_requests
                if not any(u == existing[0] for existing in target):
                    target.append((u, _extract_hdrs(req_headers)))
                    if verified:
                        stream_event.set()

            def _on_request(req) -> None:
                lower = req.url.lower()
                if any(ext in lower for ext in (".m3u8", ".mp4", ".mpd")):
                    # Keep as unverified fallback only — wait for 2xx response to avoid 403/expired URLs!
                    _record(req.url, req.headers, verified=False)

            async def _on_response(resp) -> None:
                ct = (resp.headers.get("content-type") or "").lower()
                lower_url = resp.url.lower()
                is_media_url = any(ext in lower_url for ext in (".m3u8", ".mp4", ".mpd"))
                is_media_ct = "mpegurl" in ct or "video/mp4" in ct or "dash+xml" in ct

                if is_media_url or is_media_ct:
                    # Only accept successful (200/206) stream responses; ignore 403/404 expired URLs
                    # so the player's automatic fallback/refresh request gets captured instead!
                    if 200 <= resp.status < 300:
                        _record(resp.url, resp.request.headers, verified=True)
                elif ("application/json" in ct or "text/x-component" in ct) and host in resp.url:
                    try:
                        txt = await resp.text()
                        for u in _extract_stream_urls_from_text(txt):
                            _record(u, {"referer": f"{origin}/"}, verified=True)
                    except Exception:
                        pass

            page.on("request", _on_request)
            page.on("response", _on_response)

            try:
                await self._goto_with_503_retry(page, episode.page_url)
                await session.strip_overlays(page)
                await session.wait_for_human_if_needed(page, host)

                # 1. Fast check: scan full unescaped HTML / Next.js RSC flight payload
                html = await page.content()
                for u in _extract_stream_urls_from_text(html):
                    _record(u, {"referer": f"{origin}/"})

                # 2. If not in HTML yet, trigger the Play facade button cleanly via DOM JS
                #    (retry up to 3 times in case React hydration hasn't attached onClick yet)
                if not found:
                    for attempt in range(3):
                        if found:
                            break
                        if attempt > 0:
                            await asyncio.sleep(1.0)
                        try:
                            await page.evaluate(
                                """() => {
                                    document.querySelectorAll('#safePopupArea, [class*="__content-block"], iframe[id^="container-"]').forEach(el => el.remove());
                                    const playBtn = document.querySelector('button[aria-label="Play"], button[aria-label*="play" i], .player-stage button');
                                    if (playBtn) playBtn.click();
                                    const v = document.querySelector('video');
                                    if (v) { v.muted = true; v.play().catch(() => {}); }
                                }"""
                            )
                        except Exception:
                            pass

                        try:
                            await asyncio.wait_for(stream_event.wait(), timeout=4.5)
                            break
                        except asyncio.TimeoutError:
                            pass

                # 3. Secondary check: after Play mounted <video>, try triggering video.play()
                if not found:
                    try:
                        await page.evaluate(
                            """() => {
                                const v = document.querySelector('video');
                                if (v) { v.muted = true; v.play().catch(() => {}); }
                            }"""
                        )
                        await asyncio.wait_for(stream_event.wait(), timeout=6.0)
                    except Exception:
                        pass

                # 4. Final fallback: inspect <video> currentSrc or non-expired observed requests
                if not found:
                    try:
                        src = await page.eval_on_selector("video", "v => v.currentSrc || v.src || ''")
                        if src and src.startswith("http") and not _is_expired_signed_url(src):
                            _record(src, {"referer": f"{origin}/"}, verified=True)
                    except Exception:
                        pass
                if not found and fallback_requests:
                    # Prefer the LAST observed non-expired request (player error-recovery URLs come last)
                    found.append(fallback_requests[-1])

                if not found:
                    # Capture diagnostic info so the user sees WHY it failed
                    v_info = ""
                    try:
                        v_info = await page.evaluate(
                            """() => {
                                const v = document.querySelector('video');
                                const b = document.querySelector('button[aria-label="Play"]');
                                return `title=${document.title} | video=${v ? v.src : 'none'} | playBtn=${Boolean(b)}`;
                            }"""
                        )
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"No .m3u8/.mp4 stream captured for {episode.title} ({v_info})"
                    )

                # Prefer HLS master playlist (.m3u8) or MP4
                m3u8s = [item for item in found if ".m3u8" in item[0].lower()]
                chosen_url, raw_headers = m3u8s[0] if m3u8s else found[0]
                chosen_headers = dict(raw_headers)
                # Always ensure Referer & Origin are set (Playwright's req.headers often omits them,
                # and proxied CDNs like cdn.dramadizilerim.xyz return HTTP 451 without Referer;
                # downloader.py still falls back to no-Referer automatically if a CDN rejects it.)
                chosen_headers.setdefault("Referer", f"{origin}/")
                chosen_headers.setdefault("Origin", origin)
                episode.stream_url = chosen_url
                episode.headers = chosen_headers
                return chosen_url, chosen_headers
            finally:
                try:
                    page.remove_listener("request", _on_request)
                    page.remove_listener("response", _on_response)
                except Exception:
                    pass
