"""Adapter for DramaKizz (dramakizz.online) — pure HTTP/JSON API, zero browser & zero ads!

Covers all currently active `webFreeProviders` (e.g. DramaBox, NetShort, StardustTV,
ReelShort, DramaWave, ShortMax) via TanStack Start `_serverFn` endpoints with automatic
bundle hash discovery if the site redeploys.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional
from urllib.parse import parse_qs, quote, urlparse

import httpx

from ..browser import DEFAULT_USER_AGENT, BrowserSession
from ..downloader import DRMProtectedError
from ..subtitles import pick_preferred_subtitle
from .base import Episode, SeriesInfo, SiteAdapter

# Fallback _serverFn hashes (auto-refreshed from JS bundles if the site ever redeploys)
_DEFAULT_RPC_IDS: dict[str, str] = {
    "availability": "45ba476352231d013ea02f0db4d8b56f0c8fb99d95fa4f6f6f8f8a0f6afa7a54",
    "search": "83ac1a0be4bccecf16467a696565a07972a5e3580e01449e47d0d1fd6bcbc4a2",
    "drama": "920f93b34019a363feb26af88a8e14a42505d84d4325d9234af920bddd095928",
    "playback": "ca0487a43727af0f553004f3959b1791ad03a05ca9278a87e7afd31b227054ae",
}

_DEFAULT_FREE_PROVIDERS: list[str] = [
    "dramabox",
    "netshort",
    "stardusttv",
    "reelshort",
    "dramawave",
    "shortmax",
]

# Cached per origin so we only fetch availability/hashes once per session
_RPC_CACHE: dict[str, dict[str, str]] = {}
_FREE_PROVIDERS_CACHE: dict[str, list[str]] = {}


def seroval_encode(obj: Any) -> dict[str, Any]:
    """Encode a plain Python dict/list/primitive structure into TanStack Start seroval JSON."""
    ref_id = [0]

    def _enc(val: Any) -> dict[str, Any]:
        if val is None:
            return {"t": 2}
        if isinstance(val, bool):
            return {"t": 3, "s": 1 if val else 0}
        if isinstance(val, (int, float)):
            return {"t": 0, "s": val}
        if isinstance(val, str):
            return {"t": 1, "s": val}
        if isinstance(val, dict):
            i = ref_id[0]
            ref_id[0] += 1
            keys = list(val.keys())
            return {"t": 10, "i": i, "p": {"k": keys, "v": [_enc(val[k]) for k in keys]}}
        if isinstance(val, list):
            i = ref_id[0]
            ref_id[0] += 1
            return {"t": 9, "i": i, "a": [_enc(x) for x in val], "o": 0}
        return {"t": 1, "s": str(val)}

    return {"t": _enc(obj), "f": 63, "m": []}


def seroval_decode(root: Any) -> Any:
    """Decode TanStack Start seroval JSON responses (including object/array back-references)."""
    refs: dict[int, Any] = {}
    if isinstance(root, dict) and "t" in root and isinstance(root.get("t"), dict):
        root = root["t"]

    def _dec(node: Any) -> Any:
        if not isinstance(node, dict) or "t" not in node:
            return node
        t = node["t"]
        if t == 4 and "i" in node:
            return refs.get(node["i"])
        if t in (0, 1):
            return node.get("s")
        if t == 2:
            return None
        if t == 3:
            return bool(node.get("s"))
        if t == 9:
            arr: list[Any] = []
            if "i" in node:
                refs[node["i"]] = arr
            for x in node.get("a") or []:
                arr.append(_dec(x))
            return arr
        if t == 10:
            d: dict[str, Any] = {}
            if "i" in node:
                refs[node["i"]] = d
            p = node.get("p") or {}
            for k, v in zip(p.get("k") or [], p.get("v") or []):
                d[k] = _dec(v)
            return d
        return node.get("s", node)

    return _dec(root)


def _rpc_headers(origin: str, referer: str | None = None, is_post: bool = False) -> dict[str, str]:
    hdrs = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Origin": origin,
        "Referer": referer or f"{origin}/",
        "Accept": "application/json",
        "x-tsr-serverFn": "true",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
    }
    if is_post:
        hdrs["Content-Type"] = "application/json"
    return hdrs


async def _refresh_rpc_ids(origin: str, client: httpx.AsyncClient) -> dict[str, str]:
    """Auto-discover live `_serverFn` 64-hex hashes from DramaKizz's JS bundles."""
    ids = dict(_DEFAULT_RPC_IDS)
    try:
        r_home = await client.get(f"{origin}/", headers={"User-Agent": DEFAULT_USER_AGENT})
        if r_home.status_code == 200:
            idx_js = re.findall(r'(/assets/index-[^"\'<> ]+\.js)', r_home.text)
            for js_path in dict.fromkeys(idx_js):
                rj = await client.get(f"{origin}{js_path}", headers={"User-Agent": DEFAULT_USER_AGENT})
                if rj.status_code != 200 or len(rj.text) < 50_000:
                    continue
                txt = rj.text
                m_av = re.search(r'handler\([A-Za-z0-9_$]+\("([a-f0-9]{64})"\)\)[^;]{0,80}provider-availability', txt)
                if m_av:
                    ids["availability"] = m_av.group(1)
                m_sr = re.search(
                    r'([A-Za-z0-9_$]+)=[A-Za-z0-9_$]+\(\{method:"GET"\}\)\.handler\([A-Za-z0-9_$]+\("([a-f0-9]{64})"\)\)[^;]{0,600}?\1\(\{data:\{q:',
                    txt,
                )
                if m_sr:
                    ids["search"] = m_sr.group(2)
                else:
                    # Fallback: match the GET handler right next to `um=ye({method:"GET"}).handler(...)`
                    m_sr2 = re.search(r'component:[A-Za-z0-9_$]+\([^)]+\)\}\),[A-Za-z0-9_$]+=[A-Za-z0-9_$]+\(\{method:"GET"\}\)\.handler\([A-Za-z0-9_$]+\("([a-f0-9]{64})"\)\)', txt)
                    if m_sr2:
                        ids["search"] = m_sr2.group(1)
                m_dr = re.search(
                    r'const ([A-Za-z0-9_$]+)=[A-Za-z0-9_$]+\(\{method:"GET"\}\)\.handler\([A-Za-z0-9_$]+\("([a-f0-9]{64})"\)\)[^;]{0,120}_slug-',
                    txt,
                )
                if m_dr:
                    ids["drama"] = m_dr.group(2)
                # Discover watch._slug chunk for playback POST hash
                m_wchunk = re.search(r'watch\._slug-[^"\'<> ]+\.js', txt)
                if m_wchunk:
                    rw = await client.get(
                        f"{origin}/assets/{m_wchunk.group(0)}",
                        headers={"User-Agent": DEFAULT_USER_AGENT},
                    )
                    if rw.status_code == 200:
                        m_pl = re.search(
                            r'method:"POST"\}\)\.handler\([A-Za-z0-9_$]+\("([a-f0-9]{64})"\)\)[^;]{0,120}playback-session',
                            rw.text,
                        )
                        if m_pl:
                            ids["playback"] = m_pl.group(1)
                break
    except Exception:
        pass
    _RPC_CACHE[origin] = ids
    return ids


async def get_rpc_ids(origin: str, client: httpx.AsyncClient, force_refresh: bool = False) -> dict[str, str]:
    if not force_refresh and origin in _RPC_CACHE:
        return _RPC_CACHE[origin]
    if not force_refresh:
        _RPC_CACHE[origin] = dict(_DEFAULT_RPC_IDS)
        return _RPC_CACHE[origin]
    return await _refresh_rpc_ids(origin, client)


async def call_server_fn(
    origin: str,
    fn_key: str,
    *,
    method: str = "GET",
    data: Optional[dict[str, Any]] = None,
    client: httpx.AsyncClient,
    referer: str | None = None,
) -> Any:
    """Call a DramaKizz `_serverFn` RPC with automatic bundle hash refresh on 404/405."""
    for attempt in range(2):
        ids = await get_rpc_ids(origin, client, force_refresh=(attempt == 1))
        fn_hash = ids[fn_key]
        url = f"{origin}/_serverFn/{fn_hash}"
        if method.upper() == "POST":
            body = json.dumps(seroval_encode({"data": data})) if data is not None else "{}"
            resp = await client.post(
                url,
                content=body,
                headers=_rpc_headers(origin, referer=referer, is_post=True),
            )
        else:
            if data is not None:
                payload = quote(json.dumps(seroval_encode({"data": data})))
                url = f"{url}?payload={payload}"
            resp = await client.get(url, headers=_rpc_headers(origin, referer=referer, is_post=False))

        if resp.status_code in (404, 405) and attempt == 0:
            continue
        resp.raise_for_status()
        decoded = seroval_decode(resp.json())
        if isinstance(decoded, dict) and decoded.get("error"):
            err = decoded["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"DramaKizz API error ({fn_key}): {msg}")
        return decoded.get("result") if isinstance(decoded, dict) else decoded
    raise RuntimeError(f"DramaKizz RPC '{fn_key}' failed after hash refresh.")


async def get_web_free_providers(origin: str, client: httpx.AsyncClient) -> list[str]:
    """Return the live list of completely free web providers on DramaKizz."""
    if origin in _FREE_PROVIDERS_CACHE:
        return _FREE_PROVIDERS_CACHE[origin]
    try:
        res = await call_server_fn(origin, "availability", method="GET", client=client)
        if isinstance(res, dict):
            provs = res.get("webFreeProviders") or res.get("freeProviders") or []
            cleaned = [str(p).strip().lower() for p in provs if str(p).strip()]
            if cleaned:
                _FREE_PROVIDERS_CACHE[origin] = cleaned
                return cleaned
    except Exception:
        pass
    _FREE_PROVIDERS_CACHE[origin] = list(_DEFAULT_FREE_PROVIDERS)
    return _FREE_PROVIDERS_CACHE[origin]


def parse_dramakizz_url(url: str) -> tuple[str, str, str]:
    """Extract (origin, slug, provider) from /drama/<slug>?provider=... or /watch/<slug>?provider=..."""
    parsed = urlparse(url.strip())
    origin = f"{parsed.scheme}://{parsed.netloc}"
    qs = parse_qs(parsed.query)
    provider = (qs.get("provider") or [""])[0].strip().lower()
    m = re.search(r"/(?:drama|watch)/([^/?#]+)", parsed.path, re.I)
    if not m:
        raise ValueError(
            f"Could not parse DramaKizz slug from URL: {url} "
            "(expected /drama/<slug>?provider=... or /watch/<slug>?provider=...)"
        )
    slug = m.group(1).strip("/")
    return origin, slug, provider


class DramakizzAdapter(SiteAdapter):
    name = "dramakizz"
    requires_browser = False

    def __init__(self) -> None:
        self._origin: str = "https://dramakizz.online"
        self._provider: str = ""
        self._drama_id: str = ""
        self._ep_ids: dict[int, str] = {}

    async def fetch_series(
        self, url: str, session: Optional[BrowserSession], preferred_quality: str = "1080"
    ) -> SeriesInfo:
        origin, slug, provider = parse_dramakizz_url(url)
        self._origin = origin
        self._ep_ids.clear()

        async with httpx.AsyncClient(follow_redirects=True, timeout=25.0) as client:
            free_provs = await get_web_free_providers(origin, client)
            if not provider:
                # Try to guess provider from the free list if omitted in URL
                for cand in free_provs:
                    try:
                        res = await call_server_fn(
                            origin,
                            "drama",
                            method="GET",
                            data={"slug": slug, "provider": cand},
                            client=client,
                        )
                        if isinstance(res, dict) and res.get("episodes"):
                            provider = cand
                            break
                    except Exception:
                        continue
            if not provider:
                raise RuntimeError(
                    f"Could not determine provider for DramaKizz URL: {url} "
                    "(URL should include ?provider=dramabox / netshort / reelshort / dramawave / shortmax / stardusttv)."
                )

            if free_provs and provider not in free_provs:
                raise DRMProtectedError(
                    f"Provider '{provider}' on {urlparse(origin).hostname} requires Premium "
                    f"(free web providers: {', '.join(free_provs)}). "
                    "Try searching DramArchive, DramaTip, or ChartDrama!",
                    series_title=slug.replace("-", " ").title(),
                )

            res = await call_server_fn(
                origin,
                "drama",
                method="GET",
                data={"slug": slug, "provider": provider},
                client=client,
                referer=f"{origin}/drama/{slug}?provider={provider}",
            )

        if not isinstance(res, dict):
            raise RuntimeError(f"Drama not found on DramaKizz for '{slug}' (provider={provider}).")

        title = str(res.get("title") or slug.replace("-", " ").title()).strip()
        drama_id = str(res.get("dramaId") or res.get("id") or "").strip()
        if not drama_id:
            # Fallback: trailing numeric/hex ID embedded in slug (e.g. ...-42000022167)
            m_id = re.search(r"-([0-9a-fA-F]{6,})$", slug)
            if m_id:
                drama_id = m_id.group(1)
        if not drama_id:
            raise RuntimeError(f"DramaKizz did not return a dramaId for '{title}'.")

        raw_eps = res.get("episodes") or []
        if not raw_eps:
            raise RuntimeError(f"No episodes listed on DramaKizz for '{title}'.")

        self._provider = provider
        self._drama_id = drama_id

        episodes: list[Episode] = []
        for idx, item in enumerate(raw_eps, start=1):
            if not isinstance(item, dict):
                continue
            ep_num = int(item.get("number") or idx)
            ep_id = str(item.get("id") or item.get("episodeId") or ep_num).strip()
            self._ep_ids[ep_num] = ep_id
            episodes.append(
                Episode(
                    index=ep_num,
                    title=f"Episode {ep_num}",
                    page_url=f"{origin}/watch/{slug}?provider={provider}&episode={ep_num}",
                    headers={"Referer": f"{origin}/", "Origin": origin},
                )
            )

        episodes.sort(key=lambda e: e.index)
        return SeriesInfo(
            title=title,
            source_url=f"{origin}/drama/{slug}?provider={provider}",
            template=self.name,
            episodes=episodes,
            available_qualities=["auto"],
        )

    async def resolve_episode_stream(
        self, episode: Episode, session: Optional[BrowserSession], preferred_quality: str = "1080"
    ) -> tuple[str, dict[str, str]]:
        ep_id = self._ep_ids.get(episode.index) or str(episode.index)
        origin = self._origin

        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
            res = await call_server_fn(
                origin,
                "playback",
                method="POST",
                data={
                    "provider": self._provider,
                    "dramaId": self._drama_id,
                    "episodeId": ep_id,
                },
                client=client,
                referer=episode.page_url,
            )

        if not isinstance(res, dict):
            raise RuntimeError(f"Empty playback response from DramaKizz for {episode.title}.")

        stream_url = str(res.get("playbackUrl") or res.get("url") or "").strip()
        if not stream_url:
            raise RuntimeError(f"No playbackUrl returned by DramaKizz for {episode.title}.")

        mime = str(res.get("mimeType") or "").lower()
        episode.stream_type = (
            "hls"
            if ("mpegurl" in mime or ".m3u8" in stream_url.lower())
            else "mp4"
        )
        episode.stream_url = stream_url
        episode.headers = {"Referer": f"{origin}/", "Origin": origin}

        # Capture soft subtitle track if DramaKizz returns one in `subtitles`
        picked_sub = pick_preferred_subtitle(res.get("subtitles") or [])
        if picked_sub:
            raw_sub, sub_lang = picked_sub
            episode.subtitle_url = raw_sub if raw_sub.startswith("http") else f"{origin}{raw_sub}"
            episode.subtitle_lang = sub_lang

        return stream_url, episode.headers
