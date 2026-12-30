"""Persistent Gemini API usage tracker & daily/weekly quota monitor."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT

USAGE_DB_PATH = PROJECT_ROOT / "api_usage.json"
USAGE_LOG_PATH = PROJECT_ROOT / "logs" / "api_usage.log"

# Google AI Studio daily quotas reset at midnight Pacific Time (UTC-8 / UTC-7).
# We use fixed UTC-8 as a clean, dependency-free approximation for Pacific quota day.
_PACIFIC_STD = timezone(timedelta(hours=-8))

# Conservative reference Free Tier daily request budgets (user-editable in Settings).
# Google updates per-account Free Tier limits dynamically at https://aistudio.google.com/rate-limit
DEFAULT_FREE_RPD_ESTIMATE: dict[str, int] = {
    "gemini-helium": 250,
    "gemini-4-hydrogen": 250,
    "gemini-3.5-flash-lite": 1000,
    "gemini-3.1-flash-lite": 1000,
}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _quota_day_str(dt_utc: datetime) -> str:
    return dt_utc.astimezone(_PACIFIC_STD).strftime("%Y-%m-%d")


def _load_usage_db() -> dict[str, Any]:
    if not USAGE_DB_PATH.exists():
        return {"events": []}
    try:
        data = json.loads(USAGE_DB_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("events"), list):
            return data
    except Exception:
        pass
    return {"events": []}


def _save_usage_db(data: dict[str, Any]) -> None:
    USAGE_DB_PATH.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def record_api_call(
    *,
    provider: str = "gemini",
    model: str,
    operation: str,
    series_title: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    thought_tokens: int = 0,
    total_tokens: int = 0,
    status: str = "ok",
    latency_ms: int = 0,
    error: str = "",
) -> dict[str, Any]:
    """Append one API call record to both `api_usage.json` and `logs/api_usage.log`."""
    now_utc = _now_utc()
    quota_day = _quota_day_str(now_utc)
    if total_tokens <= 0:
        total_tokens = input_tokens + output_tokens + thought_tokens

    event = {
        "timestamp_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "local_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "quota_day_pt": quota_day,
        "provider": provider,
        "model": model,
        "operation": operation,
        "series_title": series_title,
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "thought_tokens": int(thought_tokens or 0),
        "total_tokens": int(total_tokens or 0),
        "status": status,
        "latency_ms": int(latency_ms or 0),
        "error": error[:200] if error else "",
    }

    db = _load_usage_db()
    db.setdefault("events", []).append(event)
    # Keep up to 10,000 recent events so file stays fast
    if len(db["events"]) > 10_000:
        db["events"] = db["events"][-10_000:]
    _save_usage_db(db)

    try:
        USAGE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        err_part = f" | err={event['error']}" if event["error"] else ""
        line = (
            f"[{event['local_time']}] {provider}/{model} | {operation} | {status} | "
            f"in={event['input_tokens']} out={event['output_tokens']} "
            f"think={event['thought_tokens']} total={event['total_tokens']} | "
            f"{event['latency_ms']}ms | series={series_title or '-'}{err_part}\n"
        )
        with USAGE_LOG_PATH.open("a", encoding="utf-8") as lf:
            lf.write(line)
    except Exception:
        pass

    return event


def get_usage_summary(
    model: str = "gemini-helium",
    daily_limit_override: int | None = None,
) -> dict[str, Any]:
    """Compute today (Pacific quota day), last-7-days, and all-time usage stats."""
    db = _load_usage_db()
    events: list[dict[str, Any]] = db.get("events", [])

    now_utc = _now_utc()
    today_pt = _quota_day_str(now_utc)
    week_cutoff = (now_utc - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
        ok_rows = [r for r in rows if r.get("status") == "ok"]
        rate_limited = sum(1 for r in rows if r.get("status") == "rate_limited")
        errors = sum(1 for r in rows if r.get("status") == "error")
        return {
            "requests_total": len(rows),
            "requests_ok": len(ok_rows),
            "rate_limited": rate_limited,
            "errors": errors,
            "input_tokens": sum(int(r.get("input_tokens") or 0) for r in rows),
            "output_tokens": sum(int(r.get("output_tokens") or 0) for r in rows),
            "thought_tokens": sum(int(r.get("thought_tokens") or 0) for r in rows),
            "total_tokens": sum(int(r.get("total_tokens") or 0) for r in rows),
        }

    today_all = [e for e in events if e.get("quota_day_pt") == today_pt]
    today_model = [e for e in today_all if e.get("model") == model]
    week_all = [e for e in events if str(e.get("timestamp_utc") or "") >= week_cutoff]

    est_rpd = (
        int(daily_limit_override)
        if daily_limit_override and daily_limit_override > 0
        else DEFAULT_FREE_RPD_ESTIMATE.get(model, 250)
    )
    used_today_model = len(today_model)
    est_remaining_today = max(0, est_rpd - used_today_model)

    by_model_today: dict[str, int] = {}
    for e in today_all:
        m = str(e.get("model") or "unknown")
        by_model_today[m] = by_model_today.get(m, 0) + 1

    return {
        "quota_day_pt": today_pt,
        "model": model,
        "estimated_daily_rpd": est_rpd,
        "used_today_model": used_today_model,
        "estimated_remaining_today": est_remaining_today,
        "today": _agg(today_all),
        "today_model": _agg(today_model),
        "last_7_days": _agg(week_all),
        "all_time": _agg(events),
        "by_model_today": by_model_today,
        "recent_events": events[-10:],
        "usage_db_path": str(USAGE_DB_PATH),
        "usage_log_path": str(USAGE_LOG_PATH),
    }
