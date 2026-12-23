"""Multi-site drama title search across all supported HTTP-searchable websites."""

from __future__ import annotations

import asyncio
import html as html_lib
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus

import httpx

from .browser import DEFAULT_USER_AGENT


@dataclass
class SearchHit:
    site: str  # template name: "dramarchive", "chartdrama", "dramafren"
    title: str
    url: str
    episodes: str = "?"
    extra: str = ""


def _primary_domain(config: dict[str, Any], template_name: str, default: str) -> str:
    domains = config.get("templates", {}).get(template_name, {}).get("domains") or []
    return str(domains[0]).strip() if domains else default


async def _search_dramarchive(
    query: str, domain: str, limit: int = 12
) -> tuple[list[SearchHit], str | None]:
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
            hits.append(
                SearchHit(
                    site="dramarchive",
                    title=title,
                    url=f"https://{domain}/series/{slug}",
                    episodes=f"{ep_cnt} eps" if ep_cnt else "?",
                    extra=plat,
                )
            )
        return hits, None
    except Exception as exc:
        return [], f"dramarchive: {exc}"


async def _search_chartdrama(
    query: str, domain: str, limit: int = 12
) -> tuple[list[SearchHit], str | None]:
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
        return hits, None
    except Exception as exc:
        return [], f"chartdrama: {exc}"


async def _search_dramafren(
    query: str, domain: str, limit: int = 12
) -> tuple[list[SearchHit], str | None]:
    url = f"https://{domain}/?msdb_catalog=1&s={quote_plus(query)}"
    headers = {"User-Agent": DEFAULT_USER_AGENT, "Referer": f"https://{domain}/"}
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0, headers=headers) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            text = resp.text

        hits: list[SearchHit] = []
        seen_urls: set[str] = set()
        # Parse <article class="msdb-card"><a href="...msdb_book=...">...<h2>Title</h2>
        card_pattern = re.compile(
            r'<article[^>]*class="[^"]*msdb-card[^"]*"[^>]*>.*?<a[^>]*href="([^"]*msdb_book=\d+[^"]*)"[^>]*>.*?<h2[^>]*>(.*?)</h2>',
            re.S | re.I,
        )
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
        return hits, None
    except Exception as exc:
        return [], f"dramafren: {exc}"


def _relevance_score(hit: SearchHit, query: str) -> tuple[int, int]:
    q = query.lower().strip()
    t = hit.title.lower().strip()
    if t == q:
        rank = 0
    elif q in t:
        rank = 1
    else:
        q_words = [w for w in re.findall(r"[a-z0-9]+", q) if len(w) > 1]
        matched = sum(1 for w in q_words if w in t)
        rank = 2 if q_words and matched >= max(1, len(q_words) // 2) else 3
    site_pref = {"dramarchive": 0, "dramafren": 1, "chartdrama": 2}.get(hit.site, 3)
    return (rank, site_pref)


async def search_all_sites(
    query: str,
    config: dict[str, Any],
    exclude_sites: set[str] | None = None,
    limit_per_site: int = 10,
) -> tuple[list[SearchHit], list[str]]:
    """Search DramArchive, DramaFren, and ChartDrama concurrently.

    Returns (sorted_hits, warnings).
    """
    exclude = exclude_sites or set()
    tasks = []
    if "dramarchive" not in exclude:
        tasks.append(
            _search_dramarchive(query, _primary_domain(config, "dramarchive", "dramarchive.com"), limit_per_site)
        )
    if "dramafren" not in exclude:
        tasks.append(
            _search_dramafren(query, _primary_domain(config, "dramafren", "v2.dramafren.org"), limit_per_site)
        )
    if "chartdrama" not in exclude:
        tasks.append(
            _search_chartdrama(query, _primary_domain(config, "chartdrama", "chartdrama.com"), limit_per_site)
        )

    if not tasks:
        return [], []

    results = await asyncio.gather(*tasks)
    all_hits: list[SearchHit] = []
    warnings: list[str] = []
    for hits, warn in results:
        all_hits.extend(hits)
        if warn:
            warnings.append(warn)

    all_hits.sort(key=lambda h: _relevance_score(h, query))
    return all_hits, warnings
