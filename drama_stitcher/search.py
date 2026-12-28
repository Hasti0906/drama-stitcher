"""Multi-site drama title search across all 5 supported websites."""

from __future__ import annotations

import asyncio
import html as html_lib
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus

import httpx

from .adapters.dramakizz import call_server_fn, get_web_free_providers
from .browser import DEFAULT_USER_AGENT, BrowserSession

DEFAULT_SITE_PRIORITY: list[str] = [
    "dramarchive",
    "dramatip",
    "chartdrama",
    "dramakizz",
    "dramafren",
]


def get_site_priority(config: dict[str, Any] | None = None) -> list[str]:
    """Return ordered list of active site template names by user preference."""
    allowed = set(DEFAULT_SITE_PRIORITY)
    raw = (config or {}).get("settings", {}).get("site_priority")
    if isinstance(raw, list) and raw:
        cleaned = [
            str(s).strip().lower()
            for s in raw
            if str(s).strip().lower() in allowed
        ]
        for site in DEFAULT_SITE_PRIORITY:
            if site not in cleaned:
                cleaned.append(site)
        return cleaned
    return list(DEFAULT_SITE_PRIORITY)


@dataclass
class SearchHit:
    site: str  # template name: "dramarchive", "dramatip", "chartdrama", "dramakizz", "dramafren"
    title: str
    url: str
    episodes: str = "?"
    extra: str = ""


@dataclass
class SearchSummary:
    hits: list[SearchHit] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    site_counts: dict[str, int] = field(default_factory=dict)


def _primary_domain(config: dict[str, Any], template_name: str, default: str) -> str:
    domains = config.get("templates", {}).get(template_name, {}).get("domains") or []
    return str(domains[0]).strip() if domains else default


async def _search_dramakizz(
    query: str, domain: str, limit: int = 12
) -> tuple[str, list[SearchHit], str | None]:
    origin = f"https://{domain}"
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
            free_provs = await get_web_free_providers(origin, client)

            rate_limited = False

            async def _search_one_prov(prov: str) -> list[SearchHit]:
                nonlocal rate_limited
                try:
                    res = await call_server_fn(
                        origin,
                        "search",
                        method="GET",
                        data={"q": query, "provider": prov, "page": 1},
                        client=client,
                        referer=f"{origin}/search",
                    )
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 429:
                        rate_limited = True
                    return []
                except Exception:
                    return []

                if not isinstance(res, dict):
                    return []
                out: list[SearchHit] = []
                for item in (res.get("items") or [])[:5]:
                    if not isinstance(item, dict):
                        continue
                    slug = str(item.get("slug") or "").strip()
                    title = str(item.get("title") or "").strip()
                    if not slug or not title:
                        continue
                    ep_lbl = str(item.get("progressLabel") or "?").strip()
                    out.append(
                        SearchHit(
                            site="dramakizz",
                            title=title,
                            url=f"{origin}/drama/{slug}?provider={prov}",
                            episodes=ep_lbl or "?",
                            extra=prov,
                        )
                    )
                return out

            prov_results = await asyncio.gather(*(_search_one_prov(p) for p in free_provs))

        hits: list[SearchHit] = []
        seen_urls: set[str] = set()
        for batch in prov_results:
            for h in batch:
                if h.url not in seen_urls:
                    seen_urls.add(h.url)
                    hits.append(h)
        hits = hits[:limit]
        warn = "dramakizz: rate-limited on some providers (10/min limit)" if rate_limited else None
        return "dramakizz", hits, warn
    except Exception as exc:
        return "dramakizz", [], f"dramakizz: {exc}"


async def _search_dramarchive(
    query: str, domain: str, limit: int = 12
) -> tuple[str, list[SearchHit], str | None]:
    url = f"https://{domain}/api/search?q={quote_plus(query)}&lang=en"
    headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": f"https://{domain}/"}
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0, headers=headers) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
        hits: list[SearchHit] = []
        for item in (data.get("items") or [])[:limit]:
            slug = str(item.get("slug") or "").strip()
            title = str(item.get("title") or "").strip()
            if not slug or not title:
                continue
            ep_cnt = item.get("episodeCount")
            plat = str(item.get("platform") or "").strip()
            extra = f"{plat} (DRM!)" if plat.lower() == "storeel" else plat
            hits.append(
                SearchHit(
                    site="dramarchive",
                    title=title,
                    url=f"https://{domain}/series/{slug}",
                    episodes=f"{ep_cnt} eps" if ep_cnt else "?",
                    extra=extra,
                )
            )
        return "dramarchive", hits, None
    except Exception as exc:
        return "dramarchive", [], f"dramarchive: {exc}"


async def _search_chartdrama(
    query: str, domain: str, limit: int = 12
) -> tuple[str, list[SearchHit], str | None]:
    url = f"https://{domain}/api/series?q={quote_plus(query)}&page=1&limit={limit}"
    headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": f"https://{domain}/"}
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0, headers=headers) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
        hits: list[SearchHit] = []
        for item in (data.get("items") or [])[:limit]:
            slug = str(item.get("slug") or "").strip()
            title = str(item.get("title") or "").strip()
            if not slug or not title:
                continue
            ep_label = str(item.get("latestEpisodeLabel") or "?").strip()
            src = item.get("source")
            hits.append(
                SearchHit(
                    site="chartdrama",
                    title=title,
                    url=f"https://{domain}/d/{slug}",
                    episodes=ep_label,
                    extra=f"src #{src}" if src else "",
                )
            )
        return "chartdrama", hits, None
    except Exception as exc:
        return "chartdrama", [], f"chartdrama: {exc}"


async def _search_dramafren(
    query: str, domain: str, limit: int = 12
) -> tuple[str, list[SearchHit], str | None]:
    url = f"https://{domain}/?msdb_catalog=1&s={quote_plus(query)}"
    headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": f"https://{domain}/"}
    card_pattern = re.compile(
        r'<article[^>]*class="[^"]*msdb-card[^"]*"[^>]*>.*?<a[^>]*href="([^"]*msdb_book=\d+[^"]*)"[^>]*>.*?<h2[^>]*>(.*?)</h2>',
        re.S | re.I,
    )
    try:
        text = ""
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0, headers=headers) as client:
            for attempt in range(2):
                resp = await client.get(url)
                resp.raise_for_status()
                text = resp.text
                if "msdb-card" in text or attempt == 1:
                    break
                await asyncio.sleep(0.8)

        hits: list[SearchHit] = []
        seen_urls: set[str] = set()
        for raw_href, raw_title in card_pattern.findall(text):
            href = html_lib.unescape(raw_href).strip()
            title = html_lib.unescape(re.sub(r"<[^>]+>", "", raw_title)).strip()
            if not href or not title or href in seen_urls:
                continue
            seen_urls.add(href)
            hits.append(
                SearchHit(
                    site="dramafren",
                    title=title,
                    url=href,
                    episodes="DramaBox",
                    extra="1080p/720p MP4",
                )
            )
            if len(hits) >= limit:
                break
        return "dramafren", hits, None
    except Exception as exc:
        return "dramafren", [], f"dramafren: {exc}"


def _parse_dramatip_cards_html(html_text: str, domain: str, limit: int) -> list[SearchHit]:
    hits: list[SearchHit] = []
    seen_urls: set[str] = set()
    articles = re.findall(r"<article[^>]*>.*?</article>", html_text, re.S | re.I)
    for art in articles:
        href_m = re.search(r'href="(/series/[^"]+)"', art)
        title_m = re.search(r"<h2[^>]*>(.*?)</h2>", art, re.S | re.I)
        if not href_m or not title_m:
            continue
        href = f"https://{domain}{html_lib.unescape(href_m.group(1)).strip()}"
        title = html_lib.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip()
        if not title or href in seen_urls:
            continue
        seen_urls.add(href)

        ep_m = re.search(r"\bEP\s*\d+\b", art, re.I)
        ep_str = ep_m.group(0).upper() if ep_m else "?"

        img_m = re.search(r'<img[^>]*src="([^"]+)"', art, re.I)
        img_src = (img_m.group(1) if img_m else "").lower()
        if "storeel.app" in img_src:
            extra = "StoreEl (DRM!)"
        else:
            lang_m = re.search(r'class="[^"]*rounded-full[^"]*"[^>]*>(.*?)</span>', art, re.S | re.I)
            extra = (
                html_lib.unescape(re.sub(r"<[^>]+>", "", lang_m.group(1))).strip()
                if lang_m
                else ""
            )

        hits.append(
            SearchHit(
                site="dramatip",
                title=title,
                url=href,
                episodes=ep_str,
                extra=extra,
            )
        )
        if len(hits) >= limit:
            break
    return hits


async def search_dramatip_site(
    query: str,
    config: dict[str, Any],
    *,
    limit: int = 12,
    visible_browser: bool = True,
) -> tuple[list[SearchHit], str | None]:
    """Search DramaTip (tries fast HTTP first, then falls back to Playwright browser session)."""
    domain = _primary_domain(config, "dramatip", "dramatip.net")
    search_url = f"https://{domain}/search?q={quote_plus(query)}"
    headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": f"https://{domain}/"}

    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=8.0, headers=headers) as client:
            resp = await client.get(search_url)
            if resp.status_code == 200 and "just a moment" not in resp.text.lower():
                hits = _parse_dramatip_cards_html(resp.text, domain, limit)
                if hits or "no results" in resp.text.lower() or "<article" in resp.text.lower():
                    return hits, None
    except Exception:
        pass

    try:
        async with BrowserSession(headless=not visible_browser) as session:
            page = await session.new_clean_page(allowed_host=domain)
            resp = await page.goto(search_url, wait_until="load", timeout=35_000)
            if resp and resp.status in (429, 503):
                await asyncio.sleep(8)
                await page.goto(search_url, wait_until="load", timeout=35_000)

            await session.strip_overlays(page)
            await session.wait_for_human_if_needed(page, domain)

            try:
                await page.wait_for_selector('main article a[href^="/series/"]', timeout=8_000)
            except Exception:
                pass

            raw_cards = await page.eval_on_selector_all(
                "main article",
                """els => els.map(el => {
                    const a = el.querySelector('a[href^="/series/"]');
                    const h2 = el.querySelector('h2');
                    const img = el.querySelector('img');
                    const ep = Array.from(el.querySelectorAll('span')).find(s => /^EP\\s*\\d+/i.test((s.textContent || '').trim()));
                    const lang = el.querySelector('span.rounded-full');
                    return {
                        href: a ? (a.getAttribute('href') || '') : '',
                        title: h2 ? (h2.textContent || '').trim() : '',
                        imgSrc: img ? (img.getAttribute('src') || '') : '',
                        ep: ep ? (ep.textContent || '').trim() : '',
                        lang: lang ? (lang.textContent || '').trim() : '',
                    };
                })""",
            )

            hits: list[SearchHit] = []
            seen_urls: set[str] = set()
            for c in raw_cards:
                href_rel = str(c.get("href") or "").strip()
                title = str(c.get("title") or "").strip()
                if not href_rel or not title:
                    continue
                full_url = f"https://{domain}{href_rel}" if href_rel.startswith("/") else href_rel
                if full_url in seen_urls:
                    continue
                seen_urls.add(full_url)
                img_src = str(c.get("imgSrc") or "").lower()
                if "storeel.app" in img_src:
                    extra = "StoreEl (DRM!)"
                else:
                    extra = str(c.get("lang") or "").strip()
                hits.append(
                    SearchHit(
                        site="dramatip",
                        title=title,
                        url=full_url,
                        episodes=str(c.get("ep") or "?").strip() or "?",
                        extra=extra,
                    )
                )
                if len(hits) >= limit:
                    break
            return hits, None
    except Exception as exc:
        return [], f"dramatip: {exc}"


def _relevance_score(
    hit: SearchHit, query: str, site_priority: list[str] | None = None
) -> tuple[int, int, int, float]:
    """Rank search hits by relevance tier, availability (unlocked > DRM), and site priority."""
    q = query.lower().strip()
    t = hit.title.lower().strip()
    q_words = [w for w in re.findall(r"[a-z0-9]+", q) if len(w) > 1]
    t_words = set(re.findall(r"[a-z0-9]+", t))
    matched = sum(1 for w in q_words if w in t_words or w in t)
    ratio = (matched / len(q_words)) if q_words else 0.0

    if t == q:
        rank = 0
    elif q in t:
        rank = 1
    elif q_words and ratio >= 0.6:
        rank = 2
    elif matched > 0:
        rank = 3
    else:
        rank = 4

    avail_penalty = 1 if "drm" in hit.extra.lower() else 0
    priority_list = site_priority or DEFAULT_SITE_PRIORITY
    site_pref = priority_list.index(hit.site) if hit.site in priority_list else len(priority_list)
    return (rank, avail_penalty, site_pref, -ratio)


def order_site_counts(
    site_counts: dict[str, int], config: dict[str, Any] | None = None
) -> dict[str, int]:
    """Return site_counts ordered according to site_priority."""
    prio = get_site_priority(config)
    ordered: dict[str, int] = {}
    for s in prio:
        if s in site_counts:
            ordered[s] = site_counts[s]
    for s, cnt in site_counts.items():
        if s not in ordered:
            ordered[s] = cnt
    return ordered


async def search_http_sites(
    query: str,
    config: dict[str, Any],
    exclude_sites: set[str] | None = None,
    limit_per_site: int = 10,
) -> SearchSummary:
    """Search fast pure-HTTP sites (DramArchive, ChartDrama, DramaKizz, DramaFren) concurrently."""
    exclude = exclude_sites or set()
    tasks = []
    if "dramarchive" not in exclude:
        tasks.append(
            _search_dramarchive(
                query, _primary_domain(config, "dramarchive", "dramarchive.com"), limit_per_site
            )
        )
    if "chartdrama" not in exclude:
        tasks.append(
            _search_chartdrama(
                query, _primary_domain(config, "chartdrama", "chartdrama.com"), limit_per_site
            )
        )
    if "dramakizz" not in exclude:
        tasks.append(
            _search_dramakizz(
                query, _primary_domain(config, "dramakizz", "dramakizz.online"), limit_per_site
            )
        )
    if "dramafren" not in exclude:
        tasks.append(
            _search_dramafren(
                query, _primary_domain(config, "dramafren", "v2.dramafren.org"), limit_per_site
            )
        )

    summary = SearchSummary()
    if not tasks:
        return summary

    results = await asyncio.gather(*tasks)
    for site_name, hits, warn in results:
        summary.site_counts[site_name] = len(hits)
        summary.hits.extend(hits)
        if warn:
            summary.warnings.append(warn)

    prio = get_site_priority(config)
    summary.site_counts = order_site_counts(summary.site_counts, config)
    summary.hits.sort(key=lambda h: _relevance_score(h, query, prio))
    return summary


async def search_all_sites(
    query: str,
    config: dict[str, Any],
    exclude_sites: set[str] | None = None,
    limit_per_site: int = 10,
    include_browser_sites: bool = True,
    visible_browser: bool | None = None,
) -> SearchSummary:
    """Search ALL 5 supported sites (DramArchive, DramaTip, ChartDrama, DramaKizz, DramaFren)."""
    exclude = exclude_sites or set()
    vis = (
        visible_browser
        if visible_browser is not None
        else bool(config.get("settings", {}).get("visible_browser", False))
    )

    summary = await search_http_sites(
        query, config, exclude_sites=exclude, limit_per_site=limit_per_site
    )

    if include_browser_sites and "dramatip" not in exclude:
        dt_hits, dt_warn = await search_dramatip_site(
            query, config, limit=limit_per_site, visible_browser=vis
        )
        summary.site_counts["dramatip"] = len(dt_hits)
        summary.hits.extend(dt_hits)
        if dt_warn:
            summary.warnings.append(dt_warn)

    prio = get_site_priority(config)
    summary.site_counts = order_site_counts(summary.site_counts, config)
    summary.hits.sort(key=lambda h: _relevance_score(h, query, prio))
    return summary
