"""Playwright browser helper with ad-blocking and popup/overlay suppression."""

from __future__ import annotations

from typing import Optional
from urllib.parse import urlparse

from playwright.async_api import Browser, BrowserContext, Page, Route, async_playwright

# Common ad, popunder, and scareware domains seen on free streaming sites
BLOCKED_DOMAIN_KEYWORDS = (
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "popads.net",
    "popcash.net",
    "propellerads",
    "adsterra",
    "highperformanceformat",
    "profitablecpmrate",
    "topcreativeformat",
    "effectivegatecpm",
    "monetag",
    "exoclick",
    "juicyads",
    "trafficjunky",
    "onclickalgo",
    "acscdn.com",
    "alwingulla",
    "tsyndicate",
    "magsrv",
    "realsrv",
    "adtng",
    "histats.com",
    "mc.yandex.ru",
    "clarity.ms",
    "facebook.net",
    "connect.facebook",
)

OVERLAY_HIDE_CSS = """
#safePopupArea,
[class*="__content-block"],
[id^="container-"],
.popunder,
.ad-overlay {
    display: none !important;
    pointer-events: none !important;
    visibility: hidden !important;
}
"""

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)


class BrowserSession:
    """Async context manager for a clean, ad-blocked Chromium session."""

    def __init__(self, headless: bool = True) -> None:
        self.headless = headless
        self._pw = None
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None

    async def __aenter__(self) -> "BrowserSession":
        self._pw = await async_playwright().start()
        self.browser = await self._pw.chromium.launch(
            headless=self.headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
            ],
        )
        self.context = await self.browser.new_context(
            user_agent=DEFAULT_USER_AGENT,
            viewport={"width": 1280, "height": 900},
            locale="en-US",
        )
        # Prevent popups/new tabs opened by ad scripts
        self.context.on("page", lambda p: p.close() if len(self.context.pages) > 1 else None)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self.context:
            await self.context.close()
        if self.browser:
            await self.browser.close()
        if self._pw:
            await self._pw.stop()

    async def new_clean_page(self, allowed_host: str | None = None) -> Page:
        assert self.context is not None
        page = await self.context.new_page()

        async def _route_filter(route: Route) -> None:
            url = route.request.url
            host = (urlparse(url).hostname or "").lower()
            rtype = route.request.resource_type

            # Block known ad networks
            if any(k in host for k in BLOCKED_DOMAIN_KEYWORDS):
                await route.abort()
                return

            # Block heavy non-essential third-party assets (fonts/images from ad hosts)
            if rtype in ("image", "font") and allowed_host and allowed_host not in host:
                await route.abort()
                return

            await route.continue_()

        await page.route("**/*", _route_filter)
        await page.add_init_script(
            """
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            window.open = () => null;
            """
        )
        return page

    @staticmethod
    async def strip_overlays(page: Page) -> None:
        try:
            await page.add_style_tag(content=OVERLAY_HIDE_CSS)
        except Exception:
            pass
