"""Playwright browser helper with ad-blocking, popup suppression, and visible-mode pause."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from playwright.async_api import Browser, BrowserContext, Page, Route, async_playwright
from rich.console import Console
from rich.panel import Panel

from .config import PROJECT_ROOT

console = Console()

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

PROFILE_DIR: Path = PROJECT_ROOT / ".browser_profile"


def _looks_like_challenge(title: str, host: str) -> bool:
    t = title.strip().lower()
    if not t:
        return True
    if host and t == host.lower():
        return True
    markers = (
        "just a moment",
        "attention required",
        "checking your browser",
        "verify you are human",
        "ddos-guard",
        "cloudflare",
    )
    return any(m in t for m in markers)


class BrowserSession:
    """Async context manager for a clean, ad-blocked Chromium session."""

    def __init__(self, headless: bool = True) -> None:
        self.headless = headless
        self._pw = None
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self._persistent = False

    async def __aenter__(self) -> "BrowserSession":
        self._pw = await async_playwright().start()
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
        ]

        if not self.headless:
            # Persistent profile in visible mode keeps cookies so you don't re-verify every run
            PROFILE_DIR.mkdir(parents=True, exist_ok=True)
            self._persistent = True
            self.context = await self._pw.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=False,
                args=launch_args,
                user_agent=DEFAULT_USER_AGENT,
                viewport={"width": 1280, "height": 900},
                locale="en-US",
            )
        else:
            self.browser = await self._pw.chromium.launch(
                headless=True,
                args=launch_args,
            )
            self.context = await self.browser.new_context(
                user_agent=DEFAULT_USER_AGENT,
                viewport={"width": 1280, "height": 900},
                locale="en-US",
            )
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self.context:
            await self.context.close()
        if self.browser and not self._persistent:
            await self.browser.close()
        if self._pw:
            await self._pw.stop()

    async def new_clean_page(self, allowed_host: str | None = None) -> Page:
        assert self.context is not None
        page = await self.context.new_page()

        # Close ONLY ad popups opened by scripts (never close pages opened by our own code!)
        page.on("popup", lambda popup: asyncio.create_task(popup.close()))

        async def _route_filter(route: Route) -> None:
            url = route.request.url
            host = (urlparse(url).hostname or "").lower()
            rtype = route.request.resource_type

            # Block known ad networks
            if any(k in host for k in BLOCKED_DOMAIN_KEYWORDS):
                await route.abort()
                return

            # In headless mode, skip heavy third-party images/fonts; in visible mode keep UI intact
            if self.headless and rtype in ("image", "font") and allowed_host and allowed_host not in host:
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

    async def wait_for_human_if_needed(self, page: Page, host: str) -> None:
        """If a site shows a verification/loading check:
        - In headless mode: fail with a clear hint to enable Visible Browser mode.
        - In visible mode: keep the browser window open and wait until the user presses Enter.
        """
        try:
            title = await page.title()
        except Exception:
            title = ""

        if not _looks_like_challenge(title, host):
            return

        if self.headless:
            raise RuntimeError(
                f"{host} presented a verification page ('{title or host}') in headless mode. "
                "Enable Visible Browser mode (Settings -> 6, or pass --visible) so you can "
                "complete any verification directly in the browser window."
            )

        try:
            await page.bring_to_front()
        except Exception:
            pass

        console.print(
            Panel.fit(
                f"[bold yellow]Action Needed in Browser Window[/bold yellow]\n"
                f"Site: [cyan]{host}[/cyan]\n"
                "The browser window will stay open as long as you need.\n"
                "Wait for the drama page to load (or complete any check in the window),\n"
                "then come back here and press [bold green]ENTER[/bold green] to continue.",
                border_style="yellow",
            )
        )
        await asyncio.to_thread(input, "Press ENTER once the drama page is loaded in the browser... ")
        await self.strip_overlays(page)
