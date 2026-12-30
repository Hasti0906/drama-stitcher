"""Configuration and future-proof domain/template registry."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SITES_CONFIG_PATH = PROJECT_ROOT / "sites.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "templates": {
        "dramafren": {
            "description": "WordPress moviestream-dramabox sites (e.g. dramafren.org)",
            "domains": ["v2.dramafren.org", "dramafren.org"],
            "url_patterns": ["msdb_book="],
        },
        "dramatip": {
            "description": "Next.js /series/<slug> micro-drama sites (e.g. dramatip.net)",
            "domains": ["dramatip.net", "www.dramatip.net"],
            "url_patterns": ["/series/"],
        },
        "dramarchive": {
            "description": "DramArchive free micro-drama archive (dramarchive.com)",
            "domains": ["dramarchive.com", "www.dramarchive.com"],
            "url_patterns": ["/watch/"],
        },
        "chartdrama": {
            "description": "ChartDrama / FindDrama JSON-API catalog (chartdrama.com)",
            "domains": ["chartdrama.com", "www.chartdrama.com"],
            "url_patterns": ["/d/", "/p/"],
        },
        "dramakizz": {
            "description": "DramaKizz pure HTTP multi-provider catalog (dramakizz.online)",
            "domains": ["dramakizz.online", "www.dramakizz.online"],
            "url_patterns": ["/drama/"],
        },
    },
    "settings": {
        "output_dir": "output",
        "preferred_quality": "1080",
        "delete_episodes_after_stitch": True,
        "add_chapters": True,
        "max_concurrent_downloads": 3,
        "visible_browser": False,
        "completion_sound": "guitar",
        "use_gpu_encoding": True,
        "soft_subtitles": True,
        "site_priority": ["dramarchive", "dramatip", "chartdrama", "dramakizz", "dramafren"],
        "asr_engine": "paraformer-zh",
        "asr_source_lang": "zh",
        "ai_target_lang": "en",
        "gemini_model": "gemini-helium",
        "gemini_daily_rpd_budget": 250,
        "gemini_min_interval_sec": 4.5,
    },
}


def load_config() -> dict[str, Any]:
    if not SITES_CONFIG_PATH.exists():
        save_config(DEFAULT_CONFIG)
        return json.loads(json.dumps(DEFAULT_CONFIG))
    with SITES_CONFIG_PATH.open("r", encoding="utf-8") as f:
        data = json.load(f)
    # Ensure required keys & newly added built-in templates exist
    data.setdefault("templates", {})
    for tpl_name, tpl_defaults in DEFAULT_CONFIG["templates"].items():
        data["templates"].setdefault(tpl_name, json.loads(json.dumps(tpl_defaults)))
    data.setdefault("settings", {})
    for k, v in DEFAULT_CONFIG["settings"].items():
        data["settings"].setdefault(k, v)
    return data


def save_config(config: dict[str, Any]) -> None:
    with SITES_CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
        f.write("\n")


def extract_domain(url: str) -> str:
    parsed = urlparse(url.strip())
    return (parsed.hostname or "").lower()


def resolve_template(url: str, config: dict[str, Any]) -> tuple[str | None, str]:
    """Resolve which site template handles `url`.

    Returns (template_name, reason) where reason is:
      - "domain": exact or subdomain match in sites.json
      - "pattern": URL structure signature match (survives domain changes!)
      - "unknown": no match found
    """
    domain = extract_domain(url)
    templates: dict[str, Any] = config.get("templates", {})

    # 1. Exact or parent-domain match
    for tpl_name, tpl_cfg in templates.items():
        for saved_domain in tpl_cfg.get("domains", []):
            sd = saved_domain.lower().strip()
            if not sd:
                continue
            if domain == sd or domain.endswith("." + sd):
                return tpl_name, "domain"

    # 2. Structural URL pattern match (auto-handles mirror/domain rotation!)
    lower_url = url.lower()
    for tpl_name, tpl_cfg in templates.items():
        for pattern in tpl_cfg.get("url_patterns", []):
            if pattern.lower() in lower_url:
                return tpl_name, "pattern"

    return None, "unknown"


def add_domain_to_template(config: dict[str, Any], template_name: str, domain: str) -> bool:
    domain = domain.lower().strip()
    if not domain or template_name not in config.get("templates", {}):
        return False
    domains: list[str] = config["templates"][template_name].setdefault("domains", [])
    if domain not in domains:
        domains.append(domain)
        save_config(config)
        return True
    return False


def remove_domain_from_template(config: dict[str, Any], template_name: str, domain: str) -> bool:
    domain = domain.lower().strip()
    if template_name not in config.get("templates", {}):
        return False
    domains: list[str] = config["templates"][template_name].get("domains", [])
    if domain in domains:
        domains.remove(domain)
        save_config(config)
        return True
    return False


def replace_domain_in_template(
    config: dict[str, Any], template_name: str, old_domain: str, new_domain: str
) -> bool:
    old_d = old_domain.lower().strip()
    new_d = new_domain.lower().strip()
    if not new_d or template_name not in config.get("templates", {}):
        return False
    domains: list[str] = config["templates"][template_name].setdefault("domains", [])
    if old_d in domains:
        idx = domains.index(old_d)
        domains[idx] = new_d
    elif new_d not in domains:
        domains.append(new_d)
    save_config(config)
    return True


def get_output_dir(config: dict[str, Any]) -> Path:
    raw = config.get("settings", {}).get("output_dir", "output")
    p = Path(raw)
    if not p.is_absolute():
        p = PROJECT_ROOT / p
    p.mkdir(parents=True, exist_ok=True)
    return p


def sanitize_filename(name: str, max_len: int = 90) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.rstrip(". ")
    if not cleaned:
        cleaned = "untitled_drama"
    return cleaned[:max_len].strip()
