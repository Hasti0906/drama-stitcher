"""Adapter for Next.js /series/<slug> micro-drama sites (e.g. dramatip.net)."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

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


def _stream_identity(url: str) -> str:
    """Canonical identity (host + path) for duplicate stream detection across signed tokens.

    Unwraps proxy query parameters like `?url=https%3A%2F%2F...` (e.g. hls-proxy-*.b-cdn.net)
    so different episodes served through the same proxy host have distinct identities!
    """
    p = urlparse(url.strip())
    qs = parse_qs(p.query)
    for key in ("url", "u", "src"):
        if key in qs and qs[key]:
            inner = unquote(qs[key][0]).strip()
            if inner.startswith(("http://", "https://")):
                ip = urlparse(inner)
                return f"{(ip.hostname or '').lower()}{ip.path}"
    return f"{(p.hostname or '').lower()}{p.path}"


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
        # Track every stream identity already assigned to another episode in this series
        # so episode N can NEVER accidentally capture episode N-1's leftover stream!
        self._used_streams: dict[str, int] = {}

    async def _get_page(self, session: BrowserSession, host: str) -> Page:
        if self._shared_page is None or self._shared_page.is_closed():
            self._shared_page = await session.new_clean_page(allowed_host=host)
        return self._shared_page

    async def _reset_page_playback(self, page: Page) -> None:
        """Stop any playing <video> / MSE player and unload to about:blank before loading the next episode.

        This guarantees zero leftover 206/HLS network traffic from the previous episode can
        bleed into the next episode's response listener!
        """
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

        self._used_streams.clear()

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
                        "and cannot be downloaded from this site. Try searching DramArchive, ChartDrama, DramaKizz, or DramaFren!",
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

            # Unload the series page before episode fetching starts
            await self._reset_page_playback(page)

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

    def forget_episode_stream(self, episode_index: int) -> None:
        """Remove a previously recorded stream identity if an episode is being re-fetched."""
        to_del = [k for k, ep_i in self._used_streams.items() if ep_i == episode_index]
        for k in to_del:
            del self._used_streams[k]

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

            # CRITICAL: Always stop & unload the previous episode BEFORE attaching network listeners
            # so leftover 206/HLS chunks from Episode N-1 can NEVER contaminate Episode N!
            await self._reset_page_playback(page)

            found: list[tuple[str, dict[str, str]]] = []
            fallback_requests: list[tuple[str, dict[str, str]]] = []
            captured_sub_urls: list[str] = []
            captured_sub_texts: list[str] = []
            stream_event = asyncio.Event()
            nav_ready = False

            def _is_already_used_by_other_ep(u: str) -> bool:
                ident = _stream_identity(u)
                owner = self._used_streams.get(ident)
                return owner is not None and owner != episode.index

            def _extract_hdrs(req_headers: Optional[dict[str, str]]) -> dict[str, str]:
                hdrs: dict[str, str] = {}
                if req_headers:
                    for k in ("referer", "origin", "user-agent"):
                        if req_headers.get(k):
                            hdrs[k.title()] = req_headers[k]
                return hdrs

            def _record(u: str, req_headers: Optional[dict[str, str]] = None, verified: bool = True) -> None:
                if not nav_ready:
                    return
                lower = u.lower()
                if any(skip in lower for skip in ("doubleclick", "googlesyndication", "adservice", "popads")):
                    return
                if _is_expired_signed_url(u):
                    return
                if _is_already_used_by_other_ep(u):
                    return
                target = found if verified else fallback_requests
                if not any(u == existing[0] for existing in target):
                    target.append((u, _extract_hdrs(req_headers)))
                    if verified:
                        stream_event.set()

            def _on_request(req) -> None:
                lower = req.url.lower()
                if any(ext in lower for ext in (".m3u8", ".mp4", ".mpd")):
                    _record(req.url, req.headers, verified=False)

            async def _on_response(resp) -> None:
                # Ignore HEAD preflight/prefetch probes (e.g. next-episode preload checks)
                if resp.request.method.upper() == "HEAD":
                    return
                ct = (resp.headers.get("content-type") or "").lower()
                lower_url = resp.url.lower()
                is_media_url = any(ext in lower_url for ext in (".m3u8", ".mp4", ".mpd"))
                is_media_ct = "mpegurl" in ct or "video/mp4" in ct or "dash+xml" in ct

                if is_media_url or is_media_ct:
                    if 200 <= resp.status < 300:
                        _record(resp.url, resp.request.headers, verified=True)
                elif (
                    nav_ready
                    and 200 <= resp.status < 300
                    and (
                        any(ext in lower_url for ext in (".vtt", ".srt"))
                        or "text/vtt" in ct
                        or "subrip" in ct
                    )
                    and not any(s in lower_url for s in ("doubleclick", "googlesyndication", "popads"))
                ):
                    if resp.url not in captured_sub_urls:
                        captured_sub_urls.append(resp.url)
                    try:
                        stxt = await resp.text()
                        if stxt and ("-->" in stxt or "WEBVTT" in stxt):
                            captured_sub_texts.append(stxt)
                    except Exception:
                        pass
                elif ("application/json" in ct or "text/x-component" in ct) and host in resp.url:
                    # Only parse RSC/JSON belonging to THIS episode URL (never prefetched next-episode RSC!)
                    if expected_suffix in resp.url or "/api/" in resp.url:
                        try:
                            txt = await resp.text()
                            for u in _extract_stream_urls_from_text(txt):
                                _record(u, {"referer": f"{origin}/"}, verified=True)
                        except Exception:
                            pass

            page.on("request", _on_request)
            page.on("response", _on_response)

            try:
                nav_ready = True
                await self._goto_with_503_retry(page, episode.page_url)
                await session.strip_overlays(page)
                await session.wait_for_human_if_needed(page, host)

                # Confirm we actually landed on this episode's page (not redirected back to ep 1)
                cur_url = page.url.rstrip("/")
                if "/episode-" in cur_url and not cur_url.endswith(expected_suffix):
                    raise RuntimeError(
                        f"Page navigated to {cur_url} instead of expected {expected_suffix}."
                    )

                # 1. Fast check: scan full unescaped HTML / Next.js RSC flight payload
                #    Only trust HTML extraction when it returns a SINGLE unique unused URL
                #    (if multiple URLs exist in HTML, let Play click reveal the active episode's URL!)
                html_candidates = [
                    u for u in _extract_stream_urls_from_text(await page.content())
                    if not _is_already_used_by_other_ep(u)
                ]
                if len(html_candidates) == 1:
                    _record(html_candidates[0], {"referer": f"{origin}/"}, verified=True)

                # 2. Trigger the Play facade button cleanly via DOM JS
                #    CRITICAL: NEVER match generic `.player-stage button` — once <video> mounts,
                #    the first button inside .player-stage is "Previous Episode", which navigates backwards!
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
                                    const v = document.querySelector('video');
                                    if (v) {
                                        v.muted = true;
                                        v.play().catch(() => {});
                                        return;
                                    }
                                    const playBtn = document.querySelector('button[aria-label="Play"]');
                                    if (playBtn) playBtn.click();
                                }"""
                            )
                        except Exception:
                            pass

                        try:
                            await asyncio.wait_for(stream_event.wait(), timeout=4.5)
                            break
                        except asyncio.TimeoutError:
                            pass

                # 3. Secondary check: after Play mounted <video>, inspect <video>.src directly
                #    AND/OR trigger video.play() if needed.
                #    CRITICAL: For direct-MP4 dramas on dramatip.net, the site prefetches Episode N+1
                #    with a 200 OK background request at the exact same moment Episode N mounts!
                #    So whenever <video>.currentSrc is a direct http(s):// URL, ALWAYS trust it
                #    over background network responses (100% immune to +1 prefetch shifting!).
                async def _read_direct_video_src(wait_for_refresh: bool = True) -> str:
                    """Read direct http(s) <video>.src; if it starts expired (e.g. cdreader.com),
                    wait briefly for the player's own error-recovery to swap it to a fresh URL
                    instead of falling through to prefetched Episode N+1 traffic!
                    """
                    try:
                        src = await page.eval_on_selector("video", "v => v.currentSrc || v.src || ''")
                    except Exception:
                        return ""
                    if not src or not src.startswith("http"):
                        return ""
                    if not _is_expired_signed_url(src):
                        return src
                    if not wait_for_refresh:
                        return ""
                    # Poll up to 5s for the player to replace the expired URL on <video>
                    for _ in range(20):
                        await asyncio.sleep(0.25)
                        try:
                            cur = await page.eval_on_selector("video", "v => v.currentSrc || v.src || ''")
                        except Exception:
                            break
                        if cur and cur.startswith("http") and not _is_expired_signed_url(cur):
                            return cur
                    return ""

                direct_video_src = ""
                try:
                    await page.wait_for_selector("video[src]", timeout=2000)
                except Exception:
                    pass
                direct_video_src = await _read_direct_video_src(wait_for_refresh=True)

                if not direct_video_src and not found:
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
                    direct_video_src = await _read_direct_video_src(wait_for_refresh=True)

                # 4. Select the final stream URL (direct <video>.src wins over prefetched network traffic!)
                chosen_url = ""
                raw_headers: dict[str, str] = {}

                if direct_video_src and not _is_already_used_by_other_ep(direct_video_src):
                    chosen_url = direct_video_src
                    # Reuse headers if we also observed this exact URL in network responses
                    for u, h in found + fallback_requests:
                        if _stream_identity(u) == _stream_identity(direct_video_src):
                            raw_headers = h
                            break
                else:
                    if not found and fallback_requests:
                        found.append(fallback_requests[-1])
                    if found:
                        m3u8s = [item for item in found if ".m3u8" in item[0].lower()]
                        chosen_url, raw_headers = m3u8s[0] if m3u8s else found[0]

                if not chosen_url:
                    v_info = ""
                    try:
                        v_info = await page.evaluate(
                            """() => {
                                const v = document.querySelector('video');
                                const b = document.querySelector('button[aria-label="Play"]');
                                return `url=${location.pathname} | video=${v ? v.src : 'none'} | playBtn=${Boolean(b)}`;
                            }"""
                        )
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"No unique .m3u8/.mp4 stream captured for {episode.title} ({v_info})"
                    )

                chosen_headers = dict(raw_headers)
                chosen_headers.setdefault("Referer", f"{origin}/")
                chosen_headers.setdefault("Origin", origin)

                # Capture soft subtitle track if present (network .vtt/.srt or DOM <track> blob)
                if captured_sub_texts:
                    episode.subtitle_text = captured_sub_texts[0]
                elif captured_sub_urls:
                    episode.subtitle_url = captured_sub_urls[0]
                else:
                    try:
                        dom_sub = await page.evaluate(
                            """async () => {
                                const track = document.querySelector('video track[src]');
                                if (track && track.src) {
                                    if (track.src.startsWith('blob:')) {
                                        try {
                                            const r = await fetch(track.src);
                                            return {text: await r.text(), lang: track.srclang || 'en'};
                                        } catch {}
                                    }
                                    return {url: track.src, lang: track.srclang || 'en'};
                                }
                                return null;
                            }"""
                        )
                        if isinstance(dom_sub, dict):
                            if dom_sub.get("text"):
                                episode.subtitle_text = str(dom_sub["text"])
                            elif dom_sub.get("url"):
                                episode.subtitle_url = str(dom_sub["url"])
                            if dom_sub.get("lang"):
                                episode.subtitle_lang = str(dom_sub["lang"])
                    except Exception:
                        pass

                # Record stream identity so no later episode can ever accidentally reuse it
                self._used_streams[_stream_identity(chosen_url)] = episode.index

                episode.stream_url = chosen_url
                episode.headers = chosen_headers
                return chosen_url, chosen_headers
            finally:
                try:
                    page.remove_listener("request", _on_request)
                    page.remove_listener("response", _on_response)
                except Exception:
                    pass
                # Stop playback immediately so it doesn't keep buffering in the background!
                await self._reset_page_playback(page)
